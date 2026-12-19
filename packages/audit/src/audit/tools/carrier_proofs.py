"""Multi-carrier workbook opening, coordinate translation, and ProofChecker-safe proof builders.

Connects ``Original`` (``.xlsx``, ``.xls``, ``.xlsm``, ``.pdf``, ``.docx``) to the four declarative layout
extractors in ``audit.tools.layout_extractors`` without mutable agent classes or global resources.
Every ``EvidenceSource`` returned through ``CarrierWorkbook`` is verified against ``doc.snapshot`` so downstream
``ProofChecker.verify_clause_proof`` always sees authentic original coordinates and verbatim excerpts.
"""

from __future__ import annotations

import hashlib
import io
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
from documents.files.printed import printed_text
from documents.original import Original
from documents.pdf.observations import graphic_inside, valid_pdf_bbox
from documents.table.address import ref
from documents.table.reader import EvidenceBudget, EvidenceLimitError, TableReader, visual_region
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
from audit.clause_execution import active_clause
from audit.clauses import ClauseReadError, PreparedProof, UnreadableOriginal, quote_clause
from audit.contracts import AuditEvidence, AuditInput, EvidenceDiagnostic, EvidenceSource, GroupContextInput
from audit.engine.checkers.date_utils import normalize_excel_date
from audit.engine.rule_engine.context import unable
from audit.engine.runtime import get_runtime
from audit.evidence import TextWindow, inspect_text_window, native_pdf_cells, resolve
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, ExcelRange, ExcelSheet, FileSpan, Locator, PdfCell, PdfPage, WordCell, WordParagraph
from audit.proofs import (
    BlockedGap,
    BoundReport,
    CellSearch,
    ClauseProof,
    ContainsDigit,
    DeadlineCriterion,
    DecimalPlaces,
    DelimitedPair,
    DetailRows,
    EachCriterion,
    EachRow,
    EqualsExpect,
    ExactlyOne,
    FilledGrid,
    FilledRow,
    FormFields,
    HistoryDate,
    InSetExpect,
    KeyedColumn,
    KeyTableCriterion,
    LineItems,
    MagnitudeLimit,
    ManualComparison,
    Marked,
    MergeScope,
    Met,
    NonEmptyExpect,
    OperationCoverage,
    PictureColumn,
    PointOutcome,
    ReadFailure,
    ReadScope,
    RelationCheckpoint,
    ReportCriterion,
    ReportHeader,
    RowCalculation,
    RowChoice,
    RowCriterion,
    RowDateOrder,
    RowDimensions,
    RowFields,
    RowPresence,
    RowRating,
    RowSummary,
    ScopeDefect,
    Signature,
    SingleOption,
    StageSelection,
    StepMarks,
    StructuralPrerequisite,
    SupplyDefect,
    TableHeader,
    TargetCheckpoint,
    TargetDefect,
    TextPattern,
    TriggeredColumn,
    Undetermined,
    UnreadGap,
    Violated,
    WrittenColumn,
    WrittenValue,
    bound_value,
    is_blank_token,
    proof_all,
    proof_any,
)
from audit.tools.audit_ir import MissingSlot, RawFact, Read, RowFilter, Unread, check_each, check_pfmea_score, check_scalar
from audit.tools.batch import registered_counterparts, unidentified_files, version_of
from audit.tools.compare import compact, inline_field_value
from audit.tools.layout_extractors import (
    ColumnBindSpec,
    DetailRow,
    FieldBindSpec,
    HeaderGap,
    IncompleteTable,
    MissingTableHeader,
    WorksheetFacts,
    bind_fields,
    distinct_table_heading,
    header_failure,
    scan_detail_rows,
    select_sheets,
)
from audit.tools.measurement_formula import ScoreOperands
from audit.tools.row_calculation import Ratio, RoundedProduct, number
from audit.tools.scan_transcription import UNREADABLE, Manifest, TranscribedPage, page_span, readable_pdf, unread_scan_pages
from audit.tools.unread_regions import aggregate_unread_gaps
from audit.tools.visual import boolean_visual_proof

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
    headers: Mapping[str, EvidenceSource] = field(default_factory=dict)
    missing: tuple[str, ...] = ()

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
    header: Mapping[str, RawFact[Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class Operation:
    number: str
    name: str
    marks: frozenset[str]
    sources: tuple[EvidenceSource, ...]


@dataclass(frozen=True)
class OperationTable:
    rows: tuple[Operation, ...]
    scope: ReadScope
    unread: tuple[EvidenceSource, ...]


@dataclass(frozen=True)
class SelectedOperations:
    layout: tuple[PointOutcome, ...]
    tables: tuple[OperationTable, OperationTable] | None = None
    relation_checks: tuple[RelationCheckpoint, ...] = ()


def prove_operations(carrier: CarrierWorkbook, rule: str, each: OperationCoverage, selected: SelectedOperations) -> list[PointOutcome]:
    from audit.tools.compare import contains_match, normalized_text_key

    outcomes = list(selected.layout)
    if selected.tables is None:
        if not any(isinstance(o, (Violated, Undetermined)) for o in outcomes):
            raise ClauseReadError("没有可核对的关联工序或查找范围。", None)
        return outcomes
    flow, target = selected.tables

    def matches(left: Operation, right: Operation) -> bool:
        if each.marks:
            return bool(contains_match(left.name, right.name))
        if left.number and right.number and left.number != right.number:
            return False
        if not left.name:
            return bool(left.number and left.number == right.number)
        return bool(contains_match(left.name, right.name) and contains_match(left.number + left.name, right.number + right.name))

    def cover(source: OperationTable, dest: OperationTable, origin: str, name: str, marks: tuple[frozenset[str], frozenset[str]] | None) -> None:
        seen: set[tuple[str, str]] = set()
        for step in source.rows:
            if marks and not step.marks.intersection(marks[0]):
                continue
            key = step.number, normalized_text_key(step.name)
            if key in seen:
                continue
            seen.add(key)
            point = f"{origin}/工序{len(seen)}"
            found = next((other for other in dest.rows if (not marks or marks[1] & other.marks) and matches(step, other)), None)
            if found:
                outcomes.append(met_outcome(carrier, *step.sources, *found.sources, point_id=point))
            elif dest.scope.is_complete and not dest.unread:
                display = f"{step.number} {step.name}".strip()
                subject = "带特殊特性标记的工序" if each.marks else "工序"
                outcomes.append(
                    violated_scope(
                        carrier,
                        point_id=point,
                        requirement=f"{origin}的每道{subject}在{name}中应有对应记录",
                        observation=f"{origin}工序“{display}”在{name}中未找到对应的{subject}",
                        rule_text=rule,
                        sources=(*step.sources, *dest.scope.searched_sources),
                    )
                )

    if each.marks and not any(each.marks[1] & op.marks for op in target.rows):
        if target.scope.is_complete and not target.unread:
            outcomes.append(
                violated_scope(
                    carrier, point_id="特殊特性", requirement=f"{each.target}应有特殊特性标记", observation=f"{each.target}中未找到“特殊特性”列或有效标记", rule_text=rule, scope=target.scope
                )
            )
        return outcomes
    cover(flow, target, "过程流程图", each.target, each.marks)
    if each.marks:
        cover(target, flow, each.target, "过程流程图", (each.marks[1], each.marks[0]))
    return outcomes


@dataclass(frozen=True)
class SelectedSteps:
    rows: tuple[DetailRow, ...]
    layout: tuple[PointOutcome, ...] = ()
    links: frozenset[tuple[int, int]] | None = None
    bands: Mapping[int, EvidenceSource] = field(default_factory=dict)


def prove_steps(carrier: CarrierWorkbook, rule: str, each: StepMarks, selected: SelectedSteps) -> ClauseProof:
    outcomes = list(selected.layout)
    if not selected.rows and not any(isinstance(o, (Violated, Undetermined)) for o in outcomes):
        raise ClauseReadError("未取得工序行或查找范围。", None)
    previous = None
    links: set[str] = set()
    for row in selected.rows:
        point = f"工序定义:R{row.row_index}"
        operation = row.fields[each.key]
        fields = {role: row.fields[role] for role in each.fields}
        marks = {role for role, v in fields.items() if isinstance(v, Read) and not is_blank_token(v.raw, blank_tokens=("none", "nan"))}
        unknown = [v for v in fields.values() if not isinstance(v, Read)]
        sites = tuple(v.source for v in (operation, *fields.values()) if not isinstance(v, MissingSlot) and v.source)
        if not isinstance(operation, Read) or (not marks and unknown):
            outcomes.append(undetermined_unread(carrier, point_id=point, scope_label="工序定义", reason="未能完整读取工序名称或图例", sources=sites))
            previous = None
            continue
        if not marks:
            if row.row_index in selected.bands:
                sites = (operation.source, selected.bands[row.row_index])
            outcomes.append(
                violated_scope(
                    carrier, point_id=point, requirement=f"在{'、'.join(each.fields)}中至少填一列", observation="未标出本行工序图例", rule_text=rule, sources=sites, written_only=each.written_only
                )
            )
            previous = None
            continue
        witnesses = (operation.source, *(v.source for role, v in fields.items() if role in marks and isinstance(v, Read)))
        outcomes.append(met_outcome(carrier, *witnesses, point_id=point))
        if each.connected and previous is not None:
            index, before, incomplete, prior = previous
            if not before.intersection(marks):
                sources = (*prior, *witnesses)
                link = unique_point_id(links, "工序连线")
                if selected.links is not None and (index, row.row_index) in selected.links:
                    outcomes.append(met_outcome(carrier, *sources, point_id=link))
                elif selected.links is None or unknown or incomplete:
                    outcomes.append(undetermined_unread(carrier, point_id=link, scope_label="工序连线", reason="无法核实相邻工序的图例或连线", sources=sources))
                else:
                    outcomes.append(
                        violated_scope(
                            carrier,
                            point_id=link,
                            requirement="用连接线连接相邻工序的有内容区域",
                            observation="两道相邻工序没有同列标记，也没有连接其有内容区域的连线",
                            rule_text=rule,
                            sources=sources,
                        )
                    )
        previous = (row.row_index, marks, bool(unknown), witnesses)
    return ClauseProof(outcomes=tuple(outcomes))


def _calculation(carrier: CarrierWorkbook, rule: str, point: str, row: DetailRow, each: RowCalculation) -> PointOutcome:
    formula = each.formula
    required = each.columns[1:]
    displayed = each.pdf_rounding and carrier.source_format == "pdf"
    extra = formula.cross_check.operands if displayed and isinstance(formula, RoundedProduct) and formula.cross_check else ()
    key = row.fields[each.key]
    assert isinstance(key, Read)
    sources = [key.source]
    values: dict[str, Decimal] = {}
    written = False
    for role in (*required, *extra):
        fact = row.fields.get(role)
        if isinstance(fact, Unread):
            return Undetermined(gap=UnreadGap(point_id=point, scope_label=role, reason=fact.reason, sources=(fact.source,) if fact.source else ()))
        if not isinstance(fact, Read):
            if role in extra:
                continue
            return Undetermined(gap=UnreadGap(point_id=point, scope_label=role, reason="未取得计算所需的单元格"))
        sources.append(fact.source)
        text = "" if fact.raw is None else str(fact.raw).strip()
        if role in required and text:
            written = True
        value = number(text, percent=role in each.percentages, grouped=each.grouped_numbers)
        if value is not None:
            values[role] = value
    missing = [role for role in required if role not in values]
    if not written:
        return Met(witnesses=tuple(sources))
    if missing:
        problem = "、".join(missing) + "为空或不是数字"
        if each.unread_pdf_numbers and carrier.source_format == "pdf":
            return Undetermined(gap=UnreadGap(point_id=point, scope_label=formula.result, reason=problem, sources=tuple(sources)))
    else:
        discrepancy = formula.discrepancy(values, displayed)
        if discrepancy is None:
            return Met(witnesses=tuple(sources))
        problem = discrepancy
    operation = "÷" if isinstance(formula, Ratio) else "×"
    return violated_scope(
        carrier, point_id=point, requirement=f"{formula.result}应等于{operation.join(formula.operands)}", observation=f"第{row.row_index}行{problem}", rule_text=rule, sources=sources
    )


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
        if isinstance(entry, Read) and not each.written.is_violated_by("" if entry.raw is None else str(entry.raw)):
            return Met(point_id=point, witnesses=(entry.source,))
    values = [facts[name] for name in each.columns]
    unread = [entry for entry in values if not isinstance(entry, Read)]
    if unread:
        reasons = tuple(dict.fromkeys(v.reason if isinstance(v, Unread) else "未定位对应字段" for v in unread))
        return undetermined_unread(
            carrier, point_id=point, scope_label="、".join(each.fields), reason="；".join(reasons), sources=tuple(v.source for v in unread if isinstance(v, Unread) and v.source)
        )
    sources = [entry.source for entry in values if isinstance(entry, Read)]
    roles = "、".join(each.fields)
    requirement = f"至少填写{roles}中的一列" if len(each.fields) > 1 else f"填写{roles}"
    return violated_scope(carrier, point_id=point, requirement=requirement, observation=f"应填行的{roles}为空", rule_text=rule, sources=sources)


def _row_witness(row: DetailRow, each: EachRow | RowFields | RowDateOrder | RowCalculation, point: str) -> tuple[PointOutcome, bool]:
    key = row.fields[each.key]
    witnesses = []
    if isinstance(key, Read):
        witnesses.append(key.source)
        if not isinstance(each, EachRow) or not each.when:
            return Met(witnesses=tuple(witnesses)), True
        for name in each.when.fields:
            field = row.fields[name]
            if isinstance(field, Read) and not each.when.matches.is_violated_by("" if field.raw is None else str(field.raw)):
                return Met(witnesses=(key.source,) if name == each.key else (key.source, field.source)), True
        # A compulsory condition has its own checkpoint per field, including unread fields.
        if each.when.required:
            return Met(witnesses=(key.source,)), False
        names = tuple(name for name in each.when.fields if name != each.key)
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


def _row_summary(carrier: CarrierWorkbook, rule: str, each: RowSummary, selection: SelectedRows) -> ClauseProof:
    outcomes = list(selection.layout)
    if not selection.header:
        if not outcomes:
            raise ClauseReadError("未取得表头或查找依据。", None)
        return ClauseProof(outcomes=tuple(outcomes), scope=selection.scope)
    matches: list[EvidenceSource] = []
    for point, row in selection.rows:
        for role in each.columns:
            fact = row.fields[role]
            if isinstance(fact, Read):
                outcomes.append(Met(witnesses=(fact.source,)))
                if role in each.when.fields and not each.when.matches.is_violated_by(str(fact.raw)):
                    matches.append(fact.source)
            else:
                reason = fact.reason if isinstance(fact, Unread) else "未找到条件列"
                sources = (fact.source,) if isinstance(fact, Unread) and fact.source else ()
                outcomes.append(Undetermined(gap=UnreadGap(point_id=f"{point}/{role}", scope_label=role, reason=reason, sources=sources)))
    required = (each.conclusion, each.follow_up) if matches or each.always_follow_up else (each.conclusion,)
    checks: list[TargetCheckpoint] = []
    for role in required:
        field = selection.header[role]
        proof = _form_value(carrier, rule, role, role, field, each.written)
        outcomes.extend(proof.outcomes)
        checks.extend(proof.target_checks)
        if role == each.conclusion and matches and proof.status == "PASS" and isinstance(field, Read):
            if not any(term in compact(field.raw) for term in each.allowed_phrases):
                outcomes.append(
                    violated_scope(
                        carrier,
                        point_id=f"{role}/内容",
                        requirement=f"{role}须包含{'或'.join(each.allowed_phrases)}",
                        observation=f"{role}为{field.raw}",
                        rule_text=rule,
                        sources=(matches[0], field.source),
                    )
                )
    return ClauseProof(outcomes=tuple(outcomes), target_checks=tuple(checks), scope=selection.scope)


def _line_items(carrier: CarrierWorkbook, rule: str, point: str, row: DetailRow, key: str, role: str, lines: LineItems) -> ClauseProof:
    fact = row.fields[role]
    result = check_scalar(fact, lines.written, point_id=point, field=role, rule_quote=rule)
    if not isinstance(fact, Read) or result.status != "PASS":
        return result
    serial = row.fields.get(lines.serial)
    if serial is None or isinstance(serial, MissingSlot):
        return result
    # A populated field proves presence, but may still omit a step.
    point = f"{point}/lines"
    outcome: PointOutcome
    if isinstance(serial, Unread):
        outcome = undetermined_unread(carrier, point_id=point, scope_label=lines.serial, reason=serial.reason, sources=(serial.source,) if serial.source else ())
    else:
        name = row.fields[key]
        assert isinstance(name, Read)
        count = lines.count(serial.raw)
        expected = max(count, lines.count(name.raw)) if lines.count_names else count
        if count > 1 and lines.count(fact.raw) < expected:
            outcome = violated_scope(
                carrier, point_id=point, requirement=f"为每道工序逐行填写{role}", observation=f"{role}少于{expected}行", rule_text=rule, sources=(name.source, serial.source, fact.source)
            )
        else:
            outcome = Met(point_id=point, witnesses=(serial.source,))
    return ClauseProof(outcomes=(*result.outcomes, outcome), target_checks=result.target_checks)


def rating_rows(carrier: CarrierWorkbook, sheet: Worksheet, columns: tuple[str, ...], description: tuple[int, int], rating: tuple[int, int], area: EvidenceSource) -> SelectedRows:
    detail, score = columns
    rows = tuple((f"{score}-{i}", DetailRow(i, {detail: measure, score: value}, {})) for i, measure, value in carrier.score_rows(sheet, description, rating))
    return SelectedRows(rows, scope=ReadScope(total=1, checked=1, searched_sources=(area,)))


def _empty_rows(carrier: CarrierWorkbook, scope: ReadScope | None, reason: str) -> ClauseProof:
    if scope is None:
        raise ClauseReadError("未取得应查行或范围证据。", None)
    searched = scope.model_copy(update={"empty_basis": reason})
    return ClauseProof(outcomes=(met_outcome(carrier, scope=searched, summary=reason),), scope=searched)


def _dimensions(carrier: CarrierWorkbook, rule: str, each: RowDimensions, selection: SelectedRows) -> ClauseProof:
    outcomes = list(selection.layout)
    field = each.field
    header = selection.header.get(field)
    prefix = re.compile(r"([SOC])[:：]", re.I)
    data = [(point, row.fields[field]) for point, row in selection.rows]
    use_prefixes = bool(each.prefix_headers) and (
        isinstance(header, Read) and any(compact(h) in compact(header.raw) for h in each.prefix_headers) or any(isinstance(value, Read) and prefix.search(str(value.raw)) for _, value in data[:20])
    )
    for point, value in data:
        if not isinstance(value, Read):
            sources = (value.source,) if isinstance(value, Unread) and value.source else ()
            outcomes.append(undetermined_unread(carrier, point_id=point, scope_label=field, reason=f"未读清“{field}”", sources=sources))
            continue
        text = "" if value.raw is None else "".join(str(value.raw).split())
        if use_prefixes:
            if not text:
                continue
            marks = {mark.upper() for mark in prefix.findall(text)}
            missing = [name for name in "SOC" if name not in marks]
        else:
            missing = [names[0] for names in each.names if not any(alias in text for alias in names)]
        if missing:
            outcomes.append(
                violated_scope(carrier, point_id=point, requirement=f"在“{field}”中填写全部维度", observation=f"{field}缺少维度“{'、'.join(missing)}”", rule_text=rule, sources=(value.source,))
            )
        else:
            outcomes.append(met_outcome(carrier, value.source, point_id=point))
    if not outcomes:
        return _empty_rows(carrier, selection.scope, f"没有需要核对维度的{field}记录")
    return ClauseProof(outcomes=tuple(outcomes))


def _ratings(carrier: CarrierWorkbook, rule: str, each: RowRating, selection: SelectedRows) -> ClauseProof:
    detail, score = each.columns
    outcomes = list(selection.layout)
    checks: list[TargetCheckpoint] = []
    for point, row in selection.rows:
        measure, rating = row.fields[detail], row.fields[score]
        if isinstance(measure, Read) and each.records == "written_description" and not str(measure.raw if measure.raw is not None else "").strip():
            continue
        sites = tuple(v.source for v in (measure, rating) if not isinstance(v, MissingSlot) and v.source)
        if not isinstance(measure, Read) or not isinstance(rating, Read):
            outcomes.append(undetermined_unread(carrier, point_id=point, scope_label=score, reason=f"“{detail}”或“{score}”无法确认", sources=sites))
            continue
        required = check_scalar(rating, each.required, field=score, point_id=point + "-填写", rule_quote=rule)
        outcomes.extend(required.outcomes)
        checks.extend(required.target_checks)
        text = "" if measure.raw is None else str(measure.raw).strip()
        scores, error = each.formula.scores(text) if text else ((), f"“{detail}”为空")
        if error:
            outcomes.append(violated_scope(carrier, point_id=point, requirement=f"为“{detail}”的各项分别填写分值", observation=error, rule_text=rule, sources=sites))
        elif required.status == "PASS":
            if not re.fullmatch(r"[+-]?\d+", str(rating.raw).strip()):
                outcomes.append(violated_scope(carrier, point_id=point, requirement=f"“{score}”须为整数", observation=f"“{score}”不是有效整数", rule_text=rule, sources=(rating.source,)))
                continue
            operands = ScoreOperands(formula=each.formula, description=measure.source, scores=scores)
            checked = check_pfmea_score(rating, operands, point_id=point, field=score, rule_quote=rule)
            outcomes.extend(checked.outcomes)
            checks.extend(checked.target_checks)
    if not outcomes:
        if not selection.scope:
            raise ClauseReadError("缺少评分明细读取范围。", None)
        if each.records == "written_description":
            outcomes.append(violated_scope(carrier, point_id=detail, requirement=f"填写至少一行“{detail}”", observation=f"没有“{detail}”有内容的数据行", rule_text=rule, scope=selection.scope))
        else:
            return _empty_rows(carrier, selection.scope, f"没有“{detail}”或“{score}”已填写的记录")
    return ClauseProof(outcomes=tuple(outcomes), target_checks=tuple(checks))


@dataclass(frozen=True)
class DetailBand:
    sheet: Worksheet
    header: int
    columns: Mapping[str, tuple[int, int]]
    key_labels: tuple[str, ...]
    labels: Mapping[str, Read[Any] | Unread] = field(default_factory=dict)
    end: int | None = None  # First row of the next section, even if it cannot bind all columns.


@dataclass(frozen=True)
class DetailLayout:
    bands: tuple[DetailBand, ...]
    layout: tuple[PointOutcome, ...]
    missing_columns: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ScannedTable:
    sheet: Worksheet
    rows: tuple[DetailRow, ...]
    headers: Mapping[str, EvidenceSource]
    scope: ReadScope
    header_band: int

    @property
    def incomplete(self) -> tuple[IncompleteTable, ...]:
        return tuple(gap for gap in self.scope.unread if isinstance(gap, IncompleteTable))

    @property
    def data_start(self) -> int:
        locator = self.scope.searched_sources[0].locator
        assert isinstance(locator, ExcelRange)
        return _coord_to_row_col(locator.start)[0] + self.header_band

    @property
    def header_start(self) -> int:
        # A vertically merged key can begin above the leaf captions.
        top = self.data_start - self.header_band
        return min([top, *(_coord_to_row_col(s.locator.cell)[0] for s in self.headers.values() if isinstance(s.locator, ExcelCell))])

    def column(self, role: str) -> int:
        locator = self.headers[role].locator
        assert isinstance(locator, ExcelCell)
        return _coord_to_row_col(locator.cell)[1]

    def band(self, key_labels: tuple[str, ...]) -> DetailBand:
        positions = {}
        for role, source in self.headers.items():
            assert isinstance(source.locator, ExcelCell)
            positions[role] = _coord_to_row_col(source.locator.cell)
        return DetailBand(self.sheet, self.data_start - 1, positions, key_labels)

    def present(self, required: Sequence[str]) -> bool:
        return all(role in self.headers for role in required)


def read_table(
    carrier: CarrierWorkbook,
    sheet: Worksheet,
    aliases: Mapping[str, tuple[str, ...]],
    required: Sequence[str],
    *,
    max_header_row: int,
    min_header_row: int = 1,
    max_col: int = 80,
    exact: Collection[str] = (),
    inherit: Sequence[str] = (),
    stop: Sequence[str] = (),
    header_only: bool = False,
    adjacent: tuple[tuple[str, str], ...] = (),
) -> ScannedTable:
    left = dict(adjacent)
    columns = {role: ColumnBindSpec(names, exact=role in exact, adjacent_to=left.get(role)) for role, names in aliases.items()}
    # Try a two-line heading as well as an ordinary header. Prefer the
    # one-line heading on a tie so the first data row remains in scope.
    candidates = []
    for band in (1, 2):
        rows, headers, scope = scan_detail_rows(
            sheet,
            file_version_id=carrier.file_version_id,
            columns=columns,
            required_columns=required,
            header_max_row=max_header_row,
            header_min_row=min_header_row,
            header_band=band,
            header_only=header_only,
            max_cols=max_col,
            inherit_merged=inherit,
            stop_tokens=stop,
            uncomputed=carrier.uncomputed,
        )
        candidates.append(ScannedTable(sheet, rows, headers, scope, band))
    complete = [table for table in candidates if table.present(required)]
    if complete:
        return min(complete, key=lambda table: (table.data_start, -len(table.headers)))
    return max(candidates, key=lambda table: (not isinstance(header_failure(table.scope), MissingTableHeader), len(table.headers)))


def same_row_header(sheets: Sequence[Worksheet], aliases: Mapping[str, tuple[str, ...]], *, min_hits: int, max_rows: int, max_cols: int) -> tuple[Worksheet, ...]:
    alias_sets = {role: {compact(term) for term in terms} for role, terms in aliases.items()}
    matched = []
    for sheet in sheets:
        for row in sheet.iter_rows(max_row=min(max_rows, sheet.max_row), max_col=min(max_cols, sheet.max_column), values_only=True):
            keys = {compact(value) for value in row if value is not None}
            if sum(not keys.isdisjoint(terms) for terms in alias_sets.values()) >= min_hits:
                matched.append(sheet)
                break
    return tuple(matched)


@dataclass(frozen=True)
class NumberedLayout:
    doc_type: PpapDocumentType
    titles: tuple[str, ...]
    key: str
    anchors: tuple[str, ...]
    header: tuple[tuple[str, FieldBindSpec], ...]
    columns: tuple[tuple[str, ColumnBindSpec], ...]
    stops: tuple[str, ...]
    fallback_all: bool = False


def _numbered(carrier: CarrierWorkbook, rule: str, each: EachRow | RowDateOrder | FormFields, layout: NumberedLayout, prerequisite: StructuralPrerequisite | None = None) -> ClauseProof:
    from audit.checker_lib.report_headers import absent_header

    if carrier.issue:
        return issue_proof(carrier, rule_text=rule, requirement=layout.titles[0])
    eligible, scope = carrier.select_sheets(fallback_all=True)
    columns = dict(layout.columns)
    aliases = {key: columns[key].aliases for key in layout.anchors}
    found = same_row_header(eligible, aliases, min_hits=2, max_rows=80, max_cols=80)
    sheets = tuple(sheet for sheet in eligible if sheet in found or any(compact(term) in compact(sheet.title) for term in layout.titles))
    if not sheets and layout.fallback_all:
        if isinstance(each, FormFields):
            sheets = eligible
        else:
            aliases = {role: column.aliases for role, column in columns.items()}
            sheets = same_row_header(eligible, aliases, min_hits=1, max_rows=80, max_cols=80)
            if not sheets:
                _, scope = carrier.select_sheets(content_anchors=tuple(alias for names in aliases.values() for alias in names), max_anchor_rows=80, max_anchor_cols=80)
    if not sheets:
        missing_sheet = _missing_table(carrier, rule, layout.titles[0], scope)
        if prerequisite and prerequisite.sheet_clause_id:
            missing_sheet = block_on_prerequisite(missing_sheet, dependency_clause_id=prerequisite.sheet_clause_id, dependency_point_id=prerequisite.sheet_point_id or layout.titles[0])
        return ClauseProof(outcomes=(missing_sheet,))
    if isinstance(each, FormFields):
        # A field belongs to its first label, including a blank or unread value.
        bound: dict[str, RawFact[Any]] = {}
        searches = []
        for sheet in sheets:
            end = sheet.max_row
            if sheet in found:
                heading = read_table(carrier, sheet, aliases, (), max_header_row=80, header_only=True)
                end = heading.data_start - heading.header_band - 1
            if end < 1:
                continue
            fields, searched = carrier.bind_fields(sheet, {key: spec for key, spec in layout.header if key not in bound}, max_rows=end, max_cols=sheet.max_column, search_area="header")
            searches.append(searched)
            bound.update((key, value) for key, value in fields.items() if not isinstance(value, MissingSlot))
            if len(bound) == len(each.fields):
                break
        return prove_form(carrier, rule, each, {**absent_header(carrier, tuple(each.fields), ReadScope.combine(*searches) or scope), **bound})

    def read(sheet: Worksheet, roles: tuple[str, ...]) -> RequiredTable:
        return carrier.required_table(
            sheet,
            {role: columns[role] for role in roles},
            roles,
            header_max_row=80,
            inherit_merged=roles,
            anchor_columns=(layout.key,),
            row_filter=RowFilter((layout.key,), "numbered"),
            stop_tokens=layout.stops,
        )

    def structure(sheet: Worksheet, table: RequiredTable, roles: tuple[str, ...]) -> Violated | Undetermined:
        reason = table.header_failure or f"没有{layout.key}为数字的数据行"
        # A one-row and a two-row heading can bind the same key and search different ranges.
        key = table.headers.get(layout.key) if table.found else None
        sources = (*table.scope.searched_sources, key) if key else ()
        return violated_scope(carrier, point_id=f"{sheet.title}/明细", requirement="应有明细列" + "、".join(roles), observation=reason, rule_text=rule, scope=table.scope, sources=sources)

    proofs = []
    for sheet in sheets:
        table = read(sheet, each.columns)
        if table.header_failure is not None or not table.rows:
            outcome: PointOutcome = structure(sheet, table, each.columns)
            if isinstance(outcome, Violated) and prerequisite and prerequisite.table_columns:
                owner_id = prerequisite.table_clause_id if table.header_failure is not None else prerequisite.rows_clause_id
                if owner_id:
                    owner = read(sheet, prerequisite.table_columns)
                    missing = set(each.columns) - table.headers.keys()
                    owner_missing = set(prerequisite.table_columns) - owner.headers.keys()
                    if (
                        table.header_failure is not None
                        and owner.header_failure is not None
                        and table.missing
                        and missing <= owner_missing
                        or table.found
                        and owner.found
                        and not owner.rows
                        and table.headers.get(layout.key) == owner.headers.get(layout.key)
                    ):
                        outcome = block_on_scope_outcome(outcome, structure(sheet, owner, prerequisite.table_columns), owner_id)
            proofs.append(ClauseProof(outcomes=(outcome,)))
        else:
            rows = tuple((f"{sheet.title}!R{row.row_index}", row) for row in table.rows)
            proofs.append(_prove_selected_rows(carrier, rule, each, SelectedRows(rows, scope=table.scope)))
    return proof_all(*proofs, scope=ReadScope.combine(*(part.scope for part in proofs)))


@dataclass(frozen=True)
class DetailTableLayout:
    doc_type: PpapDocumentType
    title: str
    titles: tuple[str, ...]
    columns: tuple[tuple[str, tuple[str, ...]], ...]
    exclude: tuple[str, ...] = ()
    group: str | None = None
    exact: bool = False
    header_rows: int = 80
    header_cols: int = 80
    docx: DocxTableContract | None = None
    adjacent: tuple[tuple[str, str], ...] = ()
    # A title match takes precedence over header discovery only for declared fallback layouts.
    fallback_header_hits: int | None = None


def _header_rows(sheet: Worksheet, key: ColumnBindSpec, other: Collection[str], inspecting: bool) -> Iterator[tuple[int, int, int, bool, bool]]:
    """Seek captions in occupied cells, including sheets with very large formatted regions."""
    primary = key.matcher()
    keys = {compact(label) for label in key.aliases}
    supplemental = {compact(label) for label in other}
    exact_keys: set[int] = set()
    companions: set[int] = set()
    merged = {(m.min_row, m.min_col): m.max_row for m in sheet.merged_cells.ranges}
    rows: dict[int, int] = {}
    widths: dict[int, int] = {}
    for cell in sheet._cells.values():
        if cell.value is None:
            continue
        widths[cell.row] = max(widths.get(cell.row, 0), cell.column)
        if cell.data_type == "s":
            label = compact(cell.value)
            if primary(cell.value):
                last = merged.get((cell.row, cell.column), cell.row)
                rows[cell.row] = max(rows.get(cell.row, 0), last)
                if label in keys:
                    exact_keys.add(cell.row)
            elif label in supplemental:
                companions.add(cell.row)
                if inspecting:
                    rows.setdefault(cell.row, 0)
    for row, bottom in sorted(rows.items()):
        last = bottom or row
        yield row, last, max(widths.get(r, 0) for r in range(row, last + 2)), bool(bottom), row in exact_keys and row in companions


def _detail_key(grid: WorksheetFacts, row: int, col: int, domain: DetailRows) -> tuple[Read[Any] | Unread, str, bool]:
    stops = tuple(compact(token) for token in domain.stops if compact(token))
    last = col if domain.stop_in == "key_label" else grid.max_col
    cells = tuple(grid.text(row, c).strip().casefold() for c in range(1, last + 1))
    lead = next((v for v in cells if v), "")
    key = grid.read(row, col)
    if domain.stop_in == "key_label":
        stopped = isinstance(key, Read) and compact((str(key.raw).strip() or lead).replace("：", ":").partition(":")[0]) in stops
    else:
        lead_key = compact(lead)
        stopped = any(stop in lead_key for stop in stops) or (domain.stop_in == "row" and any(stop in compact(cell) for cell in cells for stop in stops))
    return key, lead, stopped


def _detail_bands(carrier: CarrierWorkbook, rule: str, domain: DetailRows, layout: DetailTableLayout) -> DetailLayout:
    required = domain.row.columns
    aliases = dict(layout.columns)
    sheets, scope = carrier.select_sheets(exclude=layout.exclude, fallback_all=True)
    run = active_clause.get()
    native = carrier.source_format in {"xlsx", "xlsm", "xls"}
    selected = {sheet.title for sheet in sheets}
    inspecting = native and run is not None and run.inspect_tables
    if inspecting:
        # A second inventory starts from the original tab list, not the program's selected sheets.
        assert carrier.workbook is not None
        sheets = tuple(sheet for sheet in carrier.workbook.worksheets if not any(compact(term) in compact(sheet.title) for term in layout.exclude))
    if layout.fallback_header_hits is not None:
        named_sheets = tuple(sheet for sheet in sheets if any(compact(t) in compact(sheet.title) for t in layout.titles))
        sheets = named_sheets or same_row_header(sheets, aliases, min_hits=layout.fallback_header_hits, max_rows=layout.header_rows, max_cols=layout.header_cols)
    bands: list[DetailBand] = []
    failures: list[PointOutcome] = []
    missing_columns: dict[str, tuple[str, ...]] = {}
    searched: list[EvidenceSource] = []
    incomplete: list[tuple[HeaderGap, tuple[EvidenceSource, ...]]] = []
    for sheet in sheets:
        # Titles alone miss renamed continuation sheets. Independently recognise the column pattern.
        exact = aliases.keys() if layout.exact else ()
        table = read_table(carrier, sheet, aliases, required, max_header_row=layout.header_rows, max_col=layout.header_cols, exact=exact, header_only=True, adjacent=layout.adjacent)
        additional: dict[int, ScannedTable] = {}
        titled = any(compact(t) in compact(sheet.title) for t in layout.titles)
        named = layout.fallback_header_hits is not None or titled
        discovered = sheet.title not in selected
        if native or carrier.source_format == "pdf":
            # Each complete caption row binds its own columns. Never borrow a role from
            # another row. Review can discover a key from the other mandatory captions.
            others = tuple(label for role in aliases if role != domain.key for label in aliases[role])
            bounded = layout.fallback_header_hits is not None and not titled
            key_spec = ColumnBindSpec(aliases[domain.key], exact=layout.exact)
            prior = table
            for row, bottom, width, keyed, paired in _header_rows(sheet, key_spec, others, inspecting):
                continuation = table.present(required)
                if continuation and table.header_start <= row < table.data_start:
                    continue
                if not continuation and bounded and row > layout.header_rows:
                    break
                in_window = not continuation and bottom <= layout.header_rows and width <= layout.header_cols
                if in_window and not inspecting:
                    continue
                candidate = read_table(
                    carrier,
                    sheet,
                    aliases,
                    required,
                    min_header_row=row,
                    max_header_row=bottom,
                    max_col=layout.header_cols if bounded else width,
                    exact=exact,
                    header_only=True,
                    adjacent=layout.adjacent,
                )
                complete = candidate.present(required)
                if not complete and not paired:
                    # A second caption can itself be unreadable. Keep that uncertainty
                    # only when the key is explicit, never from a loose substring hit.
                    key_label = candidate.headers.get(domain.key)
                    if not key_label or compact(key_label.excerpt) not in map(compact, key_spec.aliases) or isinstance(header_failure(candidate.scope), MissingTableHeader):
                        continue
                # Inside an open table, part names and values can resemble captions.
                # Require the full heading unless the key moved or the prior section ended.
                if continuation and row >= prior.data_start and domain.key in candidate.headers and candidate.column(domain.key) == prior.column(domain.key):
                    if not complete or any(compact(candidate.headers[name].excerpt) not in {compact(prior.headers[name].excerpt), *(compact(a) for a in aliases[name])} for name in required):
                        grid = WorksheetFacts(sheet, carrier.file_version_id, carrier.uncomputed)
                        if not any(_detail_key(grid, r, prior.column(domain.key), domain)[2] for r in range(prior.data_start, row)):
                            continue
                if not complete:
                    additional[row] = candidate
                    continue
                found = candidate.band(aliases[domain.key])
                if found.columns[domain.key][0] != row:
                    continue
                if continuation:
                    additional[candidate.header_start] = candidate
                else:
                    table = candidate
                prior = candidate
                discovered |= not keyed or in_window
        searched.extend(table.scope.searched_sources)
        if not named and not (domain.key in table.headers and any(role in table.headers for role in required if role != domain.key)):
            gap = header_failure(table.scope)
            if gap is not None and not isinstance(gap, MissingTableHeader):
                incomplete.append((gap, table.scope.searched_sources))
            continue
        if (
            table.present(required)
            and layout.group
            and not any(
                compact(layout.group) in compact(value) for row in sheet.iter_rows(max_row=table.data_start - 1, max_col=min(sheet.max_column, layout.header_cols), values_only=True) for value in row
            )
        ):
            failures.append(
                violated_scope(
                    carrier,
                    point_id=f"{sheet.title}/{layout.group}",
                    requirement=f"表头应包含{layout.group}",
                    observation=f"未找到{layout.group}列组",
                    rule_text=rule,
                    sources=table.scope.searched_sources,
                )
            )
            continue
        sections = additional if table.present(required) else {}
        sections[table.header_start] = table
        starts = sorted(sections)
        for i, start in enumerate(starts):
            current = sections[start]
            if not current.present(required):
                failure = header_failure(current.scope)
                point = f"{sheet.title}/表头" if len(starts) == 1 else f"{sheet.title}!R{start}/表头"
                if isinstance(failure, MissingTableHeader):
                    missing_columns[point] = tuple(role for role in required if role not in current.headers)
                    failures.append(
                        violated_scope(carrier, point_id=point, requirement="应包括" + "、".join(failure.missing), observation=failure.reason, rule_text=rule, sources=current.scope.searched_sources)
                    )
                else:
                    failures.append(
                        undetermined_unread(carrier, point_id=point, scope_label=layout.title, reason=failure.reason if failure else "表头无法定位", sources=current.scope.searched_sources)
                    )
                continue
            for issue in current.incomplete:
                issue_point = f"{sheet.title}/{issue.scope_label}" if len(starts) == 1 else f"{sheet.title}!R{start}/{issue.scope_label}"
                failures.append(undetermined_unread(carrier, point_id=issue_point, scope_label=issue.scope_label, reason=issue.reason, sources=issue.sources, structural=True))
            section = current.band(aliases[domain.key])
            if discovered and run:
                key = ExcelCell(sheet=sheet.title, cell=ref(*section.columns[domain.key]))
                run.table_headers.append(TableHeader(file_version_id=carrier.file_version_id, key=key))
            if carrier.source_format == "pdf":
                labels: dict[str, Read[Any] | Unread] = {}
                for role in required:
                    site = ExcelCell(sheet=sheet.title, cell=ref(*section.columns[role]))
                    if (printed := carrier.printed_cell(site)) and any(compact(alias) in compact(printed.excerpt) for alias in aliases[role]):
                        labels[role] = Read(printed.excerpt, printed)
                section = DetailBand(sheet, section.header, section.columns, section.key_labels, labels)
            bands.append(replace(section, end=starts[i + 1]) if i + 1 < len(starts) else section)
    for gap, area in incomplete:
        failures.append(undetermined_unread(carrier, point_id=gap.point_id, scope_label=layout.title, reason=gap.reason, sources=area, structural=gap.structural))
    if not bands and not failures:
        failures.append(
            violated_scope(carrier, point_id=layout.title, requirement=f"应提供{layout.title}", observation=f"未找到{layout.title}", rule_text=rule, sources=searched or scope.searched_sources)
        )
    return DetailLayout(tuple(bands), tuple(failures), missing_columns)


def prove_details(carrier: CarrierWorkbook, rule: str, domain: DetailRows, spec: DetailTableLayout, prerequisite: StructuralPrerequisite | None = None) -> ClauseProof:
    each = domain.row
    if carrier.issue:
        return issue_proof(carrier, rule_text=rule, requirement="原件应包含可读的" + "、".join(each.columns))
    layout = _detail_bands(carrier, rule, domain, spec)
    proof = prove_bands(carrier, rule, domain, layout)
    if not prerequisite or not prerequisite.table_columns or not isinstance(each, EachRow):
        return proof

    sheet_point = prerequisite.sheet_point_id or spec.title
    rows_points = {prerequisite.rows_point_id or domain.key, *(f"{band.sheet.title}/{domain.key}" for band in layout.bands)}
    structural_points = {sheet_point, *rows_points, *layout.missing_columns}
    if not any(isinstance(outcome, Violated) and isinstance(outcome.defect, ScopeDefect) and outcome.defect.point_id in structural_points for outcome in proof.outcomes):
        return proof

    key, *fields = prerequisite.table_columns
    owner_domain = replace(domain, row=EachRow(each.customer, key, tuple(fields), NonEmptyExpect()))
    owner_layout = _detail_bands(carrier, rule, owner_domain, spec)
    owners = {outcome.defect.point_id: outcome for outcome in owner_layout.layout if isinstance(outcome, Violated) and isinstance(outcome.defect, ScopeDefect)}
    if prerequisite.rows_clause_id and layout.bands and _band_keys(layout, domain.key) == _band_keys(owner_layout, key):
        owner_proof = prove_bands(carrier, rule, owner_domain, owner_layout)
        owners.update((outcome.defect.point_id, outcome) for outcome in owner_proof.outcomes if isinstance(outcome, Violated) and isinstance(outcome.defect, ScopeDefect))

    outcomes = []
    for outcome in proof.outcomes:
        if isinstance(outcome, Violated) and isinstance(outcome.defect, ScopeDefect) and (owner := owners.get(point := outcome.defect.point_id)):
            if point == sheet_point:
                clause_id = prerequisite.sheet_clause_id
            elif point in rows_points:
                clause_id = prerequisite.rows_clause_id
            elif (missing := layout.missing_columns.get(point)) and set(missing) <= set(owner_layout.missing_columns.get(point, ())):
                clause_id = prerequisite.table_clause_id
            else:
                clause_id = None
            if clause_id:
                outcome = block_on_scope_outcome(outcome, owner, clause_id)
        outcomes.append(outcome)
    return proof.model_copy(update={"outcomes": tuple(outcomes)})


def _band_keys(layout: DetailLayout, key: str) -> tuple[tuple[str, int, tuple[int, int]], ...]:
    return tuple((band.sheet.title, band.header, band.columns[key]) for band in layout.bands)


def prove_bands(carrier: CarrierWorkbook, rule: str, domain: DetailRows, layout: DetailLayout) -> ClauseProof:
    from audit.engine.checkers.control_plan_section_headers import detail_section_header_merge, detail_table_bounds

    each = domain.row
    rows: list[tuple[str, DetailRow]] = []
    outcomes = list(layout.layout)
    exempt: list[EvidenceSource] = []
    start = 0
    previous = None
    for i, band in enumerate(layout.bands):
        if i == 0 or layout.bands[i - 1].sheet is not band.sheet:
            start = len(rows)
            previous = None
        following = layout.bands[i + 1] if i + 1 < len(layout.bands) else None
        continuation = following if following and following.sheet is band.sheet else None
        grid = WorksheetFacts(band.sheet, carrier.file_version_id, carrier.uncomputed)
        columns = dict(band.columns)
        if domain.fallback_key and domain.key not in columns:
            columns[domain.key] = columns[domain.fallback_key]
        headings = {name: band.labels.get(name) or grid.read(*columns[name]) for name in each.columns}
        header, col = columns[domain.key]
        bound_columns = {columns[name][1] for name in each.columns}
        min_bound_col, max_bound_col = min(bound_columns | {col}), max(bound_columns | {col})
        if domain.section_headers:
            left, right = detail_table_bounds(band.sheet, header_row=band.header, columns=bound_columns)
        merged = grid.merges.get((header, col))
        first = max(band.header, merged.max_row if merged else header) + 1
        labels = {compact(token) for token in (*band.key_labels, grid.text(header, col)) if compact(token)}
        # A printed continuation repeats all levels of the header, often under one merged key.
        other_labels = [(h - header, c, compact(grid.text(h, c))) for name, (h, c) in columns.items() if c != col and name in each.columns]
        stops = tuple(compact(token) for token in domain.stops if compact(token))
        previous = None
        band_end = band.end or (grid.max_row + 1)
        resume_at = first
        for r in range(first, band_end):
            if r < resume_at:
                continue
            point = f"{band.sheet.title}!R{r}"
            cells = tuple(grid.text(r, c).strip().casefold() for c in range(1, grid.max_col + 1))
            lead_limit = col if domain.stop_in == "key_label" else grid.max_col
            lead = next((text for text in cells[:lead_limit] if text), "")
            key = grid.read(r, col)
            key_text = cells[col - 1] if col <= len(cells) else ""
            if domain.section_headers and detail_section_header_merge(band.sheet, r, table_left=left, table_right=right) is not None:
                continue
            merge = grid.merges.get((r, col))
            if isinstance(key, Read) and compact(key.raw) in labels:
                if not other_labels:
                    previous = None
                    continue
                anchor = merge.min_row if merge else r
                if r - anchor < first - header and all(label and 0 < anchor + offset < band_end and compact(grid.text(anchor + offset, c)) == label for offset, c, label in other_labels):
                    previous = None
                    continue
            full_width = merge and merge.min_row == r and min_bound_col < max_bound_col and merge.min_col <= min_bound_col and merge.max_col >= max_bound_col
            spanning_note = merge and merge.min_col != merge.max_col and any(marker in key_text for marker in domain.spanning_notes)
            if spanning_note or (full_width and not compact(key_text).startswith(stops)):
                previous = None
                continue
            if lead.startswith(domain.notes):
                previous = None
                continue
            fresh_key = isinstance(key, Read) and key_text not in domain.blanks and (merge is None or merge.min_row == r) and not compact(key_text).startswith(stops)
            active_row = fresh_key and any(c != col and grid.is_filled(r, c) for c in bound_columns)
            lead_key = compact(lead)
            if domain.stop_in == "key_label":
                is_stop = isinstance(key, Read) and compact((str(key.raw).strip() or lead).replace("：", ":").partition(":")[0]) in stops
            else:
                is_stop = (any(stop in lead_key for stop in stops) and (lead_key.startswith(stops) or not active_row)) or (
                    domain.stop_in == "row" and not fresh_key and any(stop in compact(cell) for cell in cells for stop in stops)
                )
            if is_stop:
                trailing_unread = False
                tail_end = band_end - 1
                for next_row in range(r + 1, band_end):
                    following_key = grid.read(next_row, col)
                    following_text = grid.text(next_row, col).strip().casefold()
                    if (
                        isinstance(following_key, Read)
                        and compact(following_text) in labels
                        and any(label and 0 < next_row + offset < band_end and compact(grid.text(next_row + offset, c)) == label for offset, c, label in other_labels)
                    ):
                        resume_at = next_row
                        break
                    if distinct_table_heading(grid, next_row, grid.max_col):
                        tail_end = next_row - 1
                        break
                    if following_text not in domain.blanks and any(isinstance(grid.read(next_row, c), Unread) for c in bound_columns):
                        trailing_unread = True
                if resume_at > r:
                    previous = None
                    continue
                if trailing_unread:
                    outcomes.append(
                        undetermined_unread(
                            carrier,
                            point_id=f"{band.sheet.title}/表尾未闭合",
                            scope_label="表尾后续区域",
                            reason="结束标记之后仍有无法核实的明细行",
                            sources=(grid.region(r + 1, 1, tail_end, grid.max_col),),
                            structural=True,
                        )
                    )
                break
            if merge and domain.continuation == "anchor_only" and merge.min_row != r:
                continue
            if domain.continuation == "after_first" and previous is not None and isinstance(key, Unread):
                key = previous
            elif isinstance(key, Read):
                if domain.exempt_key is not None and str(key.raw).strip() == domain.exempt_key:
                    exempt.append(key.source)
                    continue
                if key_text in domain.blanks:
                    if domain.continuation == "after_first" and previous is not None:
                        if not lead and not any(grid.is_filled(r, columns[name][1]) for name in each.fields):
                            continue
                        key = previous
                    elif domain.reject_orphans:
                        orphans = []
                        for name in each.columns[1:]:
                            value = grid.read(r, columns[name][1])
                            if isinstance(value, Unread):
                                outcomes.append(undetermined_unread(carrier, point_id=f"{point}/{name}", scope_label=name, reason=value.reason, sources=(value.source,) if value.source else ()))
                            elif not domain.reject_orphans.is_violated_by(str(value.raw)):
                                orphans.append(value.source)
                        if orphans:
                            outcomes.append(
                                violated_scope(
                                    carrier,
                                    point_id=point,
                                    requirement=f"未填写{domain.key}的行应留空相关列",
                                    observation=f"{domain.key}为空，同行仍填写了相关信息",
                                    rule_text=rule,
                                    sources=(key.source, *orphans),
                                )
                            )
                        continue
                    else:
                        continue
                else:
                    previous = key
            fields: dict[str, RawFact[Any]] = {}
            for name in each.columns:
                fact = key if name == domain.key else grid.read(r, columns[name][1])
                label = headings[name]
                if isinstance(label, Unread):
                    fact = label
                elif isinstance(fact, Read):
                    fact = Read(fact.raw, fact.source, label.source)
                fields[name] = carrier.translate_fact(fact)
            rows.append((point, DetailRow(r, fields, {})))
        if continuation:
            continue
        if domain.nonempty == "sheet" and len(rows) == start:
            outcomes.append(
                violated_scope(
                    carrier,
                    point_id=f"{band.sheet.title}/{domain.key}",
                    requirement="主数据区应至少有一条有效记录",
                    observation=f"未识别到有效{domain.key}数据行",
                    rule_text=rule,
                    sources=(grid.region(band.header, 1, grid.max_row, grid.max_col),),
                )
            )
    if not rows and not outcomes:
        regions = tuple(
            EvidenceSource(
                file_version_id=carrier.file_version_id, kind="structure", locator=ExcelRange(sheet=band.sheet.title, start=ref(band.header, 1), end=ref(band.sheet.max_row, band.sheet.max_column))
            )
            for band in layout.bands
        )
        if domain.nonempty == "optional" and regions:
            scope = ReadScope(total=0, checked=0, empty_basis=f"没有填写{domain.key}的数据行", searched_sources=regions)
            return _prove_selected_rows(carrier, rule, each, SelectedRows((), scope=scope))
        outcomes.append(
            violated_scope(carrier, point_id=domain.key, requirement=f"至少应有一条有效的{domain.key}记录", observation=f"没有找到{domain.key}有内容的数据行", rule_text=rule, sources=regions)
        )
    if exempt:
        outcomes.append(met_outcome(carrier, *exempt, summary=f"按条文排除{len(exempt)}行{domain.exempt_key}"))
    return _prove_selected_rows(carrier, rule, each, SelectedRows(tuple(rows), tuple(outcomes)))


def _prove_selected_rows(carrier: CarrierWorkbook, rule: str, each: RowCriterion | RowFields | FilledRow | RowChoice | RowSummary | RowCalculation, selection: SelectedRows) -> ClauseProof:
    if isinstance(each, RowDimensions):
        return _dimensions(carrier, rule, each, selection)
    if isinstance(each, RowRating):
        return _ratings(carrier, rule, each, selection)
    if isinstance(each, RowSummary):
        return _row_summary(carrier, rule, each, selection)
    outcomes = list(selection.layout)
    if not selection.rows and not outcomes and selection.scope and selection.scope.empty_basis and selection.scope.is_complete:
        outcomes.append(met_outcome(carrier, scope=selection.scope, summary=selection.scope.empty_basis))
    elif not selection.rows and not any(isinstance(item, (Violated, Undetermined)) for item in outcomes):
        raise ClauseReadError("未取得应查行或范围证据。", None)
    checks: list[TargetCheckpoint] = []
    notes: list[str] = []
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
        if isinstance(each, RowCalculation):
            outcomes.append(_calculation(carrier, rule, point + "/" + each.formula.result, row, each))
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
                if isinstance(each.predicate, LineItems):
                    proof = _line_items(carrier, rule, f"{point}/{role}", row, each.key, role, each.predicate)
                elif isinstance(each.predicate, MagnitudeLimit):
                    fact = row.fields[role]
                    limit = each.predicate
                    proof = check_scalar(fact, limit.bounds, point_id=f"{point}/{role}", field=role, rule_quote=rule)
                    key = row.fields[each.key]
                    if proof.status == "PASS" and isinstance(key, Read) and isinstance(fact, Read):
                        value = bound_value(str(fact.raw), limit.bounds.unit)
                        if value is not None and abs(value) > limit.warn_above:
                            notes.append(f"{each.key}{key.raw}（{point}）{role}绝对值大于{limit.warn_above}，且不超过{limit.bounds.upper}。")
                elif isinstance(each.predicate, TextPattern):
                    proof = _form_value(carrier, rule, f"{point}/{role}", role, row.fields[role], each.predicate)
                else:
                    proof = check_scalar(row.fields[role], each.predicate, point_id=f"{point}/{role}", field=role, rule_quote=rule)
                outcomes.extend(proof.outcomes)
                checks.extend(proof.target_checks)
    return ClauseProof(outcomes=tuple(outcomes), target_checks=tuple(checks), scope=selection.scope, notes=tuple(notes))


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
class GridLayout:
    doc_type: PpapDocumentType
    titles: tuple[str, ...]
    exclude: tuple[str, ...] = ()


@dataclass(frozen=True)
class LabelLayout:
    doc_type: PpapDocumentType
    titles: tuple[str, ...]
    aliases: tuple[tuple[str, tuple[str, ...]], ...]
    exclude: tuple[str, ...] = ()
    summary_titles: tuple[str, ...] = ()
    occurrence: Literal["first", "all"] = "all"


@dataclass(frozen=True)
class KeyTableLayout:
    """One report in the first matching worksheet, including all applicable keyed rows."""

    doc_type: PpapDocumentType
    title: str
    key: str
    exclude: tuple[str, ...]
    header: tuple[tuple[str, FieldBindSpec], ...]
    columns: tuple[tuple[str, ColumnBindSpec], ...]
    written_key_only: bool
    header_cols: int | None = None
    fallback: Literal["eligible", "first"] = "eligible"


def _empty_line_scope(carrier: CarrierWorkbook, sheet: Worksheet, scope: ReadScope, key: str, column: ColumnBindSpec) -> ReadScope | None:
    """An empty converted sheet proves no applicable row only when the original table's process column is empty."""
    _, headers, _ = scan_detail_rows(sheet, file_version_id=carrier.file_version_id, columns={key: column}, required_columns=(key,), header_only=True, uncomputed=carrier.uncomputed)
    raw_header = headers.get(key)
    header = carrier.try_translate_source(raw_header) if raw_header else None
    if header is None:
        return None
    loc = header.locator
    snapshot = carrier.doc.snapshot
    if isinstance(loc, ExcelCell):
        table = next(t for t in snapshot["tables"] if t["id"] == loc.sheet)
        start, col = _coord_to_row_col(loc.cell)
        try:
            reader = TableReader(table, EvidenceBudget())
            for row in range(start + 1, table["rows"] + 1):
                cell = reader.cell(row, col)
                if cell["state"] != "known" or (cell.get("value") is not None and str(cell["value"]).strip()):
                    return None
        except EvidenceLimitError:
            return None
        area = ExcelRange(sheet=loc.sheet, start=loc.cell, end=ref(table["rows"], col))
        sources = [header.model_copy(update={"locator": area, "excerpt": ""})]
    elif isinstance(loc, PdfCell) and len(snapshot.get("pages", ())) == 1:
        native = next((t for t in snapshot.get("tables", ()) if t["id"] == f"page-{loc.page}"), None)
        if native is None:
            return None
        sources = [header]
        for row in range(loc.row + 1, native["rows"] + 1):
            target = PdfCell(page=loc.page, row=row, column=loc.column)
            try:
                observation = resolve(snapshot, target)
            except ValueError:
                return None
            if not observation.known or any(value.strip() for value in observation.values):
                return None
            sources.append(EvidenceSource(file_version_id=carrier.file_version_id, locator=target, kind="structure"))
    else:
        return None
    return scope.model_copy(update={"searched_sources": tuple(sources)})


def prove_key_table(carrier: CarrierWorkbook, rule: str, each: KeyTableCriterion, layout: KeyTableLayout, prerequisite: StructuralPrerequisite | None = None) -> ClauseProof:
    if carrier.issue:
        return issue_proof(carrier, rule_text=rule, requirement=layout.title)
    sheets, scope = carrier.select_sheets(include=(layout.title,), exclude=layout.exclude, fallback_all=layout.fallback == "eligible")
    if not sheets and layout.fallback == "first":
        sheets, scope = carrier.select_sheets(fallback_all=True)
    if not sheets:
        outcome = violated_scope(carrier, point_id="sheet", requirement=layout.title, observation="未找到所需工作表", rule_text=rule, scope=scope)
        if prerequisite and prerequisite.sheet_clause_id:
            outcome = block_on_prerequisite(outcome, dependency_clause_id=prerequisite.sheet_clause_id, dependency_point_id=prerequisite.sheet_point_id)
        return ClauseProof(outcomes=(outcome,))
    sheet = sheets[0]
    header: dict[str, RawFact[Any]] = {}
    if isinstance(each, (ReportHeader, RowSummary)):
        header, _ = carrier.bind_fields(sheet, dict(layout.header), max_rows=20, max_cols=layout.header_cols or sheet.max_column or 1, search_area="header")
        if isinstance(each, ReportHeader):
            return prove_form(carrier, rule, each, {role: header[role] for role in each.fields})
    key = layout.key
    summary = isinstance(each, RowSummary)
    pdf = carrier.source_format == "pdf"
    extra: tuple[str, ...] = ()
    if pdf and isinstance(each, RowCalculation) and isinstance(each.formula, RoundedProduct) and each.formula.cross_check:
        extra = each.formula.cross_check.operands
    specs = dict(layout.columns)
    columns = {name: specs[name] for name in (key, *each.columns, *extra)}
    required = each.columns[1:] if layout.written_key_only and isinstance(each, RowCalculation) else each.columns
    anchors = (key, *each.columns) if summary and pdf and each.key is None else (key,) if summary or not layout.written_key_only else ()

    table = carrier.required_table(
        sheet,
        columns,
        required,
        anchor_columns=anchors,
        inherit_merged=(key,),
        row_filter=RowFilter((key,), NonEmptyExpect()) if layout.written_key_only and not summary else None,
        empty_basis=f"没有“{key}”有内容的行" if layout.written_key_only else None,
    )
    scope = table.scope
    issues: list[PointOutcome] = []

    def header_defect(table: RequiredTable, roles: tuple[str, ...]) -> Violated | Undetermined:
        assert table.header_failure is not None
        return violated_scope(carrier, point_id=f"{sheet.title}/columns", requirement="表中须有" + "、".join(roles) + "列", observation=table.header_failure, rule_text=rule, scope=table.scope)

    def empty_rows(scope: ReadScope) -> Violated | Undetermined:
        return violated_scope(carrier, point_id=f"{sheet.title}/rows", requirement=f"{key}列须有数据行", observation=f"没有任何“{key}”有内容的行", rule_text=rule, scope=scope)

    if table.header_failure is not None:
        issues.append(header_defect(table, required))
    elif not table.rows and not (summary and layout.written_key_only):
        empty = _empty_line_scope(carrier, sheet, scope, key, columns[key]) if layout.written_key_only and scope.is_complete else None
        if not scope.is_complete or (layout.written_key_only and empty is None) or (pdf and not layout.written_key_only):
            issues.append(undetermined_unread(carrier, point_id=f"{sheet.title}/rows", scope_label=key, reason=f"无法核实原件的{key}列是否为空", sources=scope.searched_sources))
        else:
            scope = empty or scope
            if not isinstance(each, RowCalculation) or not layout.written_key_only:
                issues.append(empty_rows(scope))
    if issues and isinstance(issues[0], Violated) and prerequisite and prerequisite.table_columns:
        owner_id = prerequisite.table_clause_id if table.header_failure is not None else prerequisite.rows_clause_id
        if owner_id:
            roles = prerequisite.table_columns
            owner = carrier.required_table(
                sheet,
                {name: specs[name] for name in roles},
                roles,
                anchor_columns=() if layout.written_key_only else (key,),
                inherit_merged=(key,),
                row_filter=RowFilter((key,), NonEmptyExpect()) if layout.written_key_only else None,
                empty_basis=f"没有“{key}”有内容的行" if layout.written_key_only else None,
            )
            missing = set(required) - table.headers.keys()
            owner_missing = set(roles[1:]) - owner.headers.keys()
            if table.header_failure is not None and owner.header_failure is not None and missing and missing <= owner_missing:
                issues[0] = block_on_scope_outcome(issues[0], header_defect(owner, roles), owner_id)
            elif table.found and owner.found and not owner.rows and owner.scope.is_complete:
                owner_scope = _empty_line_scope(carrier, sheet, owner.scope, key, specs[key]) if layout.written_key_only else owner.scope if not pdf else None
                if owner_scope is not None:
                    issues[0] = block_on_scope_outcome(issues[0], empty_rows(owner_scope), owner_id)
    rows = tuple((f"{sheet.title}!R{row.row_index}", row) for row in table.rows)
    return _prove_selected_rows(carrier, rule, each, SelectedRows(rows, tuple(issues), scope, header))


@dataclass(frozen=True)
class PrintedForm:
    """Converted sheet names may repeat the first title on every page.
    Only the printed guide or another named section closes the business form.
    """

    headings: tuple[str, ...]
    instructions: tuple[str, ...]
    appendices: tuple[str, ...] = ()

    def business_pages(self, texts: Sequence[str]) -> set[int]:
        pages = set()
        business = True
        for page_no, text in enumerate(texts, 1):
            page = compact(text)
            if any(compact(heading) in page for heading in self.headings):
                business = not (self.instructions and all(compact(label) in page for label in self.instructions))
            elif any(compact(heading) in page for heading in self.appendices):
                business = False
            if business:
                pages.add(page_no)
        return pages


@dataclass(frozen=True)
class ReportLayout:
    doc_type: PpapDocumentType
    title: str
    anchors: tuple[str, ...]
    header_rows: int | None
    stops: tuple[str, ...]
    status_stops: tuple[str, ...]
    printed: PrintedForm | None = None
    aliases: tuple[tuple[str, str], ...] = ()
    exclude: tuple[str, ...] = ()
    fallback_all: bool = False
    adjacent: bool = False
    exact_title: bool = False
    empty_run: int | None = None
    below: bool = False
    header_stops: tuple[str, ...] = ()

    def names(self, role: str) -> tuple[str, ...]:
        return (role, *(alias for field, alias in self.aliases if field == role))


@dataclass(frozen=True)
class CellValues:
    scope: ReadScope
    cells: tuple[Read[str] | Unread, ...]


def prove_cell_search(carrier: CarrierWorkbook, rule: str, search: CellSearch, column: CellValues) -> ClauseProof:
    unread = []
    for cell in column.cells:
        if isinstance(cell, Unread):
            unread.append(cell)
        elif search.matches(cell.raw):
            witnesses = (cell.label_source, cell.source) if cell.label_source else (cell.source,)
            return ClauseProof(outcomes=(met_outcome(carrier, *witnesses, summary=search.requirement),))
    outcome: PointOutcome
    if unread:
        outcome = undetermined_unread(carrier, point_id=search.field, scope_label=search.field, reason=unread[0].reason, sources=tuple(x.source for x in unread if x.source))
    else:
        outcome = violated_scope(carrier, point_id=search.field, requirement=search.requirement, observation=f"未找到符合要求的{search.field}", rule_text=rule, scope=column.scope)
    return ClauseProof(outcomes=(outcome,))


def prove_report(carrier: CarrierWorkbook, rule: str, each: ReportCriterion, layout: ReportLayout, prerequisite: StructuralPrerequisite | None = None) -> ClauseProof:
    if carrier.issue:
        return issue_proof(carrier, rule_text=rule, requirement=layout.title)
    sheets, scope = carrier.select_sheets(
        include=(layout.title,), exclude=layout.exclude, content_anchors=layout.anchors, fallback_all=layout.fallback_all, exact_title=layout.exact_title, printed=layout.printed
    )
    if not sheets:
        missing_sheet = violated_scope(carrier, point_id="sheet", requirement=layout.title, observation="未找到所需工作表", rule_text=rule, scope=scope)
        if prerequisite and prerequisite.sheet_clause_id:
            missing_sheet = block_on_prerequisite(missing_sheet, dependency_clause_id=prerequisite.sheet_clause_id, dependency_point_id=prerequisite.sheet_point_id)
        return ClauseProof(outcomes=(missing_sheet,))
    if isinstance(each, ReportHeader):
        forms = []
        for sheet in sheets:
            specs = {
                name: FieldBindSpec(
                    layout.names(name),
                    directions=("below",),
                    max_offset=sheet.max_row or 1,
                    stop_labels=layout.status_stops,
                    stop_rows=layout.header_stops,
                    any_written=expected if isinstance(expected, NonEmptyExpect) else None,
                )
                if layout.below
                else FieldBindSpec(layout.names(name), directions=("right",), max_offset=8)
                for name, expected in each.fields.items()
            }
            forms.append(carrier.bind_fields(sheet, specs, max_rows=layout.header_rows or sheet.max_row or 1, max_cols=sheet.max_column or 1)[0])
        return prove_form(carrier, rule, each, {role: tuple(form[role] for form in forms) for role in each.fields})

    def read(sheet: Worksheet, roles: tuple[str, ...]) -> RequiredTable:
        key = each.column if isinstance(each, TriggeredColumn) else each.key if isinstance(each, RowFields) else None
        columns = {role: ColumnBindSpec(layout.names(role), exact=key is None) for role in roles}
        return carrier.required_table(
            sheet,
            columns,
            roles,
            anchor_columns=(key,) if key else (),
            inherit_merged=roles if not key and len(roles) > 1 else (),
            stop_tokens=layout.stops,
            stop_before_field=key,
            stop_after_empty=layout.empty_run,
            row_filter=RowFilter((key,) if key else roles, each.written),
            empty_basis=f"没有“{key}”不为空的行" if key else None,
            header_max_row=layout.header_rows or sheet.max_row or 1,
        )

    if isinstance(each, TriggeredColumn):
        return proof_all(*(_triggered_sheet(carrier, rule, each, layout, sheet, lambda selected: read(selected, (each.column,))) for sheet in sheets))

    def structure(sheet: Worksheet, table: RequiredTable, roles: tuple[str, ...], empty: str = "") -> Violated | Undetermined:
        return violated_scope(carrier, point_id=f"{sheet.title}/columns", requirement="须含" + "、".join(roles) + "列", observation=table.header_failure or empty, rule_text=rule, scope=table.scope)

    rows: list[tuple[str, DetailRow]] = []
    issues: list[PointOutcome] = []
    scopes: list[ReadScope] = []
    for sheet in sheets:
        detail = read(sheet, each.columns)
        scopes.append(detail.scope)
        if not detail.found or (not detail.rows and not isinstance(each, RowFields)):
            empty = "该列没有任何填写内容" if isinstance(each, WrittenColumn) else f"没有任何{each.columns[1]}数据行" if len(each.columns) > 1 else "没有任何数据行"
            outcome: PointOutcome = structure(sheet, detail, each.columns, empty)
            if isinstance(outcome, Violated) and not detail.found and prerequisite and prerequisite.table_clause_id and prerequisite.table_columns:
                missing = set(each.columns) - detail.headers.keys()
                owner = read(sheet, prerequisite.table_columns)
                if not owner.found and detail.missing and missing <= (set(prerequisite.table_columns) - owner.headers.keys()):
                    outcome = block_on_scope_outcome(outcome, structure(sheet, owner, prerequisite.table_columns), prerequisite.table_clause_id)
            issues.append(outcome)
        else:
            rows.extend((f"{sheet.title}!R{row.row_index}", row) for row in detail.rows)
    combined = ReadScope.combine(*scopes)
    if isinstance(each, WrittenColumn):
        issues.extend(_characters(carrier, rule, point, each.field, row.fields[each.field], each.predicate) for point, row in rows)
        return ClauseProof(outcomes=tuple(issues), scope=combined)
    return _prove_selected_rows(carrier, rule, each, SelectedRows(tuple(rows), tuple(issues), combined))


def _triggered_sheet(carrier: CarrierWorkbook, rule: str, when: TriggeredColumn, layout: ReportLayout, sheet: Worksheet, read: Callable[[Worksheet], RequiredTable]) -> ClauseProof:
    requirement = "、".join(when.statuses)
    specs = {role: FieldBindSpec((role, role.rstrip("？")), directions=("below",), max_offset=1 if layout.adjacent else sheet.max_row or 1, stop_labels=layout.status_stops) for role in when.statuses}
    statuses, _ = carrier.bind_fields(sheet, specs, max_rows=sheet.max_row or 1, max_cols=sheet.max_column or 1)
    outcomes: list[PointOutcome] = []
    values: list[Read[Any]] = []
    for role in when.statuses:
        fact = statuses[role]
        if isinstance(fact, MissingSlot):
            outcomes.append(violated_scope(carrier, point_id=f"{sheet.title}/{role}", requirement=f"须有{role}字段", observation=f"缺少{role}", rule_text=rule, scope=fact.searched))
        elif isinstance(fact, Unread):
            outcomes.append(undetermined_unread(carrier, point_id=f"{sheet.title}/{role}", scope_label=role, reason=fact.reason, sources=(fact.source,) if fact.source else ()))
        else:
            values.append(fact)
            if when.require_each and is_blank_token(fact.raw):
                outcomes.append(violated_scope(carrier, point_id=f"{sheet.title}/{role}", requirement=f"填写{role}", observation=f"{role}为空", rule_text=rule, sources=(fact.source,)))
    sites = tuple(fact.source for fact in values)
    if not outcomes and all(is_blank_token(fact.raw) for fact in values):
        outcomes.append(violated_scope(carrier, point_id=f"{sheet.title}/status", requirement=f"{requirement}至少填写一项", observation="所有状态均为空", rule_text=rule, sources=sites))
    triggers = tuple(fact.source for fact in values if not when.trigger.is_violated_by(str(fact.raw)))
    if not triggers:
        return ClauseProof(outcomes=tuple(outcomes) or (met_outcome(carrier, *sites, summary=f"未触发{when.column}要求"),))

    table = read(sheet)
    cells = [row.fields[when.column] for row in table.rows]
    witness = next((cell.source for cell in cells if isinstance(cell, Read) and not is_blank_token(cell.raw, blank_tokens=when.written.blank_tokens)), None)
    if witness:
        outcomes.append(met_outcome(carrier, *sites, witness, summary=f"已找到非空{when.column}"))
    elif unread := [cell for cell in cells if isinstance(cell, Unread)]:
        outcomes.append(
            undetermined_unread(carrier, point_id=f"{sheet.title}/{when.column}", scope_label=when.column, reason=unread[0].reason, sources=tuple(cell.source for cell in unread if cell.source))
        )
    else:
        outcomes.append(
            violated_scope(
                carrier,
                point_id=f"{sheet.title}/{when.column}",
                requirement=f"存在“{'、'.join(when.trigger.allowed)}”时须填写{when.column}",
                observation=table.header_failure or f"未找到非空{when.column}",
                rule_text=rule,
                sources=(*triggers, *table.scope.searched_sources),
                scope=table.scope,
            )
        )
    return ClauseProof(outcomes=tuple(outcomes))


@dataclass(frozen=True)
class CheckedOptions:
    selected: Mapping[str, EvidenceSource | tuple[EvidenceSource, ...]]
    area: EvidenceSource

    def sources(self) -> tuple[EvidenceSource, ...]:
        return tuple(source for value in self.selected.values() for source in (value if isinstance(value, tuple) else (value,)))


@dataclass(frozen=True)
class PictureArea:
    label: EvidenceSource
    picture: EvidenceSource | None
    unread: str | None = None


@dataclass(frozen=True)
class SignatureBox:
    area: PictureArea
    text: Read[Any] | Unread | None


@dataclass(frozen=True)
class HistoryColumn:
    target: RawFact[Any]
    entries: tuple[RawFact[Any], ...]
    scope: ReadScope


FormReading = RawFact[Any] | CheckedOptions | PictureArea | SignatureBox | HistoryColumn
FormValue = FormReading | tuple[FormReading, ...]


def _form_value(
    carrier: CarrierWorkbook,
    rule: str,
    point: str,
    role: str,
    fact: FormReading,
    expected: NonEmptyExpect | InSetExpect | DelimitedPair | WrittenValue | SingleOption | TextPattern | PictureColumn | Signature | HistoryDate,
    *,
    question_allowed: bool = True,
) -> ClauseProof:
    outcome: PointOutcome
    if isinstance(fact, HistoryColumn) and isinstance(expected, HistoryDate):
        first = expected.endpoint == "first"
        ordered = iter(fact.entries) if first else reversed(fact.entries)
        values = (carrier.translate_fact(item) for item in ordered)
        authority = next((f for f in values if not isinstance(f, Read) or not is_blank_token(f.raw, blank_tokens=expected.blank_tokens)), MissingSlot(fact.scope))
        return check_calendar_day(carrier, fact.target, authority, point_id=point, field=role, authority_role="变更履历中第一行修订日期" if first else "变更履历中最后一行修订日期", rule_text=rule)
    if isinstance(fact, SignatureBox) and isinstance(expected, Signature):
        area, text = fact.area, fact.text
        sources = (area.label, *((text.source,) if text and text.source else ()))
        requirement = f"{role}须有签名文字或签名图片" if expected.picture_alone else f"{role}右侧须有文字，仅有模板提示时还须有签名图片"
        written = compact(text.raw) if isinstance(text, Read) and not is_blank_token(text.raw) else ""
        if written and not expected.is_prompt(written):
            outcome = met_outcome(carrier, *sources, point_id=point)
        elif area.picture and (expected.picture_alone or written):
            outcome = met_outcome(carrier, area.label, area.picture, *((text.source,) if isinstance(text, Read) and written else ()), point_id=point)
        elif isinstance(text, Unread) or area.unread and (expected.picture_alone or written):
            reason = (text.reason if isinstance(text, Unread) else area.unread) or "签名区域尚未读清"
            outcome = undetermined_unread(carrier, point_id=point, scope_label=role, reason=reason, sources=sources)
            if isinstance(outcome.gap, UnreadGap) and (site := carrier.try_translate_source(area.label)) is not None:
                return boolean_visual_proof(
                    point_id=point,
                    scope_label=role,
                    reason=reason,
                    requirement=requirement,
                    absent_observation=f"{role}字段未填写有效签名",
                    rule_quote=rule,
                    sources=outcome.gap.sources,
                    question_source=site,
                )
        else:
            observation = f"{role}字段只有签名提示文字，未找到签名图片" if written else f"{role}字段未填写有效签名"
            outcome = violated_scope(carrier, point_id=point, requirement=requirement, observation=observation, rule_text=rule, sources=sources)
    elif isinstance(fact, PictureArea) and isinstance(expected, PictureColumn):
        requirement = f"{role}列下须至少有一张图片"
        absent = f"{role}列下未找到图片"
        if fact.picture:
            outcome = met_outcome(carrier, fact.label, fact.picture, point_id=point)
        elif fact.unread:
            outcome = undetermined_unread(carrier, point_id=point, scope_label=role, reason=fact.unread, sources=(fact.label,))
            if question_allowed and isinstance(outcome.gap, UnreadGap) and (site := carrier.try_translate_source(fact.label)) is not None:
                return boolean_visual_proof(
                    point_id=point, scope_label=role, reason=fact.unread, requirement=requirement, absent_observation=absent, rule_quote=rule, sources=outcome.gap.sources, question_source=site
                )
        else:
            outcome = violated_scope(carrier, point_id=point, requirement=requirement, observation=absent, rule_text=rule, sources=(fact.label,))
    elif isinstance(fact, MissingSlot):
        outcome = violated_scope(carrier, point_id=point, requirement=f"填写{role}", observation=f"{role}缺失或为空", rule_text=rule, scope=fact.searched)
    elif isinstance(fact, (PictureArea, SignatureBox, HistoryColumn)) or isinstance(expected, (PictureColumn, Signature, HistoryDate)):
        raise ClauseReadError("读取结果与表单字段声明不匹配。", None)
    elif isinstance(fact, CheckedOptions):
        if not isinstance(expected, SingleOption):
            raise ClauseReadError("字段需要原文，收到了勾选结果。", None)
        if len(fact.selected) == 1 and next(iter(fact.selected)) in expected.allowed:
            outcome = met_outcome(carrier, *fact.sources(), point_id=point)
        else:
            selected = "、".join(fact.selected) or "无"
            outcome = violated_scope(
                carrier,
                point_id=point,
                requirement=f"{role}须且仅须勾选一项（{'、'.join(expected.allowed)}）",
                observation=f"勾选的选项为“{selected}”",
                rule_text=rule,
                sources=(*fact.sources(), fact.area),
            )
    elif isinstance(expected, (NonEmptyExpect, InSetExpect)):
        if carrier.source_format == "pdf":
            fact = carrier.form_field(fact, expected)
        return check_scalar(fact, expected, point_id=point, field=role, rule_quote=rule)
    elif isinstance(fact, Unread):
        outcome = undetermined_unread(carrier, point_id=point, scope_label=role, reason=fact.reason, sources=(fact.source,) if fact.source else ())
    elif isinstance(expected, SingleOption):
        raise ClauseReadError("勾选项需要选项和位置。", None)
    elif is_blank_token(fact.raw) and (not isinstance(expected, WrittenValue) or not fact.source.excerpt.strip()):
        return check_scalar(carrier.translate_fact(fact), NonEmptyExpect(), point_id=point, field=role, rule_quote=rule)
    elif isinstance(expected, WrittenValue):
        if expected.accepts(fact.raw):
            outcome = met_outcome(carrier, fact.source, point_id=point)
        else:
            reason = "只有字段名、占位符或引用说明" if expected.references else "只有字段名或占位符"
            outcome = violated_scope(carrier, point_id=point, requirement=f"填写{role}", observation=f"{role}{reason}", rule_text=rule, sources=(fact.source,))
    elif expected.accepts(str(fact.raw)):
        outcome = met_outcome(carrier, fact.source, point_id=point)
    else:
        requirement = expected.requirement if isinstance(expected, TextPattern) else f"{role}须为“{expected.left}{expected.separator}{expected.right}”格式"
        outcome = violated_scope(carrier, point_id=point, requirement=requirement, observation=f"{role}格式错误", rule_text=rule, sources=(fact.source,))
    return ClauseProof(outcomes=(outcome,))


def prove_form(carrier: CarrierWorkbook, rule: str, form: FormFields | ReportHeader, facts: Mapping[str, FormValue]) -> ClauseProof:
    if facts.keys() != form.fields.keys():
        raise ClauseReadError("读取的字段与条款声明不一致。未找到的字段须给出查找范围。", None)
    proofs: list[ClauseProof] = []
    for role, expected in form.fields.items():
        value = facts[role]
        occurrences = value if isinstance(value, tuple) else (value,)
        if not occurrences:
            raise ClauseReadError("字段没有读数或搜索范围。", None)
        question_allowed = True
        if isinstance(expected, PictureColumn) and expected.sheets == "any":
            areas = [item for item in occurrences if isinstance(item, PictureArea)]
            question_allowed = len({(item.label.file_version_id, item.label.locator) for item in areas if item.unread}) <= 1
            found = next((item for item in areas if item.picture), None) or next((item for item in areas if item.unread), None)
            if found:
                occurrences = (found,)
        for index, fact in enumerate(occurrences, 1):
            point = role if len(occurrences) == 1 else f"{role}:{index}"
            proofs.append(_form_value(carrier, rule, point, role, fact, expected, question_allowed=question_allowed))

    def coverage(outcomes: tuple[PointOutcome, ...]) -> ReadScope:
        gaps = tuple(item.gap for item in outcomes if isinstance(item, Undetermined) and isinstance(item.gap, UnreadGap))
        return ReadScope(total=len(outcomes), checked=len(outcomes) - len(gaps), unread=gaps)

    if any(proof.fact_questions for proof in proofs):
        return proof_all(*(proof.model_copy(update={"scope": coverage(proof.outcomes)}) for proof in proofs))
    outcomes = tuple(item for proof in proofs for item in proof.outcomes)
    checks = tuple(check for proof in proofs for check in proof.target_checks)
    return ClauseProof(outcomes=outcomes, target_checks=checks, scope=coverage(outcomes))


def _missing_table(carrier: CarrierWorkbook, rule: str, role: str, scope: ReadScope) -> Violated | Undetermined:
    if carrier.source_format == "pdf":
        return undetermined_unread(carrier, point_id=role, scope_label=role, reason=f"未能从原件确认{role}", sources=scope.searched_sources)
    return violated_scope(carrier, point_id=role, requirement=f"应提供{role}", observation=f"未找到{role}", rule_text=rule, scope=scope)


def _label_values(carrier: CarrierWorkbook, rule: str, role: str, layout: LabelLayout) -> SelectedFields:
    from audit.checker_lib.excel import read_cell
    from audit.checker_lib.msa import UnreadOwner, task_status

    sheets, scope = carrier.select_sheets(include=layout.summary_titles, exact_title=True) if layout.summary_titles else ((), None)
    summary = bool(sheets)
    if not sheets:
        sheets, scope = carrier.select_sheets(include=layout.titles, exclude=layout.exclude)
    assert scope is not None
    aliases = dict(layout.aliases)[role]
    if layout.summary_titles and not summary:
        aliases = aliases[:1]
    labels = {compact(alias) for alias in aliases}
    entries: list[tuple[str, RawFact[Any]]] = []
    gaps: list[PointOutcome] = []
    for sheet in sheets:
        for row in sheet.iter_rows():
            for cell in row:
                if not cell.value or compact(cell.value) not in labels:
                    continue
                label = read_cell(carrier, sheet, cell.row, cell.column)
                fact: RawFact[Any]
                if isinstance(label, Unread):
                    fact = UnreadOwner(label.reason, label.source)
                elif layout.summary_titles:
                    fact = task_status(carrier, sheet, (cell.row, cell.column), summary=summary)
                elif cell.column == 1:
                    fact = MissingSlot(ReadScope(total=1, checked=1, searched_sources=(label.source,)))
                else:
                    fact = read_cell(carrier, sheet, cell.row, cell.column - 1, inherit_merge=True)
                if isinstance(label, Read) and isinstance(fact, Read):
                    fact = Read(fact.raw, fact.source, label.source)
                point = f"{sheet.title}!{cell.coordinate}/{role}"
                if isinstance(fact, UnreadOwner):
                    gaps.append(undetermined_unread(carrier, point_id=point, scope_label=role, reason=fact.reason, sources=(fact.source,) if fact.source else ()))
                else:
                    entries.append((point, fact))
                if layout.occurrence == "first":
                    return SelectedFields(tuple(entries), tuple(gaps))
    if not entries and not gaps:
        return SelectedFields((), (_missing_table(carrier, rule, role, scope),))
    return SelectedFields(tuple(entries), tuple(gaps))


def prove_grid(carrier: CarrierWorkbook, rule: str, grid: FilledGrid, layout: GridLayout) -> ClauseProof:
    from audit.checker_lib.excel import read_cell

    if carrier.issue:
        return issue_proof(carrier, rule_text=rule, requirement=grid.role)
    sheets, scope = carrier.select_sheets(include=layout.titles, exclude=layout.exclude)
    if not sheets:
        return ClauseProof(outcomes=(_missing_table(carrier, rule, grid.role, scope),))
    alternatives = []
    for sheet in sheets:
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
        return proof
    return ClauseProof(outcomes=tuple(item for branch in alternatives for item in branch.outcomes))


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


@dataclass(frozen=True)
class ColumnLayout:
    doc_type: PpapDocumentType
    title: str
    columns: tuple[str, ...]
    aliases: tuple[tuple[str, str], ...] = ()
    exclude: tuple[str, ...] = ()
    header_limit: int | None = None


def prove_column(carrier: CarrierWorkbook, rule: str, each: KeyedColumn, layout: ColumnLayout) -> ClauseProof:
    if carrier.issue:
        return issue_proof(carrier, rule_text=rule, requirement=f"原件应包含可读的{each.field}")
    names = {compact(role): role for role in layout.columns}
    names.update((compact(alias), role) for alias, role in layout.aliases)
    sheets, scope = carrier.select_sheets(include=(layout.title,), exclude=layout.exclude, fallback_all=True)
    candidates = []
    searched = []
    for sheet in sheets:
        grid = WorksheetFacts(sheet, carrier.file_version_id, carrier.uncomputed)
        height, width = min(grid.max_row, layout.header_limit or grid.max_row), min(grid.max_col, layout.header_limit or grid.max_col)
        searched.append(grid.region(1, 1, height, width))
        headings: dict[int, dict[str, set[int]]] = {}
        for cells in sheet.iter_rows(max_row=height, max_col=width):
            for cell in cells:
                if cell.value is None or (role := names.get(compact(cell.value))) is None:
                    continue
                merged = grid.merges.get((cell.row, cell.column))
                for line in range(cell.row, (merged.max_row if merged else cell.row) + 1):
                    headings.setdefault(line, {}).setdefault(role, set()).add(cell.column)
        if headings or compact(layout.title) in compact(sheet.title):
            candidates.append((grid, headings))
    if len(candidates) != 1:
        problem = violated_scope(
            carrier, point_id=layout.title, requirement=f"应有唯一的{layout.title}", observation=f"找到{len(candidates)}张匹配的工作表", rule_text=rule, sources=searched or scope.searched_sources
        )
        return ClauseProof(outcomes=(problem,))
    grid, headings = candidates[0]
    headers = [line for line, cols in sorted(headings.items()) if each.key in cols and len(cols) > 1]
    if not headers:
        headers = [min(headings, default=1)]
    outcomes: list[PointOutcome] = []
    checks: list[TargetCheckpoint] = []
    skipped = {compact(token) for token in each.skip_keys}
    seen: set[str] = set()
    for index, header in enumerate(headers):
        columns = headings.get(header, {})
        missing = [role for role in (each.key, each.field) if role not in columns]
        if missing:
            outcomes.append(
                violated_scope(
                    carrier,
                    point_id=f"R{header}/表头",
                    requirement=f"应包含{each.key}和{each.field}列",
                    observation="表头缺少" + "、".join(missing) + "列",
                    rule_text=rule,
                    sources=(grid.region(1, 1, min(grid.max_row, layout.header_limit or grid.max_row), grid.max_col),),
                )
            )
            continue
        if any(len(columns[role]) != 1 for role in (each.key, each.field)):
            outcomes.append(
                undetermined_unread(carrier, point_id=f"R{header}/表头", scope_label=each.field, reason="同一表头中存在多个匹配列", sources=(grid.region(header, 1, header, grid.max_col),))
            )
            continue
        (key_col,), (value_col,) = columns[each.key], columns[each.field]
        # The headings identify columns even when a data cell is unread. They do not supply a measurement unit.
        if any(not isinstance(carrier.translate_fact(grid.read(header, col)), Read) for col in (key_col, value_col)):
            outcomes.append(undetermined_unread(carrier, point_id=f"R{header}/表头", scope_label=each.field, reason="未能在原件中核实列标题", sources=(grid.region(header, 1, header, grid.max_col),)))
            continue
        end = headers[index + 1] if index + 1 < len(headers) else grid.max_row + 1
        first = header + 1
        for col in (key_col, value_col):
            if merged := grid.merges.get((header, col)):
                first = max(first, merged.max_row + 1)
        terminated = False
        for row in range(first, end):
            if not grid.is_filled(row, key_col):
                if each.end == "first_blank":
                    terminated = True
                    break
                continue
            key = carrier.translate_fact(grid.read(row, key_col))
            if isinstance(key, Unread):
                outcomes.append(undetermined_unread(carrier, point_id=f"{grid.sheet.title}!R{row}/{each.key}", scope_label=each.key, reason=key.reason, sources=(key.source,) if key.source else ()))
                continue
            raw = grid.text(row, key_col)
            if compact(raw) in skipped:
                continue
            point = unique_point_id(seen, f"{str(raw).strip()} {each.field}")
            value = grid.read(row, value_col)
            expected = ExcelCell(sheet=grid.sheet.title, cell=ref(*grid.anchor(row, value_col)))
            if value.source is None or value.source.file_version_id != carrier.file_version_id or value.source.locator != expected:
                raise ClauseReadError("读取到的字段位置与本行的原件位置不一致。", None)
            proof = check_scalar(carrier.translate_fact(value), each.predicate, point_id=point, field=each.field, rule_quote=rule)
            outcomes.extend(proof.outcomes)
            checks.extend(proof.target_checks)
        if terminated:
            break
    if not outcomes:
        outcomes.append(
            violated_scope(
                carrier,
                point_id=each.key,
                requirement=f"数据区应有有效的{each.key}",
                observation=f"未识别到有效的{each.key}数据行",
                rule_text=rule,
                sources=(grid.region(1, 1, grid.max_row, grid.max_col),),
            )
        )
    return ClauseProof(outcomes=tuple(outcomes), target_checks=tuple(checks))


def prove_each(carrier: CarrierWorkbook, rule: str, each: EachCriterion, values: tuple[SelectedFields, ...]) -> ClauseProof:
    if carrier.issue:
        return issue_proof(carrier, rule_text=rule, requirement="原件应包含可读的" + "、".join(each.fields))
    outcomes: list[PointOutcome] = []
    checks: list[TargetCheckpoint] = []
    scopes = []
    for subject, role, selected in zip(each.subjects, each.fields, values, strict=True):
        scopes.append(selected.scope)
        if not selected.entries:
            if not any(isinstance(item, (Violated, Undetermined)) for item in selected.layout):
                raise ClauseReadError("未取得应查字段或范围证据。", None)
        elif isinstance(each.predicate, (DelimitedPair, WrittenValue)):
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
    scans: Manifest = field(default_factory=Manifest)
    unread_pages: tuple[int, ...] = ()
    _formula_book: Workbook | None = field(default=None, init=False, repr=False)
    _owned_books: list[Workbook] = field(default_factory=list, init=False, repr=False)
    _text_windows: dict[ExcelRange, TextWindow] = field(default_factory=dict, init=False, repr=False)

    @property
    def file_version_id(self) -> str:
        return self.doc.file_version_id

    def scan_table(self, sheet: Worksheet) -> TranscribedPage | None:
        """Only a one-to-one page and worksheet can share physical row and column numbers."""
        if not self.scans.transcribed:
            return None
        pages = self._pdf_scope(ExcelSheet(sheet=sheet.title))
        if len(pages) != 1 or not isinstance(pages[0].locator, PdfPage):
            return None
        page = self.scans.page(pages[0].locator.page)
        if page and len(page.pair.grids) == 1:
            grid = page.pair.grids[0]
            if (len(grid.ys) - 1, len(grid.xs) - 1) == (sheet.max_row, sheet.max_column):
                return page
        return None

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
        if self.scans.page(where[0]):
            # The converted cell belongs to a reconstructed page. Only the original page number survives.
            import fitz

            run = active_clause.get()
            if run is None or self.file_version_id not in run.scans:
                return None
            # Re-read the agreed words, not the derived spreadsheet's interpretation of a date or number.
            with fitz.open(run.scans[self.file_version_id][0]) as pdf:
                excerpt = printed_text(pdf[where[0] - 1], fitz.Rect(where[1])).strip()
            if UNREADABLE in excerpt or len(excerpt) > 500:
                return None
            return EvidenceSource(file_version_id=self.file_version_id, kind="visual", locator=PdfPage(page=where[0]), excerpt=excerpt)
        native = self._native_pdf_cells.get(where)
        if native is not None and native[1].strip():
            locator: PdfCell | PdfPage
            locator, original = native
        else:
            import fitz

            page_number, bounds = where
            page = self.doc.printed_page(page_number)
            if page is None or not valid_pdf_bbox(list(bounds), page.rect.width, page.rect.height):
                return None
            box = fitz.Rect(bounds)
            covered: list[fitz.Rect] = []
            original = page.text(box, obscured=covered).strip()
            if covered:
                return None
            if native is not None and original:
                # A clip can contain only the tail of a word printed in another cell.
                # Keep a blank only when every intersecting word belongs to its own original cell.
                words = [(fitz.Rect(w[:4]), w[4]) for w in page.words if box.intersects(fitz.Rect(w[:4]))]
                outside = [(rect, text) for rect, text in words if not box.contains((rect.tl + rect.br) / 2)]
                if outside:
                    if len(outside) != len(words):
                        return None
                    wb_value = self.workbook[loc.sheet][loc.cell].value
                    wb_text = "" if wb_value is None else str(wb_value).strip()
                    for rect, text in outside:
                        center = (rect.tl + rect.br) / 2
                        if not any(
                            number == page_number
                            and value
                            and fitz.Rect(area).contains(center)
                            and not (wb_text and rect.x0 < area[0] - 3.5 and rect.x1 > area[2] + 3.5)
                            and text in "".join(value.split())
                            for (number, area), (_, value) in self._native_pdf_cells.items()
                        ):
                            # A word can span several tightly spaced fields. Only presence may use a
                            # directly matching clip without a complete scalar or an adjacent owner.
                            if not presence_only or original != wb_text:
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

    def form_field(self, fact: RawFact[Any], criterion: NonEmptyExpect | InSetExpect) -> RawFact[Any]:
        # A clipped word can prove presence without proving the exact scalar shown.
        if self.source_format != "pdf" or not isinstance(fact, Read) or not isinstance(criterion, NonEmptyExpect) or not isinstance(fact.source.locator, ExcelCell) or fact.inline_label:
            return self.translate_fact(fact)
        printed = self.printed_cell(fact.source.locator, presence_only=True)
        if printed is None:
            return Unread("无法在原件核实该字段的填写内容", self.translate_source(fact.source, unread=True))
        label = self.try_translate_source(fact.label_source) if fact.label_source else None
        if fact.label_source and label is None:
            return Unread("未能在原件中定位字段标签", printed)
        return Read(printed.excerpt, printed, label)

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
        return tuple(EvidenceSource(file_version_id=self.file_version_id, kind="visual" if self.scans.page(number) else "structure", locator=PdfPage(page=number)) for number in sorted(pages))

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
        # Converting a search range to a page number must not turn a disputed cell into a proven absence.
        if self.scans.transcribed and not unread and self.workbook is not None:
            for source in scope.searched_sources:
                loc = source.locator
                if source.file_version_id != self.file_version_id or not isinstance(loc, (ExcelSheet, ExcelRange)) or loc.sheet not in self.workbook.sheetnames:
                    continue
                sheet = self.workbook[loc.sheet]
                cells = sheet[loc.start : loc.end] if isinstance(loc, ExcelRange) else sheet.rows
                if any(UNREADABLE in str(cell.value) for row in cells for cell in row):
                    unread = (IncompleteTable(point_id="scan-scope", scope_label="扫描表格", reason="搜索范围内有未读清的扫描格，不能确认缺项。", sources=self._pdf_scope(loc)),)
                    break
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
        exact_title: bool = False,
        exclude: Sequence[str] = (),
        content_anchors: Sequence[str] = (),
        fallback_all: bool = False,
        max_anchor_rows: int = 30,
        max_anchor_cols: int = 20,
        empty_basis: str | None = None,
        printed: PrintedForm | None = None,
    ) -> tuple[tuple[Worksheet, ...], ReadScope]:
        assert self.workbook is not None
        sheets, scope = select_sheets(
            self.workbook,
            file_version_id=self.file_version_id,
            include=include,
            exact_title=exact_title,
            exclude=exclude,
            content_anchors=content_anchors,
            fallback_all=fallback_all,
            max_anchor_rows=max_anchor_rows,
            max_anchor_cols=max_anchor_cols,
            empty_basis=empty_basis,
        )
        if printed and self.source_format == "pdf" and sheets:
            pages = printed.business_pages(self.page_texts())

            def in_scope(sheet: Worksheet) -> bool:
                locations = self._pdf_scope(ExcelSheet(sheet=sheet.title))
                return not locations or any(isinstance(item.locator, PdfPage) and item.locator.page in pages for item in locations)

            sheets = tuple(sheet for sheet in sheets if in_scope(sheet))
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
        row_filter: RowFilter | None = None,
        skip_merged_heading: bool = False,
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
            skip_merged_heading=skip_merged_heading,
            resolve_key=self.translate_fact,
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
        row_filter: RowFilter | None = None,
        stop_tokens: Collection[str] = (),
        stop_before_field: str | None = None,
        stop_after_empty: int | None = None,
        empty_basis: str | None = None,
    ) -> RequiredTable:
        """Bind one of the permitted header layouts. A missing column needs a readable original search in every candidate layout."""
        searched: list[EvidenceSource] = []
        unknown: RequiredTable | None = None
        best: RequiredTable | None = None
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
                return RequiredTable(rows, scope, headers=headers)
            reason = gap.reason
            if isinstance(gap, MissingTableHeader):
                # Without any bound label the table itself could be in a picture.
                allowed = (TextWindow.NATIVE, TextWindow.MIXED) if headers else (TextWindow.NATIVE,)
                if all(self.text_window(s) in allowed for s in gap.sources):
                    searched.extend(gap.sources)
                    if best is None or len(headers) > len(best.headers):
                        best = RequiredTable((), scope, reason, headers, gap.missing)
                    continue
                reason += "；查找范围未能完整定位到原件，无法确认原件缺列"
                scope = scope.model_copy(update={"unread": (gap.model_copy(update={"reason": reason}),)})
            if unknown is None:
                unknown = RequiredTable((), scope, reason, headers)
        if unknown is not None:
            return unknown
        assert best is not None
        sources = tuple(dict.fromkeys(searched))
        return replace(best, scope=ReadScope(total=len(sources), checked=len(sources), searched_sources=sources))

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

    runtime = get_runtime()
    convert = runtime.convert_pdf_to_excel if runtime is not None else conversion_pipeline.convert_pdf_to_excel_auto
    return convert(FileRef(location=str(path)), enable_cache=True, doc_type=doc_type)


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
            from audit.tools.read import FormInputError, native_workbook

            try:
                with native_workbook(str(doc.path)) as wb:
                    carrier = CarrierWorkbook(doc=doc, workbook=wb, source_format=suffix)
                    yield carrier
            except FormInputError as exc:
                raise UnreadableOriginal("原件读取失败，尚未取得业务结论。", None) from exc
            return

        if suffix == "pdf":
            run = active_clause.get()
            # Table searches bind the page transcript separately from their optical field receipts.
            target = bool(run and run.target == doc.file_version_id)
            search = run.table_search if run else None
            if not target and isinstance(search, ManualComparison):
                search = None  # The related page is read through its own located optical fields.
            bind = bool(search or (run and run.collect_images))
            readable, scans = readable_pdf(doc.path, version=doc.file_version_id, bind_tables=True) if bind else (str(doc.path), Manifest())
            # A single verified selection suffices. Absence still requires every page.
            existential = isinstance(search, StageSelection)
            complete = bind and not existential and (target or search is not None)
            unread_pages = tuple(unread_scan_pages(readable, scans)) if existential else ()
            cache_key = ("carrier_pdf_conversion", str(doc_type), readable, complete)
            receipt_key = ("carrier_pdf_conversion_receipt", str(doc_type), readable, complete)
            cached_bytes = doc.read_cache.get(cache_key)
            cached_receipt = doc.read_cache.get(receipt_key)
            if cached_bytes is not None and cached_receipt is not None:
                cached_artifact = ConversionArtifact.model_validate_json(cached_receipt)
                stream = io.BytesIO(cached_bytes)
                wb = ExcelLoader.load_workbook(stream)
                setattr(wb, "_ppap_source_bytes", cached_bytes)
                carrier = CarrierWorkbook(doc=doc, workbook=wb, source_format="pdf", scans=scans, unread_pages=unread_pages, conversion_artifact=cached_artifact)
                carrier._owned_books.append(wb)
                yield carrier
                return

            if complete and (unread := unread_scan_pages(readable, scans)):
                reason = f"第{page_span(unread)}页扫描内容未读清，请核实原页。"
                carrier = CarrierWorkbook(doc=doc, workbook=None, source_format="pdf", scans=scans, unread_pages=tuple(unread), issue=CarrierOpenIssue(kind="unable", reason=reason))
                yield carrier
                return
            try:
                artifact = _convert_pdf_file(Path(readable), doc_type=doc_type)
            except Exception as exc:
                raise UnreadableOriginal("PDF 转换失败，尚未取得业务结论。", None) from exc
            if not artifact.success or not artifact.xlsx_path:
                code = str((artifact.diagnostics or {}).get("error_code") or "")
                artifact.close()
                if code in _UNCONFIRMED_PDF_CODES:
                    carrier = CarrierWorkbook(
                        doc=doc,
                        workbook=None,
                        source_format="pdf",
                        issue=CarrierOpenIssue(kind="unable", reason="当前原件未取得可确认的表格证据，需核对原件。"),
                        conversion_artifact=artifact,
                    )
                    yield carrier
                    return
                raise UnreadableOriginal("PDF to Excel conversion failed, cannot run deterministic rule checker.", None)
            try:
                xlsx_bytes = Path(artifact.xlsx_path).read_bytes()
                wb = load_excel_workbook(artifact.xlsx_path)
            except Exception as exc:
                raise UnreadableOriginal("转换后的工作簿无法读取，尚未取得业务结论。", None) from exc
            finally:
                artifact.close()
            sanitized_artifact = artifact.model_copy(update={"xlsx_path": None, "temp_files": []})
            doc.read_cache[cache_key] = xlsx_bytes
            doc.read_cache[receipt_key] = sanitized_artifact.model_dump_json().encode()
            carrier = CarrierWorkbook(doc=doc, workbook=wb, source_format="pdf", scans=scans, unread_pages=unread_pages, conversion_artifact=sanitized_artifact)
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
        return Undetermined(gap=UnreadGap(point_id=f"reference-{name}", merge_scope="file", scope_label=name, reason=reason, sources=sources))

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
            if rel_carrier.issue and rel_carrier.unread_pages:
                yield (), pending((item,), rel_carrier.issue.reason)
                return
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


def issue_proof(carrier: CarrierWorkbook, *, rule_text: str, requirement: str = "", preferred_quotes: Sequence[str] = ()) -> ClauseProof:
    """Convert a CarrierOpenIssue (PDF unconfirmed table or DOCX missing/ambiguous table) into a ClauseProof."""
    del requirement
    assert carrier.issue is not None
    src = carrier.file_scope()
    if carrier.issue.kind == "unable":
        gap = UnreadGap(point_id="table-unconfirmed", merge_scope="file", scope_label="原件表格结构", reason=carrier.issue.reason, sources=(src,))
        return ClauseProof(outcomes=(Undetermined(gap=gap),))
    scope = ReadScope(total=1, checked=1, unread=(), searched_sources=(src,))
    defect = ScopeDefect(
        point_id="docx-table-structure",
        merge_scope="file",
        requirement="原件包含可识别的数据表",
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
    target = carrier.translate_fact(target)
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
    written_only: bool = False,
) -> Violated | Undetermined:
    if scope is not None:
        scope = carrier.translate_scope(scope)
    translated = carrier.located_sources(sources) if sources else scope.searched_sources if scope else ()
    if not translated:
        return undetermined_unread(carrier, point_id=point_id, merge_scope=merge_scope, scope_label=requirement, reason="缺少该检查点的完整原件依据。")
    if scope is not None and not scope.is_complete:
        unread_sources = tuple(source for gap in scope.unread for source in gap.sources)
        reason = "；".join(dict.fromkeys(gap.reason for gap in scope.unread)) or f"仅核查 {scope.checked}/{scope.total} 项"
        return undetermined_unread(carrier, point_id=point_id, merge_scope=merge_scope, scope_label=requirement, reason=reason, sources=unread_sources or translated)
    unread = tuple(s for s in translated if s.file_version_id == carrier.file_version_id and isinstance(s.locator, ExcelRange) and not carrier.text_window(s).supports(written_only=written_only))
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


def block_on_prerequisite(
    outcome: Violated | Undetermined,
    *,
    dependency_clause_id: str,
    dependency_point_id: str | None = None,
    point_id: str | None = None,
    prerequisite_sources: Sequence[EvidenceSource] | None = None,
) -> Violated | Undetermined:
    if not isinstance(outcome, Violated) or not isinstance(outcome.defect, ScopeDefect):
        return outcome
    defect = outcome.defect
    if prerequisite_sources is not None and not any((source.file_version_id, source.locator) == (owner.file_version_id, owner.locator) for source in defect.sources for owner in prerequisite_sources):
        return outcome
    return Undetermined(
        gap=BlockedGap(
            point_id=point_id or defect.point_id,
            merge_scope=defect.merge_scope,
            dependency_clause_id=dependency_clause_id,
            dependency_point_id=dependency_point_id or defect.point_id,
            sources=defect.sources,
        )
    )


def block_on_scope_outcome(outcome: PointOutcome, owner: PointOutcome, clause_id: str) -> PointOutcome:
    if isinstance(outcome, Violated) and isinstance(owner, Violated) and isinstance(owner.defect, ScopeDefect):
        return block_on_prerequisite(outcome, dependency_clause_id=clause_id, dependency_point_id=owner.defect.point_id, prerequisite_sources=owner.defect.sources)
    return outcome


def block_matching_scope(outcomes: list[PointOutcome], owners: Sequence[PointOutcome], clause_id: str) -> None:
    by_point = {item.defect.point_id: item for item in owners if isinstance(item, Violated) and isinstance(item.defect, ScopeDefect)}
    for index, outcome in enumerate(outcomes):
        if isinstance(outcome, Violated) and isinstance(outcome.defect, ScopeDefect) and (owner := by_point.get(outcome.defect.point_id)):
            outcomes[index] = block_on_scope_outcome(outcome, owner, clause_id)


def undetermined_unread(
    carrier: CarrierWorkbook,
    *,
    point_id: str,
    scope_label: str,
    reason: str,
    sources: Sequence[EvidenceSource] = (),
    merge_scope: MergeScope = "clause",
    structural: bool = False,
    failure: ReadFailure | None = None,
) -> Undetermined:
    translated = tuple(dict.fromkeys(carrier.translate_source(s, unread=True) for s in sources))
    return Undetermined(
        gap=UnreadGap(
            point_id=point_id,
            merge_scope=merge_scope,
            scope_label=scope_label,
            reason=reason,
            sources=translated,
            structural=structural,
            failure=failure,
        )
    )


def met_outcome(
    carrier: CarrierWorkbook, *witnesses: EvidenceSource, point_id: str | None = None, summary: str = "", scope: ReadScope | None = None, points: set[str] | None = None
) -> Met | Undetermined:
    if not witnesses and scope and scope.is_complete and scope.empty_basis:
        witnesses = scope.searched_sources
    translated = carrier.located_sources(witnesses)
    if not translated:
        point = point_id or (unique_point_id(points, "unverified") if points is not None else "unverified")
        return undetermined_unread(carrier, point_id=point, scope_label="原件事实", reason="缺少该检查点的完整原件依据。", sources=witnesses)
    return Met(point_id=point_id, witnesses=translated, summary=summary)


def finish_carrier(
    carrier: CarrierWorkbook,
    outcomes: Sequence[PointOutcome] | ClauseProof,
    *,
    scope: ReadScope | None = None,
    notes: Sequence[str] = (),
    target_checks: Sequence[TargetCheckpoint] = (),
    relation_checks: Sequence[RelationCheckpoint] = (),
    extra_diagnostics: Sequence[EvidenceDiagnostic] = (),
) -> ClauseProof | PreparedProof:
    clean_notes = tuple(n.strip() for n in (outcomes.notes if isinstance(outcomes, ClauseProof) else notes) if n and n.strip())
    if carrier.scans.transcribed:
        clean_notes += (f"第{page_span(carrier.scans.pages)}页是扫描页，内容由机器转写，请对照原件核实。",)
    if isinstance(outcomes, ClauseProof):
        proof = outcomes.model_copy(update={"notes": clean_notes})
    else:
        translated_scope = carrier.translate_scope(scope) if scope is not None else None
        proof = ClauseProof(outcomes=tuple(outcomes), target_checks=tuple(target_checks), relation_checks=tuple(relation_checks), notes=clean_notes, scope=translated_scope)
    proof = aggregate_unread_gaps(proof)
    prepared = carrier.prepared_evidence(proof, extra_diagnostics=extra_diagnostics)
    return PreparedProof(proof=proof, evidence=prepared) if prepared is not None else proof


@dataclass(frozen=True)
class SectionLayout:
    doc_type: PpapDocumentType
    start: str
    end: str
    width: int
    window: tuple[int, int] | None = None
    continuation: bool = False


@dataclass(frozen=True)
class WarrantLayout:
    titles: tuple[str, ...]
    exclude: tuple[str, ...]
    weight: tuple[str, ...]
    printed: PrintedForm
    doc_type: PpapDocumentType = field(default=PpapDocumentType.PSW, init=False)


def _warrant_values(carrier: CarrierWorkbook, rule: str, each: EachCriterion | FormFields, layout: WarrantLayout) -> ClauseProof:
    from audit.checker_lib.psw import warrant_fields

    if carrier.issue:
        return issue_proof(carrier, rule_text=rule, requirement="零件提交保证书")
    sheets, scope = carrier.select_sheets(include=layout.titles, exclude=layout.exclude, fallback_all=True, printed=layout.printed)
    if not sheets:
        return ClauseProof(outcomes=(_missing_table(carrier, rule, "零件提交保证书", scope),))
    if isinstance(each, FormFields):
        forms = [warrant_fields(carrier, sheet, tuple(each.fields)) for sheet in sheets]
        return prove_form(carrier, rule, each, {role: tuple(form[role] for form in forms) for role in each.fields})
    spec = FieldBindSpec(layout.weight, directions=("inline", "right"), max_offset=10)

    def weight(book: CarrierWorkbook, text: str, role: str) -> SelectedFields:
        return SelectedFields(tuple((f"{sheet.title}/重量", book.bind_fields(sheet, {role: spec})[0][role]) for sheet in sheets))

    return prove_each(carrier, rule, each, tuple(weight(carrier, rule, role) for role in each.subjects))


def evaluate_table(plan: BoundReport, doc: Original, rule: str, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    from audit.proofs import SheetDomain

    layout, each = plan.layout, plan.criterion
    contract = layout.docx if isinstance(layout, DetailTableLayout) else PSW_DOCX_CONTRACT if isinstance(layout, WarrantLayout) else None
    with open_carrier_workbook(doc, doc_type=layout.doc_type, docx_contract=contract) as carrier:
        if carrier.issue and carrier.issue.kind == "unable":
            return issue_proof(carrier, rule_text=rule, requirement="读取原件表格")
        if isinstance(layout, SheetDomain):
            from audit.kernel.report_domains import evaluate_sheet

            proof = issue_proof(carrier, rule_text=rule, requirement="读取原件表格") if carrier.issue else evaluate_sheet(layout, each, carrier, rule, batch, plan.prerequisite)
        elif isinstance(layout, KeyTableLayout) and isinstance(each, KeyTableCriterion):
            proof = prove_key_table(carrier, rule, each, layout, plan.prerequisite)
        elif isinstance(layout, ReportLayout) and isinstance(each, ReportCriterion):
            proof = prove_report(carrier, rule, each, layout, plan.prerequisite)
        elif isinstance(layout, ColumnLayout) and isinstance(each, KeyedColumn):
            proof = prove_column(carrier, rule, each, layout)
        elif isinstance(layout, SectionLayout) and isinstance(each, EachCriterion):
            proof = prove_each(carrier, rule, each, tuple(_section_field(carrier, rule, each, subject, layout) for subject in each.subjects))
        elif isinstance(layout, WarrantLayout) and isinstance(each, (EachCriterion, FormFields)):
            proof = _warrant_values(carrier, rule, each, layout)
        elif isinstance(layout, NumberedLayout) and isinstance(each, (EachRow, RowDateOrder, FormFields)):
            proof = _numbered(carrier, rule, each, layout, plan.prerequisite)
        elif isinstance(layout, DetailTableLayout) and isinstance(each, DetailRows):
            proof = prove_details(carrier, rule, each, layout, plan.prerequisite)
        elif isinstance(layout, GridLayout) and isinstance(each, FilledGrid):
            proof = prove_grid(carrier, rule, each, layout)
        elif isinstance(layout, LabelLayout) and isinstance(each, EachCriterion):
            proof = prove_each(carrier, rule, each, tuple(_label_values(carrier, rule, role, layout) for role in each.subjects))
        else:
            raise TypeError("incompatible_report_layout")
        if proof.fact_questions:
            return finish_carrier(carrier, proof)
        return finish_carrier(carrier, proof.outcomes, target_checks=proof.target_checks, relation_checks=proof.relation_checks, scope=proof.scope, notes=proof.notes)


def _section_field(carrier: CarrierWorkbook, rule: str, each: EachCriterion, subject: str, layout: SectionLayout) -> SelectedFields:
    """Search the declared section, then bind the first value to the right of its label."""
    sheets, scope = carrier.select_sheets(include=(subject,))
    field = each.field
    if field is None:
        raise ValueError("section_requires_field")
    point = f"{subject}/{field}"
    searched = []
    markers: list[EvidenceSource] = []
    operand: tuple[WorksheetFacts, int, int] | None = None
    for sheet in sheets:
        grid = WorksheetFacts(sheet, carrier.file_version_id, carrier.uncomputed)
        height, width = layout.window or (grid.max_row, grid.max_col)
        height, width = min(height, grid.max_row), min(width, grid.max_col)
        searched.append(grid.region(1, 1, height, width))
        labels = [(cell.row, cell.column, compact(cell.value).casefold().rstrip(":：")) for row in sheet.iter_rows(max_row=height, max_col=width) for cell in row if cell.value is not None]
        active = layout.continuation and not any(label in (layout.start, layout.end) for _, _, label in labels)
        for r, c, label in labels:
            if label == layout.start:
                active = True
                markers.append(grid.source(r, c, str(grid.physical(r, c))))
            elif label == layout.end:
                active = False
            elif active and label == field.casefold() and operand is None:
                operand = grid, r, c
        if operand is not None and markers:
            break
    if operand is None or not markers:
        locations = tuple(searched) or scope.searched_sources
        return SelectedFields(
            (),
            (
                violated_scope(
                    carrier, point_id=point, requirement=f"{subject}须有{layout.start}的{field}字段", observation=f"未找到{subject}的{layout.start} {field}", rule_text=rule, sources=locations
                ),
            ),
        )
    grid, r, c = operand
    label_fact = grid.read(r, c)
    if isinstance(label_fact, Unread):
        return SelectedFields(((point, carrier.translate_fact(label_fact)),))
    _, _, _, edge = grid.bounds(r, c)
    fact: RawFact[Any] = MissingSlot(ReadScope(total=1, checked=1, searched_sources=(grid.region(r, c, r, min(edge + layout.width, grid.max_col)),)))
    for col in range(edge + 1, min(edge + layout.width, grid.max_col) + 1):
        cell = grid.read(r, col)
        if isinstance(cell, Read):
            if compact(cell.raw).casefold().rstrip(":：") in (layout.start, layout.end, field.casefold()):
                break
            if is_blank_token(cell.raw):
                continue
        fact = cell
        break
    if isinstance(fact, MissingSlot) and carrier.source_format == "pdf":
        fact = Unread(f"转换表未找到{field}数值，需核对原页。", label_fact.source)
    return SelectedFields(((point, carrier.translate_fact(fact)),), (met_outcome(carrier, markers[0], label_fact.source),))
