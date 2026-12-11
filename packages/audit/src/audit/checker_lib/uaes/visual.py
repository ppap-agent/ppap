"""Read UAES visual fields, distinguish unreadable marks, and verify a controlled stamp."""

from __future__ import annotations

import unicodedata
from collections.abc import Collection
from typing import Any

from documents.excel.emf import placed_inscriptions
from documents.original import Original
from documents.table.address import ref

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.clauses import ClauseReadError, read_failure
from audit.contracts import AuditInput
from audit.engine.rule_engine import ReadAbort
from audit.engine.rule_engine.context import unable as unread_field
from audit.tools.visual import Presence, VisualReadError, VisualReading, observe


def read_visual_fields(item: AuditInput, fields: dict[str, str], *, native: bool, existential_fields: Collection[str] = ()) -> tuple[VisualReading, ReadAbort | None]:
    """Keep located facts when a visual read stops or the model is unavailable."""
    try:
        reading = observe(item, fields, operation="uaes_original_visual_facts", existential_fields=existential_fields)
    except VisualReadError as exc:
        cause = exc.cause
        reading = VisualReading(dict.fromkeys(fields), frozenset(), exc.sources)
        return reading, read_failure(cause, native=native)
    return reading, unread_field(reading.unavailable_reason) if reading.unavailable_reason is not None else None


def controlled_stamp(doc: Original, item: AuditInput, reads: OriginalReads) -> tuple[Presence, str]:
    """Check for a placed stamp inscription or a visual witness. Only an inspected, illegible mark can fail for illegibility."""
    try:
        for table, visual, text in placed_inscriptions(doc.path, doc.snapshot):
            area = visual.get("range") or visual.get("bounds") or ([visual["from"]["row"], visual["from"]["column"]] * 2 if "from" in visual else None)
            legend = "".join(unicodedata.normalize("NFKC", text).split()).casefold()
            if legend in {"受控", "controlled"} and area:
                first_row, first_column, last_row, last_column = area
                reads.record({"kind": "xlsx_range", "sheet": table["id"], "start": ref(first_row, first_column), "end": ref(last_row, last_column)}, text, visual=True)
                return "present", "原件中盖有受控章（图片内文字“" + text.strip() + "”）。"
    except Exception as exc:
        raise ClauseReadError("原件读取失败，尚未取得业务结论。", reads.evidence, checks_performed=len(reads.sources), priority="P1") from exc
    fields = {"controlled_stamp": "原件中存在真实的受控印迹。非受控、不受控等否定印文不是受控章；只有“受控章/受控/盖章处”标签或空白栏也不算。"}
    reading, error = read_visual_fields(item, fields, native=False, existential_fields=("controlled_stamp",))
    reads.include_visual(reading)
    if error:
        if error.status == "ERR":
            raise ClauseReadError(error.message, reads.evidence, checks_performed=len(reads.sources), priority="P1")
        return "unknown", error.message
    state = reading.state("controlled_stamp")
    return state, {
        "present": "已从原件核实受控章。",
        "absent": "原件没有受控章。",
        "unreadable": "原件上的受控章无法辨识，需人工复核。",
        "unknown": "检查程序未能核实受控章，需人工复核。",
    }[state]


def transcribe_field(image: bytes, prompt: str, schema: dict[str, Any], subject: str, *, output_correction: str | None = None) -> dict[str, Any]:
    """One image of an original transcribed into `schema` by the image model; the model transcribes, code decides."""
    from documents.model_access import ModelUnavailable

    from audit.tools.visual import VisualFactsUnavailable, transcribe

    try:
        return transcribe([image], prompt, schema, output_correction=output_correction)
    except VisualFactsUnavailable:
        raise unread_field(f"当前运行环境不提供原件图像转写，{subject}尚未核实，需人工复核。") from None
    except Exception as exc:
        if isinstance(exc, ModelUnavailable) and exc.code in ModelUnavailable.UNGRANTED:
            raise unread_field(f"当前没有可用的模型，{subject}尚未核实，需人工复核。") from None
        raise read_failure(exc) from exc
