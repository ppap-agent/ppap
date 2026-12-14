"""Whether a model configuration can serve PPAP: one text, one structured and one vision call, before it is saved.

Used for the platform models and for an enterprise's own model alike (`/ops`, #390, #421).
"""

from __future__ import annotations

import io
from collections.abc import Mapping

from documents.ai import AIError, run_json
from documents.model_access import ModelAccess, ModelPurpose, ModelUnavailable, model_access_scope


def _probe_image() -> bytes:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (240, 80), "white")
    ImageDraw.Draw(image).text((10, 30), "P-204", fill="black")
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def check_capabilities(accesses: Mapping[ModelPurpose, ModelAccess]) -> list[str]:
    """The calls these models could not answer ("text", "structured", "vision"). An empty list means they can be saved."""
    missing = []
    with model_access_scope(lambda purpose: accesses[purpose]):
        for name, call in (
            ("text", lambda: run_json("tenant_key_check", prompt='只返回 JSON：{"ok": true}', max_tokens=50, timeout=60)),
            (
                "structured",
                lambda: run_json(
                    "tenant_key_check",
                    prompt="北京是哪个国家的首都？",
                    schema={"type": "object", "properties": {"country": {"type": "string"}}, "required": ["country"], "additionalProperties": False},
                    max_tokens=100,
                    timeout=60,
                ),
            ),
            (
                "vision",
                lambda: run_json(
                    "tenant_key_check",
                    purpose="vision",
                    prompt="读取图中的编号。",
                    images=[_probe_image()],
                    schema={"type": "object", "properties": {"number": {"type": "string"}}, "required": ["number"], "additionalProperties": False},
                    max_tokens=100,
                    timeout=60,
                ),
            ),
        ):
            try:
                if not call().output:
                    missing.append(name)
            except (AIError, ModelUnavailable):
                missing.append(name)
    return missing


def failed_uses(accesses: Mapping[ModelPurpose, ModelAccess]) -> list[str]:
    """The uses (text, vision) a check found failing; any error of the check itself fails both."""
    try:
        missing = check_capabilities(accesses)
    except Exception:  # noqa: BLE001 - a check that cannot run saves nothing
        return ["text", "vision"]
    return sorted({"text" if name == "structured" else name for name in missing})
