"""Whether saved model settings can serve PPAP: each use called once, side by side (the back office's 「检查」, #421).

Checking is its own action on what is saved: saving never calls a model. The result is returned to the person who
asked and never stored. Used for the platform models and for an enterprise's own model alike.
"""

from __future__ import annotations

import asyncio
import io
from collections.abc import Mapping
from dataclasses import replace
from typing import Literal, TypedDict

from documents.ai import AIError, run_json_async
from documents.model_access import ModelAccess, ModelPurpose, ModelUnavailable, model_access_scope

from product.logs import emit
from product.store.model_credentials import DEEP_DEFAULT_EFFORT

Use = Literal["text", "structured", "vision", "coding"]
# timeout: no answer in time; provider_status: the model service refused (its HTTP status only, never its text);
# invalid_output: an answer that is not what was asked; request_failed: no answer at all (not reachable);
# unconfigured: nothing usable is set for this use.
Reason = Literal["timeout", "provider_status", "invalid_output", "request_failed", "unconfigured"]
USES: tuple[Use, ...] = ("text", "structured", "vision", "coding")
# Each use at most this long; the uses run side by side, so the whole check answers within about a minute.
TIMEOUT = 60


class Outcome(TypedDict):
    use: Use
    ok: bool
    reason: Reason | None
    status: int | None


def _probe_image() -> bytes:
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (320, 120), "white")
    ImageDraw.Draw(image).text((20, 30), "P-204", fill="black", font=ImageFont.load_default(size=48))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def _schema(field: str) -> dict:
    return {"type": "object", "properties": {field: {"type": "string"}}, "required": [field], "additionalProperties": False}


async def _call(use: Use) -> bool:
    """One call for this use; whether its answer is what was asked."""
    if use == "structured":
        result = await run_json_async("model_check", prompt="北京是哪个国家的首都？", schema=_schema("country"), max_tokens=2000, timeout=TIMEOUT)
        return isinstance(result.output, dict) and bool(str(result.output.get("country") or "").strip())
    if use == "vision":
        result = await run_json_async("model_check", purpose="vision", prompt="读取图中的编号。", images=[_probe_image()], schema=_schema("number"), max_tokens=2000, timeout=TIMEOUT)
        return isinstance(result.output, dict) and "204" in str(result.output.get("number") or "")
    purpose: ModelPurpose = "coding" if use == "coding" else "text"
    result = await run_json_async("model_check", purpose=purpose, prompt='只返回 JSON：{"ok": true}', max_tokens=2000, timeout=TIMEOUT)
    return bool(result.output)


async def _outcome(use: Use) -> Outcome:
    try:
        ok = await _call(use)
    except ModelUnavailable:
        return {"use": use, "ok": False, "reason": "unconfigured", "status": None}
    except AIError as error:
        reason: Reason = error.code if error.code in ("timeout", "provider_status", "invalid_output") else "request_failed"  # type: ignore[assignment]
        return {"use": use, "ok": False, "reason": reason, "status": error.status if reason == "provider_status" else None}
    except Exception as error:  # noqa: BLE001 - whatever else went wrong, this use gave no answer
        emit("model_check_error", use=use, error=type(error).__name__)
        return {"use": use, "ok": False, "reason": "request_failed", "status": None}
    return {"use": use, "ok": ok, "reason": None if ok else "invalid_output", "status": None}


async def _check(accesses: Mapping[ModelPurpose, ModelAccess | ModelUnavailable]) -> list[Outcome]:
    def resolve(purpose: ModelPurpose) -> ModelAccess:
        access = accesses.get(purpose)
        if not isinstance(access, ModelAccess):
            raise access if isinstance(access, ModelUnavailable) else ModelUnavailable()
        return replace(access, reasoning_effort=access.reasoning_effort or DEEP_DEFAULT_EFFORT) if purpose == "coding" else access

    with model_access_scope(resolve):
        return list(await asyncio.gather(*(_outcome(use) for use in USES)))


def check(accesses: Mapping[ModelPurpose, ModelAccess | ModelUnavailable]) -> list[Outcome]:
    """Text, structured output, vision and Deep, each called once at its own effort; one outcome per use, in that order."""
    return asyncio.run(_check(accesses))
