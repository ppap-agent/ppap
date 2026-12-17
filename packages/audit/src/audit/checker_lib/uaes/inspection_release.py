"""Read item-specific customer decisions from a frozen, native-text release, without a prescribed template."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from documents.files.text_rows import scanned_pages
from documents.original import Original

from audit.engine.checkers.text_evidence import native_fragments
from audit.engine.rule_engine import ReadAbort
from audit.models import ExcelCell, Locator, ModelObservation, PdfBlock, WordCell, WordParagraph
from audit.proofs import ReadFailure
from audit.tools.batch import version_of
from audit.tools.text import TextReadError, read_facts


class _Field(ModelObservation):
    source: str
    value: str


class _Decision(ModelObservation):
    issuer: _Field
    part: _Field
    supplier: _Field | None
    item: _Field
    specification: _Field | None
    statement: _Field
    action: Literal["accepted", "refused", "unclear"]


class _Decisions(ModelObservation):
    coverage: Literal["complete", "uncertain"]
    decisions: list[_Decision]


_INSTRUCTIONS = (
    "只读原件中本次顾客对具体尺寸超差项实际作出的处理，不决定审核结果。不返回仅笼统认可整件的文字，不提取填表说明、申请人的建议或历史案例。"
    "每条记录分别摘录签发顾客、其批准对象的零件号、供应商、尺寸项号、原要求（若写有）及顾客决定原句。来源键带原页/原表位置，"
    "所有字段只取明确属于同一份有效决定的内容，不可跨记录/跨附件拼接。不要把发给顾客的申请或第三方说法当成顾客批准。"
    "value必须逐字来自对应source。statement必须照录所在来源的完整原文，保留否定、对象、限制和条件。"
    "accepted只用于已对该项本次实测偏差明确无条件放行；明确拒绝写refused；尚待审批、附条件、相互冲突、对象或范围不明确写unclear。"
    "若放行范围受批号、日期、图版、数值上限或特定实测值等限制而未能核对，action必须为unclear，不可默认为覆盖本次。声明只对本次该项实测差异无条件放行才为accepted。"
    "无法认定出具主体或条目归属，或无法完整识别当前决定时，coverage为uncertain。不得根据推定的惯例补字段。"
)


def _address(location: Locator) -> str:
    if isinstance(location, ExcelCell):
        return f"{location.sheet}:{location.cell}"
    if isinstance(location, WordCell):
        return f"{location.table}:{location.row}:{location.column}"
    if isinstance(location, WordParagraph):
        return f"p{location.paragraph}"
    assert isinstance(location, PdfBlock)
    return f"{location.page}:{location.block}"


def _record(location: Locator) -> tuple[str | int, str | int] | None:
    if isinstance(location, ExcelCell):
        return location.sheet, location.cell.lstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    if isinstance(location, WordCell):
        return location.table, location.row
    return None


def _read_release(doc: Original, instructions: str, witness) -> list[_Decision] | ReadFailure:
    fragments = native_fragments(doc)
    if not fragments:
        return []
    locations = {f"{i}@{_address(loc)}": loc for i, loc in enumerate(fragments)}
    sources = {key: fragments[loc] for key, loc in locations.items()}
    try:
        result = read_facts("uaes_ir_release", sources=sources, instructions=instructions, result=_Decisions)
    except TextReadError as exc:
        return exc.problem
    except ReadAbort as exc:
        if exc.status != "UNABLE":
            raise
        return []
    if result.coverage != "complete":
        return []
    used: dict[str, None] = {}
    for event in result.decisions:
        for field in (event.issuer, event.part, event.supplier, event.item, event.specification, event.statement):
            if field is None:
                continue
            text = sources.get(field.source)
            if not text or not field.value.strip():
                return []
            if field is event.statement:
                if text.strip() != field.value.strip():
                    return []
            elif not re.search(rf"(?<![\w.±/-]){re.escape(field.value)}(?![\w.±/-])", text, re.ASCII):
                return []
            used[field.source] = None
        statement = _record(locations[event.statement.source])
        if statement and any(field and _record(locations[field.source]) != statement for field in (event.item, event.specification)):
            return []
    for key in used:
        witness(locations[key], sources[key], doc.file_version_id)
    return result.decisions


def read_releases(witness, items, *, item_role="尺寸项号") -> dict[str, list[_Decision] | ReadFailure]:
    """Read each original independently and never commit a partially validated release."""
    instructions = _INSTRUCTIONS if item_role == "尺寸项号" else _INSTRUCTIONS.replace("尺寸超差项", "不合格项目").replace("尺寸项号", item_role).replace("实测偏差", "不合格项目")
    grouped = {}
    for item in items:
        path = Path(item.file_metadata.get("source_pdf_url") or item.file_url)
        if path.suffix.lower() not in {".pdf", ".docx", ".xlsx", ".xlsm", ".xls"} or scanned_pages(str(path)):
            continue
        doc = Original(version_of(item), path)
        if records := _read_release(doc, instructions, witness):
            grouped[doc.file_version_id] = records
    return grouped
