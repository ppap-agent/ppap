"""Multi-carrier workbook opening, coordinate translation, and ProofChecker-safe proof builders.

Connects ``Original`` (``.xlsx``, ``.xls``, ``.xlsm``, ``.pdf``, ``.docx``) to the four declarative layout
extractors in ``audit.tools.layout_extractors`` without mutable agent classes or global resources.
Every ``EvidenceSource`` returned through ``CarrierWorkbook`` is verified against ``doc.snapshot`` so downstream
``ProofChecker.verify_clause_proof`` always sees authentic original coordinates and verbatim excerpts.
"""

from __future__ import annotations

import hashlib
import inspect
import io
import os
import re
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import cached_property
from pathlib import Path
from typing import Any, Literal, TypeVar

from documents.contracts import ConversionArtifact, FileRef
from documents.excel import ExcelLoader, load_excel_workbook
from documents.original import Original
from documents.pdf.observations import graphic_inside, valid_pdf_bbox
from documents.table.address import ref
from documents.table.reader import visual_region
from documents.word import (
    WordDocument,
    WordImageEvidence,
    WordParagraphBlock,
    WordTableBlock,
    extract_docx_structure,
    resolve_docx_image_evidence,
    word_document_to_workbook,
)
from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_core import _contains_excerpt
from audit.clauses import ClauseReadError, PreparedProof, UnreadableOriginal, quote_clause
from audit.contracts import AuditEvidence, AuditInput, EvidenceDiagnostic, EvidenceSource, GroupContextInput
from audit.engine.checkers.date_utils import normalize_excel_date
from audit.engine.rule_engine.context import unable
from audit.engine.runtime import get_runtime
from audit.evidence import TextWindow, inspect_text_window, native_pdf_cells, resolve
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, ExcelRange, ExcelSheet, FileSpan, Locator, PdfCell, PdfPage, WordCell, WordParagraph
from audit.proofs import (
    ClauseProof,
    ContainsDigit,
    DeadlineCriterion,
    DecimalPlaces,
    DelimitedPair,
    EachCriterion,
    EachRow,
    EqualsExpect,
    ExactlyOne,
    FilledGrid,
    FilledRow,
    FormFields,
    InSetExpect,
    Marked,
    MergeScope,
    Met,
    NonEmptyExpect,
    PointOutcome,
    ReadScope,
    RelationCheckpoint,
    RowChoice,
    RowCriterion,
    RowDateOrder,
    RowFields,
    RowPresence,
    ScopeDefect,
    SupplyDefect,
    TargetCheckpoint,
    TargetDefect,
    TriggeredColumn,
    Undetermined,
    UnreadGap,
    Violated,
    is_blank_token,
    proof_all,
    proof_any,
)
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread, check_each, check_scalar
from audit.tools.batch import registered_counterparts, unidentified_files, version_of
from audit.tools.compare import compact, inline_field_value
from audit.tools.layout_extractors import (
    ColumnBindSpec,
    DetailRow,
    FieldBindSpec,
    IncompleteTable,
    MissingTableHeader,
    WorksheetFacts,
    bind_fields,
    header_failure,
    observe_checkbox,
    scan_detail_rows,
    select_sheets,
)
from audit.tools.visual import VisualReading

_T = TypeVar("_T")

STANDARD_TABLE_FORMATS: frozenset[str] = frozenset({".xlsx", ".xls", ".xlsm", ".pdf"})
DOCX_TABLE_FORMATS: frozenset[str] = frozenset({".xlsx", ".xls", ".xlsm", ".pdf", ".docx"})

_UNCONFIRMED_PDF_CODES = frozenset(
    {
        "native_table_unconfirmed",
        "native_visual_evidence_required",
        "ocr_evidence_unconfigured",
        "ocr_page_selection_required",
        "ocr_table_unconfirmed",
        "ocr_cell_unconfirmed",
    }
)


@dataclass(frozen=True, slots=True)
class DocxTableContract:
    """Declarative recognition contract for one primary DOCX business table."""

    title: str
    anchors: tuple[str, ...]
    minimum_anchor_hits: int = 2
    placeholder_markers: tuple[str, ...] = ()
    named_tables: tuple[tuple[str, tuple[str, ...], int], ...] = ()
    scoring_headers: tuple[tuple[str, ...], ...] = ()


EQUIPMENT_DOCX_CONTRACT = DocxTableContract(
    title="设备验收清单",
    anchors=("产线/工序", "设备开发", "设备验收", "设备", "验收结果"),
    scoring_headers=(
        ("设备名称", "设备"),
        ("设备供应商", "供应商", "厂家", "制造商"),
        ("设备编号", "资产编号"),
        ("产线/工序", "工序", "工位"),
        ("数量", "台数"),
        ("验收结果", "状态", "结论"),
    ),
)

PSW_DOCX_CONTRACT = DocxTableContract(
    title="PSW主表",
    anchors=("零件提交保证书", "重量", "供应商名称/供应商代码", "提交原因", "认可情况"),
    placeholder_markers=("xxxx", "填写禁用物质报告编号", "sample", "示例"),
    named_tables=(("尺寸/材料/性能结果附表", ("尺寸结果", "材料试验", "性能试验"), 2),),
    scoring_headers=(
        ("零件名称",),
        ("零件号", "顾客零件号"),
        ("重量",),
        ("供应商名称", "制造厂名称"),
        ("提交等级",),
        ("认可情况", "处置"),
    ),
)


@dataclass(frozen=True, slots=True)
class CarrierOpenIssue:
    """Non-throwing business or observation issue encountered while preparing a carrier workbook."""

    kind: Literal["unable", "missing_table", "ambiguous_table"]
    reason: str
    artifact: ConversionArtifact | None = None


def _norm_docx_text(value: object) -> str:
    return "".join(str(value).split()).lower()


def _sheet_all_text(sheet: Worksheet) -> str:
    return _norm_docx_text("\n".join(str(cell.value) for row in sheet.iter_rows() for cell in row if cell.value is not None))


def _score_docx_sheet(sheet: Worksheet, contract: DocxTableContract) -> tuple[int, int, int, int]:
    header_hits = 0
    header_end_row = sheet.max_row + 1
    if contract.scoring_headers:
        max_scan = min(sheet.max_row or 1, 20)
        matched_roles: dict[int, int] = {}
        for row_idx in range(1, max_scan + 1):
            for col_idx in range(1, (sheet.max_column or 1) + 1):
                val = sheet.cell(row_idx, col_idx).value
                key = compact(val)
                if not key:
                    continue
                for role_idx, aliases in enumerate(contract.scoring_headers):
                    if role_idx not in matched_roles and any(compact(alias) in key for alias in aliases if compact(alias)):
                        matched_roles[role_idx] = row_idx + 1
        header_hits = len(matched_roles)
        if matched_roles:
            header_end_row = min(matched_roles.values())
    data_cells = 0
    if header_end_row <= (sheet.max_row or 0):
        data_cells = sum(1 for row in sheet.iter_rows(min_row=header_end_row) for cell in row if cell.value is not None and bool(str(cell.value).strip()))
    text = _sheet_all_text(sheet)
    anchor_hits = sum(_norm_docx_text(anchor) in text for anchor in contract.anchors)
    placeholder_hits = sum(text.count(_norm_docx_text(marker)) for marker in contract.placeholder_markers)
    return header_hits, data_cells, anchor_hits, -placeholder_hits


class _DocxLocatorMap:
    """Maps worksheet cell coordinates back to 1-based WordCell / WordParagraph original locators."""

    def __init__(self, document: WordDocument, workbook: Workbook, images: tuple[WordImageEvidence, ...]) -> None:
        tables = [block for block in document.blocks if isinstance(block, WordTableBlock)]
        self._table_by_sheet = {id(sheet): table for sheet, table in zip(workbook.worksheets, tables, strict=False)}
        self.document = document
        self.images = images

    def _cell_position(self, ws: Worksheet, source_path: str) -> tuple[int, int] | None:
        table = self._table_by_sheet.get(id(ws))
        if table is None:
            return None
        matching = [cell for cell in table.cells if cell.origin and source_path.startswith(cell.source.path)]
        if not matching:
            return None
        chosen = max(matching, key=lambda item: len(item.source.path))
        return chosen.row + 1, chosen.col + 1

    def source_locator(self, part: str, path: str) -> Locator | None:
        if part != "word/document.xml":
            return None
        for block in self.document.blocks:
            if block.source.part != part:
                continue
            if isinstance(block, WordTableBlock):
                hit = re.fullmatch(r"body/tbl\[(\d+)\]", block.source.path)
                if hit is None:
                    continue
                for cell in block.cells:
                    if cell.origin and (path == cell.source.path or path.startswith(cell.source.path + "/")):
                        return WordCell(table=int(hit[1]), row=cell.row + 1, column=cell.col + 1)
            elif isinstance(block, WordParagraphBlock):
                hit = re.fullmatch(r"body/p\[(\d+)\]", block.source.path)
                if hit is not None and (path == block.source.path or path.startswith(block.source.path + "/")):
                    return WordParagraph(paragraph=int(hit[1]))
        return None

    def cell_locator(self, ws: Worksheet, row: int, column: int) -> Locator | None:
        table = self._table_by_sheet.get(id(ws))
        if table is None:
            return None
        for cell in table.cells:
            if cell.origin and cell.row <= row - 1 < cell.row + cell.rowspan and cell.col <= column - 1 < cell.col + cell.colspan:
                return self.source_locator(cell.source.part, cell.source.path)
        return None

    def cells_in(self, ws: Worksheet, area: ExcelRange) -> Iterator[WordCell]:
        table = self._table_by_sheet.get(id(ws))
        if table is None or not (hit := re.fullmatch(r"body/tbl\[(\d+)\]", table.source.path)):
            return
        top, left = _coord_to_row_col(area.start)
        bottom, right = _coord_to_row_col(area.end)
        for cell in table.cells:
            if cell.origin and cell.row < bottom and cell.col < right and cell.row + cell.rowspan >= top and cell.col + cell.colspan >= left:
                yield WordCell(table=int(hit[1]), row=cell.row + 1, column=cell.col + 1)

    def checkbox_controls(self, ws: Worksheet, *, include_characters: bool = True) -> list[tuple[int, int, bool]]:
        controls: list[tuple[int, int, bool]] = []
        kinds = {"checkbox_character", "content_control"} if include_characters else {"content_control"}
        for item in self.document.visual_evidence:
            if item.kind not in kinds or item.checked is None:
                continue
            pos = self._cell_position(ws, item.source.path)
            if pos is not None:
                controls.append((*pos, item.checked))
        return sorted(controls, key=lambda entry: (entry[0], entry[1], not entry[2]))


def _coord_to_row_col(address: str) -> tuple[int, int]:
    from openpyxl.utils.cell import coordinate_to_tuple

    return coordinate_to_tuple(address)


@dataclass(frozen=True)
class RequiredTable:
    rows: tuple[DetailRow, ...]
    scope: ReadScope
    header_failure: str | None = None

    @property
    def found(self) -> bool:
        return self.header_failure is None


@dataclass(frozen=True)
class SelectedFields:
    entries: tuple[tuple[str, RawFact[Any]], ...]
    layout: tuple[PointOutcome, ...] = ()
    scope: ReadScope | None = None


@dataclass(frozen=True)
class SelectedRows:
    """Rows selected by the layout. The rule owns the applicability test."""

    rows: tuple[tuple[str, DetailRow], ...]
    layout: tuple[PointOutcome, ...] = ()
    scope: ReadScope | None = None


def _date_order(carrier: CarrierWorkbook, rule: str, point: str, row: DetailRow, order: RowDateOrder) -> Iterator[PointOutcome]:
    days = []
    sources = []
    for role in (order.start, order.end):
        fact = row.fields[role]
        if not isinstance(fact, Read):
            reason = fact.reason if isinstance(fact, Unread) else "未取得日期"
            evidence = (fact.source,) if isinstance(fact, Unread) and fact.source else ()
            yield Undetermined(gap=UnreadGap(point_id=f"{point}/{role}", scope_label=role, reason=reason, sources=evidence))
        elif (day := normalize_excel_date(fact.raw)) is None:
            actual = str(fact.raw) if fact.raw is not None else ""
            yield violated_scope(
                carrier,
                point_id=f"{point}/{role}",
                requirement=f"{role}须为可识别的日期",
                observation=f"第{row.row_index}行{role}为「{actual}」，不是有效日期",
                rule_text=rule,
                sources=(fact.source,),
            )
        else:
            days.append(day)
            sources.append(fact.source)
    if len(days) < 2:
        if sources:
            yield Met(witnesses=tuple(sources))
        return
    start, end = days
    if start < end or (order.allow_same_day and start == end):
        yield Met(witnesses=tuple(sources))
    else:
        relation = "不晚于" if order.allow_same_day else "早于"
        yield violated_scope(
            carrier,
            point_id=f"{point}/order",
            requirement=f"{order.start}须{relation}同行的{order.end}",
            observation=f"第{row.row_index}行{order.start}为{start}，{order.end}为{end}",
            rule_text=rule,
            sources=sources,
        )


def _row_presence(carrier: CarrierWorkbook, rule: str, point: str, row: DetailRow, each: RowPresence) -> PointOutcome:
    # A readable false premise or a true consequent suffices. A defect needs both sides.
    facts = row.fields
    if each.when:
        name, predicate = each.when
        guard = facts[name]
        if isinstance(guard, Read) and predicate.is_violated_by("" if guard.raw is None else str(guard.raw)):
            return Met(point_id=point, witnesses=(guard.source,))
    for name in each.fields:
        entry = facts[name]
        if isinstance(entry, Read) and entry.raw is not None and str(entry.raw).strip():
            return Met(point_id=point, witnesses=(entry.source,))
    sources = []
    for name in each.columns:
        value = facts[name]
        if not isinstance(value, Read):
            reason = value.reason if isinstance(value, Unread) else "未定位对应字段"
            return undetermined_unread(carrier, point_id=point, scope_label=name, reason=reason, sources=(value.source,) if isinstance(value, Unread) and value.source else ())
        sources.append(value.source)
    roles = "、".join(each.fields)
    requirement = f"至少填写{roles}中的一列" if len(each.fields) > 1 else f"填写{roles}"
    return violated_scope(carrier, point_id=point, requirement=requirement, observation=f"应填行的{roles}为空", rule_text=rule, sources=sources)


def _row_witness(row: DetailRow, each: EachRow | RowFields | RowDateOrder, point: str) -> tuple[PointOutcome, bool]:
    key = row.fields[each.key]
    witnesses = []
    if isinstance(key, Read):
        witnesses.append(key.source)
        if not isinstance(each, EachRow) or not each.when:
            return Met(witnesses=tuple(witnesses)), True
        for name in each.when.fields:
            field = row.fields[name]
            if isinstance(field, Read) and not each.when.matches.is_violated_by("" if field.raw is None else str(field.raw)):
                return Met(witnesses=(key.source, field.source)), True
        # A compulsory condition has its own checkpoint per field, including unread fields.
        if each.when.required:
            return Met(witnesses=(key.source,)), False
        names = each.when.fields
    else:
        names = (each.key,)
    for name in names:
        field = row.fields[name]
        if not isinstance(field, Read):
            reason = field.reason if isinstance(field, Unread) else "未取得适用条件"
            sources = (field.source,) if isinstance(field, Unread) and field.source else ()
            return Undetermined(gap=UnreadGap(point_id=f"{point}/{name}", scope_label=name, reason=reason, sources=sources)), False
        witnesses.append(field.source)
    return Met(witnesses=tuple(witnesses)), False


def _exactly_one(carrier: CarrierWorkbook, rule: str, point: str, facts: Sequence[RawFact[Any]], choice: ExactlyOne) -> PointOutcome:
    known = [fact for fact in facts if isinstance(fact, Read)]
    selected = [fact.source for fact in known if not choice.selected.is_violated_by("" if fact.raw is None else str(fact.raw))]
    if len(selected) < 2 and len(known) < len(facts):
        unread = [fact.source for fact in facts if isinstance(fact, Unread) and fact.source]
        return undetermined_unread(carrier, point_id=point, scope_label=choice.role, reason="候选列未全部读清，无法确认是否只有一列被选中", sources=unread)
    sources = tuple(fact.source for fact in known)
    if len(selected) == 1:
        return Met(point_id=point, witnesses=sources)
    return violated_scope(carrier, point_id=point, requirement=f"{choice.role}列必须且仅能勾选一列", observation=f"{choice.role}勾选了 {len(selected)} 列", rule_text=rule, sources=selected or sources)


def _populated_row(carrier: CarrierWorkbook, rule: str, point: str, row: DetailRow, each: FilledRow | RowChoice) -> ClauseProof:
    facts = {role: row.fields[role] for role in each.columns}
    active = any(isinstance(value, Read) and not is_blank_token(value.raw, blank_tokens=each.written.blank_tokens) for value in facts.values())
    if not active:
        # A row containing only unread and blank cells might be a spacer. Blank neighbours are not defects yet.
        return proof_all(*(check_scalar(value, each.written, point_id=f"{point}/{role}", field=role, rule_quote=rule) for role, value in facts.items() if not isinstance(value, Read)))
    if isinstance(each, FilledRow):
        return proof_all(*(check_scalar(value, each.written, point_id=f"{point}/{role}", field=role, rule_quote=rule) for role, value in facts.items()))
    key = facts[each.key]
    if not isinstance(key, Read) or is_blank_token(key.raw, blank_tokens=each.written.blank_tokens):
        return check_scalar(key, each.written, point_id=f"{point}/{each.key}", field=each.key, rule_quote=rule)
    predicate, quote = each.otherwise if each.matches.is_violated_by(str(key.raw)) else each.then
    target = check_scalar(facts[each.target], predicate, point_id=f"{point}/{each.target}", field=each.target, rule_quote=quote)
    return ClauseProof(outcomes=(Met(witnesses=(key.source,)), *target.outcomes), target_checks=target.target_checks)


def prove_rows(carrier: CarrierWorkbook, rule: str, each: RowCriterion, select: Callable[[CarrierWorkbook, str, tuple[str, ...]], SelectedRows]) -> ClauseProof:
    if carrier.issue:
        return issue_proof(carrier, rule_text=rule, requirement="原件应包含可读的" + "、".join(each.columns))
    selection = select(carrier, rule, each.columns)
    outcomes = list(selection.layout)
    if not selection.rows and not outcomes and selection.scope and selection.scope.empty_basis and selection.scope.is_complete:
        outcomes.append(met_outcome(carrier, scope=selection.scope, summary=selection.scope.empty_basis))
    elif not selection.rows and not any(isinstance(item, (Violated, Undetermined)) for item in outcomes):
        raise ClauseReadError("未取得应查行或范围证据。", None)
    checks: list[TargetCheckpoint] = []
    for point, row in selection.rows:
        if isinstance(each, (FilledRow, RowChoice)):
            proof = _populated_row(carrier, rule, point, row, each)
            outcomes.extend(proof.outcomes)
            checks.extend(proof.target_checks)
            continue
        if isinstance(each, RowPresence):
            outcomes.append(_row_presence(carrier, rule, point, row, each))
            continue
        evidence, applies = _row_witness(row, each, point)
        outcomes.append(evidence)
        if isinstance(each, EachRow) and each.when and each.when.required and isinstance(row.fields[each.key], Read):
            for role in each.when.fields:
                fact = row.fields[role]
                proof = check_scalar(fact, each.when.required, point_id=f"{point}/{role}", field=role, rule_quote=rule)
                outcomes.extend(proof.outcomes)
                checks.extend(proof.target_checks)
        if not applies:
            continue
        if isinstance(each, RowDateOrder):
            outcomes.extend(_date_order(carrier, rule, point, row, each))
            continue
        if isinstance(each, RowFields):
            for role, expected in each.fields.items():
                if isinstance(expected, DeadlineCriterion):
                    raise ClauseReadError("时间条件尚未绑定本轮审核时刻。", None)
                proof = check_scalar(row.fields[role], expected, point_id=f"{point}/{role}", field=role, rule_quote=rule)
                outcomes.extend(proof.outcomes)
                checks.extend(proof.target_checks)
            continue
        if isinstance(each.predicate, ExactlyOne):
            outcomes.append(_exactly_one(carrier, rule, point, [row.fields[name] for name in each.fields], each.predicate))
            continue
        for role in each.fields:
            if isinstance(each.predicate, DecimalPlaces):
                outcomes.append(_precision(carrier, rule, f"{point}/{role}", role, row.fields[role], each.predicate))
            else:
                proof = check_scalar(row.fields[role], each.predicate, point_id=f"{point}/{role}", field=role, rule_quote=rule)
                outcomes.extend(proof.outcomes)
                checks.extend(proof.target_checks)
    return ClauseProof(outcomes=tuple(outcomes), target_checks=tuple(checks), scope=selection.scope)


def decimal_places(value: object, number_format: str, criterion: DecimalPlaces) -> int | None:
    """Count displayed digits, distinguishing optional placeholders and literal text."""
    if not isinstance(value, (int, float, Decimal)) or isinstance(value, bool):
        text = str(value).strip()
        number = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
        match = re.search(number, text.replace(",", "")) if criterion.basis == "printed_number" else re.fullmatch(number, text)
        return len(match[0].partition(".")[2]) if match else None

    numeric = Decimal(str(value))
    raw = len(format(numeric, "f").partition(".")[2])
    if criterion.basis == "numeric_cell" and raw == criterion.places:
        return raw
    sections = re.sub(r'"[^"]*"|\\.|[_*].', "", number_format).split(";")
    index = 2 if numeric == 0 and len(sections) >= 3 else int(numeric < 0 and len(sections) >= 2)
    section = sections[index]
    if section.lower() in {"general", "@"}:
        return raw
    if re.search(r"\[[<>=]", number_format):
        raise ValueError("conditional_number_format")
    section = re.sub(r"\[[^]]*\]", "", section)
    if "%" in section or not re.search(r"[0#?]", section):
        return raw if criterion.basis == "numeric_cell" else None
    if re.search(r"[Ee][+-]|/|[0#?],+$", section):
        raise ValueError("scaled_number_format")
    decimals = re.search(r"\.([0#?]+)", section)
    digits = decimals[1] if decimals else ""
    shown = digits.rfind("0") + 1
    if shown < len(digits):
        rounded = numeric.quantize(Decimal(1).scaleb(-len(digits)), rounding=ROUND_HALF_UP)
        shown = max(shown, len(format(rounded, "f").partition(".")[2].rstrip("0")))
    return raw if criterion.basis == "numeric_cell" and shown != criterion.places else shown


def _precision(carrier: CarrierWorkbook, rule: str, point: str, role: str, fact: RawFact[Any], criterion: DecimalPlaces) -> PointOutcome:
    if isinstance(fact, MissingSlot):
        return violated_scope(carrier, point_id=point, requirement=f"提供{role}", observation=f"未找到“{role}”字段", rule_text=rule, scope=fact.searched)
    if isinstance(fact, Unread):
        return undetermined_unread(carrier, point_id=point, scope_label=role, reason=fact.reason, sources=(fact.source,) if fact.source else ())
    locator = fact.source.locator
    original = fact.raw
    fmt = "General"
    if isinstance(locator, ExcelCell):
        assert carrier.workbook is not None
        fmt = carrier.workbook[locator.sheet][locator.cell].number_format
    elif not fact.inline_label and fact.source.excerpt:
        original = fact.source.excerpt
    try:
        places = decimal_places(original, fmt, criterion)
    except ValueError:
        return undetermined_unread(carrier, point_id=point, scope_label=role, reason="无法确认原件数字格式显示的小数位数", sources=(fact.source,))
    if places == criterion.places:
        return Met(point_id=point, witnesses=(fact.source,))
    requirement = f"{role}必须是四位小数格式" if criterion.places == 4 else f"{role}须保留{criterion.places}位小数"
    observation = f"{role}为空或非数值" if places is None else f"{role}小数位数应为{criterion.places}位，实际为{places}位"
    return violated_scope(carrier, point_id=point, requirement=requirement, observation=observation, rule_text=rule, sources=(fact.source,))


@dataclass(frozen=True)
class SelectedSheets:
    sheets: tuple[Worksheet, ...]
    layout: tuple[PointOutcome, ...] = ()


@dataclass(frozen=True)
class FormColumn:
    statuses: Mapping[str, RawFact[Any]]
    detail: Callable[[str], RequiredTable]


def prove_trigger(carrier: CarrierWorkbook, rule: str, when: TriggeredColumn, select: Callable[[CarrierWorkbook, tuple[str, ...]], FormColumn | MissingSlot]) -> ClauseProof:
    requirement = "、".join(when.statuses)
    if carrier.issue:
        return issue_proof(carrier, rule_text=rule, requirement=requirement)
    form = select(carrier, when.statuses)
    if isinstance(form, MissingSlot):
        return ClauseProof(outcomes=(violated_scope(carrier, point_id="sheet", requirement=requirement, observation="未找到所需工作表", rule_text=rule, scope=form.searched),))
    outcomes: list[PointOutcome] = []
    values: list[Read[Any]] = []
    for role in when.statuses:
        fact = form.statuses[role]
        if isinstance(fact, MissingSlot):
            outcomes.append(violated_scope(carrier, point_id=role, requirement=f"须有{role}字段", observation=f"缺少{role}", rule_text=rule, scope=fact.searched))
        elif isinstance(fact, Unread):
            outcomes.append(undetermined_unread(carrier, point_id=role, scope_label=role, reason=fact.reason, sources=(fact.source,) if fact.source else ()))
        else:
            values.append(fact)
            if when.require_each and is_blank_token(fact.raw):
                outcomes.append(violated_scope(carrier, point_id=role, requirement=f"填写{role}", observation=f"{role}为空", rule_text=rule, sources=(fact.source,)))
    sites = tuple(fact.source for fact in values)
    if not outcomes and all(is_blank_token(fact.raw) for fact in values):
        outcomes.append(violated_scope(carrier, point_id="status", requirement=f"{requirement}至少填写一项", observation="所有状态均为空", rule_text=rule, sources=sites))
    triggers = tuple(fact.source for fact in values if not when.trigger.is_violated_by(str(fact.raw)))
    if not triggers:
        return ClauseProof(outcomes=tuple(outcomes) or (met_outcome(carrier, *sites, summary=f"未触发{when.column}要求"),))

    table = form.detail(when.column)
    cells = [row.fields[when.column] for row in table.rows]
    witness = next((cell.source for cell in cells if isinstance(cell, Read) and not is_blank_token(cell.raw, blank_tokens=when.written.blank_tokens)), None)
    if witness:
        outcomes.append(met_outcome(carrier, *sites, witness, summary=f"已找到非空{when.column}"))
    elif unread := [cell for cell in cells if isinstance(cell, Unread)]:
        outcomes.append(undetermined_unread(carrier, point_id=when.column, scope_label=when.column, reason=unread[0].reason, sources=tuple(cell.source for cell in unread if cell.source)))
    else:
        outcomes.append(
            violated_scope(
                carrier,
                point_id=when.column,
                requirement=f"存在“{'、'.join(when.trigger.allowed)}”时须填写{when.column}",
                observation=table.header_failure or f"未找到非空{when.column}",
                rule_text=rule,
                sources=(*triggers, *table.scope.searched_sources),
                scope=table.scope,
            )
        )
    return ClauseProof(outcomes=tuple(outcomes))


def _form_value(carrier: CarrierWorkbook, rule: str, point: str, role: str, fact: RawFact[Any], expected: NonEmptyExpect | InSetExpect | DelimitedPair) -> ClauseProof:
    if not isinstance(expected, DelimitedPair):
        return check_scalar(fact, expected, point_id=point, field=role, rule_quote=rule)
    outcome: PointOutcome
    if isinstance(fact, MissingSlot):
        outcome = violated_scope(carrier, point_id=point, requirement=f"填写{role}", observation=f"{role}缺失或为空", rule_text=rule, scope=fact.searched)
    elif isinstance(fact, Unread):
        outcome = undetermined_unread(carrier, point_id=point, scope_label=role, reason=fact.reason, sources=(fact.source,) if fact.source else ())
    elif is_blank_token(fact.raw):
        return check_scalar(fact, NonEmptyExpect(), point_id=point, field=role, rule_quote=rule)
    elif expected.accepts(str(fact.raw)):
        outcome = Met(point_id=point, witnesses=(fact.source,))
    else:
        requirement = f"{role}须为“{expected.left}{expected.separator}{expected.right}”格式"
        outcome = violated_scope(carrier, point_id=point, requirement=requirement, observation=f"{role}格式错误", rule_text=rule, sources=(fact.source,))
    return ClauseProof(outcomes=(outcome,))


def prove_form(carrier: CarrierWorkbook, rule: str, form: FormFields, select: Callable[[CarrierWorkbook, tuple[str, ...]], Mapping[str, RawFact[Any]]]) -> ClauseProof:
    if carrier.issue:
        return issue_proof(carrier, rule_text=rule, requirement="原件应包含可读的" + "、".join(form.fields))
    facts = select(carrier, tuple(form.fields))
    outcomes: list[PointOutcome] = []
    checks: list[TargetCheckpoint] = []
    for role, expected in form.fields.items():
        proof = _form_value(carrier, rule, role, role, facts[role], expected)
        outcomes.extend(proof.outcomes)
        checks.extend(proof.target_checks)
    gaps = tuple(item.gap for item in outcomes if isinstance(item, Undetermined) and isinstance(item.gap, UnreadGap))
    scope = ReadScope(total=len(form.fields), checked=len(form.fields) - len(gaps), unread=gaps)
    return ClauseProof(outcomes=tuple(outcomes), target_checks=tuple(checks), scope=scope)


def prove_grid(carrier: CarrierWorkbook, rule: str, grid: FilledGrid, select: Callable[[CarrierWorkbook, str], SelectedSheets]) -> ClauseProof:
    from audit.checker_lib.excel import read_cell

    if carrier.issue:
        return issue_proof(carrier, rule_text=rule, requirement=grid.role)
    selection = select(carrier, rule)
    if not selection.sheets:
        if not any(isinstance(item, (Violated, Undetermined)) for item in selection.layout):
            raise ClauseReadError("未取得应查工作表或范围证据。", None)
        return ClauseProof(outcomes=selection.layout)
    alternatives = []
    for sheet in selection.sheets:
        outcomes: list[PointOutcome] = []
        seen = set()
        for role, rows in grid.groups:
            point = f"{sheet.title}/{role}"
            cells = [read_cell(carrier, sheet, r, c, inherit_merge=True) for r in rows for c in grid.columns]
            missing = []
            unread = []
            present = []
            for fact in cells:
                if isinstance(fact, Unread):
                    unread.append(fact)
                elif fact.source.location_key in seen or not str(fact.raw).strip():
                    missing.append(fact.source)
                else:
                    present.append(fact.source)
                    seen.add(fact.source.location_key)
            if missing:
                outcomes.append(
                    violated_scope(
                        carrier, point_id=point, requirement=f"{role}应填写 {len(cells)} 个独立读数", observation=f"{role}缺少 {len(missing)} 个独立读数", rule_text=rule, sources=(*present, *missing)
                    )
                )
            elif unread:
                outcomes.append(undetermined_unread(carrier, point_id=point, scope_label=role, reason=unread[0].reason, sources=tuple(x.source for x in unread if x.source)))
            else:
                outcomes.append(Met(point_id=point, witnesses=tuple(present)))
        alternatives.append(ClauseProof(outcomes=tuple(outcomes)))
    if grid.sheets == "any":
        proof = proof_any(*alternatives, point_id=grid.role, requirement=f"至少一张{grid.role}的所有读数均须填写", rule_quote=rule)
        return ClauseProof(outcomes=(*selection.layout, *proof.outcomes), scope=proof.scope)
    return ClauseProof(outcomes=(*selection.layout, *(item for branch in alternatives for item in branch.outcomes)))


def _characters(carrier: CarrierWorkbook, rule: str, point: str, role: str, fact: RawFact[Any], predicate: Marked | ContainsDigit) -> PointOutcome:
    if isinstance(fact, Unread):
        return undetermined_unread(carrier, point_id=point, scope_label=role, reason=fact.reason, sources=(fact.source,) if fact.source else ())
    if isinstance(predicate, ContainsDigit):
        if isinstance(fact, MissingSlot):
            return violated_scope(carrier, point_id=point, requirement=f"填写{role}", observation=f"缺少{role}", rule_text=rule, scope=fact.searched)
        if any(char.isdecimal() for char in str(fact.raw)):
            return Met(point_id=point, witnesses=(fact.source,))
        return violated_scope(carrier, point_id=point, requirement=f"{role}须包含阿拉伯数字", observation=f"{role}不含阿拉伯数字", rule_text=rule, sources=(fact.source,))
    if isinstance(fact, MissingSlot):
        return violated_scope(carrier, point_id=point, requirement=f"应勾选{role}", observation="选项左侧没有勾选位置", rule_text=rule, scope=fact.searched)
    sources = (fact.source, fact.label_source) if fact.label_source else (fact.source,)
    if any(symbol in str(fact.raw) for symbol in predicate.symbols):
        return Met(point_id=point, witnesses=sources)
    return violated_scope(carrier, point_id=point, requirement=f"应勾选{role}（{'、'.join(predicate.symbols)}）", observation="选项左侧没有规定的勾选标记", rule_text=rule, sources=sources)


def prove_each(carrier: CarrierWorkbook, rule: str, each: EachCriterion, select: Callable[[CarrierWorkbook, str, str], SelectedFields]) -> ClauseProof:
    if carrier.issue:
        return issue_proof(carrier, rule_text=rule, requirement="原件应包含可读的" + "、".join(each.fields))
    outcomes: list[PointOutcome] = []
    checks: list[TargetCheckpoint] = []
    scopes = []
    for subject, role in zip(each.subjects, each.fields, strict=True):
        selected = select(carrier, rule, subject)
        scopes.append(selected.scope)
        if not selected.entries:
            if not any(isinstance(item, (Violated, Undetermined)) for item in selected.layout):
                raise ClauseReadError("未取得应查字段或范围证据。", None)
        elif isinstance(each.predicate, DelimitedPair):
            for point, fact in selected.entries:
                proof = _form_value(carrier, rule, point, role, fact, each.predicate)
                outcomes.extend(proof.outcomes)
                checks.extend(proof.target_checks)
        elif isinstance(each.predicate, (Marked, ContainsDigit)):
            for point, fact in selected.entries:
                outcomes.append(_characters(carrier, rule, point, role, fact, each.predicate))
        elif isinstance(each.predicate, DecimalPlaces):
            for point, fact in selected.entries:
                outcomes.append(_precision(carrier, rule, point, role, fact, each.predicate))
        else:
            proof = check_each(selected.entries, each.predicate, field=role, rule_quote=rule)
            outcomes.extend(proof.outcomes)
            checks.extend(proof.target_checks)
        outcomes.extend(selected.layout)
    return ClauseProof(outcomes=tuple(outcomes), target_checks=tuple(checks), scope=ReadScope.combine(*scopes))


@dataclass
class CarrierWorkbook:
    """A prepared openpyxl Workbook paired with its frozen Original and ProofChecker-safe coordinate translator."""

    doc: Original
    workbook: Workbook | None
    source_format: str
    issue: CarrierOpenIssue | None = None
    conversion_artifact: ConversionArtifact | None = None
    docx_map: _DocxLocatorMap | None = None
    _formula_book: Workbook | None = field(default=None, init=False, repr=False)
    _owned_books: list[Workbook] = field(default_factory=list, init=False, repr=False)
    _text_windows: dict[ExcelRange, TextWindow] = field(default_factory=dict, init=False, repr=False)

    @property
    def file_version_id(self) -> str:
        return self.doc.file_version_id

    def close(self) -> None:
        if self._formula_book is not None:
            try:
                self._formula_book.close()
            except Exception:
                pass
            self._formula_book = None
        for book in self._owned_books:
            try:
                book.close()
            except Exception:
                pass
        self._owned_books.clear()

    def uncomputed(self, sheet: Worksheet, row: int, col: int) -> bool:
        if self.source_format not in {"xlsx", "xlsm"}:
            return False
        if self._formula_book is None:
            try:
                self._formula_book = load_workbook(str(self.doc.path), data_only=False)
            except Exception:
                return False
        if sheet.title not in self._formula_book.sheetnames:
            return False
        raw_cell = self._formula_book[sheet.title].cell(row, col)
        return getattr(raw_cell, "data_type", None) == "f"

    def page_texts(self) -> tuple[str, ...]:
        if self.source_format != "pdf":
            return ()
        pages = self.doc.snapshot.get("pages") or ()
        return tuple(str(page.get("text") or "") for page in pages if isinstance(page, Mapping))

    def file_scope(self) -> EvidenceSource:
        """A search of the whole original has no implied first cell or first page."""
        locator = FileSpan(part="word/document.xml") if self.source_format == "docx" else FileSpan()
        return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=locator)

    @staticmethod
    def _pdf_excerpt_candidates(raw_excerpt: str) -> list[str]:
        candidates = [raw_excerpt]
        if hit := re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})(?:\s+00:00:00)?", raw_excerpt):
            y, mm, dd = hit.groups()
            m_int, d_int = int(mm), int(dd)
            for alt in (f"{y}-{mm}-{dd}", f"{y}/{mm}/{dd}", f"{y}.{mm}.{dd}", f"{y}-{m_int}-{d_int}", f"{y}/{m_int}/{d_int}", f"{y}.{m_int}.{d_int}", f"{y}年{m_int}月{d_int}日", f"{y}年{mm}月{dd}日"):
                if alt not in candidates:
                    candidates.append(alt)
        elif re.fullmatch(r"[+-]?\d+(?:\.\d+)?", raw_excerpt):
            try:
                dec = Decimal(raw_excerpt)
            except Exception:
                dec = None
            if dec is not None and dec.is_finite():
                if dec == dec.to_integral_value() and abs(dec) >= 1000:
                    candidates.append(f"{int(dec):,}")
                if Decimal(0) < abs(dec) <= Decimal(1):
                    pct = format((dec * 100).normalize(), "f")
                    candidates.append(f"{pct}%")
        return candidates

    @cached_property
    def _native_pdf_cells(self) -> dict[tuple[int, tuple[float, ...]], tuple[PdfCell, str]]:
        return native_pdf_cells(self.doc.snapshot)

    def printed_cell(self, loc: ExcelCell, *, letters_only: bool = False, presence_only: bool = False) -> EvidenceSource | None:
        """Read the complete printed field at a mapped position, independently of the converted value."""
        if self.conversion_artifact is None or self.workbook is None or loc.sheet not in self.workbook.sheetnames:
            return None
        sheet = self.workbook.sheetnames.index(loc.sheet)
        where = self.conversion_artifact.cell_regions.get(sheet, {}).get(loc.cell)
        if where is None:
            return None
        native = self._native_pdf_cells.get(where)
        if native is not None and native[1].strip():
            locator: PdfCell | PdfPage
            locator, original = native
        else:
            import fitz

            page_number, bounds = where
            with fitz.open(self.doc.path) as pdf:
                if not 1 <= page_number <= len(pdf):
                    return None
                page = pdf[page_number - 1]
                page.set_rotation(0)
                if not valid_pdf_bbox(list(bounds), page.rect.width, page.rect.height):
                    return None
                box = fitz.Rect(bounds)
                original = str(page.get_text(clip=box)).strip()
                if native is not None and original:
                    # A clip can contain only the tail of a word printed in another cell.
                    # Keep a blank only when every intersecting word belongs to its own original cell.
                    words = [(fitz.Rect(w[:4]), w[4]) for w in page.get_text("words") if box.intersects(fitz.Rect(w[:4]))]
                    outside = [(rect, text) for rect, text in words if not box.contains((rect.tl + rect.br) / 2)]
                    if outside:
                        if len(outside) != len(words):
                            return None
                        for rect, text in outside:
                            center = (rect.tl + rect.br) / 2
                            if not any(
                                number == page_number and value and fitz.Rect(area).contains(center) and text in "".join(value.split()) for (number, area), (_, value) in self._native_pdf_cells.items()
                            ):
                                # A word can span several tightly spaced fields. Only presence may use a
                                # directly matching clip without a complete scalar or an adjacent owner.
                                if not presence_only or original != str(self.workbook[loc.sheet][loc.cell].value).strip():
                                    return None
                                break
                        else:
                            original = ""
            # A grid can omit printed text. Bind the exact clip when it contradicts a blank grid cell.
            if native is not None and not original:
                locator = native[0]
            else:
                if not original and graphic_inside(str(self.doc.path), page_number, list(bounds), 1.0, letters_only=letters_only):
                    return None
                locator = PdfPage(page=page_number, region=bounds)
        original = original.strip()
        if len(original) > 500:
            return None
        return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=locator, excerpt=original)

    def _pdf_cell_source(self, loc: ExcelCell, excerpt: str) -> EvidenceSource | None:
        source = self.printed_cell(loc)
        if source is None:
            return None
        original = source.excerpt
        raw = excerpt.strip()
        matched = original.strip() == raw or any(_contains_excerpt(candidate, original) and _contains_excerpt(original, candidate) for candidate in self._pdf_excerpt_candidates(raw))
        if not matched:
            try:
                matched = Decimal(original.strip().replace(",", "")) == Decimal(raw)
            except InvalidOperation:
                pass
        if not matched:
            return None
        return source

    def _pdf_scope(self, loc: ExcelSheet | ExcelRange) -> tuple[EvidenceSource, ...]:
        """A converted search may span several pages. Never use a page as a cell value."""
        if self.workbook is None or self.conversion_artifact is None or loc.sheet not in self.workbook.sheetnames:
            return ()
        sheet = self.workbook.sheetnames.index(loc.sheet)
        cells = self.conversion_artifact.cell_regions.get(sheet, {})
        if isinstance(loc, ExcelRange):
            top, left = _coord_to_row_col(loc.start)
            bottom, right = _coord_to_row_col(loc.end)
            pages = {page for address, (page, _) in cells.items() for row, col in [_coord_to_row_col(address)] if top <= row <= bottom and left <= col <= right}
        else:
            pages = {page for page, _ in cells.values()}
        if not cells and len(self.page_texts()) == 1:
            pages = {1}
        return tuple(EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=PdfPage(page=number)) for number in sorted(pages))

    def try_translate_source(self, source: EvidenceSource) -> EvidenceSource | None:
        if source.file_version_id != self.file_version_id or source.kind != "structure":
            return source
        loc = source.locator
        if self.source_format in {"xlsx", "xlsm", "xls"}:
            snap = self.doc.snapshot
            tables = {str(t["id"]): t for t in snap.get("tables", ())}
            table = tables.get(loc.sheet) if isinstance(loc, (ExcelCell, ExcelRange)) else None
            if isinstance(loc, ExcelRange):
                if table is None:
                    return None
                max_r, max_c = max(1, int(table["rows"])), max(1, int(table["cols"]))
                r1, c1 = _coord_to_row_col(loc.start)
                r2, c2 = _coord_to_row_col(loc.end)
                if r1 > max_r or c1 > max_c or r1 > r2 or c1 > c2:
                    return None
                cr2, cc2 = min(max(1, r2), max_r), min(max(1, c2), max_c)
                cr1, cc1 = min(max(1, r1), cr2), min(max(1, c1), cc2)
                clamped = ExcelRange(sheet=loc.sheet, start=ref(cr1, cc1), end=ref(cr2, cc2))
                # A search receipt must keep its entire area. A readable corner proves nothing
                # about the rest of the rectangle.
                return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=clamped, excerpt="")
            if isinstance(loc, ExcelCell):
                if table is None:
                    return None
                try:
                    obs = resolve(snap, loc)
                except ValueError:
                    obs = None
                if obs is not None and obs.known:
                    return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=loc, excerpt="\n".join(obs.values)[:500])
                max_r, max_c = max(1, int(table["rows"])), max(1, int(table["cols"]))
                r, c = _coord_to_row_col(loc.cell)
                has_sheet_visual = any(v.get("placement") == "sheet" for v in table.get("visual_evidence", ()))
                if obs is None and (r > table["rows"] or c > table["cols"]) and r <= max_r + 1 and c <= max_c + 1 and not has_sheet_visual and not source.excerpt.strip():
                    return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=loc, excerpt="")
                return None
            if isinstance(loc, FileSpan):
                return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=loc, excerpt="")
            return source

        if self.source_format == "docx":
            if isinstance(loc, (ExcelRange, FileSpan)) and not source.excerpt.strip():
                # A rectangle describes a search, never the value of its upper-left cell.
                return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=FileSpan(part="word/document.xml"))
            if isinstance(loc, ExcelCell) and self.workbook is not None and self.docx_map is not None:
                if loc.sheet not in self.workbook.sheetnames:
                    return None
                mapped = self.docx_map.cell_locator(self.workbook[loc.sheet], *_coord_to_row_col(loc.cell))
                if mapped is None:
                    return None
                loc = mapped
            if not isinstance(loc, (WordCell, WordParagraph)):
                return None
            try:
                snapshot = self.doc.snapshot
            except (KeyError, ValueError, OSError) as exc:
                raise UnreadableOriginal("DOCX 原件无法逐格定位，尚未取得业务结论。", None) from exc
            try:
                obs = resolve(snapshot, loc)
            except ValueError:
                return None
            if not obs.known:
                return None
            return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=loc, excerpt="\n".join(obs.values)[:500])

        if self.source_format == "pdf":
            if isinstance(loc, ExcelCell):
                return self._pdf_cell_source(loc, source.excerpt)
            if isinstance(loc, (ExcelSheet, ExcelRange)):
                pages = self._pdf_scope(loc)
                return pages[0] if len(pages) == 1 else None
            if isinstance(loc, FileSpan) and source.excerpt.strip():
                for number, text in enumerate(self.page_texts(), 1):
                    if _contains_excerpt(source.excerpt, text):
                        return source.model_copy(update={"locator": PdfPage(page=number)})
                return None
            return source

        return None

    def translate_source(self, source: EvidenceSource, *, unread: bool = False) -> EvidenceSource:
        if source.file_version_id != self.file_version_id or source.kind != "structure":
            return source
        matched = self.try_translate_source(source)
        if matched is not None:
            return matched
        if unread and self.source_format in {"xlsx", "xlsm", "xls"} and isinstance(source.locator, ExcelCell):
            return source.model_copy(update={"excerpt": ""})
        if unread:
            if isinstance(source.locator, ExcelCell) and self.source_format == "pdf":
                area = source.model_copy(update={"locator": ExcelRange(sheet=source.locator.sheet, start=source.locator.cell, end=source.locator.cell), "excerpt": ""})
                return self.try_translate_source(area) or self.file_scope()
            return self.file_scope()
        raise unable("未能在原件中定位所查字段。")

    def located_sources(self, sources: Sequence[EvidenceSource]) -> tuple[EvidenceSource, ...]:
        located: list[EvidenceSource] = []
        for source in sources:
            if self.docx_map and self.workbook and isinstance(source.locator, ExcelRange) and source.file_version_id == self.file_version_id:
                area = source.locator
                if area.sheet not in self.workbook.sheetnames or not (cells := tuple(self.docx_map.cells_in(self.workbook[area.sheet], area))):
                    return ()
                located.extend(source.model_copy(update={"locator": cell, "excerpt": ""}) for cell in cells)
                continue
            if self.source_format == "pdf" and source.file_version_id == self.file_version_id and isinstance(source.locator, (ExcelSheet, ExcelRange)):
                if not (pages := self._pdf_scope(source.locator)):
                    return ()
                located.extend(pages)
                continue
            match = self.try_translate_source(source)
            if match is None:
                return ()
            located.append(match)
        return tuple(dict.fromkeys(located))

    def translate_scope(self, scope: ReadScope) -> ReadScope:
        unread = tuple(gap.model_copy(update={"sources": tuple(dict.fromkeys(self.translate_source(s, unread=True) for s in gap.sources))}) for gap in scope.unread)
        searched = self.located_sources(scope.searched_sources)
        if scope.searched_sources and not searched:
            unread += (IncompleteTable(point_id="original-scope", scope_label="原件范围", reason="未能确认已检查区域在原件中的位置。"),)
        return scope.model_copy(update={"unread": unread, "searched_sources": searched})

    def translate_fact(self, fact: RawFact[_T]) -> RawFact[_T]:
        if isinstance(fact, Read):
            matched = self.try_translate_source(fact.source)
            if matched is None:
                if self.source_format in {"xlsx", "xlsm", "xls"} and isinstance(fact.source.locator, ExcelCell):
                    return Unread("原件单元格的内容未能核实", fact.source.model_copy(update={"excerpt": ""}))
                return Unread("转换单元格内容未能在原件定位核实，需人工复核", self.translate_source(fact.source, unread=True))
            label = self.try_translate_source(fact.label_source) if fact.label_source is not None else None
            if fact.label_source is not None and label is None:
                return Unread("未能在原件中定位字段标签", matched)
            return Read(fact.raw, matched, label, fact.inline_label)
        if isinstance(fact, Unread):
            src = self.translate_source(fact.source, unread=True) if fact.source is not None else None
            return Unread(fact.reason, src)
        return MissingSlot(self.translate_scope(fact.searched))

    def select_sheets(
        self,
        *,
        include: Sequence[str] = (),
        exclude: Sequence[str] = (),
        content_anchors: Sequence[str] = (),
        fallback_all: bool = False,
        max_anchor_rows: int = 30,
        max_anchor_cols: int = 20,
        empty_basis: str | None = None,
    ) -> tuple[tuple[Worksheet, ...], ReadScope]:
        assert self.workbook is not None
        sheets, scope = select_sheets(
            self.workbook,
            file_version_id=self.file_version_id,
            include=include,
            exclude=exclude,
            content_anchors=content_anchors,
            fallback_all=fallback_all,
            max_anchor_rows=max_anchor_rows,
            max_anchor_cols=max_anchor_cols,
            empty_basis=empty_basis,
        )
        return sheets, self.translate_scope(scope)

    def bind_fields(
        self,
        sheet: Worksheet,
        specs: Mapping[str, FieldBindSpec],
        *,
        max_rows: int = 60,
        max_cols: int = 30,
        search_area: Literal["sheet", "header"] = "sheet",
    ) -> tuple[dict[str, RawFact[Any]], ReadScope]:
        facts, scope = bind_fields(
            sheet,
            specs,
            file_version_id=self.file_version_id,
            max_rows=max_rows,
            max_cols=max_cols,
            search_area=search_area,
            uncomputed=self.uncomputed,
        )
        translated_facts = {role: self.translate_fact(fact) for role, fact in facts.items()}
        translated_scope = self.translate_scope(scope)
        degraded = [
            UnreadGap(
                point_id=f"{sheet.title}!{role}",
                scope_label=f"字段“{role}”",
                reason=new_fact.reason,
                sources=(new_fact.source,) if new_fact.source is not None else (),
            )
            for role, old_fact in facts.items()
            if isinstance(old_fact, Read) and isinstance((new_fact := translated_facts[role]), Unread)
        ]
        if degraded:
            translated_scope = translated_scope.model_copy(update={"checked": max(0, translated_scope.checked - len(degraded)), "unread": (*translated_scope.unread, *degraded)})
        return translated_facts, translated_scope

    def score_rows(self, sheet: Worksheet, description: tuple[int, int], rating: tuple[int, int]) -> Iterator[tuple[int, Read[Any] | Unread, Read[Any] | Unread]]:
        """Read both PFMEA fields at each original record, including merged, formula and graphical cells."""
        grid = WorksheetFacts(sheet, self.file_version_id, self.uncomputed)
        first = 1 + max(grid.bounds(*head)[2] for head in (description, rating))
        columns = description[1], rating[1]
        native = self.source_format in {"xls", "xlsx", "xlsm"}
        rows: Sequence[int] = range(first, grid.max_row + 1)
        if native:
            table = next(t for t in self.doc.snapshot["tables"] if t["id"] == sheet.title)
            occupied = {_coord_to_row_col(address)[0] for address in table["cells"]}
            for visual in table.get("visual_evidence", ()):
                region = visual_region(visual)
                if region is None:
                    rows = range(first, table["rows"] + 1)
                    break
                if any(region[1] <= column <= region[3] for column in columns):
                    occupied.update(range(max(first, region[0]), region[2] + 1))
            else:
                rows = sorted(row for row in occupied if row >= first)

        def at(row: int, col: int) -> Read[Any] | Unread:
            fact = grid.read(row, col)
            if native and grid.anchor(row, col) != (row, col) and fact.source is not None:
                # The native reader can independently reread the merged content at this record's address.
                site = fact.source.model_copy(update={"locator": ExcelCell(sheet=sheet.title, cell=ref(row, col))})
                fact = replace(fact, source=site)
            translated = self.translate_fact(fact)
            assert not isinstance(translated, MissingSlot)
            return translated

        labels = tuple(compact(grid.peek(*head)[0]) for head in (description, rating))
        for row in rows:
            measure, score = at(row, columns[0]), at(row, columns[1])
            if isinstance(measure, Read) and isinstance(score, Read):
                if (compact(measure.raw), compact(score.raw)) == labels or not any(value is not None and str(value).strip() for value in (measure.raw, score.raw)):
                    continue
            yield row, measure, score

    def select_column_rows(
        self,
        sheet: Worksheet,
        *,
        first_row: int,
        key_col: int,
        value_col: int,
        field: str,
        stop_at_empty_key: bool,
        skip_keys: Collection[str] = (),
        last_row: int | None = None,
        point_ids: set[str] | None = None,
    ) -> SelectedFields:
        """Select the applicable original cells before evaluating any predicate."""
        grid = WorksheetFacts(sheet, self.file_version_id, self.uncomputed)
        skipped = {compact(token) for token in skip_keys}
        seen = point_ids if point_ids is not None else set()
        gaps: list[Undetermined] = []
        selected: list[tuple[str, RawFact[Any]]] = []

        def read_at(row: int, col: int) -> RawFact[Any]:
            fact = grid.read(row, col)
            expected = ExcelCell(sheet=sheet.title, cell=ref(*grid.anchor(row, col)))
            if fact.source is None or fact.source.file_version_id != self.file_version_id or fact.source.locator != expected:
                raise ClauseReadError("读取到的字段位置与本行的原件位置不一致。", None)
            return self.translate_fact(fact)

        for row in range(first_row, (grid.max_row if last_row is None else min(last_row, grid.max_row)) + 1):
            key = read_at(row, key_col)
            if isinstance(key, Unread):
                gaps.append(Undetermined(gap=UnreadGap(point_id=f"{field}/row-{row}", scope_label="行标识", reason=key.reason, sources=(key.source,) if key.source else ())))
                if stop_at_empty_key:
                    break
                continue
            assert isinstance(key, Read)
            subject = str(key.raw if key.raw is not None else "").strip()
            if not subject and stop_at_empty_key:
                break
            if not subject or compact(subject) in skipped:
                continue
            selected.append((unique_point_id(seen, f"{subject} {field}"), read_at(row, value_col)))
        return SelectedFields(tuple(selected), tuple(gaps))

    def scan_detail_rows(
        self,
        sheet: Worksheet,
        *,
        columns: Mapping[str, ColumnBindSpec],
        required_columns: Collection[str] = (),
        header_max_row: int = 40,
        header_band: int = 1,
        max_cols: int = 60,
        max_rows: int = 5000,
        inherit_merged: Collection[str] = (),
        anchor_columns: Collection[str] = (),
        row_filter: Callable[[Mapping[str, RawFact[Any]]], bool] | None = None,
        skip_pattern: Callable[[Mapping[str, RawFact[Any]]], bool] | None = None,
        stop_tokens: Collection[str] = (),
        stop_before_field: str | None = None,
        stop_after_empty: int | None = None,
        empty_basis: str | None = None,
    ) -> tuple[tuple[DetailRow, ...], dict[str, EvidenceSource], ReadScope]:
        rows, headers, scope = scan_detail_rows(
            sheet,
            file_version_id=self.file_version_id,
            columns=columns,
            required_columns=required_columns,
            header_max_row=header_max_row,
            header_band=header_band,
            max_cols=max_cols,
            max_rows=max_rows,
            inherit_merged=inherit_merged,
            anchor_columns=anchor_columns,
            row_filter=row_filter,
            skip_pattern=skip_pattern,
            stop_tokens=stop_tokens,
            stop_before_field=stop_before_field,
            stop_after_empty=stop_after_empty,
            empty_basis=empty_basis,
            uncomputed=self.uncomputed,
        )
        translated_rows_list: list[DetailRow] = []
        row_gaps: list[UnreadGap] = []
        for row in rows:
            had_unread = any(isinstance(fact, Unread) for fact in row.fields.values())
            new_fields = {role: self.translate_fact(fact) for role, fact in row.fields.items()}
            new_unreads = [fact for fact in new_fields.values() if isinstance(fact, Unread)]
            if not had_unread and new_unreads:
                row_gaps.append(
                    UnreadGap(
                        point_id=f"{sheet.title}!R{row.row_index}",
                        scope_label=f"第{row.row_index}行",
                        reason="；".join(dict.fromkeys(fact.reason for fact in new_unreads)),
                        sources=tuple(dict.fromkeys(fact.source for fact in new_unreads if fact.source is not None)),
                    )
                )
            translated_rows_list.append(
                DetailRow(
                    row.row_index,
                    new_fields,
                    {role: (unit, self.translate_source(src)) for role, (unit, src) in row.units.items()},
                )
            )
        translated_headers = {}
        for role, source in headers.items():
            if matched := self.try_translate_source(source):
                translated_headers[role] = matched
            else:
                row_gaps.append(UnreadGap(point_id=f"{sheet.title}!header/{role}", scope_label=f"表头“{role}”", reason="未能确认表头在原件中的位置。"))
        translated_scope = self.translate_scope(scope)
        if row_gaps:
            translated_scope = translated_scope.model_copy(update={"checked": max(0, translated_scope.checked - len(row_gaps)), "unread": (*translated_scope.unread, *row_gaps)})
        return tuple(translated_rows_list), translated_headers, translated_scope

    def text_window(self, source: EvidenceSource) -> TextWindow:
        area = source.locator
        if not isinstance(area, ExcelRange):
            return TextWindow.UNREAD
        if area not in self._text_windows:
            self._text_windows[area] = inspect_text_window(self.doc.snapshot, area)
        return self._text_windows[area]

    def required_table(
        self,
        sheet: Worksheet,
        columns: Mapping[str, ColumnBindSpec],
        required: Sequence[str],
        *,
        bands: tuple[int, int] = (1, 2),
        header_max_row: int = 40,
        inherit_merged: Collection[str] = (),
        anchor_columns: Collection[str] = (),
        row_filter: Callable[[Mapping[str, RawFact[Any]]], bool] | None = None,
        stop_tokens: Collection[str] = (),
        stop_before_field: str | None = None,
        stop_after_empty: int | None = None,
        empty_basis: str | None = None,
    ) -> RequiredTable:
        """Bind one of the permitted header layouts. A missing column needs a readable original search in every candidate layout."""
        searched: list[EvidenceSource] = []
        unknown: RequiredTable | None = None
        reason = ""
        for band in bands:
            rows, headers, scope = self.scan_detail_rows(
                sheet,
                columns=columns,
                required_columns=required,
                header_band=band,
                header_max_row=header_max_row,
                inherit_merged=inherit_merged,
                anchor_columns=anchor_columns,
                row_filter=row_filter,
                stop_tokens=stop_tokens,
                stop_before_field=stop_before_field,
                stop_after_empty=stop_after_empty,
                empty_basis=empty_basis,
            )
            gap = header_failure(scope)
            if gap is None:
                return RequiredTable(rows, scope)
            reason = gap.reason
            if isinstance(gap, MissingTableHeader):
                # Without any bound label the table itself could be in a picture.
                allowed = (TextWindow.NATIVE, TextWindow.MIXED) if headers else (TextWindow.NATIVE,)
                if all(self.text_window(s) in allowed for s in gap.sources):
                    searched.extend(gap.sources)
                    continue
                reason += "；查找范围未能完整定位到原件，无法确认原件缺列"
                scope = scope.model_copy(update={"unread": (gap.model_copy(update={"reason": reason}),)})
            if unknown is None:
                unknown = RequiredTable((), scope, reason)
        if unknown is not None:
            return unknown
        sources = tuple(dict.fromkeys(searched))
        return RequiredTable((), ReadScope(total=len(sources), checked=len(sources), searched_sources=sources), reason)

    def observe_checkbox(
        self,
        options: Sequence[str],
        *,
        cell_texts: Sequence[tuple[str, EvidenceSource]] = (),
        visual_reading: VisualReading | None = None,
        visual_field_map: Mapping[str, str] | None = None,
    ) -> tuple[dict[str, RawFact[bool]], ReadScope]:
        translated_cells = tuple((text, self.translate_source(src)) for text, src in cell_texts)
        facts, scope = observe_checkbox(
            options,
            file_version_id=self.file_version_id,
            cell_texts=translated_cells,
            visual_reading=visual_reading,
            visual_field_map=visual_field_map or {},
        )
        return {opt: self.translate_fact(fact) for opt, fact in facts.items()}, self.translate_scope(scope)

    def prepared_evidence(self, proof: ClauseProof, *, extra_diagnostics: Sequence[EvidenceDiagnostic] = ()) -> AuditEvidence | None:
        sources = proof.cited_sources()
        kinds = {s.kind for s in sources}
        used: Literal["none", "structure", "visual", "both"] = "both" if len(kinds) == 2 else next(iter(kinds), "none")
        if self.source_format == "pdf" and self.conversion_artifact is not None:
            observed = self.conversion_artifact.diagnostics or {}
            strategies: list[str] = []
            for attempt in observed.get("conversion_attempts") or []:
                if isinstance(attempt, Mapping) and attempt.get("backend"):
                    strategies.append(str(attempt["backend"]))
            if self.conversion_artifact.strategy_used and self.conversion_artifact.strategy_used not in strategies:
                strategies.append(self.conversion_artifact.strategy_used)
            return AuditEvidence(
                required="structure_or_visual",
                used=used,
                source_format="pdf",
                prepared_format="xlsx" if self.conversion_artifact.success else "pdf",
                conversion_strategies=tuple(strategies),
                sources=sources,
                diagnostics=tuple(extra_diagnostics),
            )
        if extra_diagnostics:
            fmt: Any = self.source_format if self.source_format in {"xlsx", "xls", "xlsm", "pdf", "docx", "doc"} else "xlsx"
            return AuditEvidence(
                required="structure_or_visual",
                used=used,
                source_format=fmt,
                prepared_format="docx" if fmt == "doc" else fmt,
                sources=sources,
                diagnostics=tuple(extra_diagnostics),
            )
        return None


def _convert_pdf_file(path: Path, *, doc_type: PpapDocumentType | None = None) -> ConversionArtifact:
    from documents.conversion import pipeline as conversion_pipeline

    file_ref = FileRef(location=str(path))
    runtime = get_runtime()
    if runtime is not None:
        try:
            params = inspect.signature(runtime.convert_pdf_to_excel).parameters
            if "doc_type" in params:
                return runtime.convert_pdf_to_excel(file_ref, enable_cache=True, doc_type=doc_type)
            return runtime.convert_pdf_to_excel(file_ref, enable_cache=True)
        except Exception as exc:
            if type(exc).__name__ == "ReadAbort" and getattr(exc, "status", "") == "UNABLE":
                return ConversionArtifact(success=False, diagnostics={"error_code": "ocr_evidence_unconfigured", "error": str(exc)})
            raise
    fn = conversion_pipeline.convert_pdf_to_excel_auto
    params = inspect.signature(fn).parameters
    if "doc_type" in params:
        return fn(file_ref, enable_cache=True, doc_type=doc_type)
    return fn(file_ref, enable_cache=True)


def _cleanup_conversion_temps(artifact: ConversionArtifact) -> None:
    candidates = list(artifact.temp_files or ())
    if artifact.xlsx_path and artifact.xlsx_path not in candidates:
        candidates.append(artifact.xlsx_path)
    for temp_path in candidates:
        try:
            if temp_path and os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass


@contextmanager
def open_carrier_workbook(
    doc: Original,
    *,
    doc_type: PpapDocumentType | None = None,
    docx_contract: DocxTableContract | None = None,
) -> Iterator[CarrierWorkbook]:
    """Open an Original (Excel, PDF, or DOCX) as a CarrierWorkbook and clean up temporary resources on exit."""
    suffix = doc.path.suffix.lower().lstrip(".")
    carrier: CarrierWorkbook | None = None
    try:
        if suffix in {"xlsx", "xls", "xlsm"}:
            runtime = get_runtime()
            owned = False
            try:
                if runtime is not None:
                    wb = runtime.load_workbook_auto(FileRef(location=str(doc.path)))
                else:
                    wb = load_excel_workbook(str(doc.path))
                    owned = True
            except Exception as exc:
                raise UnreadableOriginal("原件读取失败，尚未取得业务结论。", None) from exc
            if not isinstance(wb, Workbook):
                raise UnreadableOriginal("原件不是有效的工作簿。", None)
            carrier = CarrierWorkbook(doc=doc, workbook=wb, source_format=suffix)
            if owned:
                carrier._owned_books.append(wb)
            yield carrier
            return

        if suffix == "pdf":
            cache_key = ("carrier_pdf_conversion", str(doc_type))
            receipt_key = ("carrier_pdf_conversion_receipt", str(doc_type))
            cached_bytes = doc.read_cache.get(cache_key)
            cached_receipt = doc.read_cache.get(receipt_key)
            if cached_bytes is not None and cached_receipt is not None:
                cached_artifact = ConversionArtifact.model_validate_json(cached_receipt)
                stream = io.BytesIO(cached_bytes)
                wb = ExcelLoader.load_workbook(stream)
                setattr(wb, "_ppap_source_bytes", cached_bytes)
                carrier = CarrierWorkbook(doc=doc, workbook=wb, source_format="pdf", conversion_artifact=cached_artifact)
                carrier._owned_books.append(wb)
                yield carrier
                return

            runtime_owns_temps = hasattr(get_runtime(), "_closeables")
            try:
                artifact = _convert_pdf_file(doc.path, doc_type=doc_type)
            except Exception as exc:
                raise UnreadableOriginal("PDF 转换失败，尚未取得业务结论。", None) from exc
            if not artifact.success or not artifact.xlsx_path:
                code = str((artifact.diagnostics or {}).get("error_code") or "")
                if not runtime_owns_temps:
                    _cleanup_conversion_temps(artifact)
                if code in _UNCONFIRMED_PDF_CODES:
                    carrier = CarrierWorkbook(
                        doc=doc,
                        workbook=None,
                        source_format="pdf",
                        issue=CarrierOpenIssue(kind="unable", reason="当前原件未取得可确认的表格证据，需核对原件。", artifact=artifact),
                        conversion_artifact=artifact,
                    )
                    yield carrier
                    return
                raise UnreadableOriginal("PDF to Excel conversion failed, cannot run deterministic rule checker.", None)
            try:
                xlsx_bytes = Path(artifact.xlsx_path).read_bytes()
                wb = load_excel_workbook(artifact.xlsx_path)
            except Exception as exc:
                if not runtime_owns_temps:
                    _cleanup_conversion_temps(artifact)
                raise UnreadableOriginal("转换后的工作簿无法读取，尚未取得业务结论。", None) from exc
            if not runtime_owns_temps:
                _cleanup_conversion_temps(artifact)
            sanitized_artifact = artifact.model_copy(update={"xlsx_path": None, "temp_files": []})
            doc.read_cache[cache_key] = xlsx_bytes
            doc.read_cache[receipt_key] = sanitized_artifact.model_dump_json().encode()
            carrier = CarrierWorkbook(doc=doc, workbook=wb, source_format="pdf", conversion_artifact=sanitized_artifact)
            carrier._owned_books.append(wb)
            yield carrier
            return

        if suffix == "docx":
            try:
                content = doc.content
            except Exception as exc:
                raise UnreadableOriginal("DOCX 原件读取失败，尚未取得业务结论。", None) from exc
            word_doc = extract_docx_structure(content)
            if not word_doc.valid:
                detail = "; ".join(item.message for item in word_doc.diagnostics) or "无法解析 DOCX 结构"
                raise UnreadableOriginal(f"DOCX 解析失败: {detail}", None)
            try:
                images = resolve_docx_image_evidence(content, word_doc)
            except Exception as exc:
                raise UnreadableOriginal(f"DOCX 内嵌图像损坏: {exc}", None) from exc
            wb = word_document_to_workbook(word_doc)
            docx_map = _DocxLocatorMap(word_doc, wb, images)
            issue: CarrierOpenIssue | None = None
            if docx_contract is not None:
                if not wb.worksheets:
                    issue = CarrierOpenIssue(kind="missing_table", reason="DOCX 未包含可审核表格。")
                else:
                    scored = [(_score_docx_sheet(ws, docx_contract), ws) for ws in wb.worksheets]
                    best_score = max(score for score, _ in scored)
                    if best_score[2] < docx_contract.minimum_anchor_hits:
                        issue = CarrierOpenIssue(kind="missing_table", reason=f"DOCX 未找到满足 {docx_contract.title} 结构契约的主表。")
                    else:
                        winners = [ws for score, ws in scored if score == best_score]
                        if len(winners) != 1:
                            titles = ", ".join(ws.title for ws in winners)
                            issue = CarrierOpenIssue(kind="ambiguous_table", reason=f"DOCX 主表候选存在歧义: {titles}")
                        else:
                            winners[0].title = docx_contract.title
                            for named_title, anchors, min_hits in docx_contract.named_tables:
                                cands = [(sum(_norm_docx_text(a) in _sheet_all_text(ws) for a in anchors), ws) for ws in wb.worksheets if ws.title != docx_contract.title]
                                if cands:
                                    top = max(score for score, _ in cands)
                                    if top >= min_hits:
                                        top_sheets = [ws for score, ws in cands if score == top]
                                        if len(top_sheets) != 1:
                                            names = ", ".join(ws.title for ws in top_sheets)
                                            issue = CarrierOpenIssue(kind="ambiguous_table", reason=f"DOCX 附表 {named_title} 候选存在歧义: {names}")
                                            break
                                        top_sheets[0].title = named_title
            carrier = CarrierWorkbook(doc=doc, workbook=wb, source_format="docx", issue=issue, docx_map=docx_map)
            carrier._owned_books.append(wb)
            yield carrier
            return

        raise UnreadableOriginal("该检查程序尚不支持此原件格式。", None)
    finally:
        if carrier is not None:
            carrier.close()


@contextmanager
def open_related_carriers(
    batch: GroupContextInput,
    target_carrier: CarrierWorkbook,
    doc_type: PpapDocumentType,
    *,
    identifies: Callable[[CarrierWorkbook], bool] | None = None,
    single: bool = False,
) -> Iterator[tuple[tuple[CarrierWorkbook, ...], Violated | Undetermined | None]]:
    """Resolve a required peer by its frozen role. A native sheet title may identify an otherwise unclassified peer."""
    name = doc_type.get_type_name()
    own = target_carrier.file_version_id
    peers, unavailable = registered_counterparts(batch, own, doc_type)
    if unavailable:
        raise UnreadableOriginal("本轮冻结关联资料无法读取，不能完成本项核对。", None)

    unknown = {item.audit_id: item for item in unidentified_files(batch, own)}

    def pending(items: Sequence[AuditInput], reason: str) -> Undetermined:
        sources = tuple(EvidenceSource(file_version_id=version_of(item), kind="structure", locator=FileSpan()) for item in items)
        return Undetermined(gap=UnreadGap(point_id=f"reference-{name}", scope_label=name, reason=reason, sources=sources))

    if single and len(peers) > 1:
        yield (), pending(peers, f"存在多份{name}，无法确定主文档")
        return
    if not peers and not unknown:
        defect = SupplyDefect(
            point_id=f"missing-{name}",
            merge_scope="file",
            mode="missing",
            document=name,
            checked_versions=tuple(sorted({own, *batch.by_audit_id})),
            sources=(target_carrier.file_scope(),),
        )
        yield (), Violated(defect=defect)
        return

    with ExitStack() as stack:
        opened: list[CarrierWorkbook] = []
        unresolved = []
        for item in (*peers, *unknown.values()):
            unidentified = item.audit_id in unknown
            version = version_of(item)
            metadata = item.file_metadata
            path = Path(item.file_url)
            if unidentified and (identifies is None or path.suffix.lower() not in {".xlsx", ".xlsm", ".xls"}):
                unresolved.append(item)
                continue
            if not path.is_file():
                raise UnreadableOriginal("本轮冻结关联资料无法读取，不能完成本项核对。", None)
            expected_sha = metadata.get("source_sha256") or metadata.get("sha256")
            if expected_sha and hashlib.sha256(path.read_bytes()).hexdigest() != expected_sha:
                raise UnreadableOriginal("本轮冻结关联资料已变化，不能完成本项核对。", None)
            rel_doc = Original(version, path)
            try:
                rel_carrier = stack.enter_context(open_carrier_workbook(rel_doc, doc_type=doc_type))
            except UnreadableOriginal as exc:
                raise UnreadableOriginal("本轮冻结关联资料无法读取，不能完成本项核对。", None) from exc
            if rel_carrier.issue is not None or rel_carrier.workbook is None:
                raise UnreadableOriginal("本轮冻结关联资料无法读取，不能完成本项核对。", None)
            if unidentified and identifies is not None and not identifies(rel_carrier):
                unresolved.append(item)
                continue
            opened.append(rel_carrier)
        if single and len(opened) > 1:
            yield (), pending(tuple(item for item in (*peers, *unknown.values()) if item not in unresolved), f"存在多份{name}，无法确定主文档")
            return
        gap = pending(unresolved, f"已提供的关联原件类型尚未确定，需核实是否为{name}") if unresolved else None
        yield (() if gap and single else tuple(opened)), gap


def unique_point_id(seen: set[str], base: str) -> str:
    clean = base.strip() or "point"
    if clean not in seen:
        seen.add(clean)
        return clean
    index = 2
    while f"{clean}#{index}" in seen:
        index += 1
    candidate = f"{clean}#{index}"
    seen.add(candidate)
    return candidate


def issue_proof(carrier: CarrierWorkbook, *, rule_text: str, requirement: str, preferred_quotes: Sequence[str] = ()) -> ClauseProof:
    """Convert a CarrierOpenIssue (PDF unconfirmed table or DOCX missing/ambiguous table) into a ClauseProof."""
    assert carrier.issue is not None
    src = carrier.file_scope()
    if carrier.issue.kind == "unable":
        gap = UnreadGap(point_id="table-unconfirmed", scope_label=requirement, reason=carrier.issue.reason, sources=(src,))
        return ClauseProof(outcomes=(Undetermined(gap=gap),))
    scope = ReadScope(total=1, checked=1, unread=(), searched_sources=(src,))
    defect = ScopeDefect(
        point_id="docx-table-structure",
        requirement=requirement,
        observation=carrier.issue.reason,
        rule_quote=quote_clause(rule_text, *preferred_quotes),
        scope=scope,
        sources=(src,),
    )
    return ClauseProof(outcomes=(Violated(defect=defect),), scope=scope)


def violated_non_empty(
    carrier: CarrierWorkbook,
    *,
    point_id: str,
    field: str,
    source: EvidenceSource,
    blank_tokens: Sequence[str] = (),
    rule_text: str,
    preferred_quotes: Sequence[str] = (),
    merge_scope: MergeScope = "clause",
    scope: ReadScope | None = None,
    observation: str | None = None,
) -> Violated | Undetermined:
    translated = carrier.try_translate_source(source)
    if translated is None:
        return undetermined_unread(carrier, point_id=point_id, merge_scope=merge_scope, scope_label=field, reason="未能定位原件中的字段，无法判定是否空白。")
    rq = quote_clause(rule_text, *preferred_quotes)
    actual = translated.excerpt
    expect = NonEmptyExpect(blank_tokens=tuple(blank_tokens))
    can_use_target = (
        translated.file_version_id == carrier.file_version_id
        and expect.is_violated_by(actual)
        and not (isinstance(translated.locator, PdfPage) and not actual.strip())
        and not isinstance(translated.locator, ExcelRange)
    )
    if can_use_target:
        return Violated(
            defect=TargetDefect(
                point_id=point_id,
                merge_scope=merge_scope,
                field=field,
                source=translated,
                actual=actual,
                expect=expect,
                rule_quote=rq,
            )
        )
    obs = observation or (f"“{field}”填写为“{actual.strip()}”，未填写有效值" if actual.strip() else f"“{field}”为空白")
    return violated_scope(carrier, point_id=point_id, merge_scope=merge_scope, requirement=f"“{field}”必须填写有效内容", observation=obs, rule_text=rq, sources=(translated,), scope=scope)


def check_calendar_day(
    carrier: CarrierWorkbook,
    target: RawFact[Any],
    authority: RawFact[Any],
    *,
    point_id: str,
    field: str,
    authority_role: str,
    rule_text: str,
) -> ClauseProof:
    target, authority = carrier.translate_fact(target), carrier.translate_fact(authority)
    if isinstance(authority, Unread):
        gap = undetermined_unread(carrier, point_id=point_id, scope_label=authority_role, reason=authority.reason, sources=(authority.source,) if authority.source else ())
        return ClauseProof(outcomes=(gap,))
    if isinstance(authority, MissingSlot):
        return check_scalar(authority, NonEmptyExpect(), point_id=point_id, field=authority_role, rule_quote=rule_text)
    if isinstance(target, (Read, Unread)) and target.source is not None and target.source.location_key == authority.source.location_key:
        gap = undetermined_unread(carrier, point_id=point_id, scope_label=field, reason="表头字段和履历日期需要两个独立原件位置", sources=(authority.source,))
        return ClauseProof(outcomes=(gap,))
    recorded = authority.source.excerpt
    if normalize_excel_date(recorded) is None:
        invalid = violated_scope(carrier, point_id=point_id, requirement=f"{authority_role}须为有效日期", observation="原件的修订日期无法识别为日期", rule_text=rule_text, sources=(authority.source,))
        return ClauseProof(outcomes=(invalid,))
    if isinstance(target, Read):
        actual = target.source.excerpt if target.inline_label is None else inline_field_value(target.source.excerpt, target.inline_label)
        if actual is None:
            target = Unread("表头日期在原件中未能核实", target.source)
        else:
            target = Read(actual, target.source, target.label_source, target.inline_label)
    expect = EqualsExpect(authority_value=recorded, authority_source=authority.source, authority_role=authority_role, comparison="calendar_day")
    return check_scalar(target, expect, point_id=point_id, field=field, rule_quote=rule_text)


def violated_scope(
    carrier: CarrierWorkbook,
    *,
    point_id: str,
    requirement: str,
    observation: str,
    rule_text: str,
    preferred_quotes: Sequence[str] = (),
    sources: Sequence[EvidenceSource] = (),
    merge_scope: MergeScope = "clause",
    scope: ReadScope | None = None,
) -> Violated | Undetermined:
    translated = carrier.located_sources(sources or (scope.searched_sources if scope else ()))
    if not translated:
        return undetermined_unread(carrier, point_id=point_id, merge_scope=merge_scope, scope_label=requirement, reason="缺少该检查点的完整原件依据。")
    if scope is not None and not scope.is_complete:
        unread_sources = tuple(source for gap in scope.unread for source in gap.sources)
        reason = "；".join(dict.fromkeys(gap.reason for gap in scope.unread)) or f"仅核查 {scope.checked}/{scope.total} 项"
        return undetermined_unread(carrier, point_id=point_id, merge_scope=merge_scope, scope_label=requirement, reason=reason, sources=unread_sources or translated)
    unread = tuple(s for s in translated if s.file_version_id == carrier.file_version_id and isinstance(s.locator, ExcelRange) and carrier.text_window(s) is TextWindow.UNREAD)
    if unread:
        return undetermined_unread(carrier, point_id=point_id, merge_scope=merge_scope, scope_label=requirement, reason="搜索区域含未读内容，无法确认缺项", sources=unread)
    if scope is None:
        scope = ReadScope(total=len(translated), checked=len(translated), searched_sources=translated)
    elif not scope.searched_sources:
        scope = scope.model_copy(update={"searched_sources": translated})
    return Violated(
        defect=ScopeDefect(
            point_id=point_id,
            merge_scope=merge_scope,
            requirement=requirement,
            observation=observation,
            rule_quote=quote_clause(rule_text, *preferred_quotes),
            scope=scope,
            sources=translated,
        )
    )


def undetermined_unread(
    carrier: CarrierWorkbook,
    *,
    point_id: str,
    scope_label: str,
    reason: str,
    sources: Sequence[EvidenceSource] = (),
    merge_scope: MergeScope = "clause",
) -> Undetermined:
    translated = tuple(dict.fromkeys(carrier.translate_source(s, unread=True) for s in sources))
    return Undetermined(
        gap=UnreadGap(
            point_id=point_id,
            merge_scope=merge_scope,
            scope_label=scope_label,
            reason=reason,
            sources=translated,
        )
    )


def met_outcome(carrier: CarrierWorkbook, *witnesses: EvidenceSource, summary: str = "", scope: ReadScope | None = None, points: set[str] | None = None) -> Met | Undetermined:
    if not witnesses and scope and scope.is_complete and scope.empty_basis:
        witnesses = scope.searched_sources
    translated = carrier.located_sources(witnesses)
    if not translated:
        point = unique_point_id(points, "unverified") if points is not None else "unverified"
        return undetermined_unread(carrier, point_id=point, scope_label="原件事实", reason="缺少该检查点的完整原件依据。", sources=witnesses)
    return Met(witnesses=translated, summary=summary)


def finish_carrier(
    carrier: CarrierWorkbook,
    outcomes: Sequence[PointOutcome],
    *,
    scope: ReadScope | None = None,
    notes: Sequence[str] = (),
    target_checks: Sequence[TargetCheckpoint] = (),
    relation_checks: Sequence[RelationCheckpoint] = (),
    extra_diagnostics: Sequence[EvidenceDiagnostic] = (),
) -> ClauseProof | PreparedProof:
    clean_notes = tuple(n.strip() for n in notes if n and n.strip())
    translated_scope = carrier.translate_scope(scope) if scope is not None else None
    proof = ClauseProof(outcomes=tuple(outcomes), target_checks=tuple(target_checks), relation_checks=tuple(relation_checks), notes=clean_notes, scope=translated_scope)
    prepared = carrier.prepared_evidence(proof, extra_diagnostics=extra_diagnostics)
    return PreparedProof(proof=proof, evidence=prepared) if prepared is not None else proof
