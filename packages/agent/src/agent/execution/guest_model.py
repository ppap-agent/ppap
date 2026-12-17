"""Model process adapters confined to the guest; no application credentials."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, TypeVar, cast
from urllib.parse import quote, urlsplit

from audit.models import Artifact
from pydantic import BaseModel, Field

from agent.execution.activity import ActivityRelay
from agent.execution.budget import MAX_BODY
from agent.execution.secure_files import read_json, read_regular, reject_constant, unique_object

# What Pi loads natively from its agent directory: the fixed instructions (AGENTS.md) and the
# reference skills. Each run gets a fresh read-only copy; nothing from the work directory is trusted.
DEEP_AGENT = Path(__file__).resolve().parents[1] / "deep_agent"

T = TypeVar("T", bound=BaseModel)
ReasoningEffort = Literal["xhigh", "high", "medium", "low"]
# Any effort a Responses endpoint accepts; empty sends none and the model decides.
EFFORT = r"^(|none|minimal|low|medium|high|xhigh)$"


class ModelProtocolError(ValueError):
    """The model CLI did not return a valid terminal protocol message."""

    STOP_REASONS = ("length", "aborted", "error", "missing_final", "sdk_exception", "missing_terminal", "log_limit")

    def __init__(self, message: str, *, stop_reason: object = None, returncode: int | None = None) -> None:
        super().__init__(message)
        self.detail = f"pi_{stop_reason}" if stop_reason in self.STOP_REASONS else type(self).__name__
        self.returncode = returncode


class InvalidModelArtifact(ModelProtocolError):
    """Pi finished successfully but its receipt or output file needs correction."""


class ModelGrant(Artifact):
    """A short-lived local capability. It names one model per use and holds no provider key."""

    base_url: str
    token: str = Field(min_length=32, max_length=2048)
    # The coding model, which the agent uses.
    model: str = Field(min_length=1, max_length=128)
    text_model: str = Field(default="", max_length=128)
    vision_model: str = Field(default="", max_length=128)
    # Each use sends its configured effort itself; the gateway never changes a request.
    text_effort: str = Field(default="", pattern=EFFORT)
    vision_effort: str = Field(default="", pattern=EFFORT)
    # The deep review's effort: the execution policy's, which the host adds to the gateway's grant.
    # Only Pi needs it; a grant for checker programs alone has none.
    coding_effort: ReasoningEffort | None = None
    provider: str = Field(default="responses-compatible", min_length=1, max_length=64)
    revision: str = Field(default="", max_length=64)
    deployment: str = Field(default="", pattern=r"^$|^[a-f0-9]{64}$")
    wall_seconds: int = Field(ge=1, le=3600, strict=True)
    checkpoints: bool = False

    @staticmethod
    def fields_for(identity: Mapping[str, str]) -> dict[str, str]:
        """The non-secret grant fields for a frozen identity: one model per use."""
        model = identity.get("model", "")
        fields = {"model": identity.get("coding_model") or model, "text_model": model, "vision_model": identity.get("vision_model") or model}
        fields.update({key: identity[key] for key in ("provider", "revision", "deployment") if identity.get(key)})
        return fields

    def models(self) -> dict[str, str]:
        return {"text": self.text_model or self.model, "vision": self.vision_model or self.model, "coding": self.model}

    def matches(self, identity: Mapping[str, str]) -> bool:
        """The grant serves exactly the models frozen for this operation."""
        # An identity that names one model uses it for every purpose.
        model = identity.get("model", "")
        frozen = {"text": model, "vision": identity.get("vision_model") or model, "coding": identity.get("coding_model") or model}
        return self.models() == frozen and all(getattr(self, key) == identity.get(key, "") for key in ("provider", "revision", "deployment"))

    def access_scope(self):
        """Every use goes through the local gateway with this grant; never an environment key."""
        from documents.model_access import ModelAccess, model_access_scope
        from pydantic import SecretStr

        models = self.models()
        efforts = {"text": self.text_effort, "vision": self.vision_effort, "coding": self.coding_effort or ""}
        return model_access_scope(
            lambda purpose: ModelAccess(
                api_key=SecretStr(self.token), provider=self.provider, model=models[purpose], base_url=self.base_url, source="grant", revision=self.revision, reasoning_effort=efforts[purpose]
            )
        )

    def record_calls(self):
        """Every direct model call's record goes to the gateway, which stores it by round (#360); the guest stores nothing."""
        from documents.model_calls import model_call_recorder

        return model_call_recorder(GatewayCallLog(self.base_url, self.token))


class GatewayCallLog:
    """Hands each record, with images the gateway has not had yet, to the local gateway under the grant."""

    PATH = "/ppap/model-calls"

    def __init__(self, base_url: str, token: str) -> None:
        # The guest checked the grant's loopback endpoint before any call.
        url = urlsplit(base_url)
        self.host, self.port, self.path = url.hostname or "127.0.0.1", url.port or 80, url.path.rstrip("/") + self.PATH
        self.token = token
        self.sent: set[str] = set()

    def write(self, record: dict[str, Any], images: Mapping[str, bytes]) -> None:
        import base64
        import http.client

        body = json.dumps({"record": record, "images": {digest: base64.b64encode(image).decode("ascii") for digest, image in images.items() if digest not in self.sent}}, ensure_ascii=False)
        connection = http.client.HTTPConnection(str(self.host), self.port, timeout=30)
        try:
            connection.request("POST", self.path, body.encode(), {"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
            response = connection.getresponse()
            response.read()
        finally:
            connection.close()
        if response.status == 202:
            return
        if response.status != 204:
            raise ModelProtocolError(f"Model call record refused ({response.status})")
        self.sent.update(images)

    def failed(self, record: dict[str, Any], code: str) -> None:
        # The gateway saw the call and knows its record is missing; the guest keeps nothing.
        return


def sandbox_profile() -> str:
    isolation = os.environ.get("PPAP_GUEST_ISOLATION")
    if isolation == "container-only":
        profile = os.environ.get("PPAP_GUEST_SANDBOX")
        if os.getuid() != 10001 or profile not in {"off", "ppap"}:
            raise ModelProtocolError("Invalid container-only guest configuration")
        return profile
    raise ModelProtocolError("Unsupported guest isolation")


class ModelRunner:
    def __init__(self, grant: dict[str, Any]) -> None:
        self.grant = ModelGrant.model_validate(grant)
        url = urlsplit(self.grant.base_url)
        container_only = os.environ.get("PPAP_GUEST_ISOLATION") == "container-only" and os.getuid() == 10001
        local_http = container_only and url.scheme == "http" and url.hostname in {"127.0.0.1", "localhost"}
        if (url.scheme != "https" and not local_http) or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError("A HTTPS or authorized loopback model gateway is required")
        self.wall_seconds = self.grant.wall_seconds
        self.input_tokens = 0
        self.output_tokens = 0
        self.tool_calls = 0
        self.completed_tool_calls = 0
        self.compactions = 0
        # Provider token counts are observed when every turn reports them.
        self.usage_known = True

    def run(self, work: Path, prompt: str, schema: type[T], deadline: float) -> T:
        """Let the agent finish file work before it emits a small terminal receipt."""
        artifact = "execution.json"
        if (work / artifact).exists() or (work / artifact).is_symlink():
            raise ModelProtocolError("Stage artifact already exists")
        (work / "artifact_schema.json").write_text(json.dumps(schema.model_json_schema()))
        artifact_prompt = (
            prompt + "\nRead the supplied inputs and artifact_schema.json, then write the complete output as valid JSON to execution.json. "
            "Re-open execution.json and verify its required identities, frozen sources and full schema. Do not add fields outside that schema. "
            'After finishing the work, your final response must be exactly {"completed":true,"artifact":"execution.json"}. '
            "This is only a completion receipt; it must not contain the business output. "
            "A receipt without a complete execution.json fails the stage."
        )
        if self.grant.coding_effort is None:
            raise ModelProtocolError("The grant carries no review effort")
        terminal = self._run(work, artifact_prompt, deadline, reasoning_effort=self.grant.coding_effort)
        try:
            receipt = json.loads(terminal.get("result", ""), object_pairs_hook=unique_object, parse_constant=reject_constant)
        except (ValueError, TypeError):
            receipt = None
        if not isinstance(receipt, dict) or receipt.get("completed") is not True or receipt != {"completed": True, "artifact": artifact}:
            raise InvalidModelArtifact("Invalid artifact completion receipt")
        try:
            output = read_json(work, (artifact,), 16 * 1024 * 1024)
        except (OSError, ValueError) as error:
            raise InvalidModelArtifact("Missing or invalid stage artifact") from error
        return schema.model_validate(output)

    def _run(self, work: Path, prompt: str, deadline: float, *, reasoning_effort: ReasoningEffort) -> dict[str, Any]:
        raise NotImplementedError


def install_deep_agent(home: Path) -> None:
    """Copy AGENTS.md and skills/ into Pi's agent directory, read-only, exactly as shipped."""
    shutil.copy2(DEEP_AGENT / "AGENTS.md", home / "AGENTS.md")
    shutil.copytree(DEEP_AGENT / "skills", home / "skills")
    for path in [home / "AGENTS.md", *(home / "skills").rglob("*")]:
        # Files are read-only; directories stay removable with the work directory.
        if path.is_file():
            path.chmod(0o400)


def pi_logs(work: Path) -> Path:
    """Pi's own event and error logs, kept beside its working directory so it never reads them."""
    return work.parent / ".pi-logs" / work.name


class PiRunner(ModelRunner):
    # Where live steps go while Pi runs (deep review only); None sends none.
    activity: Path | None = None
    # The file being reviewed, so each file shows its own steps and attributes gateway calls.
    activity_target: str | None = None
    target_id: str | None = None
    # The round's documents as steps name them; steps name nothing else.
    activity_originals: frozenset[str] | None = None

    """Fixed Pi SDK process with the same artifact and execution-grant contract."""

    def _accumulate_stream_usage(self, events: list[dict[str, Any]]) -> None:
        """Recover observed token and tool counts from completed turns when a run is interrupted before a terminal receipt."""
        self.usage_known = False
        for event in events:
            usage: Any = None
            kind = event.get("type")
            if kind == "tool_execution_start":
                self.tool_calls += 1
            elif kind == "compaction_end":
                self.compactions += 1
                usage = event.get("usage")
            elif kind == "message_end" and isinstance(event.get("message"), dict):
                usage = event["message"].get("usage")
            if isinstance(usage, dict):
                parts = [usage.get("input"), usage.get("output"), usage.get("cacheRead", 0), usage.get("cacheWrite", 0)]
                if all(type(v) is int and v >= 0 for v in parts):
                    inp, out, cr, cw = cast(list[int], parts)
                    self.input_tokens += inp + cr + cw
                    self.output_tokens += out

    def _run(self, work: Path, prompt: str, deadline: float, *, reasoning_effort: ReasoningEffort) -> dict[str, Any]:
        if time.monotonic() >= deadline:
            raise TimeoutError("Model deadline exceeded")
        sandbox_profile()
        home = work / "pi-home"
        home.mkdir(mode=0o700)
        install_deep_agent(home)
        (work / "prompt.txt").write_text(prompt, encoding="utf-8")
        scoped_target = self.target_id or self.activity_target
        scoped_base_url = f"{self.grant.base_url.rstrip('/')}/targets/{quote(scoped_target, safe='')}" if scoped_target else self.grant.base_url
        config = {
            "home": str(home),
            "prompt": str(work / "prompt.txt"),
            "base_url": scoped_base_url,
            "max_request_bytes": MAX_BODY,
            "checkpoints": self.grant.checkpoints,
            "deadline_ms": int((time.time() + (deadline - time.monotonic())) * 1000),
            "token": self.grant.token,
            "model": self.grant.model,
            "reasoning_effort": reasoning_effort,
        }
        request = home / "request.json"
        request.write_text(json.dumps(config), encoding="utf-8")
        request.chmod(0o600)
        env = {
            # Pi inspects originals with the same Python (and libraries) that runs the checker.
            "PATH": str(Path(sys.executable).parent) + ":/usr/local/bin:/usr/bin:/bin",
            "HOME": str(home),
            "LANG": "C.UTF-8",
            # The child inherits the guest's address-space limit, but starts with a clean environment.
            "MALLOC_ARENA_MAX": "2",
            "PI_CODING_AGENT_DIR": str(home),
            "PI_OFFLINE": "1",
            "PI_TELEMETRY": "0",
            "SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt",
            "SSL_CERT_DIR": "/etc/ssl/certs",
        }
        if pythonpath := os.environ.get("PYTHONPATH"):
            env["PYTHONPATH"] = pythonpath
        logs = pi_logs(work)
        logs.mkdir(parents=True, mode=0o700)
        poll_error: BaseException | None = None
        with (logs / "stdout.jsonl").open("xb") as stdout, (logs / "stderr.log").open("xb") as stderr:
            separate_session = os.environ.get("PPAP_GUEST_ISOLATION") != "container-only"
            process = subprocess.Popen(
                ["/usr/local/bin/ppap-pi", str(request)],
                cwd=work,
                env=env,
                stdout=stdout,
                stderr=stderr,
                start_new_session=separate_session,
            )
            relay = ActivityRelay(logs / "stdout.jsonl", self.activity, self.activity_target, self.activity_originals) if self.activity is not None else None
            try:
                while True:
                    finished = process.poll() is not None
                    if not finished and time.monotonic() >= deadline:
                        poll_error = TimeoutError("Model stage deadline exceeded")
                        break
                    if stdout.tell() > 16 * 1024 * 1024 or stderr.tell() > 1024 * 1024:
                        poll_error = ModelProtocolError("Model log limit exceeded", stop_reason="log_limit")
                        break
                    if relay is not None:
                        relay.pump()
                    if finished:
                        break
                    time.sleep(0.05)
            finally:
                if process.poll() is None:
                    if separate_session:
                        try:
                            os.killpg(process.pid, signal.SIGTERM)
                        except ProcessLookupError:
                            pass
                    elif hasattr(process, "terminate"):
                        process.terminate()
                    try:
                        process.wait(timeout=0.5)
                    except (subprocess.TimeoutExpired, TypeError):
                        pass
                if separate_session:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                elif process.poll() is None:
                    process.kill()
                process.wait()
        terminal = None
        stream_events: list[dict[str, Any]] = []
        if poll_error is not None:
            raw_path = logs / "stdout.jsonl"
            with raw_path.open("rb") as handle:
                output = handle.read(16 * 1024 * 1024)
            for line in output.split(b"\n"):
                if not line:
                    continue
                try:
                    event = json.loads(line, object_pairs_hook=unique_object, parse_constant=reject_constant)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    if event.get("type") == "result" and terminal is None:
                        terminal = event
                    else:
                        stream_events.append(event)
            if terminal is not None:
                usage = terminal.get("usage")
                counts = [usage.get(name) if isinstance(usage, dict) else None for name in ("input_tokens", "output_tokens")]
                if all(type(value) is int and value >= 0 for value in counts):
                    self.input_tokens += cast(int, counts[0])
                    self.output_tokens += cast(int, counts[1])
                self.usage_known = False
                for name in ("tool_calls", "completed_tool_calls", "compactions"):
                    value = terminal.get(name)
                    if type(value) is int and value >= 0:
                        setattr(self, name, getattr(self, name) + value)
            else:
                self._accumulate_stream_usage(stream_events)
            raise poll_error
        try:
            output = read_regular(logs, ("stdout.jsonl",), 16 * 1024 * 1024)
        except ValueError:
            raise ModelProtocolError("Invalid model output stream") from None
        for line in output.split(b"\n"):
            if not line:
                continue
            try:
                event = json.loads(line, object_pairs_hook=unique_object, parse_constant=reject_constant)
            except ValueError:
                raise ModelProtocolError("Invalid Pi event") from None
            if isinstance(event, dict):
                if event.get("type") == "result":
                    if terminal is not None:
                        raise ModelProtocolError("Duplicate terminal model result")
                    terminal = event
                else:
                    stream_events.append(event)
        if terminal is None:
            self._accumulate_stream_usage(stream_events)
            raise ModelProtocolError("Missing terminal model result", stop_reason="missing_terminal", returncode=process.returncode)
        # Usage and tool counts are observations. Preserve valid partial counts even when usage_known is False.
        usage = terminal.get("usage")
        counts = [usage.get(name) if isinstance(usage, dict) else None for name in ("input_tokens", "output_tokens")]
        if all(type(value) is int and value >= 0 for value in counts):
            self.input_tokens += cast(int, counts[0])
            self.output_tokens += cast(int, counts[1])
            if terminal.get("usage_known") is False:
                self.usage_known = False
        else:
            self.usage_known = False
        for name in ("tool_calls", "completed_tool_calls", "compactions"):
            value = terminal.get(name)
            if type(value) is int and value >= 0:
                setattr(self, name, getattr(self, name) + value)
        if process.returncode != 0 or terminal.get("stop_reason") != "end_turn" or terminal.get("is_error") is not False or terminal.get("subtype") != "success":
            raise ModelProtocolError(f"Model stage failed (exit {process.returncode})", stop_reason=terminal.get("stop_reason"))
        return terminal
