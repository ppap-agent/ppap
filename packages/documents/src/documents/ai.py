"""The one entry for direct model calls (text and vision); the Deep agent has its own runtime.

PydanticAI owns the transport, the output parsing and a bounded output correction. PPAP
keeps its prompts and validates meaning after this returns: a schema-valid answer is not
a correct one, and unknown or missing evidence never becomes PASS here.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

import httpx2  # noqa: E402
from openai import AsyncOpenAI  # noqa: E402
from openai.types.responses import Response  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from pydantic_ai import Agent, BinaryContent, ModelMessage, ModelResponse, NativeOutput, PromptedOutput, StructuredDict, capture_run_messages  # noqa: E402
from pydantic_ai.exceptions import ContentFilterError, ModelConnectionError, ModelHTTPError, TransportPhase, UnexpectedModelBehavior  # noqa: E402
from pydantic_ai.models import ModelRequestParameters  # noqa: E402
from pydantic_ai.models.openai import OpenAIResponsesModel, OpenAIResponsesModelSettings  # noqa: E402
from pydantic_ai.profiles.openai import OpenAIModelProfile  # noqa: E402
from pydantic_ai.providers.openai import OpenAIProvider  # noqa: E402
from pydantic_ai.settings import ModelSettings  # noqa: E402
from pydantic_ai.usage import RequestUsage, RunUsage  # noqa: E402

from documents.model_access import MODEL_USER_AGENT, ModelAccess, ModelPurpose, ModelUnavailable, current_model_access, streams_only  # noqa: E402
from documents.model_calls import CALL_HEADER, FORMAT, CallRecorder, current_recorder, current_scope, image_sha256, recording, text_request  # noqa: E402

# One correction of an unparsable answer; an operation never loops on the model.
OUTPUT_RETRIES = 1
MAX_TOKENS = 1000
_OBJECT = {"type": "object", "additionalProperties": True}


class AIError(RuntimeError):
    """A direct call did not produce an answer. The message is only a code, never provider text.

    ``status`` is the provider's HTTP status for ``provider_status`` (tells a rate limit from an outage); it is a number only.
    """

    def __init__(self, code: str, status: int | None = None, *, phase: TransportPhase | None = None, usage: RequestUsage | None = None) -> None:
        self.code = code
        self.status = status
        self.phase = phase if phase in ("pool", "connect", "write", "read") else None
        self.usage = usage
        super().__init__(code)


@dataclass(frozen=True)
class AIResult:
    output: dict[str, Any]
    # Provider token counts when reported; observation only, never a success condition.
    input_tokens: int | None = None
    output_tokens: int | None = None
    model: str = ""

    def usage(self) -> dict[str, Any] | None:
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return {"input_tokens": self.input_tokens, "output_tokens": self.output_tokens, "source": "provider"}


_OBSERVER: ContextVar[Callable[[str, AIResult | None, float], None] | None] = ContextVar("ai_usage_observer", default=None)


@contextmanager
def usage_observer(callback: Callable[[str, AIResult | None, float], None]) -> Iterator[None]:
    """Report each call (task, result or None on failure, seconds) to the owner's tracker."""
    token = _OBSERVER.set(callback)
    try:
        yield
    finally:
        _OBSERVER.reset(token)


class _ResponsesModel(OpenAIResponsesModel):
    """Require a provider receipt before the agent can accept or correct JSON."""

    def _process_provider_details(self, response: Response) -> dict[str, Any]:
        # The SDK invokes this hook on the JSON response or a terminal SSE event.
        return {"response_status": "incomplete" if response.incomplete_details is not None else response.status}

    async def request(self, messages: list[ModelMessage], model_settings: ModelSettings | None, model_request_parameters: ModelRequestParameters) -> ModelResponse:
        streaming = self.profile.get("openai_responses_requires_streaming", False)
        try:
            response = await super().request(messages, model_settings, model_request_parameters)
        except UnexpectedModelBehavior:
            if streaming:  # Includes an empty stream before even the first event.
                raise AIError("receipt_unknown") from None
            raise
        details = response.provider_details or {}
        status = details.get("response_status")
        if details.get("finish_reason") == "max_output_tokens":
            raise AIError("token_limit", usage=response.usage)
        if status in ("incomplete", "failed", "cancelled"):
            raise AIError("provider_status", usage=response.usage)
        # Some compatible non-streaming endpoints send a complete object without status.
        if status == "completed" or (not streaming and status is None):
            return response
        raise AIError("receipt_unknown")


def _model(access: ModelAccess, timeout: float) -> OpenAIResponsesModel:
    client = AsyncOpenAI(
        api_key=access.api_key.get_secret_value(),
        base_url=access.base_url,
        max_retries=0,
        timeout=timeout,
        # Retry only TCP/TLS setup, before any POST bytes can reach the provider.
        http_client=httpx2.AsyncClient(transport=httpx2.AsyncHTTPTransport(retries=1, trust_env=False), follow_redirects=False, trust_env=False, timeout=timeout),
    )
    profile = OpenAIModelProfile(openai_responses_requires_streaming=streams_only(access.base_url))
    return _ResponsesModel(access.model, provider=OpenAIProvider(openai_client=client), profile=profile)


def _settings(
    access: ModelAccess, max_tokens: int, timeout: float, reasoning_effort: str | None, call_id: str | None, deadline: float, task: str, purpose: ModelPurpose
) -> OpenAIResponsesModelSettings:
    headers = {"User-Agent": MODEL_USER_AGENT}
    if access.source == "grant":
        # Local guest and gateway share the host monotonic clock. Never forward these headers upstream.
        from documents.ocr.observation import current_ocr_observation

        # Peer OCR observations must make independent requests even when their
        # images and prompts match. Only a retry of the same peer may resume.
        scope = current_scope()
        if "scan_source" in scope:
            # A resumed run can skip the first consuming clause. Attribute the
            # call to its consumer in the log, but restore by the scanned original.
            scope.pop("target", None)
            scope.pop("clause", None)
        identity = (purpose, task, scope, current_ocr_observation())
        headers["X-PPAP-Deadline"] = str(deadline)
        headers["X-PPAP-Scope"] = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    if call_id:
        headers[CALL_HEADER] = call_id
    settings = OpenAIResponsesModelSettings(openai_store=False, max_tokens=max_tokens, timeout=timeout, extra_headers=headers)
    # A task that only reformats text may ask for less reasoning than the deployment default.
    effort = reasoning_effort or access.reasoning_effort
    if effort:
        settings["openai_reasoning_effort"] = effort  # type: ignore[typeddict-item]
    return settings


async def _run(
    access: ModelAccess,
    *,
    purpose: ModelPurpose,
    instructions: str,
    prompt: str,
    images: Sequence[bytes],
    schema: dict[str, Any] | None,
    max_tokens: int,
    timeout: float,
    reasoning_effort: str | None = None,
    call_id: str | None = None,
    deadline: float,
    task: str,
) -> AIResult:
    output_type = StructuredDict(schema or _OBJECT, name=(schema or {}).get("title") or "answer")
    # Vision keeps the provider's native JSON Schema contract; text asks for JSON in the
    # prompt, which every Responses-compatible endpoint we use accepts.
    output = NativeOutput(output_type) if purpose == "vision" and schema else PromptedOutput(output_type)
    model = _model(access, timeout)
    agent: Agent[None, dict[str, Any]] = Agent(model, output_type=output, instructions=instructions or None, retries=OUTPUT_RETRIES)
    content: list[Any] = [prompt, *(BinaryContent(image, media_type="image/png") for image in images)]
    settings = _settings(access, max_tokens, timeout, reasoning_effort, call_id, deadline, task, purpose)
    try:
        result = await agent.run(content, model_settings=settings)
        answer, usage = result.output, result.usage
    finally:
        await model.client.close()
    if not isinstance(answer, dict):
        raise AIError("invalid_output")
    known = usage.requests > 0 and (usage.input_tokens or usage.output_tokens)
    return AIResult(answer, usage.input_tokens if known else None, usage.output_tokens if known else None, access.model)


def _error_code(exc: BaseException, *, gateway: bool = False) -> str:
    if isinstance(exc, ModelUnavailable):
        raise exc
    if isinstance(exc, AIError):
        return exc.code
    if gateway and isinstance(exc, ModelHTTPError):
        if exc.status_code == 408:
            return "queue_timeout"
        receipt = (exc.headers or {}).get("x-ppap-receipt")
        if exc.status_code == 502 and receipt in ("token_limit", "not_sent"):
            return receipt
        if exc.status_code in (409, 502) and receipt == "unknown":
            return "receipt_unknown"
    if isinstance(exc, (TimeoutError, httpx2.TimeoutException)) or "timeout" in type(exc).__name__.lower():
        return "timeout"
    if isinstance(exc, UnexpectedModelBehavior):
        return "invalid_output"
    if isinstance(exc, ModelHTTPError):
        return "provider_status"
    return "request_failed"


def _output_reason(exc: BaseException, messages: Sequence[ModelMessage]) -> str:
    """Classify the last response only. No provider text, input, field names or exception messages."""
    last = messages[-1] if messages else None
    if isinstance(exc, ContentFilterError):
        return "content_filter"
    if isinstance(last, ModelResponse) and not last.parts:
        return "empty_response"
    if isinstance(exc, AIError):  # _run received a non-object
        return "non_object"
    cause = exc.__cause__
    if cause and not isinstance(cause, ValidationError):
        cause = cause.__cause__
    if isinstance(cause, ValidationError):
        for error in cause.errors(include_input=False, include_context=False, include_url=False):
            if not error["loc"] and error["type"] == "json_invalid":
                return "invalid_json"
            if not error["loc"] and error["type"] == "dict_type":
                return "non_object"
    return "unexpected_response"


async def run_json_async(
    task: str,
    *,
    prompt: str,
    instructions: str | None = None,
    purpose: ModelPurpose = "text",
    images: Sequence[bytes] = (),
    schema: dict[str, Any] | None = None,
    max_tokens: int | None = None,
    timeout: float = 900,
    reasoning_effort: str | None = None,
    replay: Callable[[], tuple[str, Any]] | None = None,
) -> AIResult:
    """Ask the model for one JSON object. The model and key come from the current scope.

    Where a recorder is installed, the call leaves one record (#360). ``replay`` names the call as offline
    replay matches it, as (kind, request); a direct text call is matched by its own parameters.
    """
    access = current_model_access(purpose)
    recorder = current_recorder()
    call_id = uuid4().hex if recorder is not None else None
    started = time.monotonic()
    observer = _OBSERVER.get()
    try:
        async with asyncio.timeout(timeout):
            with capture_run_messages() if recorder is not None else nullcontext(()) as messages:
                result = await _run(
                    access,
                    purpose=purpose,
                    instructions=instructions or "",
                    prompt=prompt,
                    images=images,
                    schema=schema,
                    max_tokens=MAX_TOKENS if max_tokens is None else max_tokens,
                    timeout=timeout,
                    reasoning_effort=reasoning_effort,
                    call_id=call_id,
                    deadline=started + timeout,
                    task=task,
                )
    except BaseException as exc:
        seconds = time.monotonic() - started
        if observer is not None:
            observer(task, None, seconds)
        interrupted = isinstance(exc, (KeyboardInterrupt, SystemExit, asyncio.CancelledError))
        # Provider bodies may echo a credential or the document; keep only a code.
        code = "cancelled" if interrupted else _error_code(exc, gateway=access.source == "grant")
        status = exc.status_code if isinstance(exc, ModelHTTPError) else None
        phase = exc.phase if isinstance(exc, ModelConnectionError) else None
        if recorder is not None and call_id is not None:
            reason = _output_reason(exc, messages) if code == "invalid_output" else None
            usage = RunUsage()
            if isinstance(exc, AIError) and exc.usage is not None:
                usage.incr(exc.usage)
                for message in messages:
                    if isinstance(message, ModelResponse):
                        usage.incr(message.usage)
            _record(recorder, call_id, task, purpose, access, reasoning_effort, instructions, prompt, images, schema, max_tokens, timeout, replay, None, seconds, code, reason, status, phase, usage)
        if interrupted:
            raise
        raise AIError(code, status, phase=phase) from None
    seconds = time.monotonic() - started
    if observer is not None:
        observer(task, result, seconds)
    # JSON permits U+0000, but a finding stored in PostgreSQL cannot contain it.
    # Reject the observation before proof construction. Stripping it could join
    # unrelated digits or alter the original text. The call still consumed usage.
    invalid = _contains_nul(result.output)
    if recorder is not None and call_id is not None:
        _record(recorder, call_id, task, purpose, access, reasoning_effort, instructions, prompt, images, schema, max_tokens, timeout, replay, result, seconds, "invalid_output" if invalid else "ok")
    if invalid:
        raise AIError("invalid_output")
    return result


def _contains_nul(value: object) -> bool:
    if isinstance(value, dict):
        return any("\x00" in key or _contains_nul(item) for key, item in value.items())
    if isinstance(value, list):
        return any(map(_contains_nul, value))
    return isinstance(value, str) and "\x00" in value


def _record(
    recorder: CallRecorder,
    call_id: str,
    task: str,
    purpose: ModelPurpose,
    access: ModelAccess,
    reasoning_effort: str | None,
    instructions: str | None,
    prompt: str,
    images: Sequence[bytes],
    schema: dict[str, Any] | None,
    max_tokens: int | None,
    timeout: float,
    replay: Callable[[], tuple[str, Any]] | None,
    result: AIResult | None,
    seconds: float,
    code: str,
    output_reason: str | None = None,
    http_status: int | None = None,
    phase: TransportPhase | None = None,
    failed_usage: RunUsage | None = None,
) -> None:
    """Hand one call's record to the recorder. Nothing here changes the call's result."""
    record: dict[str, Any] = {"format": FORMAT, "call_id": call_id, "task": task, "purpose": purpose, "code": code}
    if output_reason is not None:
        record["output_reason"] = output_reason
    if type(http_status) is int and 100 <= http_status <= 599:
        record["http_status"] = http_status
    if phase in ("pool", "connect", "write", "read"):
        record["transport_phase"] = phase
    try:
        kind, request = replay() if replay is not None else (purpose, text_request(task, instructions=instructions, prompt=prompt, schema=schema, max_tokens=max_tokens))
        answer = json.dumps(result.output, ensure_ascii=False) if result is not None else None
        stored = {image_sha256(image): bytes(image) for image in images}
        record.update(
            recording(kind, request, answer, access.model),
            # Who answered: never the key or the full endpoint address.
            identity={
                "host": urlsplit(access.base_url).hostname or "",
                "model": access.model,
                "reasoning_effort": reasoning_effort or access.reasoning_effort,
                "revision": access.revision,
                "source": access.source,
            },
            images=[image_sha256(image) for image in images],
            timeout=timeout,
            usage=result.usage() if result is not None else None,
            duration_ms=max(0, round(seconds * 1000)),
            scope=current_scope(),
        )
        if failed_usage and (failed_usage.input_tokens or failed_usage.output_tokens):
            record["usage"] = {"input_tokens": failed_usage.input_tokens, "output_tokens": failed_usage.output_tokens, "source": "provider"}
        recorder.write(record, stored)
    except Exception as exc:  # noqa: BLE001 - a lost record never changes the call
        try:
            recorder.failed(record, "model_call_record_failed:" + type(exc).__name__)
        except Exception:  # noqa: BLE001
            pass


def run_json(task: str, **kwargs: Any) -> AIResult:
    """Synchronous form for worker and checker code that is not itself async."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(run_json_async(task, **kwargs))
    # Called from inside an event loop: run on a private loop in this context's copy.
    box: dict[str, Any] = {}
    context = copy_context()

    def target() -> None:
        try:
            box["result"] = context.run(asyncio.run, run_json_async(task, **kwargs))
        except BaseException as exc:
            box["error"] = exc

    thread = threading.Thread(target=target, name="ppap-ai-call")
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box["result"]
