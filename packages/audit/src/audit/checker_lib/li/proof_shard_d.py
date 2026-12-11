"""Pure readers and proof builders for the Li Auto capacity, issue list, annual test and PSW leaves (L14-L17).

Every function here is a pure function of one frozen original: it opens a ``CarrierWorkbook`` (Excel, PDF converted to a
workbook, or native DOCX), asks the declarative layout extractors where a field or table is, and turns what it read into
``PointOutcome`` values. Nothing here mutates global state or keeps a document handle open across clauses.
"""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from io import BytesIO
from typing import Any, cast

import fitz
from documents.original import Original
from documents.word import WordParagraphBlock, WordTableBlock
from openpyxl.utils.cell import get_column_letter, range_boundaries
from openpyxl.worksheet.worksheet import Worksheet
from PIL import Image

from audit.clauses import PreparedProof, UnreadableOriginal, quote_clause
from audit.contracts import AuditEvidence, AuditInput, EvidenceDiagnostic, EvidenceSource, GroupContextInput
from audit.engine.checkers import psw_scope
from audit.engine.checkers.date_utils import normalize_excel_date
from audit.engine.checkers.excel_field_evidence import _SIGNATURE_LABELS, _SIGNATURE_STOPS, _STAMP_LABELS, _STAMP_STOPS, _field_region, observe_excel_region
from audit.engine.checkers.ocr_visual_facts import OcrImage, observe_ocr_images
from audit.engine.checkers.psw_docx_evidence import _no_opaque_docx_graphics
from audit.engine.checkers.psw_evidence_trace import required_psw_evidence
from audit.engine.checkers.psw_pdf_evidence import _original_pdf_sources
from audit.engine.checkers.psw_visual_evidence import DATE_MISSING_NG, PSW_RULE_FIELDS, evaluate_psw_observation
from audit.engine.rule_engine.excel_ops import DefaultExcelOps
from audit.evidence import resolve
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, ExcelRange, FileSpan, PdfPage
from audit.proofs import ClauseProof, Met, PointOutcome, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import (
    PSW_DOCX_CONTRACT,
    CarrierWorkbook,
    DocxTableContract,
    finish_carrier,
    issue_proof,
    open_carrier_workbook,
    undetermined_unread,
    unique_point_id,
    violated_in_set,
    violated_non_empty,
    violated_scope,
)
from audit.tools.compare import compact
from audit.tools.layout_extractors import ColumnBindSpec, DetailRow, FieldBindSpec
from audit.tools.read import evidence_source
from audit.tools.visual import VisualFactsUnavailable

Proof = ClauseProof | PreparedProof

MAX_DEFECTS = 40
_NA = ("NA",)


# ── Shared ledger ─────────────────────────────────────────────────────────────────────────────────


class Ledger:
    """Collects outcomes, witnesses and read scopes of one clause over one carrier, then closes them into one proof."""

    def __init__(self, carrier: CarrierWorkbook, rule_text: str) -> None:
        self.carrier = carrier
        self.rule_text = rule_text
        self.outcomes: list[PointOutcome] = []
        self.witnesses: list[EvidenceSource] = []
        self.scopes: list[ReadScope] = []
        self.diagnostics: list[EvidenceDiagnostic] = []
        self.notes: list[str] = []
        self._seen: set[str] = set()
        self._dropped = 0

    def point(self, base: str) -> str:
        return unique_point_id(self._seen, base)

    def usable(self, source: EvidenceSource) -> bool:
        """A region whose cells the original cannot all state (an uncalculated formula) cannot be cited as read."""
        locator = source.locator
        if self.carrier.source_format not in {"xlsx", "xlsm", "xls"} or not isinstance(locator, ExcelRange):
            return True
        try:
            return resolve(self.carrier.doc.snapshot, locator).known
        except ValueError:
            return True  # too large to enumerate; the host reads it as a bounded region

    def clean(self, sources: Iterable[EvidenceSource | None]) -> tuple[EvidenceSource, ...]:
        return tuple(dict.fromkeys(source for source in sources if source is not None and self.usable(source)))

    def clean_scope(self, scope: ReadScope | None) -> ReadScope | None:
        if scope is None:
            return None
        gaps = tuple(gap.model_copy(update={"sources": self.clean(gap.sources)}) for gap in scope.unread)
        return scope.model_copy(update={"searched_sources": self.clean(scope.searched_sources), "unread": gaps})

    def scope(self, scope: ReadScope) -> None:
        cleaned = self.clean_scope(scope)
        assert cleaned is not None
        self.scopes.append(cleaned)

    def witness(self, *sources: EvidenceSource | None) -> None:
        self.witnesses.extend(self.clean(sources))

    @property
    def defects(self) -> int:
        return sum(isinstance(outcome, Violated) for outcome in self.outcomes)

    @property
    def open(self) -> bool:
        return any(isinstance(outcome, (Violated, Undetermined)) for outcome in self.outcomes)

    def add(self, outcome: PointOutcome) -> None:
        if isinstance(outcome, Violated) and self.defects >= MAX_DEFECTS:
            self._dropped += 1
            return
        self.outcomes.append(outcome)

    def gap(self, base: str, label: str, reason: str, *sources: EvidenceSource | None) -> None:
        self.add(undetermined_unread(self.carrier, point_id=self.point(base), scope_label=label, reason=reason, sources=self.clean(sources)))

    def unread(self, base: str, label: str, fact: Unread) -> None:
        self.gap(base, label, fact.reason, fact.source)

    def blank(self, base: str, field: str, source: EvidenceSource, *, quotes: Sequence[str] = (), blank_tokens: Sequence[str] = (), scope: ReadScope | None = None) -> None:
        self.add(
            violated_non_empty(
                self.carrier,
                point_id=self.point(base),
                field=field,
                source=source,
                blank_tokens=blank_tokens,
                rule_text=self.rule_text,
                preferred_quotes=quotes,
                scope=self.clean_scope(scope),
            )
        )

    def violate(
        self,
        base: str,
        requirement: str,
        observation: str,
        *sources: EvidenceSource | None,
        quotes: Sequence[str] = (),
        scope: ReadScope | None = None,
    ) -> None:
        self.add(
            violated_scope(
                self.carrier,
                point_id=self.point(base),
                requirement=requirement,
                observation=observation,
                rule_text=self.rule_text,
                preferred_quotes=quotes,
                sources=self.clean(sources),
                scope=self.clean_scope(scope),
            )
        )

    def not_in_set(self, base: str, field: str, source: EvidenceSource, allowed: Sequence[str], *, quotes: Sequence[str] = (), scope: ReadScope | None = None, observation: str | None = None) -> None:
        self.add(
            violated_in_set(
                self.carrier,
                point_id=self.point(base),
                field=field,
                source=source,
                allowed=allowed,
                rule_text=self.rule_text,
                preferred_quotes=quotes,
                scope=self.clean_scope(scope),
                observation=observation,
            )
        )

    def merged_scope(self) -> ReadScope | None:
        if not self.scopes:
            return None
        return ReadScope(
            total=sum(scope.total for scope in self.scopes),
            checked=sum(scope.checked for scope in self.scopes),
            unread=tuple(dict.fromkeys(gap for scope in self.scopes for gap in scope.unread)),
            empty_basis="；".join(dict.fromkeys(scope.empty_basis for scope in self.scopes if scope.empty_basis)) or None,
            searched_sources=tuple(dict.fromkeys(source for scope in self.scopes for source in scope.searched_sources)),
        )

    def finish(self, summary: str, *, empty_basis: str | None = None) -> Proof:
        outcomes: list[PointOutcome] = list(self.outcomes)
        notes = list(self.notes)
        if self._dropped:
            notes.append(f"另有{self._dropped}处同类不符合项未逐项列出")
        scope = self.merged_scope()
        if scope is not None and scope.total == 0 and not scope.empty_basis and empty_basis:
            scope = scope.model_copy(update={"empty_basis": empty_basis})
        if not outcomes:
            witnesses = tuple(dict.fromkeys(self.witnesses)) or (self.carrier.fallback_source(),)
            outcomes.append(Met(witnesses=witnesses[:30], summary=summary))
        return finish_carrier(self.carrier, outcomes, scope=scope, notes=notes, extra_diagnostics=self.diagnostics)


def present(raw: object, *, na_blank: bool = True) -> bool:
    """A written value; ``/`` is written, ``NA`` is optionally an empty marker."""
    text = "" if raw is None else str(raw).strip()
    if not text:
        return False
    return not (na_blank and compact(text) == "na")


def text_of(fact: RawFact[Any]) -> str:
    return str(fact.raw).strip() if isinstance(fact, Read) and fact.raw is not None else ""


def decimal_of(raw: object, *, percent: bool = False) -> Decimal | None:
    """The number written in a cell. A percentage is only valid where ``percent`` allows it."""
    if isinstance(raw, bool):
        return None
    text = str(raw).strip().replace(",", "") if raw is not None else ""
    if not text:
        return None
    is_percent = text.endswith("%")
    if is_percent and not percent:
        return None
    try:
        number = Decimal(text.rstrip("%").strip())
    except InvalidOperation:
        return None
    if not number.is_finite():
        return None
    return number / 100 if is_percent else number


def display_tolerance(reported: str) -> Decimal:
    """Half a unit of the last displayed decimal: a PDF stores the shown value, not the computed one."""
    text = reported.strip().rstrip("%").replace(",", "").replace("，", "").strip()
    exponent = Decimal(text).as_tuple().exponent
    tolerance = Decimal("0.5").scaleb(int(exponent))
    return tolerance / 100 if reported.strip().endswith("%") else tolerance


def display_interval(reported: str) -> tuple[Decimal, Decimal]:
    number = decimal_of(reported, percent=True)
    assert number is not None
    half = display_tolerance(reported)
    return max(Decimal(0), number - half), number + half


def _band_gaps(scope: ReadScope) -> list[Any]:
    return [gap for gap in scope.unread if gap.point_id.endswith("!表头")]


@dataclass(frozen=True)
class Table:
    """A scanned detail table, or the reason its header could not be bound."""

    rows: tuple[DetailRow, ...]
    scope: ReadScope
    header_failure: str | None = None

    @property
    def found(self) -> bool:
        return self.header_failure is None


def scan_table(
    carrier: CarrierWorkbook,
    sheet: Worksheet,
    columns: Mapping[str, ColumnBindSpec],
    required: Sequence[str],
    *,
    anchors: Sequence[str] = (),
    inherit: Sequence[str] = (),
    stop_tokens: Sequence[str] = (),
    bands: Sequence[int] = (1, 2),
    empty_basis: str | None = None,
    header_max_row: int = 40,
) -> Table:
    """Scan a detail table, trying a one-row header first and a two-row (parent/child) header second."""
    failure = ""
    result: tuple[tuple[DetailRow, ...], ReadScope] | None = None
    for band in bands:
        rows, _headers, scope = carrier.scan_detail_rows(
            sheet,
            columns=columns,
            required_columns=required,
            header_band=band,
            header_max_row=header_max_row,
            inherit_merged=inherit,
            anchor_columns=anchors,
            stop_tokens=stop_tokens,
            empty_basis=empty_basis,
        )
        gaps = _band_gaps(scope)
        if not gaps:
            return Table(rows, scope)
        failure = gaps[0].reason
        result = (rows, scope)
    assert result is not None
    return Table(result[0], result[1], failure)


def header_defect(ledger: Ledger, table: Table, base: str, requirement: str, *, quotes: Sequence[str] = ()) -> None:
    """A table whose required columns are not all found is a defect of the supplier's form."""
    sources = tuple(table.scope.searched_sources)
    ledger.violate(base, requirement, table.header_failure or "未找到所需明细表头", *sources, quotes=quotes, scope=ReadScope(total=1, checked=1, searched_sources=sources))


def check_filled(
    ledger: Ledger,
    role: str,
    fact: RawFact[Any],
    *,
    base: str,
    na_blank: bool = False,
    quotes: Sequence[str] = (),
    scope: ReadScope | None = None,
    label: str | None = None,
) -> bool | None:
    """True when written, False when a defect was recorded, None when it could not be read."""
    shown = label or role
    if isinstance(fact, Unread):
        ledger.unread(base, f"字段“{shown}”", fact)
        return None
    if isinstance(fact, MissingSlot):
        sources = tuple(fact.searched.searched_sources)
        ledger.violate(base, f"表中须有“{shown}”字段", f"未找到“{shown}”字段", *sources, quotes=quotes, scope=fact.searched)
        return False
    if not present(fact.raw, na_blank=na_blank):
        ledger.blank(base, shown, fact.source, quotes=quotes, blank_tokens=_NA if na_blank else (), scope=scope)
        return False
    ledger.witness(fact.source)
    return True


def _usable_snapshot(doc: Original) -> None:
    """A Word package the generic snapshot reader rejects (yet the Word reader accepts) still has its own structure.

    Citations then fall back to the document part rather than a cell the snapshot cannot state, so no cell is claimed
    that cannot be verified.
    """
    if doc.path.suffix.lower() != ".docx" or "snapshot" in doc.__dict__:
        return
    try:
        doc.snapshot
    except Exception:
        doc.__dict__["snapshot"] = {"source": {"file": doc.path.name, "sha256": "", "format": ".docx"}, "tables": [], "paragraphs": [], "limitations": ["Word 快照不可用，仅按文档部件引用。"]}


@contextmanager
def open_for(doc: Original, doc_type: PpapDocumentType, docx_contract: DocxTableContract | None = None) -> Iterator[CarrierWorkbook]:
    """Open one prepared carrier for a frozen original; conversion bytes are cached per Original in carrier_proofs."""
    _usable_snapshot(doc)
    with open_carrier_workbook(doc, doc_type=doc_type, docx_contract=docx_contract) as carrier:
        yield carrier


# ── L14 生产系统产能评估报告 ───────────────────────────────────────────────────────────────────────

CAPACITY_TYPE = PpapDocumentType.PLANT_CAPACITY_EVALUATION_REPORT
_CAP_SHEET: dict[str, Any] = {"include": ("产能测试及评估",), "exclude": ("封面", "目录", "变更", "填写指南", "指南"), "fallback_all": True}
CAPACITY_REQUIRED_HEADER = ("零件名称", "零件号", "供应商名称", "供应商编码", "产能评估总体结论")
_CAP_HEADER_REACH = {"零件名称": 8, "零件号": 8, "供应商名称": 8, "供应商编码": 8, "产能评估总体结论": 12, "后续措施": 20}
CAPACITY_ROW_COLUMNS = (
    "线体/工序类别",
    "参与测试线体数量",
    "测试总时间（h）",
    "净利用时间（h）",
    "产出数量",
    "合格品数",
    "良率",
    "单线体/工序总产出JPH",
    "现有线体数",
    "班次/天",
    "小时/班（h）",
    "每班净利用时间（h）",
    "每月标准工作天数",
    "累积良率",
    "线体/工序预估月度产能",
    "SOP+1量纲",
    "SOP+1达成风险",
    "SOP+2预估产能",
    "SOP+2量纲",
    "SOP+2达成风险",
    "SOP+3预估产能",
    "SOP+3量纲",
    "SOP+3达成风险",
)
_CAP_ALIASES: dict[str, tuple[str, ...]] = {
    "测试总时间（h）": ("测试总时间（h）", "测试总时间(h)", "测试总时间"),
    "净利用时间（h）": ("净利用时间（h）", "净利用时间(h)", "净利用时间"),
    "小时/班（h）": ("小时/班（h）", "小时/班(h)", "小时/班"),
    "每班净利用时间（h）": ("每班净利用时间（h）", "每班净利用时间(h)", "每班净利用时间"),
}
_RISKY = frozenset({"中风险", "高风险"})


def capacity_columns(*roles: str) -> dict[str, ColumnBindSpec]:
    return {role: ColumnBindSpec(_CAP_ALIASES.get(role, (role,)), exact=True) for role in roles}


def capacity_sheet(carrier: CarrierWorkbook) -> tuple[Worksheet | None, ReadScope]:
    sheets, scope = carrier.select_sheets(**_CAP_SHEET)
    return (sheets[0] if sheets else None), scope


def _no_sheet(ledger: Ledger, scope: ReadScope, requirement: str, quotes: Sequence[str] = ()) -> None:
    sources = tuple(scope.searched_sources) or (ledger.carrier.fallback_source(),)
    ledger.violate("sheet", requirement, "未找到该表所在的工作表", *sources, quotes=quotes, scope=ReadScope(total=1, checked=1, searched_sources=sources))


def capacity_header(carrier: CarrierWorkbook, sheet: Worksheet) -> tuple[dict[str, RawFact[Any]], ReadScope]:
    specs = {role: FieldBindSpec((role,), directions=("right",), max_offset=reach) for role, reach in _CAP_HEADER_REACH.items()}
    return carrier.bind_fields(sheet, specs, max_rows=20)


def capacity_rule_1(doc: Original, rule_text: str) -> Proof:
    with open_for(doc, CAPACITY_TYPE) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="产能评估表读取")
        ledger = Ledger(carrier, rule_text)
        sheet, sheet_scope = capacity_sheet(carrier)
        ledger.scope(sheet_scope)
        if sheet is None:
            _no_sheet(ledger, sheet_scope, "须有零件产能评估表")
            return ledger.finish("")
        facts, scope = capacity_header(carrier, sheet)
        ledger.scope(scope)
        for role in CAPACITY_REQUIRED_HEADER:
            check_filled(ledger, role, facts[role], base=f"field:{role}", quotes=(f"“{role}”",), scope=scope)
        return ledger.finish("产能评估表“零件名称”“零件号”“供应商名称”“供应商编码”“产能评估总体结论”字段均已填写")


def _capacity_rows(ledger: Ledger, carrier: CarrierWorkbook, sheet: Worksheet, roles: Sequence[str], required: Sequence[str], quotes: Sequence[str]) -> Table | None:
    columns = capacity_columns("线体/工序类别", *roles)
    anchors = ("线体/工序类别", *roles) if carrier.source_format == "pdf" else ("线体/工序类别",)
    table = scan_table(carrier, sheet, columns, required, anchors=anchors, inherit=("线体/工序类别",), empty_basis="没有“线体/工序类别”有内容的行")
    ledger.scope(table.scope)
    if not table.found:
        header_defect(ledger, table, "table:header", "表中须有" + "、".join(f"“{role}”" for role in required) + "列", quotes=quotes)
        return None
    return table


def capacity_rule_2(doc: Original, rule_text: str) -> Proof:
    quotes = ("所有列均须不为空", "对应行的所有列均须不为空")
    with open_for(doc, CAPACITY_TYPE) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="产能评估表读取")
        ledger = Ledger(carrier, rule_text)
        sheet, sheet_scope = capacity_sheet(carrier)
        ledger.scope(sheet_scope)
        if sheet is None:
            _no_sheet(ledger, sheet_scope, "须有零件产能评估表", quotes)
            return ledger.finish("")
        table = _capacity_rows(ledger, carrier, sheet, CAPACITY_ROW_COLUMNS, CAPACITY_ROW_COLUMNS, quotes)
        if table is None:
            return ledger.finish("")
        if not table.rows:
            ledger.violate("rows", "“线体/工序类别”列下须有内容的行", "没有任何“线体/工序类别”有内容的行", *table.scope.searched_sources, quotes=quotes, scope=table.scope)
            return ledger.finish("")
        for row in table.rows:
            for role in CAPACITY_ROW_COLUMNS:
                check_filled(ledger, role, row.fields[role], base=f"r{row.row_index}:{role}", quotes=quotes, scope=table.scope)
        return ledger.finish("“线体/工序类别”有内容的各行，所有列均已填写")


def capacity_rule_3(doc: Original, rule_text: str) -> Proof:
    quotes = ("“产能评估总体结论”对应内容须不为空",)
    follow_quotes = ("“后续措施”对应内容须不为空", "“后续措施”")
    risk_roles = ("SOP+1达成风险", "SOP+2达成风险", "SOP+3达成风险")
    with open_for(doc, CAPACITY_TYPE) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="产能评估表读取")
        ledger = Ledger(carrier, rule_text)
        sheet, sheet_scope = capacity_sheet(carrier)
        ledger.scope(sheet_scope)
        if sheet is None:
            _no_sheet(ledger, sheet_scope, "须有零件产能评估表", quotes)
            return ledger.finish("")
        header, header_scope = capacity_header(carrier, sheet)
        ledger.scope(header_scope)
        conclusion_ok = check_filled(ledger, "产能评估总体结论", header["产能评估总体结论"], base="field:conclusion", quotes=quotes, scope=header_scope)
        table = _capacity_rows(ledger, carrier, sheet, risk_roles, risk_roles, ("“SOP+1达成风险”", "达成风险"))
        if table is None:
            return ledger.finish("")
        risky: list[tuple[DetailRow, str, EvidenceSource]] = []
        for row in table.rows:
            for role in risk_roles:
                fact = row.fields[role]
                if isinstance(fact, Unread):
                    ledger.unread(f"r{row.row_index}:{role}", f"第{row.row_index}行“{role}”", fact)
                elif isinstance(fact, Read):
                    ledger.witness(fact.source)
                    if compact(fact.raw) in _RISKY:
                        risky.append((row, role, fact.source))
        if risky:
            conclusion = header["产能评估总体结论"]
            _row, role, source = risky[0]
            if conclusion_ok:
                assert isinstance(conclusion, Read)
                value = compact(conclusion.raw)
                if "条件通过" not in value and "未通过" not in value:
                    ledger.violate(
                        "conclusion-value",
                        "存在“中风险”或“高风险”时，“产能评估总体结论”须包含“条件通过”或“未通过”",
                        f"第{_row.row_index}行“{role}”为“{text_of(_row.fields[role])}”，但“产能评估总体结论”为“{text_of(conclusion)}”",
                        conclusion.source,
                        source,
                        quotes=("须包含“条件通过”或“未通过”", "“条件通过”或“未通过”"),
                        scope=table.scope,
                    )
            follow = check_filled(ledger, "后续措施", header["后续措施"], base="field:follow-up", quotes=follow_quotes, scope=header_scope)
            del follow
        return ledger.finish("产能评估总体结论已填写，风险与结论、后续措施相符")


def _row_numbers(row: DetailRow, roles: Sequence[str], percent: Iterable[str] = ()) -> tuple[str, dict[str, Decimal] | None, list[str]]:
    """Classify a row: ``skip`` all blank, ``unread`` a cell is unreadable, ``invalid`` partly blank or non-numeric, ``ok``."""
    facts = {role: row.fields[role] for role in roles}
    if any(isinstance(fact, Unread) for fact in facts.values()):
        return "unread", None, []
    texts = {role: text_of(fact) for role, fact in facts.items()}
    if all(not value for value in texts.values()):
        return "skip", None, []
    percent_roles = set(percent)
    numbers: dict[str, Decimal] = {}
    bad: list[str] = []
    for role, value in texts.items():
        number = decimal_of(value, percent=role in percent_roles)
        if number is None:
            bad.append(role)
        else:
            numbers[role] = number
    return ("invalid" if bad else "ok"), (numbers if not bad else None), bad


def _read_sources(row: DetailRow, roles: Sequence[str]) -> list[EvidenceSource]:
    return [fact.source for role in roles if isinstance(fact := row.fields[role], Read)]


def _arithmetic(
    doc: Original,
    rule_text: str,
    *,
    roles: Sequence[str],
    quotes: Sequence[str],
    percent: Iterable[str],
    compute: Callable[[Ledger, CarrierWorkbook, Table, DetailRow, dict[str, Decimal]], None],
    summary: str,
    optional: Sequence[str] = (),
    missing_requirement: str,
) -> Proof:
    with open_for(doc, CAPACITY_TYPE) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="产能评估表读取")
        ledger = Ledger(carrier, rule_text)
        sheet, sheet_scope = capacity_sheet(carrier)
        ledger.scope(sheet_scope)
        if sheet is None:
            _no_sheet(ledger, sheet_scope, "须有零件产能评估表", quotes)
            return ledger.finish("")
        columns = capacity_columns("线体/工序类别", *roles, *optional)
        anchors = ("线体/工序类别", *roles) if carrier.source_format == "pdf" else ("线体/工序类别",)
        table = scan_table(carrier, sheet, columns, roles, anchors=anchors, inherit=("线体/工序类别",), empty_basis="没有参与计算的明细数据行")
        ledger.scope(table.scope)
        if not table.found:
            header_defect(ledger, table, "table:header", missing_requirement, quotes=quotes)
            return ledger.finish("")
        for row in table.rows:
            kind, numbers, bad = _row_numbers(row, roles, percent)
            if kind == "skip":
                continue
            cells = _read_sources(row, roles)
            if kind == "unread":
                for role in roles:
                    fact = row.fields[role]
                    if isinstance(fact, Unread):
                        ledger.unread(f"r{row.row_index}:{role}", f"第{row.row_index}行“{role}”", fact)
                continue
            if kind == "invalid":
                ledger.violate(
                    f"r{row.row_index}:invalid",
                    "参与计算的各列均须填写数字",
                    f"第{row.row_index}行" + "、".join(f"“{role}”（{text_of(row.fields[role]) or '空白'}）" for role in bad) + "未填写数字",
                    *cells,
                    quotes=quotes,
                    scope=table.scope,
                )
                continue
            assert numbers is not None
            ledger.witness(*cells)
            compute(ledger, carrier, table, row, numbers)
        return ledger.finish(summary)


def _approx(reported: str, calculated: Decimal, pdf: bool) -> bool:
    tolerance = display_tolerance(reported) if pdf else Decimal("0.0001")
    value = decimal_of(reported, percent=True)
    assert value is not None
    return abs(value - calculated) <= tolerance


def capacity_rule_4(doc: Original, rule_text: str) -> Proof:
    quotes = ("“良率”=“合格品数”÷“产出数量”", "良率")
    roles = ("良率", "合格品数", "产出数量")

    def compute(ledger: Ledger, carrier: CarrierWorkbook, table: Table, row: DetailRow, n: dict[str, Decimal]) -> None:
        sources = _read_sources(row, roles)
        if n["产出数量"] == 0:
            ledger.violate(f"r{row.row_index}:zero", "“产出数量”不得为0", f"第{row.row_index}行产出数量为0，无法计算良率", *sources, quotes=quotes, scope=table.scope)
            return
        calculated = n["合格品数"] / n["产出数量"]
        if not _approx(text_of(row.fields["良率"]), calculated, carrier.source_format == "pdf"):
            ledger.violate(
                f"r{row.row_index}:yield",
                "“良率”=“合格品数”÷“产出数量”",
                f"第{row.row_index}行“良率”为{text_of(row.fields['良率'])}，“合格品数”{n['合格品数']}÷“产出数量”{n['产出数量']}={calculated.quantize(Decimal('0.000001'))}，不一致",
                *sources,
                quotes=quotes,
                scope=table.scope,
            )

    return _arithmetic(
        doc,
        rule_text,
        roles=roles,
        quotes=quotes,
        percent=("良率",),
        compute=compute,
        summary="各行“良率”与“合格品数”÷“产出数量”一致",
        missing_requirement="表中须有“良率”“合格品数”“产出数量”三列",
    )


def capacity_rule_5(doc: Original, rule_text: str) -> Proof:
    quotes = ("“单线体/工序总产出JPH”=“产出数量”÷“净利用时间”÷“参与测试线体数量”", "单线体/工序总产出JPH")
    roles = ("单线体/工序总产出JPH", "产出数量", "净利用时间（h）", "参与测试线体数量")

    def compute(ledger: Ledger, carrier: CarrierWorkbook, table: Table, row: DetailRow, n: dict[str, Decimal]) -> None:
        sources = _read_sources(row, roles)
        if n["净利用时间（h）"] == 0 or n["参与测试线体数量"] == 0:
            ledger.violate(
                f"r{row.row_index}:zero", "“净利用时间”和“参与测试线体数量”不得为0", f"第{row.row_index}行净利用时间或参与测试线体数量为0，无法计算JPH", *sources, quotes=quotes, scope=table.scope
            )
            return
        calculated = n["产出数量"] / n["净利用时间（h）"] / n["参与测试线体数量"]
        if not _approx(text_of(row.fields["单线体/工序总产出JPH"]), calculated, carrier.source_format == "pdf"):
            ledger.violate(
                f"r{row.row_index}:jph",
                "“单线体/工序总产出JPH”=“产出数量”÷“净利用时间”÷“参与测试线体数量”",
                f"第{row.row_index}行JPH为{text_of(row.fields['单线体/工序总产出JPH'])}，按产出数量÷净利用时间÷线体数量计算为{calculated.quantize(Decimal('0.0001'))}，不一致",
                *sources,
                quotes=quotes,
                scope=table.scope,
            )

    return _arithmetic(
        doc,
        rule_text,
        roles=roles,
        quotes=quotes,
        percent=(),
        compute=compute,
        summary="各行JPH与“产出数量”÷“净利用时间”÷“参与测试线体数量”一致",
        missing_requirement="表中须有“单线体/工序总产出JPH”“产出数量”“净利用时间”“参与测试线体数量”四列",
    )


def capacity_rule_6(doc: Original, rule_text: str) -> Proof:
    quotes = ("“线体/工序预估月度产能”在计算值向下取整与向上取整之间即算相等", "线体/工序预估月度产能")
    roles = ("线体/工序预估月度产能", "单线体/工序总产出JPH", "现有线体数", "班次/天", "每班净利用时间（h）", "每月标准工作天数", "累积良率")
    optional = ("产出数量", "净利用时间（h）", "参与测试线体数量")

    def compute(ledger: Ledger, carrier: CarrierWorkbook, table: Table, row: DetailRow, n: dict[str, Decimal]) -> None:
        sources = _read_sources(row, roles)
        pdf = carrier.source_format == "pdf"
        jph_text, yield_text = text_of(row.fields["单线体/工序总产出JPH"]), text_of(row.fields["累积良率"])
        calculated = n["单线体/工序总产出JPH"] * n["现有线体数"] * n["班次/天"] * n["每班净利用时间（h）"] * n["每月标准工作天数"] * n["累积良率"]
        lower = calculated.to_integral_value(rounding=ROUND_FLOOR)
        upper = calculated.to_integral_value(rounding=ROUND_CEILING)
        if pdf:
            inputs = [row.fields.get(name) for name in optional]
            if all(isinstance(fact, Read) and decimal_of(fact.raw) is not None for fact in inputs):
                output, hours, lines = (decimal_of(text_of(fact)) for fact in inputs if fact is not None)
                assert output is not None and hours is not None and lines is not None
                extra = [fact.source for fact in inputs if isinstance(fact, Read)]
                if hours <= 0 or lines <= 0 or not _approx(jph_text, output / hours / lines, True):
                    ledger.violate(
                        f"r{row.row_index}:jph-input",
                        "月度产能使用的JPH须等于“产出数量”÷“净利用时间”÷“参与测试线体数量”",
                        f"第{row.row_index}行月度产能使用的JPH与产出数量、净利用时间及线体数量不一致",
                        *sources,
                        *extra,
                        quotes=quotes,
                        scope=table.scope,
                    )
                    return
            jph_low, jph_high = display_interval(jph_text)
            yield_low, yield_high = display_interval(yield_text)
            factor = n["现有线体数"] * n["班次/天"] * n["每班净利用时间（h）"] * n["每月标准工作天数"]
            lower = (jph_low * yield_low * factor).to_integral_value(rounding=ROUND_FLOOR)
            upper = (jph_high * yield_high * factor).to_integral_value(rounding=ROUND_CEILING)
        reported = n["线体/工序预估月度产能"]
        if not lower <= reported <= upper:
            ledger.violate(
                f"r{row.row_index}:capacity",
                "“线体/工序预估月度产能”应等于JPH×线体数×班次×每班净利用时间×工作天数×累积良率",
                f"第{row.row_index}行预估月度产能为{reported}，计算值为{calculated.quantize(Decimal('0.01'))}（允许{lower}～{upper}），不一致",
                *sources,
                quotes=quotes,
                scope=table.scope,
            )

    return _arithmetic(
        doc,
        rule_text,
        roles=roles,
        quotes=quotes,
        percent=("累积良率",),
        compute=compute,
        summary="各行“线体/工序预估月度产能”与计算值一致",
        optional=optional,
        missing_requirement="表中须有“线体/工序预估月度产能”“单线体/工序总产出JPH”“现有线体数”“班次/天”“每班净利用时间”“每月标准工作天数”“累积良率”七列",
    )


# ── L15 项目问题清单 ───────────────────────────────────────────────────────────────────────────────

ISSUE_TYPE = PpapDocumentType.XIR_ASSEMBLY_ISSUE_REPORT
_ISSUE_SHEET: dict[str, Any] = {"include": ("项目问题清单汇总",), "content_anchors": ("APQP项目问题清单", "项目问题清单"), "fallback_all": True, "exclude": ("指南",)}
ISSUE_HEADER = {
    "车型": ("车型",),
    "供应商名称": ("供应商名称",),
    "零件编号": ("零件编号", "零件号"),
    "零件名称": ("零件名称",),
}
ISSUE_STATUS = {
    "过程审核问题是否完全关闭？": ("过程审核问题是否完全关闭？", "过程审核问题是否完全关闭"),
    "检验体系审核问题是否完全关闭？": ("检验体系审核问题是否完全关闭？", "检验体系审核问题是否完全关闭"),
    "供应商追溯体系评审问题是否完全关闭？": ("供应商追溯体系评审问题是否完全关闭？", "供应商追溯体系评审问题是否完全关闭"),
    "其他专项问题": ("其他专项问题",),
}
_RISK_ALIASES = ("整车/总成功/性能性、SOP+3产能风险、安全性、法律法规风险", "整车/总成/性能性、SOP+3产能风险、安全性、法律法规风险", "SOP+3产能风险")
_ISSUE_STOP = ("理想PTC工程师", "PPAP通过条件")


def issue_sheet(carrier: CarrierWorkbook) -> tuple[Worksheet | None, ReadScope]:
    sheets, scope = carrier.select_sheets(**_ISSUE_SHEET)
    return (sheets[0] if sheets else None), scope


def issue_columns(*roles: str) -> dict[str, ColumnBindSpec]:
    table = {
        "问题描述": ColumnBindSpec(("问题描述",)),
        "对应措施": ColumnBindSpec(("对应措施",)),
        "时间节点": ColumnBindSpec(("时间节点",)),
        "负责人": ColumnBindSpec(("负责人",)),
        "风险评估": ColumnBindSpec(_RISK_ALIASES),
    }
    return {role: table[role] for role in roles}


def parse_deadline_dates(raw: object) -> tuple[datetime, ...]:
    if isinstance(raw, datetime):
        return (raw,)
    if isinstance(raw, date):
        return (datetime.combine(raw, datetime.min.time()),)
    text = "" if raw is None else str(raw)
    dates = []
    for year, month, day in re.findall(r"(\d{4})\s*(?:[/.-]|年)\s*(\d{1,2})\s*(?:[/.-]|月)\s*(\d{1,2})", text):
        try:
            dates.append(datetime(int(year), int(month), int(day)))
        except ValueError:
            continue
    return tuple(dates)


def _issue_open(doc: Original) -> Any:
    return open_for(doc, ISSUE_TYPE)


def issue_rule_1(doc: Original, rule_text: str) -> Proof:
    quotes = ("“车型”、“供应商名称”、“零件编号”、“零件名称”字段", "是否均不为空")
    with _issue_open(doc) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="项目问题清单读取")
        ledger = Ledger(carrier, rule_text)
        sheet, sheet_scope = issue_sheet(carrier)
        ledger.scope(sheet_scope)
        if sheet is None:
            _no_sheet(ledger, sheet_scope, "须有项目问题清单", quotes)
            return ledger.finish("")
        specs = {role: FieldBindSpec(aliases, directions=("right",), max_offset=8) for role, aliases in ISSUE_HEADER.items()}
        facts, scope = carrier.bind_fields(sheet, specs, max_rows=120, max_cols=50)
        ledger.scope(scope)
        for role in ISSUE_HEADER:
            check_filled(ledger, role, facts[role], base=f"field:{role}", na_blank=True, quotes=(f"“{role}”",) + quotes, scope=scope)
        return ledger.finish("“车型”“供应商名称”“零件编号”“零件名称”字段均已填写")


def _issue_rows(ledger: Ledger, carrier: CarrierWorkbook, sheet: Worksheet, roles: Sequence[str], requirement: str, quotes: Sequence[str]) -> Table | None:
    table = scan_table(carrier, sheet, issue_columns(*roles), roles, anchors=("问题描述",), stop_tokens=_ISSUE_STOP, empty_basis="没有“问题描述”不为空的行", header_max_row=260)
    ledger.scope(table.scope)
    if not table.found:
        header_defect(ledger, table, "table:header", requirement, quotes=quotes)
        return None
    return table


def _described(table: Table) -> list[DetailRow]:
    """Rows whose “问题描述” is written; blank and ``NA`` are empty."""
    return [row for row in table.rows if present(text_of(row.fields["问题描述"]))]


def issue_rule_2(doc: Original, rule_text: str) -> Proof:
    quotes = ("存在任一字段下内容为“No”时", "“问题描述”列下是否存在内容不为空的行")
    with _issue_open(doc) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="项目问题清单读取")
        ledger = Ledger(carrier, rule_text)
        sheet, sheet_scope = issue_sheet(carrier)
        ledger.scope(sheet_scope)
        if sheet is None:
            _no_sheet(ledger, sheet_scope, "须有项目问题清单", quotes)
            return ledger.finish("")
        specs = {role: FieldBindSpec(aliases, directions=("below",), max_offset=1) for role, aliases in ISSUE_STATUS.items()}
        facts, scope = carrier.bind_fields(sheet, specs, max_rows=160, max_cols=80)
        ledger.scope(scope)
        values: list[tuple[str, Read[Any]]] = []
        for role, fact in facts.items():
            if isinstance(fact, Unread):
                ledger.unread(f"field:{role}", f"字段“{role}”", fact)
            elif isinstance(fact, MissingSlot):
                sources = tuple(fact.searched.searched_sources)
                ledger.violate(f"field:{role}", f"表中须有“{role}”字段", f"未找到“{role}”字段", *sources, quotes=("四个字段", "“其他专项问题”"), scope=fact.searched)
            else:
                values.append((role, fact))
        if ledger.open:
            return ledger.finish("")
        for _role, fact in values:
            ledger.witness(fact.source)
        if all(not present(fact.raw) for _role, fact in values):
            ledger.violate("status", "四个专项审核问题关闭情况字段须填写", "四个字段均未填写", *(fact.source for _role, fact in values), quotes=("四个字段", quotes[0]), scope=scope)
            return ledger.finish("")
        closed_no = [fact for _role, fact in values if compact(fact.raw) == "no"]
        if not closed_no:
            return ledger.finish("四个专项审核字段均不为“No”，无需核对“问题描述”")
        table = _issue_rows(ledger, carrier, sheet, ("问题描述",), "表中须有“问题描述”列", quotes)
        if table is None:
            return ledger.finish("")
        described = _described(table)
        if not described:
            ledger.violate(
                "issues", "存在“No”时，“问题描述”列下须有内容不为空的行", "“问题描述”列下没有内容不为空的行", closed_no[0].source, *table.scope.searched_sources, quotes=quotes, scope=table.scope
            )
            return ledger.finish("")
        ledger.witness(*(fact.source for row in described if isinstance(fact := row.fields["问题描述"], Read)))
        return ledger.finish("存在“No”时，“问题描述”列下有内容不为空的行")


def issue_rule_3(doc: Original, rule_text: str, *, today: date | None = None) -> Proof:
    quotes = ("“对应措施”、“时间节点”、“负责人”均不为空", "“时间节点”下的内容比当前时间晚")
    now = today or datetime.now().date()
    roles = ("问题描述", "对应措施", "时间节点", "负责人")
    with _issue_open(doc) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="项目问题清单读取")
        ledger = Ledger(carrier, rule_text)
        sheet, sheet_scope = issue_sheet(carrier)
        ledger.scope(sheet_scope)
        if sheet is None:
            _no_sheet(ledger, sheet_scope, "须有项目问题清单", quotes)
            return ledger.finish("")
        table = _issue_rows(ledger, carrier, sheet, roles, "表中须有“问题描述”“对应措施”“时间节点”“负责人”四列", quotes)
        if table is None:
            return ledger.finish("")
        for row in _described(table):
            for role in roles[1:]:
                fact = row.fields[role]
                if isinstance(fact, Unread):
                    ledger.unread(f"r{row.row_index}:{role}", f"第{row.row_index}行“{role}”", fact)
                elif isinstance(fact, Read) and not present(fact.raw):
                    ledger.blank(f"r{row.row_index}:{role}", role, fact.source, quotes=quotes, blank_tokens=_NA, scope=table.scope)
            deadline = row.fields["时间节点"]
            if isinstance(deadline, Read) and present(deadline.raw):
                dates = parse_deadline_dates(deadline.raw)
                if not dates:
                    ledger.violate(
                        f"r{row.row_index}:date",
                        "“时间节点”须为可识别的日期",
                        f"第{row.row_index}行“时间节点”为“{text_of(deadline)}”，无法识别为日期",
                        deadline.source,
                        quotes=quotes,
                        scope=table.scope,
                    )
                elif any(item.date() <= now for item in dates):
                    ledger.violate(
                        f"r{row.row_index}:late",
                        "“时间节点”须晚于当前时间",
                        f"第{row.row_index}行“时间节点”为“{text_of(deadline)}”，不晚于{now.isoformat()}",
                        deadline.source,
                        quotes=quotes,
                        scope=table.scope,
                    )
                else:
                    ledger.witness(deadline.source)
        return ledger.finish("“问题描述”不为空的各行，对应措施、时间节点、负责人均已填写且时间节点晚于当前时间", empty_basis="没有“问题描述”不为空的行")


def issue_rule_4(doc: Original, rule_text: str) -> Proof:
    quotes = ("列下内容是否为“Yes”或“No”", "整车/总成功/性能性、SOP+3产能风险、安全性、法律法规风险")
    roles = ("问题描述", "风险评估")
    with _issue_open(doc) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="项目问题清单读取")
        ledger = Ledger(carrier, rule_text)
        sheet, sheet_scope = issue_sheet(carrier)
        ledger.scope(sheet_scope)
        if sheet is None:
            _no_sheet(ledger, sheet_scope, "须有项目问题清单", quotes)
            return ledger.finish("")
        table = _issue_rows(ledger, carrier, sheet, roles, "表中须有“问题描述”列和“整车/总成功/性能性、SOP+3产能风险、安全性、法律法规风险”列", quotes)
        if table is None:
            return ledger.finish("")
        for row in _described(table):
            fact = row.fields["风险评估"]
            if isinstance(fact, Unread):
                ledger.unread(f"r{row.row_index}:risk", f"第{row.row_index}行风险评估", fact)
            elif isinstance(fact, Read):
                if compact(fact.raw) in {"yes", "no"}:
                    ledger.witness(fact.source)
                else:
                    ledger.not_in_set(f"r{row.row_index}:risk", "整车/总成功/性能性、SOP+3产能风险、安全性、法律法规风险", fact.source, ("Yes", "No"), quotes=quotes, scope=table.scope)
        return ledger.finish("“问题描述”不为空的各行，风险评估列均为“Yes”或“No”", empty_basis="没有“问题描述”不为空的行")


# ── L16 零部件年度试验要求 ─────────────────────────────────────────────────────────────────────────

ANNUAL_TYPE = PpapDocumentType.ANNUAL_TEST_REQUIREMENTS
_ANNUAL_SHEET: dict[str, Any] = {"include": ("表格",), "content_anchors": ("零部件年度试验要求", "试验要求栏"), "fallback_all": True}
QUALITY_LEVELS = ("关键件", "重要件", "一般件")
BIENNIAL_ITEMS = frozenset({"elv试验", "禁限用", "emc试验"})
_ANNUAL_STOP = ("签署栏",)


def annual_sheets(carrier: CarrierWorkbook) -> tuple[tuple[Worksheet, ...], ReadScope]:
    return carrier.select_sheets(**_ANNUAL_SHEET)


def _each_annual_sheet(doc: Original, rule_text: str, body: Callable[[Ledger, CarrierWorkbook, Worksheet], None], summary: str) -> Proof:
    with open_for(doc, ANNUAL_TYPE) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="年度试验要求表读取")
        ledger = Ledger(carrier, rule_text)
        sheets, scope = annual_sheets(carrier)
        ledger.scope(scope)
        if not sheets:
            _no_sheet(ledger, scope, "须有零部件年度试验要求表")
            return ledger.finish("")
        for sheet in sheets:
            body(ledger, carrier, sheet)
        return ledger.finish(summary)


def _below(carrier: CarrierWorkbook, sheet: Worksheet, role: str, aliases: Sequence[str], *, reach: int = 3, stops: Sequence[str] = ()) -> tuple[RawFact[Any], ReadScope]:
    facts, scope = carrier.bind_fields(sheet, {role: FieldBindSpec(tuple(aliases), directions=("below",), max_offset=reach, stop_labels=tuple(stops))}, max_rows=220, max_cols=80)
    return facts[role], scope


def annual_rule_1(doc: Original, rule_text: str) -> Proof:
    quotes = ("“关键件”、“重要件”、“一般件”之一", "质量等级")

    def body(ledger: Ledger, carrier: CarrierWorkbook, sheet: Worksheet) -> None:
        fact, scope = _below(carrier, sheet, "质量等级", ("质量等级",), reach=3)
        ledger.scope(scope)
        if check_filled(ledger, "质量等级", fact, base=f"{sheet.title}:level", na_blank=True, quotes=quotes, scope=scope) and isinstance(fact, Read):
            if compact(fact.raw) not in {compact(level) for level in QUALITY_LEVELS}:
                ledger.not_in_set(f"{sheet.title}:level-value", "质量等级", fact.source, QUALITY_LEVELS, quotes=quotes, scope=scope)

    return _each_annual_sheet(doc, rule_text, body, "“质量等级”为“关键件”“重要件”“一般件”之一")


def annual_rule_3(doc: Original, rule_text: str) -> Proof:
    quotes = ("供应商代码-供应商全称", "供应商名称内容必填")

    def body(ledger: Ledger, carrier: CarrierWorkbook, sheet: Worksheet) -> None:
        fact, scope = _below(carrier, sheet, "供应商名称", ("供应商代码-全称", "供应商名称"), reach=3)
        ledger.scope(scope)
        if check_filled(ledger, "供应商名称", fact, base=f"{sheet.title}:supplier", na_blank=True, quotes=quotes, scope=scope) and isinstance(fact, Read):
            if re.fullmatch(r"[A-Za-z0-9]+-.+", "".join(str(fact.raw).split())) is None:
                ledger.violate(
                    f"{sheet.title}:supplier-format",
                    "供应商名称须为“供应商代码-供应商全称”格式",
                    f"供应商名称“{text_of(fact)}”不是“供应商代码-供应商全称”格式",
                    fact.source,
                    quotes=quotes,
                    scope=scope,
                )

    return _each_annual_sheet(doc, rule_text, body, "供应商名称已填写且为“供应商代码-供应商全称”格式")


def annual_rule_6(doc: Original, rule_text: str) -> Proof:
    quotes = ("“车型”字段对应的内容不为空", "车型")

    def body(ledger: Ledger, carrier: CarrierWorkbook, sheet: Worksheet) -> None:
        fact, scope = _below(carrier, sheet, "车型", ("车型",), reach=8, stops=("试验要求栏", "签署栏"))
        ledger.scope(scope)
        check_filled(ledger, "车型", fact, base=f"{sheet.title}:model", na_blank=True, quotes=quotes, scope=scope)

    return _each_annual_sheet(doc, rule_text, body, "“车型”已填写")


def _annual_table(ledger: Ledger, carrier: CarrierWorkbook, sheet: Worksheet, columns: Mapping[str, ColumnBindSpec], required: Sequence[str], requirement: str, quotes: Sequence[str]) -> Table | None:
    table = scan_table(carrier, sheet, columns, required, stop_tokens=_ANNUAL_STOP, empty_basis="表中没有数据行", header_max_row=220)
    ledger.scope(table.scope)
    if not table.found:
        header_defect(ledger, table, f"{sheet.title}:header", requirement, quotes=quotes)
        return None
    return table


def annual_rule_2(doc: Original, rule_text: str) -> Proof:
    quotes = ("“测试频率”列内容必须为“每两年”", "“测试频率”列内容必须为“每年”或“每半年”", "测试频率")
    columns = {"试验项目": ColumnBindSpec(("试验项目",), exact=True), "测试频率": ColumnBindSpec(("测试频率",), exact=True)}

    def body(ledger: Ledger, carrier: CarrierWorkbook, sheet: Worksheet) -> None:
        table = _annual_table(ledger, carrier, sheet, columns, tuple(columns), "表中须有“试验项目”和“测试频率”列", quotes)
        if table is None:
            return
        counted = 0
        for row in table.rows:
            item, freq = row.fields["试验项目"], row.fields["测试频率"]
            if isinstance(item, Unread) or isinstance(freq, Unread):
                for role, fact in (("试验项目", item), ("测试频率", freq)):
                    if isinstance(fact, Unread):
                        ledger.unread(f"{sheet.title}:r{row.row_index}:{role}", f"第{row.row_index}行“{role}”", fact)
                continue
            if not (present(text_of(item)) or present(text_of(freq))):
                continue
            counted += 1
            assert isinstance(item, Read) and isinstance(freq, Read)
            ok = True
            for role, fact in (("试验项目", item), ("测试频率", freq)):
                if not present(fact.raw):
                    ledger.blank(f"{sheet.title}:r{row.row_index}:{role}", role, fact.source, quotes=quotes, blank_tokens=_NA, scope=table.scope)
                    ok = False
            if not ok:
                continue
            ledger.witness(item.source, freq.source)
            name, value = compact(item.raw), compact(freq.raw)
            if name in BIENNIAL_ITEMS:
                if value != "每两年":
                    ledger.not_in_set(
                        f"{sheet.title}:r{row.row_index}:freq",
                        "测试频率",
                        freq.source,
                        ("每两年",),
                        quotes=quotes,
                        scope=table.scope,
                        observation=f"试验项目“{text_of(item)}”的测试频率为“{text_of(freq)}”，必须为“每两年”",
                    )
            elif value not in {"每年", "每半年"}:
                ledger.not_in_set(
                    f"{sheet.title}:r{row.row_index}:freq",
                    "测试频率",
                    freq.source,
                    ("每年", "每半年"),
                    quotes=quotes,
                    scope=table.scope,
                    observation=f"试验项目“{text_of(item)}”的测试频率为“{text_of(freq)}”，必须为“每年”或“每半年”",
                )
        if not counted:
            ledger.violate(f"{sheet.title}:rows", "须有试验频率数据行", "一张表中没有任何试验频率数据行", *table.scope.searched_sources, quotes=quotes, scope=table.scope)

    return _each_annual_sheet(doc, rule_text, body, "各试验项目的测试频率符合要求")


def annual_rule_4(doc: Original, rule_text: str) -> Proof:
    quotes = ("该列内容是否包含阿拉伯数字", "样本数量")
    columns = {"样本数量": ColumnBindSpec(("样本数量",), exact=True)}

    def body(ledger: Ledger, carrier: CarrierWorkbook, sheet: Worksheet) -> None:
        table = _annual_table(ledger, carrier, sheet, columns, ("样本数量",), "表中须有“样本数量”列", quotes)
        if table is None:
            return
        filled = 0
        for row in table.rows:
            fact = row.fields["样本数量"]
            if isinstance(fact, Unread):
                ledger.unread(f"{sheet.title}:r{row.row_index}:sample", f"第{row.row_index}行“样本数量”", fact)
            elif isinstance(fact, Read) and present(fact.raw):
                filled += 1
                if re.search(r"\d", compact(fact.raw)):
                    ledger.witness(fact.source)
                else:
                    ledger.violate(
                        f"{sheet.title}:r{row.row_index}:sample",
                        "“样本数量”内容须包含阿拉伯数字",
                        f"第{row.row_index}行“样本数量”为“{text_of(fact)}”，不含阿拉伯数字",
                        fact.source,
                        quotes=quotes,
                        scope=table.scope,
                    )
        if not filled and not ledger.open:
            ledger.violate(f"{sheet.title}:rows", "“样本数量”列须有填写内容", "一张表中该列没有任何填写内容", *table.scope.searched_sources, quotes=quotes, scope=table.scope)

    return _each_annual_sheet(doc, rule_text, body, "“样本数量”列各填写内容均含阿拉伯数字")


def annual_rule_5(doc: Original, rule_text: str) -> Proof:
    quotes = ("这三列下的内容均不为空", "“试验项目”、“试验要求”、“试验标准/方法”三列")
    roles = ("试验项目", "试验要求", "试验标准/方法")
    columns = {
        "试验项目": ColumnBindSpec(("试验项目",), exact=True),
        "试验要求": ColumnBindSpec(("试验要求",), exact=True),
        "试验标准/方法": ColumnBindSpec(("试验标准/方法", "试验标准方法"), exact=True),
    }

    def body(ledger: Ledger, carrier: CarrierWorkbook, sheet: Worksheet) -> None:
        table = _annual_table(ledger, carrier, sheet, columns, roles, "表中须有“试验项目”“试验要求”“试验标准/方法”三列", quotes)
        if table is None:
            return
        counted = 0
        for row in table.rows:
            facts = {role: row.fields[role] for role in roles}
            unread = [(role, fact) for role, fact in facts.items() if isinstance(fact, Unread)]
            for role, gap in unread:
                ledger.unread(f"{sheet.title}:r{row.row_index}:{role}", f"第{row.row_index}行“{role}”", gap)
            if unread or not any(present(text_of(fact)) for fact in facts.values()):
                continue
            counted += 1
            for role, fact in facts.items():
                assert isinstance(fact, Read)
                if present(fact.raw):
                    ledger.witness(fact.source)
                else:
                    ledger.blank(f"{sheet.title}:r{row.row_index}:{role}", role, fact.source, quotes=quotes, blank_tokens=_NA, scope=table.scope)
        if not counted and not ledger.open:
            ledger.violate(f"{sheet.title}:rows", "须有试验要求数据行", "一张表中没有任何试验要求数据行", *table.scope.searched_sources, quotes=quotes, scope=table.scope)

    return _each_annual_sheet(doc, rule_text, body, "试验要求栏各数据行的三列均已填写")


__all__ = [
    "MAX_DEFECTS",
    "Ledger",
    "Proof",
    "Table",
    "UnreadableOriginal",
    "annual_rule_1",
    "annual_rule_2",
    "annual_rule_3",
    "annual_rule_4",
    "annual_rule_5",
    "annual_rule_6",
    "capacity_rule_1",
    "capacity_rule_2",
    "capacity_rule_3",
    "capacity_rule_4",
    "capacity_rule_5",
    "capacity_rule_6",
    "decimal_of",
    "display_tolerance",
    "issue_rule_1",
    "issue_rule_2",
    "issue_rule_3",
    "issue_rule_4",
    "parse_deadline_dates",
    "present",
    "scan_table",
    "text_of",
]


# ── L17 零件提交保证书 ─────────────────────────────────────────────────────────────────────────────

PSW_TYPE = PpapDocumentType.PSW
_PSW_MAIN: dict[str, Any] = {"include": ("PSW", "零件提交保证书", "Part Submission Warrant"), "exclude": ("指南", "清单"), "fallback_all": True}
_PSW_LIST: dict[str, Any] = {"include": ("生产件批准交付物文件清单",), "content_anchors": ("生产件批准交付物文件清单",)}
_PSW_EMPTY = frozenset({"", "none", "nan"})
_GLYPH_CHECKED = "☑☒✓✔√"
_PSW_FIELDS: dict[str, tuple[str, ...]] = {
    "零件名称": ("零件名称", "product"),
    "理想汽车零件号": ("理想汽车零件号", "li part number"),
    "供方料号": ("供方料号", "vendor part number", "vendor par"),
    "图纸号": ("图纸号", "drawing number", "shown on drawing number"),
    "模具穴号": ("模具穴号", "tool cavity", "tool cavity #"),
    "工程更改版本": ("工程更改版本", "工程更改", "改版", "change revision", "engineering change revision"),
    "版本日期": ("版本日期", "ec dated"),
    "重量(kg)": ("重量(kg)", "weight (kg)", "weight(kg)", "重量"),
    "街道地址": ("街道地址", "street address"),
    "城市": ("城市", "city"),
    "省": ("省", "province"),
    "国家": ("国家", "country"),
    "顾客名称": ("顾客名称", "customer name", "customer name/customer"),
    "设计开发": ("设计开发", "dre"),
    "采购工程": ("采购工程", "pur"),
    "PTC": ("ptc", "tpm"),
}
_PSW_BELOW = frozenset({"顾客名称", "设计开发", "采购工程", "PTC"})
_SIGNATURE_STOP_LABELS = ("日期", "date", "代表印刷体姓名", "print name", "电话", "phone", "传真", "fax", "职务", "title", "顾客签字", "customer signature", "公司名称", "认可情况")
_RULE_LABELS = {1: "附件列", 2: "重量", 3: "印章", 4: "供应商名称/供应商代码", 5: "签字和盖章", 6: "必填字段", 7: "提交原因", 8: "认可情况", 9: "条件批准日期", 10: "条件批准补充评论"}


@dataclass
class PswView:
    """The main warrant worksheet of one carrier, with merged ranges indexed once."""

    carrier: CarrierWorkbook
    sheet: Worksheet | None
    merges: dict[tuple[int, int], tuple[int, int, int, int]]

    @classmethod
    def of(cls, carrier: CarrierWorkbook) -> PswView:
        sheet: Worksheet | None = None
        if carrier.workbook is not None:
            sheets, _scope = carrier.select_sheets(**_PSW_MAIN)
            sheet = sheets[0] if sheets else None
        merges: dict[tuple[int, int], tuple[int, int, int, int]] = {}
        if sheet is not None:
            for area in sheet.merged_cells.ranges:
                span = (area.min_row, area.min_col, area.max_row, area.max_col)
                for row in range(area.min_row, area.max_row + 1):
                    for col in range(area.min_col, area.max_col + 1):
                        merges[(row, col)] = span
        return cls(carrier, sheet, merges)

    @property
    def ws(self) -> Worksheet:
        assert self.sheet is not None
        return self.sheet

    def span(self, row: int, col: int) -> tuple[int, int, int, int]:
        return self.merges.get((row, col), (row, col, row, col))

    def raw(self, row: int, col: int) -> Any:
        top, left, _bottom, _right = self.span(row, col)
        if top > self.ws.max_row or left > self.ws.max_column:
            return None
        return self.ws.cell(top, left).value

    def text(self, row: int, col: int) -> str:
        value = self.raw(row, col)
        return "" if value is None else str(value)

    def filled(self, row: int, col: int) -> bool:
        return bool(self.text(row, col).strip())

    def source(self, row: int, col: int) -> EvidenceSource:
        top, left, _bottom, _right = self.span(row, col)
        locator = ExcelCell(sheet=self.ws.title, cell=_ref(top, left))
        raw = EvidenceSource(file_version_id=self.carrier.file_version_id, kind="structure", locator=locator, excerpt=self.text(top, left)[:500])
        return self.carrier.translate_source(raw)

    def controls(self, doc: Original) -> list[tuple[int, int, bool]]:
        if self.carrier.source_format == "docx" and self.carrier.docx_map is not None:
            return self.carrier.docx_map.checkbox_controls(self.ws)
        if self.carrier.source_format in {"xlsx", "xlsm"}:
            return DefaultExcelOps().get_checkbox_controls(self.ws, source_path=str(doc.path))
        return []

    def find(self, groups: Sequence[Sequence[str]], *, row_max: int, col_max: int) -> tuple[int, int] | None:
        wanted = [tuple(_label_key(token) for token in group if _label_key(token)) for group in groups]
        for row in range(1, min(self.ws.max_row, row_max) + 1):
            for col in range(1, min(self.ws.max_column, col_max) + 1):
                key = _label_key(self.raw(row, col))
                if key and any(group and all(token in key for token in group) for group in wanted):
                    return row, col
        return None

    def right(self, row: int, col: int, *, reach: int) -> tuple[int, int] | None:
        _top, _left, _bottom, right = self.span(row, col)
        for offset in range(reach + 1):
            column = right + 1 + offset
            if column > self.ws.max_column:
                return None
            if self.filled(row, column):
                return row, column
        return None


def _ref(row: int, col: int) -> str:
    from openpyxl.utils.cell import get_column_letter

    return f"{get_column_letter(col)}{row}"


def _label_key(value: object) -> str:
    return re.sub(r"[\s:：]", "", str(value or "")).lower()


def psw_flat(value: object) -> str:
    return re.sub(r"\s+", "", str(value or "")).lower()


@contextmanager
def open_psw(doc: Original) -> Iterator[tuple[CarrierWorkbook, PswView]]:
    contract = PSW_DOCX_CONTRACT if doc.path.suffix.lower() == ".docx" else None
    with open_for(doc, PSW_TYPE, contract) as carrier:
        yield carrier, (PswView.of(carrier) if carrier.workbook is not None and carrier.issue is None else PswView(carrier, None, {}))


def _no_form(ledger: Ledger, requirement: str, quotes: Sequence[str] = ()) -> None:
    ledger.violate("form", requirement, "未找到零件提交保证书主表", *(ledger.carrier.fallback_source(),), quotes=quotes)


def _psw_structural(doc: Original, rule_text: str, body: Callable[[Ledger, PswView], None], summary: str) -> Proof:
    with open_psw(doc) as (carrier, view):
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="零件提交保证书读取")
        ledger = Ledger(carrier, rule_text)
        if view.sheet is None:
            _no_form(ledger, "须有零件提交保证书")
            return ledger.finish("")
        body(ledger, view)
        return ledger.finish(summary)


# ── L17:1 附件列 ──


def psw_rule_1(doc: Original, rule_text: str) -> Proof:
    quotes = ("对应的“附件”列内容是否为空", "“附件”列")
    columns = {"项目": ColumnBindSpec(("项目",)), "附件": ColumnBindSpec(("附件", "attachment"))}
    with open_psw(doc) as (carrier, _view):
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="零件提交保证书读取")
        ledger = Ledger(carrier, rule_text)
        sheets, scope = carrier.select_sheets(**_PSW_LIST)
        ledger.scope(scope)
        if not sheets:
            ledger.violate("sheet", "须有“生产件批准交付物文件清单”表", "未找到“生产件批准交付物文件清单”表", *scope.searched_sources, quotes=quotes, scope=scope)
            return ledger.finish("")
        table = scan_table(carrier, sheets[0], columns, ("项目", "附件"), stop_tokens=("备注", "remarks"), bands=(2, 1), empty_basis="没有需检查的行")
        ledger.scope(table.scope)
        if not table.found:
            header_defect(ledger, table, "table:header", "表中须有“项目”和“附件”列", quotes=quotes)
            return ledger.finish("")
        checked = 0
        for row in table.rows:
            item, attachment = row.fields["项目"], row.fields["附件"]
            if not isinstance(item, Read) or not present(item.raw, na_blank=False) or compact(item.raw) == "零件认证相关":
                continue
            checked += 1
            if isinstance(attachment, Unread):
                ledger.unread(f"r{row.row_index}:attachment", f"第{row.row_index}行“附件”", attachment)
            elif isinstance(attachment, Read):
                if present(attachment.raw, na_blank=False):
                    ledger.witness(attachment.source)
                else:
                    ledger.blank(f"r{row.row_index}:attachment", "附件", attachment.source, quotes=quotes, scope=table.scope)
        if not checked and not ledger.open:
            ledger.violate("rows", "“生产件批准交付物文件清单”须有需检查的行", "没有任何需检查的行", *table.scope.searched_sources, quotes=quotes, scope=table.scope)
        return ledger.finish("清单中除“零件认证相关”行外，各行“附件”均不为空")


# ── L17:2 重量 ──


def _displayed_text(view: PswView, fact: Read[Any]) -> str:
    raw = fact.raw
    locator = fact.source.locator
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not isinstance(locator, ExcelCell) or view.carrier.source_format not in {"xlsx", "xlsm", "xls"}:
        return str(raw or "")
    try:
        number_format = str(view.ws[locator.cell].number_format).split(";", 1)[0]
    except Exception:
        return str(raw)
    if number_format.lower() in {"", "general", "@"} or "%" in number_format or not re.search(r"[0#?]", number_format):
        return str(raw)
    decimals = re.search(r"\.([0#?]+)", number_format)
    return f"{raw:.{len(decimals.group(1)) if decimals else 0}f}"


def psw_rule_2(doc: Original, rule_text: str) -> Proof:
    quotes = ("数值恰好保留小数点后四位", "“重量”对应的内容须为数值", "“重量”")
    aliases = _PSW_FIELDS["重量(kg)"]

    def body(ledger: Ledger, view: PswView) -> None:
        facts, scope = view.carrier.bind_fields(view.ws, {"重量": FieldBindSpec(aliases, directions=("right",), max_offset=10)}, max_rows=60, max_cols=30)
        ledger.scope(scope)
        fact = facts["重量"]
        if isinstance(fact, Unread):
            ledger.unread("weight", "字段“重量”", fact)
        elif isinstance(fact, MissingSlot):
            ledger.violate("weight", "须有“重量”字段", "未找到“重量”字段", *fact.searched.searched_sources, quotes=quotes, scope=fact.searched)
        else:
            shown = _displayed_text(view, fact).replace("\n", "").replace("\r", "").strip()
            hit = re.search(r"[-+]?\d+(?:\.\d+)?", shown.replace(",", ""))
            if hit is None:
                ledger.violate("weight", "“重量”须为数值", f"重量字段非数值，识别值={shown or '空'}", fact.source, quotes=quotes, scope=scope)
            else:
                number = hit.group(0)
                places = len(number.split(".", 1)[1]) if "." in number else 0
                if places == 4:
                    ledger.witness(fact.source)
                else:
                    ledger.violate("weight", "“重量”数值须恰好保留小数点后四位", f"重量小数位数应为4位，识别值={number}，小数位={places}", fact.source, quotes=quotes, scope=scope)

    return _psw_structural(doc, rule_text, body, "“重量”为数值且保留小数点后四位")


# ── L17:4 / L17:6 供应商名称/供应商代码 ──


def _supplier(carrier: CarrierWorkbook, view: PswView) -> tuple[Table, Read[Any] | None]:
    columns = {
        "供应商": ColumnBindSpec(("供应商名称/供应商代码", "organization name&vendor code", "organization name & vendor code")),
        "顾客": ColumnBindSpec(("顾客名称", "customer name")),
    }
    table = scan_table(carrier, view.ws, columns, ("供应商",), stop_tokens=("街道地址", "street address", "材料报告", "materials reporting"), bands=(2, 1), empty_basis="没有供应商信息行")
    value: Read[Any] | None = None
    for row in table.rows:
        fact = row.fields["供应商"]
        text = psw_flat(fact.raw) if isinstance(fact, Read) else ""
        if not isinstance(fact, Read) or text in _PSW_EMPTY or ("organizationname" in text and "vendorcode" in text):
            continue
        value = fact
        break
    return table, value


def psw_rule_4(doc: Original, rule_text: str) -> Proof:
    quotes = ("“总公司名称/代码”这种格式", "“供应商名称/供应商代码”")

    def body(ledger: Ledger, view: PswView) -> None:
        table, value = _supplier(view.carrier, view)
        ledger.scope(table.scope)
        if not table.found:
            header_defect(ledger, table, "table:header", "须有“供应商名称/供应商代码”字段", quotes=quotes)
            return
        if value is None:
            unread = next((fact for row in table.rows for fact in row.fields.values() if isinstance(fact, Unread)), None)
            if unread is not None:
                ledger.unread("supplier", "“供应商名称/供应商代码”", unread)
            else:
                ledger.violate("supplier", "“供应商名称/供应商代码”须填写", "供应商名称/供应商代码字段为空", *table.scope.searched_sources, quotes=quotes, scope=table.scope)
            return
        text = str(value.raw)
        parts = [part.strip() for part in text.split("/") if part.strip()]
        if "/" in text and len(parts) == 2:
            ledger.witness(value.source)
        else:
            ledger.violate(
                "supplier", "“供应商名称/供应商代码”须为“总公司名称/代码”格式", f"供应商名称/供应商代码格式错误，识别值={''.join(text.split())}", value.source, quotes=quotes, scope=table.scope
            )

    return _psw_structural(doc, rule_text, body, "“供应商名称/供应商代码”为“总公司名称/代码”格式")


def psw_rule_6(doc: Original, rule_text: str) -> Proof:
    quotes = ("的内容均不为空则通过", "“零件名称”、“理想汽车零件号”")
    specs = {
        role: FieldBindSpec(aliases, directions=("right", "below") if role in _PSW_BELOW else ("right",), max_offset=2 if role in _PSW_BELOW else 12, stop_labels=("经授权的供方代表签字",))
        for role, aliases in _PSW_FIELDS.items()
    }

    def body(ledger: Ledger, view: PswView) -> None:
        facts, scope = view.carrier.bind_fields(view.ws, specs, max_rows=120, max_cols=45)
        ledger.scope(scope)
        for role in _PSW_FIELDS:
            check_filled(ledger, role, facts[role], base=f"field:{role}", na_blank=False, quotes=(f"“{role}”",) + quotes, scope=scope)
        table, value = _supplier(view.carrier, view)
        ledger.scope(table.scope)
        if table.found and value is None:
            unread = next((fact for row in table.rows for fact in row.fields.values() if isinstance(fact, Unread)), None)
            if unread is not None:
                ledger.unread("supplier", "“供应商名称/供应商代码”", unread)
            else:
                ledger.violate("supplier", "“供应商名称/供应商代码”须填写", "供应商名称/供应商代码字段为空", *table.scope.searched_sources, quotes=quotes, scope=table.scope)
        elif value is not None:
            ledger.witness(value.source)

    return _psw_structural(doc, rule_text, body, "必填字段内容均不为空")


# ── L17:7 提交原因 ──

_OTHER_LABEL = re.compile(r"其他\s*[-—:：]?\s*请在下方说明|other\s*[-:]?\s*specify\s*below", re.I)
_SUBMISSION_STOPS = ("提交结果", "submission results", "供方声明", "declaration", "认可情况", "warrant disposition", *_SIGNATURE_LABELS)


def _region_source(view: PswView, region: str) -> EvidenceSource:
    left, top, right, bottom = range_boundaries(region)
    locator = ExcelRange(sheet=view.ws.title, start=_ref(top, left), end=_ref(bottom, right))
    return view.carrier.translate_source(EvidenceSource(file_version_id=view.carrier.file_version_id, kind="structure", locator=locator))


def _submission_native(view: PswView, doc: Original) -> tuple[dict[str, object], list[tuple[int, int]], str | None]:
    region = _field_region(view.ws, ("提交原因", "reason for submission"), _SUBMISSION_STOPS, block=True)
    if region is None:
        return {}, [], None
    left, top, right, bottom = range_boundaries(region)
    facts: dict[str, object] = {"submission_any_checked": False, "submission_other_present": False}
    cells: list[tuple[int, int]] = []
    for row, column, checked in view.controls(doc):
        if left <= column <= right and top <= row <= bottom and checked:
            facts["submission_any_checked"] = True
            cells.append((row, column))
    ws = view.ws
    for line in ws[region]:
        for cell in line:
            if cell.data_type == "e":
                facts["submission_other_present"] = None
                continue
            text = str(cell.value or "")
            if any(mark in text for mark in _GLYPH_CHECKED):
                facts["submission_any_checked"] = True
                cells.append((cell.row, cell.column))
            label = _OTHER_LABEL.search(text)
            if label is None:
                continue
            top_row, left_col, bottom_row, right_col = view.span(cell.row, cell.column)
            positions = [(cell.row, right_col + 1), (bottom_row + 1, cell.column)]
            notes = [text[label.end() :]]
            for number, column in positions:
                if left <= column <= right and top <= number <= bottom:
                    candidate = ws.cell(number, column)
                    if candidate.data_type == "e":
                        facts["submission_other_present"] = None
                    else:
                        notes.append(str(candidate.value or ""))
            if any(_OTHER_LABEL.sub("", value).strip(" \r\n:-：—_/□☐") for value in notes):
                facts["submission_other_present"] = True
                cells.append((cell.row, cell.column))
    return facts, cells, region


def _settle(
    ledger: Ledger,
    base: str,
    requirement: str,
    status: str,
    reason: str,
    sources: Sequence[EvidenceSource | None],
    *,
    quotes: Sequence[str],
    label: str,
) -> None:
    """Fold one decided predicate into the ledger: a defect, an open reading, or a witnessed pass."""
    cleaned = ledger.clean(sources)
    if status == "PASS":
        if cleaned:
            ledger.witness(*cleaned)
        else:
            ledger.gap(base, label, "未取得可追溯的原件事实，不能判为通过")
    elif status == "NG":
        ledger.violate(base, requirement, reason, *cleaned, quotes=quotes, scope=ReadScope(total=1, checked=1, searched_sources=cleaned))
    else:
        ledger.gap(base, label, reason, *cleaned)


def _excel_region_ocr(doc: Original, view: PswView, region: str, audit: AuditInput) -> tuple[dict[str, object], list[EvidenceSource]]:
    """Whole-field OCR of an Excel region that holds drawn graphics (a printed tick the cells do not state)."""
    from documents.excel.visual import has_region_graphics, renderable_xlsx

    suffix = doc.path.suffix.lower()
    if suffix not in {".xlsx", ".xlsm", ".xls"}:
        return {}, []
    normalized = renderable_xlsx(doc.content)
    if not normalized.startswith(b"PK") or not has_region_graphics(normalized, sheet_name=view.ws.title, cell_range=region):
        return {}, []
    sources: list[EvidenceSource] = []

    def witness(locator: Any, excerpt: str, *, visual: bool = False) -> None:
        sources.append(evidence_source(locator.get("file_version_id") or audit.audit_id, locator, excerpt, visual=visual))

    cache = cast(dict[Any, Any], doc.read_cache)
    facts = observe_excel_region(audit, view.ws, region, PSW_RULE_FIELDS[7], ("提交原因", "reason for submission"), cache=cache, witness=witness, whole_field=True)
    return facts, sources


def psw_audit_input(doc: Original, batch: GroupContextInput | None) -> AuditInput:
    known = batch.by_audit_id.get(doc.file_version_id) if batch is not None else None
    metadata = dict(known.file_metadata or {}) if known is not None else {}
    return AuditInput(audit_id=doc.file_version_id, file_url=str(doc.path), file_metadata=metadata)


def _psw_structural_7(doc: Original, batch: GroupContextInput | None, rule_text: str) -> Proof:
    quotes = ("“提交原因”区域的选项至少有一个选项被选中", "“其他-请在下方说明”下的内容不为空")

    def body(ledger: Ledger, view: PswView) -> None:
        facts, cells, region = _submission_native(view, doc)
        if region is None:
            ledger.gap("region", "“提交原因”区域", "无法确定“提交原因”的完整区域", view.carrier.fallback_source())
            return
        extra: list[EvidenceSource] = []
        if True not in facts.values():
            more, extra = _excel_region_ocr(doc, view, region, psw_audit_input(doc, batch))
            facts.update(more)
        decided = evaluate_psw_observation(7, facts)
        cited = [view.source(row, col) for row, col in dict.fromkeys(cells)] or [_region_source(view, region)]
        _settle(ledger, "reason", "“提交原因”区域至少一个选项被选中，或“其他-请在下方说明”下有内容", decided.status, decided.suggestions, [*cited, *extra], quotes=quotes, label="“提交原因”的勾选")

    return _psw_structural(doc, rule_text, body, "“提交原因”区域至少有一个选项被选中，或“其他”说明不为空")


# ── L17:8 / 9 / 10 认可情况 ──


def _glyph_option(text: str) -> str:
    flat = re.sub(r"\s+", "", text).lower()
    ordinary = re.sub(r"条件批准|conditional(?:approved)?", "", flat)
    options = [
        name
        for name, found in (
            ("conditional", "条件批准" in flat or "conditional" in flat),
            ("rejected", "拒绝" in flat or "rejected" in flat),
            ("approved", "批准" in ordinary or "approved" in ordinary),
        )
        if found
    ]
    return options[0] if len(options) == 1 else "unknown"


def _classify_control(view: PswView, checked_row: int, checked_col: int, disposition_row: int) -> tuple[str, list[tuple[int, int]]]:
    """Bind a control to the nearest option label; column numbers carry no meaning."""
    ws = view.ws
    choices: list[tuple[int, str, tuple[int, int]]] = []
    for row in ws.iter_rows(min_row=max(1, disposition_row - 1), max_row=disposition_row + 2, max_col=min(ws.max_column, 30)):
        for cell in row:
            text = _label_key(cell.value)
            ordinary = re.sub(r"条件批准|conditional(?:approved)?", "", text)
            options = [
                name
                for name, found in (
                    ("conditional", "条件批准" in text or "conditional" in text),
                    ("rejected", "拒绝" in text or "rejected" in text),
                    ("approved", "批准" in ordinary or "approved" in ordinary),
                )
                if found
            ]
            if len(options) != 1:
                continue
            top, left, bottom, right = view.span(cell.row, cell.column)
            row_distance = max(top - checked_row, checked_row - bottom, 0)
            col_distance = max(left - checked_col, checked_col - right, 0)
            if row_distance <= 1 and col_distance <= 3:
                choices.append((row_distance * 10 + col_distance, options[0], (cell.row, cell.column)))
    if not choices:
        return "unknown", []
    nearest = min(item[0] for item in choices)
    matched = [item for item in choices if item[0] == nearest]
    if len({item[1] for item in matched}) != 1:
        return "unknown", []
    return matched[0][1], [item[2] for item in matched]


def _disposition(view: PswView, doc: Original) -> tuple[str, list[tuple[int, int]], int | None]:
    found = view.find((("认可", "情况"), ("warrant", "disposition")), row_max=120, col_max=25)
    if found is None:
        return "missing_field", [], None
    disposition_row = found[0]
    ws = view.ws
    row_min, row_max = max(1, disposition_row - 2), min(ws.max_row, disposition_row + 3)
    checks = [(row, col) for row, col, checked in view.controls(doc) if checked and row_min <= row <= row_max]
    glyphs: list[tuple[int, int, str]] = []
    for line in ws.iter_rows(min_row=row_min, max_row=row_max, max_col=min(ws.max_column, 30)):
        for cell in line:
            if cell.data_type == "e":
                continue
            segments = re.findall(r"([☑☒✓✔√□☐])([^☑☒✓✔√□☐]*)", str(cell.value or ""))
            glyphs.extend((cell.row, cell.column, text) for mark, text in segments if mark not in "□☐" and (cell.row, cell.column) not in checks)
    if len(checks) + len(glyphs) != 1:
        return "invalid_selection", [*checks, *[glyph[:2] for glyph in glyphs]], disposition_row
    if glyphs:
        row, col, text = glyphs[0]
        option = _glyph_option(text)
        if option != "unknown":
            return option, [(row, col)], disposition_row
        checks = [(row, col)]
    option, labels = _classify_control(view, checks[0][0], checks[0][1], disposition_row)
    return option, [*checks, *labels], disposition_row


def _submission_results(view: PswView, controls: Sequence[tuple[int, int, bool]]) -> tuple[bool | None, list[tuple[int, int]]]:
    """Each required result owns its mark; an adjacent option cannot lend one."""
    ws = view.ws
    aliases = {
        "dimension": ("尺寸测量", "dimensionalmeasurement"),
        "appearance": ("外观标准", "appearancecriteria"),
        "material": ("材料和功能试验", "材料及功能试验", "materialandfunctionaltests", "materialfunctionaltests"),
        "statistics": ("统计过程数据", "statisticalprocesspackage", "statisticalprocessdata"),
    }
    labels: dict[str, Any] = {}
    required = (*aliases, "yes")
    overall = []
    for row in ws.iter_rows(max_row=min(ws.max_row, 200), max_col=min(ws.max_column, 60)):
        for cell in row:
            text = _label_key(cell.value)
            if "这些结果均满足" in text or "theseresult" in text and "meetall" in text:
                overall.append(cell)
            for name, options in aliases.items():
                if any(option in text for option in options):
                    if name in labels:
                        return None, []
                    labels[name] = cell
    if len(overall) != 1 or any(name not in labels for name in aliases):
        return None, []
    anchor = overall[0]
    touched = [(anchor.row, anchor.column)]
    for row in ws.iter_rows(min_row=anchor.row, max_row=anchor.row + 1, min_col=anchor.column, max_col=min(ws.max_column, anchor.column + 15)):
        for cell in row:
            text = re.sub(r"^[☑☒✓✔√□☐\s]+", "", str(cell.value or "")).strip().casefold()
            option = "yes" if text in {"是", "yes", "是yes"} else "no" if text in {"否", "no", "否no"} else None
            if option is not None:
                if option in labels:
                    return None, touched
                labels[option] = cell
    if "yes" not in labels or max(cell.row for cell in labels.values()) - min(cell.row for cell in labels.values()) > 20:
        return None, touched
    observations: dict[str, list[bool]] = {name: [] for name in labels}
    for name, cell in labels.items():
        touched.append((cell.row, cell.column))
        marks = re.findall(r"[☑☒✓✔√□☐]", str(cell.value or ""))
        if len(marks) == 1:
            observations[name].append(marks[0] not in "□☐")
    for number, column, checked in controls:
        candidates = []
        for name, cell in labels.items():
            top, left, bottom, right = view.span(cell.row, cell.column)
            row_distance = max(top - number, number - bottom, 0)
            col_distance = max(left - column, column - right, 0)
            if row_distance <= 1 and col_distance <= 3:
                candidates.append((row_distance * 10 + col_distance, name))
        if not candidates:
            continue
        best = min(distance for distance, _ in candidates)
        owners = [name for distance, name in candidates if distance == best]
        if len(owners) == 1:
            touched.append((number, column))
            observations[owners[0]].append(checked)
    values = [set(observations[name]) for name in required]
    if any(value == {False} for value in values):
        return False, touched
    return (True if all(value == {True} for value in values) else None), touched


def _approval_date(view: PswView, disposition_row: int) -> tuple[date | str | None, tuple[int, int] | None]:
    ws = view.ws
    candidates: list[tuple[str, tuple[int, int]]] = []
    seen: set[tuple[int, int]] = set()
    row_min, row_max = max(1, disposition_row), min(ws.max_row, disposition_row + 8)
    col_min = max(10, ws.max_column - 10)

    def push(pos: tuple[int, int]) -> None:
        if pos not in seen:
            seen.add(pos)
            candidates.append((view.text(*pos), pos))

    label = view.find((("日期",), ("date",)), row_max=row_max, col_max=ws.max_column)
    if label is not None and label[0] >= row_min and label[1] >= col_min:
        right = view.right(label[0], label[1], reach=8)
        if right is not None:
            push(right)
        for row in range(label[0], min(ws.max_row, label[0] + 2) + 1):
            for col in range(max(1, label[1] - 1), min(ws.max_column, label[1] + 8) + 1):
                if (row == label[0] and col <= label[1]) or not view.filled(row, col):
                    continue
                push((row, col))
    for row in range(row_min, row_max + 1):
        for col in range(col_min, ws.max_column + 1):
            if view.filled(row, col) and view.span(row, col)[:2] == (row, col):
                push((row, col))
    invalid = False
    for value, position in candidates:
        parsed = _parse_psw_date(value)
        if isinstance(parsed, date):
            return parsed, position
        invalid = invalid or parsed == "invalid"
    return ("invalid" if invalid else None), None


def _parse_psw_date(value: object) -> date | str | None:
    parsed = normalize_excel_date(value)
    if parsed is not None:
        return parsed
    text = str(value or "").replace("\n", "").replace("\r", "").strip()
    if not text:
        return None
    invalid = False
    for pattern in (r"(20\d{2})\D{0,3}(1[0-2]|0?[1-9])\D{0,3}(3[01]|[12]\d|0?[1-9])", r"(20\d{2})[./-](1[0-2]|0?[1-9])[./-](3[01]|[12]\d|0?[1-9])"):
        match = re.search(pattern, text)
        if not match:
            continue
        year, month, day = (int(group) for group in match.groups())
        try:
            return datetime(year, month, day).date()
        except ValueError:
            invalid = True
    return "invalid" if invalid else None


def _disposition_guard(ledger: Ledger, view: PswView, doc: Original, quotes: Sequence[str]) -> tuple[str, list[EvidenceSource], int | None] | None:
    """The shared first steps of rules 8-10; ``None`` when the disposition itself already decided the clause."""
    kind, checks, row = _disposition(view, doc)
    cited = [view.source(r, c) for r, c in dict.fromkeys(checks)]
    if kind == "missing_field":
        ledger.violate("disposition", "须有“认可情况”字段", "未找到“认可情况”字段", view.carrier.fallback_source(), quotes=quotes)
        return None
    if kind == "invalid_selection":
        ledger.violate("selection", "“认可情况”须有且仅有一个选项被勾选", "“认可情况”需且仅需勾选一个选项", *(cited or [view.carrier.fallback_source()]), quotes=quotes)
        return None
    if kind == "unknown":
        ledger.gap("option", "“认可情况”的勾选项", "无法确定控件对应的“认可情况”选项", *cited)
        return None
    return kind, cited, row


def _psw_native_8(doc: Original, rule_text: str) -> Proof:
    quotes = ("“认可情况”字段是否有且仅有一个选项被勾选", "“批准”选项被勾选时", "“认可情况”")

    def body(ledger: Ledger, view: PswView) -> None:
        guard = _disposition_guard(ledger, view, doc, quotes)
        if guard is None:
            return
        kind, cited, _row = guard
        if kind != "approved":
            ledger.witness(*cited)
            return
        decided, touched = _submission_results(view, view.controls(doc))
        extra = [view.source(r, c) for r, c in dict.fromkeys(touched)]
        if decided is True:
            ledger.witness(*cited, *extra)
        elif decided is None:
            ledger.gap("results", "“提交结果”的勾选", "无法将提交结果的全部选项与各自的勾选状态绑定", *cited, *extra)
        else:
            ledger.violate("results", "“批准”时“提交结果”各项及“是”均须勾选", "“批准”状态下提交结果勾选不完整", *cited, *extra, quotes=quotes)

    return _psw_structural(doc, rule_text, body, "“认可情况”勾选符合要求")


def _psw_native_9(doc: Original, rule_text: str, *, today: date | None = None) -> Proof:
    quotes = ("继续识别文件右下角日期和当前日期是否在3个月之内", "“条件批准”")

    def body(ledger: Ledger, view: PswView) -> None:
        guard = _disposition_guard(ledger, view, doc, quotes)
        if guard is None:
            return
        kind, cited, row = guard
        if kind != "conditional" or row is None:
            ledger.witness(*cited)
            return
        found, position = _approval_date(view, row)
        located = [view.source(*position)] if position is not None else []
        if found is None:
            ledger.gap("date", "条件批准日期", "无法识别条件批准日期", *cited)
        elif not isinstance(found, date):
            ledger.violate("date", "条件批准日期须为有效日期", "无法识别条件批准日期：日期无效", *cited, *located, quotes=quotes)
        else:
            delta = ((today or datetime.now().date()) - found).days
            if 0 <= delta <= 92:
                ledger.witness(*cited, *located)
            else:
                ledger.violate("date", "条件批准日期须在3个月之内", f"条件批准日期{found.isoformat()}超出3个月", *cited, *located, quotes=quotes)

    return _psw_structural(doc, rule_text, body, "条件批准日期在3个月之内")


def _psw_native_10(doc: Original, rule_text: str) -> Proof:
    quotes = ("补充评论内容须不为空", "“条件批准”")

    def body(ledger: Ledger, view: PswView) -> None:
        guard = _disposition_guard(ledger, view, doc, quotes)
        if guard is None:
            return
        kind, cited, _row = guard
        if kind != "conditional":
            ledger.witness(*cited)
            return
        facts, scope = view.carrier.bind_fields(view.ws, {"补充评论": FieldBindSpec(("补充评论", "comments"), directions=("right",), max_offset=20)}, max_rows=120, max_cols=45)
        fact = facts["补充评论"]
        ledger.scope(scope)
        if isinstance(fact, Unread):
            ledger.unread("comments", "补充评论", fact)
        elif isinstance(fact, MissingSlot):
            ledger.violate("comments", "条件批准须填写补充评论", "条件批准需填写补充评论", *cited, *fact.searched.searched_sources, quotes=quotes, scope=fact.searched)
        elif psw_flat(fact.raw) in _PSW_EMPTY:
            ledger.violate("comments", "条件批准须填写补充评论", "条件批准需填写补充评论", *cited, fact.source, quotes=quotes, scope=scope)
        else:
            ledger.witness(*cited, fact.source)

    return _psw_structural(doc, rule_text, body, "条件批准时补充评论不为空")


# ── L17:3 / 5 印章与签字（原件图像事实）──────────────────────────────────────────────────────────


def _native_signature(view: PswView, region: str | None = None) -> tuple[bool | None, list[tuple[int, int]]]:
    """Whether the signature field holds written content in its own cells (a printed name or ``/`` is not a signature)."""
    ws = view.ws
    region = region or _field_region(ws, _SIGNATURE_LABELS, _SIGNATURE_STOPS)
    if region is None:
        return None, []
    values = []
    unknown = False
    cells: list[tuple[int, int]] = []
    for row in ws[region]:
        for cell in row:
            cells.append((cell.row, cell.column))
            if cell.data_type == "e":
                unknown = True
                continue
            text = _compact_psw(cell.value)
            for label in _SIGNATURE_LABELS:
                if text.startswith(_compact_psw(label)):
                    text = text.removeprefix(_compact_psw(label))
            if text and text not in {"/", "na", "n/a", "none", "nan"} and re.fullmatch(r"[_\-—.]+", text) is None:
                values.append(text)
    return (None if unknown else bool(values)), cells


def _compact_psw(value: object) -> str:
    return re.sub(r"[\s:：()（）]", "", str(value or "")).casefold()


def _kinds(sources: Iterable[EvidenceSource]) -> str:
    kinds = {source.kind for source in sources}
    return "both" if len(kinds) == 2 else next(iter(kinds), "none")


def _with_evidence(proof: Proof, doc: Original, rule_no: int, *, prepared: str, strategies: Sequence[str] = (), diagnostics: Sequence[EvidenceDiagnostic] = ()) -> PreparedProof:
    """Attach this clause's evidence provenance to a proof; the cited sources stay the proof's own."""
    body = proof.proof if isinstance(proof, PreparedProof) else proof
    previous = proof.evidence if isinstance(proof, PreparedProof) and proof.evidence is not None else None
    sources = body.cited_sources()
    suffix = doc.path.suffix.lower().lstrip(".")
    fmt: Any = suffix if suffix in {"xlsx", "xls", "xlsm", "pdf", "docx"} else "xlsx"
    evidence = AuditEvidence(
        required=required_psw_evidence(rule_no),
        used=cast(Any, _kinds(sources)),
        source_format=fmt,
        prepared_format=cast(Any, prepared),
        conversion_strategies=tuple(strategies) or (previous.conversion_strategies if previous is not None else ()),
        sources=sources,
        diagnostics=(*(previous.diagnostics if previous is not None else ()), *diagnostics),
    )
    return PreparedProof(proof=body, evidence=evidence)


def _excel_visual(doc: Original, view: PswView, rule_no: int, audit: AuditInput) -> tuple[Any, list[EvidenceSource]]:
    """Stamp and signature facts of an Excel original: native cells where they decide, the rendered region otherwise."""
    from documents.excel.visual import has_region_graphics, renderable_xlsx

    original = doc.content
    normalized = renderable_xlsx(original)
    facts: dict[str, Any] = dict.fromkeys(PSW_RULE_FIELDS[rule_no])
    sources: list[EvidenceSource] = []
    cache = cast(dict[Any, Any], doc.read_cache)
    digest = hashlib.sha256(original).hexdigest()
    expected = (audit.file_metadata or {}).get("source_sha256") or (audit.file_metadata or {}).get("sha256")
    if (expected and expected != digest) or cache.get("source_sha256", digest) != digest:
        raise ValueError("Frozen Excel identity changed")
    cache["source_sha256"] = digest

    def witness(locator: Any, excerpt: str, *, visual: bool = False) -> None:
        source = evidence_source(locator.get("file_version_id") or audit.audit_id, locator, excerpt, visual=visual)
        if source.kind == "structure" and isinstance(source.locator, ExcelRange):
            source = source.model_copy(update={"excerpt": ""})  # a region note is the reader's wording, not the cells' text
        if source not in sources:
            sources.append(source)

    def read(target: Worksheet, labels: tuple[str, ...], stops: tuple[str, ...], fields: dict[str, str], *, signature: bool = False) -> dict[str, object]:
        region = _field_region(target, labels, stops, block=not signature)
        if not normalized.startswith(b"PK"):
            return dict.fromkeys(fields)
        if region is None:
            if has_region_graphics(normalized, sheet_name=target.title, cell_range=None):
                return observe_excel_region(audit, target, None, fields, (*labels, *_SIGNATURE_LABELS), cache=cache, witness=witness, whole_field=True)
            region = f"A1:{get_column_letter(target.max_column)}{target.max_row}"
            if signature:
                return dict.fromkeys(fields)
        if has_region_graphics(normalized, sheet_name=target.title, cell_range=region):
            return observe_excel_region(audit, target, region, fields, labels, cache=cache, witness=witness, whole_field=True)
        locator = {
            "kind": "xlsx_field",
            "sheet": target.title,
            "cell_range": region,
            "source_sha256": digest,
            "file_version_id": str((audit.file_metadata or {}).get("file_version_id") or audit.audit_id),
        }
        if signature:
            value, cells = _native_signature(PswView(view.carrier, target, view.merges), region)
            excerpt = "；".join(str(target.cell(row, col).value) for row, col in cells if target.cell(row, col).value not in (None, ""))
        else:
            value, excerpt = False, "完整区域未包含图形印章对象"
        witness(locator, excerpt)
        return dict.fromkeys(fields, value)

    sheet = view.ws
    if rule_no == 5:
        fields = {"authorized_signature_present": PSW_RULE_FIELDS[5]["authorized_signature_present"]}
        facts.update(read(sheet, _SIGNATURE_LABELS, _SIGNATURE_STOPS, fields, signature=True))
        if facts["authorized_signature_present"] is False:
            return evaluate_psw_observation(rule_no, facts), sources
    stamp_fields = {field: text for field, text in PSW_RULE_FIELDS[rule_no].items() if field in {"psw_stamp_present", "psw_stamp_ends_with_company"}}
    facts.update(read(sheet, _STAMP_LABELS, _STAMP_STOPS, stamp_fields))
    decision = evaluate_psw_observation(rule_no, facts)
    if rule_no == 3 and decision.status == "UNABLE":
        declarations, _scope = view.carrier.select_sheets(include=("部门章授权声明",))
        visible = [item for item in declarations if item.sheet_state == "visible"]
        facts["authorization_table_present"] = bool(visible)
        if len(visible) == 1:
            facts.update(read(visible[0], _STAMP_LABELS, (), {"authorization_company_stamp_present": PSW_RULE_FIELDS[3]["authorization_company_stamp_present"]}))
        decision = evaluate_psw_observation(rule_no, facts)
    return decision, sources


def _excel_visual_rule(doc: Original, batch: GroupContextInput | None, rule_no: int, rule_text: str, quotes: Sequence[str], requirement: str) -> Proof:
    def body(ledger: Ledger, view: PswView) -> None:
        decision, sources = _excel_visual(doc, view, rule_no, psw_audit_input(doc, batch))
        _settle(ledger, f"rule-{rule_no}", requirement, decision.status, decision.suggestions, sources, quotes=quotes, label=_RULE_LABELS[rule_no])

    proof = _psw_structural(doc, rule_text, body, requirement)
    return _with_evidence(
        proof,
        doc,
        rule_no,
        prepared="png" if any(source.kind == "visual" for source in cast(Any, proof.proof if isinstance(proof, PreparedProof) else proof).cited_sources()) else doc.path.suffix.lower().lstrip("."),
    )


_NO_GRAPHICS = {"psw_stamp_ends_with_company": False, "authorization_table_present": False, "authorization_company_stamp_present": False, "psw_stamp_present": False}


def _docx_visual_facts(doc: Original, view: PswView, audit: AuditInput) -> tuple[dict[str, object], list[tuple[tuple[Any, ...], dict[str, Any]]], list[tuple[int, int]]]:
    docx_map = view.carrier.docx_map
    assert docx_map is not None
    digest = hashlib.sha256(doc.content).hexdigest()
    images = []
    for item in docx_map.images:
        payload = base64.b64decode(item.data_url.split(",", 1)[-1], validate=True)
        with Image.open(BytesIO(payload)) as original:
            width, height = original.size
            if width * height > 12_000_000:
                raise VisualFactsUnavailable("原件图像超出本次有界读取范围，尚不能确认视觉事实。")
            original.load()
            output = BytesIO()
            original.convert("RGB").save(output, format="PNG")
        images.append(
            OcrImage(
                output.getvalue(),
                {
                    "kind": "docx_image",
                    "part": item.evidence.source.part,
                    "path": item.evidence.source.path,
                    "file_version_id": audit.audit_id,
                    "source_sha256": digest,
                    "coordinate_system": "image_pixels",
                    "bbox": [0, 0, width, height],
                    "scope": "docx:psw",
                    "context": True,
                },
                width,
                height,
            )
        )
    fields = {field: text for number in (3, 5) for field, text in PSW_RULE_FIELDS[number].items()}
    paragraphs: list[WordParagraphBlock] = []

    def visit(blocks: Sequence[Any]) -> None:
        for block in blocks:
            if isinstance(block, WordParagraphBlock):
                if block.text.strip():
                    paragraphs.append(block)
            elif isinstance(block, WordTableBlock):
                for cell in block.cells:
                    if cell.origin:
                        visit(cell.blocks)

    word = docx_map.document
    visit((*word.blocks, *word.headers, *word.footers))
    native_text = "\n".join(f"{block.source.part}:{block.source.path}: {block.text}" for block in paragraphs)
    observed: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    facts = observe_ocr_images(images, fields, lambda *args, **kwargs: observed.append((args, kwargs)), context=native_text)
    signature, cells = _native_signature(view)
    native_cells: list[tuple[int, int]] = []
    if signature is True:
        facts["authorized_signature_present"] = True
        native_cells = cells
    return facts, observed, native_cells


def _docx_visual_rule(doc: Original, batch: GroupContextInput | None, rule_no: int, rule_text: str, quotes: Sequence[str], requirement: str) -> Proof:
    with open_psw(doc) as (carrier, view):
        ledger = Ledger(carrier, rule_text)
        if carrier.issue is not None or view.sheet is None or carrier.docx_map is None:
            reason = carrier.issue.reason if carrier.issue is not None else "DOCX 未找到零件提交保证书主表"
            ledger.gap(f"rule-{rule_no}", _RULE_LABELS[rule_no], reason + "，无法定位视觉证据", carrier.fallback_source())
            ledger.diagnostics.append(EvidenceDiagnostic(code="psw.structure.insufficient", stage="structure", severity="warning", message="DOCX 结构不足，无法定位 PSW 视觉证据。"))
            return ledger.finish("")
        docx_map = carrier.docx_map
        audit = psw_audit_input(doc, batch)
        if not docx_map.images:
            word = docx_map.document
            if not any(item.kind in {"embedded_image", "drawing"} for item in word.visual_evidence) and _no_opaque_docx_graphics(str(doc.path)):
                decision = evaluate_psw_observation(rule_no, _NO_GRAPHICS)
                _settle(
                    ledger,
                    f"rule-{rule_no}",
                    requirement,
                    decision.status,
                    decision.suggestions,
                    [evidence_source(doc.file_version_id, FileSpan(), "完整原件未包含图形、绘图或内嵌图片。")],
                    quotes=quotes,
                    label=_RULE_LABELS[rule_no],
                )
            else:
                ledger.gap(f"rule-{rule_no}", _RULE_LABELS[rule_no], "未找到可验证的印章或签字事实，请核对原件")
                ledger.diagnostics.append(EvidenceDiagnostic(code="psw.visual.missing", stage="visual", severity="warning", message="DOCX 未找到可验证的内嵌视觉证据；缺少证据不证明缺少印章或签字。"))
            return ledger.finish("")
        cache = cast(dict[Any, Any], doc.read_cache)
        key = ("psw-docx-visual", hashlib.sha256(doc.content).hexdigest())
        if key not in cache:
            try:
                cache[key] = _docx_visual_facts(doc, view, audit)
            except Exception as exc:
                cache[key] = exc
        cached = cache[key]
        if isinstance(cached, Exception):
            return _visual_failure(ledger, cached, rule_no)
        facts, observed, native_cells = cached
        located: list[EvidenceSource] = []
        for args, kwargs in observed:
            raw, excerpt = args
            if raw.get("fact") not in PSW_RULE_FIELDS[rule_no]:
                continue
            locator = docx_map.source_locator(raw["part"], raw["path"]) if raw.get("kind") == "docx_image" else raw
            source = evidence_source(raw.get("file_version_id") or audit.audit_id, locator or FileSpan(), excerpt, visual=bool(kwargs.get("visual")))
            located.append(source.model_copy(update={"source_sha256": raw["source_sha256"]}) if raw.get("source_sha256") else source)
        if rule_no == 5:
            located.extend(view.source(row, col) for row, col in native_cells)
        decision = evaluate_psw_observation(rule_no, facts)
        _settle(ledger, f"rule-{rule_no}", requirement, decision.status, decision.suggestions, located, quotes=quotes, label=_RULE_LABELS[rule_no])
        if decision.status == "UNABLE":
            ledger.diagnostics.append(EvidenceDiagnostic(code="psw.visual.unconfirmed", stage="visual", severity="warning", message="原件视觉事实尚不能确认，请核对原件。"))
        return ledger.finish(requirement)


def _classify_visual_error(error: Exception) -> tuple[str, str]:
    from documents.model_access import ModelUnavailable

    if isinstance(error, VisualFactsUnavailable):
        return "UNABLE", str(error)
    if getattr(error, "status", None) == "UNABLE":
        return "UNABLE", str(getattr(error, "message", error))
    if isinstance(error, ModelUnavailable) and error.code in ModelUnavailable.UNGRANTED:
        return "UNABLE", "当前没有可用的模型，所需原件事实尚未核实。"
    if isinstance(error, ModelUnavailable):
        return "ERR", "原件模型请求失败或结果尚未确认，尚未取得业务结论。"
    return "ERR", "原件读取或检查执行失败，尚未取得业务结论。"


def _visual_failure(ledger: Ledger, error: Exception, rule_no: int) -> Proof:
    """An unavailable model or unreadable image leaves the fact open; any other failure is an execution error."""
    err_status, err_reason = _classify_visual_error(error)
    if err_status == "UNABLE":
        ledger.gap(f"rule-{rule_no}", _RULE_LABELS[rule_no], err_reason)
        ledger.diagnostics.append(EvidenceDiagnostic(code="psw.visual.unconfirmed", stage="visual", severity="warning", message="原件视觉事实尚不能确认，请核对原件。"))
        return ledger.finish("")
    raise UnreadableOriginal(err_reason, None) from error


# ── 原页事实（PDF）─────────────────────────────────────────────────────────────────────────────────

_DATE_MISSING_UNABLE = "条件批准日期为空或无法识别，无法判断；请核对原件。"


def _pdf_source_usable(doc: Original, source: EvidenceSource) -> EvidenceSource:
    """A native observation cites its region; a note that the region's text does not contain is kept without the quotation."""
    locator = source.locator
    if source.kind != "structure" or not isinstance(locator, PdfPage) or locator.region is None or not source.excerpt.strip():
        return source
    try:
        with fitz.open(doc.path) as document:
            page = document[locator.page - 1]
            page.set_rotation(0)
            left, top, right, bottom = locator.region
            held = page.get_text(clip=fitz.Rect(left or 0, top or 0, right if right is not None else page.rect.width, bottom if bottom is not None else page.rect.height))
    except Exception:
        return source.model_copy(update={"excerpt": ""})
    return source if "".join(source.excerpt.split()) in "".join(held.split()) else source.model_copy(update={"excerpt": ""})


def _pdf_page_source(doc: Original) -> EvidenceSource:
    return EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=PdfPage(page=1))


def _pdf_fact_rule(doc: Original, batch: GroupContextInput | None, rule_no: int, rule_text: str, quotes: Sequence[str], requirement: str) -> Proof:
    audit = psw_audit_input(doc, batch)
    observations: list[tuple[dict[str, Any], str, bool]] = []

    def witness(locator: dict[str, object], excerpt: str, *, visual: bool = False) -> None:
        if locator.get("fact") and locator["fact"] not in {*PSW_RULE_FIELDS[rule_no], "psw_reference_content"}:
            return
        observations.append((locator, excerpt, visual))

    cache = cast(dict[Any, Any], doc.read_cache)
    diagnostics: list[EvidenceDiagnostic] = []
    failure: Exception | None = None
    try:
        _facts, result = psw_scope.evaluate_psw_pdf_rule(audit, rule_no, witness, cache, lambda: {})
        status, reason = result.status, result.suggestions
    except VisualFactsUnavailable:
        result = evaluate_psw_observation(rule_no, {})
        status, reason = result.status, result.suggestions
    except Exception as exc:
        failure, status, reason = exc, "ERR", ""
    sources, located = _original_pdf_sources(audit, observations)
    cited = tuple(_pdf_source_usable(doc, source) for source in sources)
    diagnostics.extend(located)
    if failure is not None:
        err_status, err_reason = _classify_visual_error(failure)
        if err_status != "UNABLE":
            raise UnreadableOriginal(err_reason, None) from failure
        status, reason = "UNABLE", err_reason
    if rule_no == 9 and status == "NG" and reason == DATE_MISSING_NG:
        status, reason = "UNABLE", _DATE_MISSING_UNABLE
    if status == "PASS" and (not cited or any(item.blocks_pass for item in diagnostics)):
        status, reason = "UNABLE", "未取得可追溯的原件事实，不能判为通过"
    if status == "UNABLE":
        diagnostics.append(EvidenceDiagnostic(code="psw.visual.fact_unconfirmed", stage="visual", severity="warning", message="原生或OCR模型证据未能确认所需事实，请核对原件。"))
    if status == "PASS":
        proof = ClauseProof(outcomes=(Met(witnesses=cited, summary=requirement),), scope=ReadScope(total=1, checked=1, searched_sources=cited))
    elif status == "NG":
        evidence = cited or (_pdf_page_source(doc),)
        scope = ReadScope(total=1, checked=1, searched_sources=evidence)
        defect = ScopeDefect(point_id=f"rule-{rule_no}", requirement=requirement, observation=reason, rule_quote=quote_clause(rule_text, *quotes), scope=scope, sources=evidence)
        proof = ClauseProof(outcomes=(Violated(defect=defect),), scope=scope)
    else:
        proof = _open_pdf_proof(rule_no, reason, cited)
    visual = any(item[2] for item in observations)
    strategies = ("native_pdf", "ocr_llm") if visual else ("native_pdf",)
    return _with_evidence(proof, doc, rule_no, prepared="pdf", strategies=strategies, diagnostics=diagnostics)


def _open_pdf_proof(rule_no: int, reason: str, sources: Sequence[EvidenceSource]) -> ClauseProof:
    gap = UnreadGap(point_id=f"rule-{rule_no}", scope_label=_RULE_LABELS[rule_no], reason=reason, sources=tuple(sources))
    return ClauseProof(outcomes=(Undetermined(gap=gap),))


# ── L17 分派 ───────────────────────────────────────────────────────────────────────────────────────


def _is(doc: Original, suffix: str) -> bool:
    return doc.path.suffix.lower() == suffix


def psw_rule_3(doc: Original, batch: GroupContextInput | None, rule_text: str) -> Proof:
    quotes = ("如果印章中文字的最后两个字为“公司”，则直接通过", "“部门章授权声明”表格中有公司章则通过", "印章")
    requirement = "保证书印章文字最后两字为“公司”，或有盖有公司章的“部门章授权声明”"
    if _is(doc, ".pdf"):
        return _pdf_fact_rule(doc, batch, 3, rule_text, quotes, requirement)
    if _is(doc, ".docx"):
        return _docx_visual_rule(doc, batch, 3, rule_text, quotes, requirement)
    return _excel_visual_rule(doc, batch, 3, rule_text, quotes, requirement)


def psw_rule_5(doc: Original, batch: GroupContextInput | None, rule_text: str) -> Proof:
    quotes = ("“经授权的供方代表签字”和“盖章”缺一不可", "盖章")
    requirement = "“经授权的供方代表签字”和“盖章”均须提供"
    if _is(doc, ".pdf"):
        return _pdf_fact_rule(doc, batch, 5, rule_text, quotes, requirement)
    if _is(doc, ".docx"):
        return _docx_visual_rule(doc, batch, 5, rule_text, quotes, requirement)
    return _excel_visual_rule(doc, batch, 5, rule_text, quotes, requirement)


def psw_rule_7(doc: Original, batch: GroupContextInput | None, rule_text: str) -> Proof:
    if not _is(doc, ".pdf"):
        return _psw_structural_7(doc, batch, rule_text)
    try:
        structured: Proof | None = _psw_structural_7(doc, batch, rule_text)
    except UnreadableOriginal:
        structured = None
    if structured is not None and (structured.proof if isinstance(structured, PreparedProof) else structured).status == "PASS":
        return structured
    quotes = ("“提交原因”区域的选项至少有一个选项被选中", "“其他-请在下方说明”下的内容不为空")
    return _pdf_fact_rule(doc, batch, 7, rule_text, quotes, "“提交原因”区域至少一个选项被选中，或“其他”说明不为空")


def _fact_or_native(doc: Original, batch: GroupContextInput | None, rule_no: int, rule_text: str, native: Callable[[], Proof], quotes: Sequence[str], requirement: str) -> Proof:
    return _pdf_fact_rule(doc, batch, rule_no, rule_text, quotes, requirement) if _is(doc, ".pdf") else native()


def psw_rule_8(doc: Original, batch: GroupContextInput | None, rule_text: str) -> Proof:
    quotes = ("“认可情况”字段是否有且仅有一个选项被勾选", "“认可情况”")
    return _fact_or_native(doc, batch, 8, rule_text, lambda: _psw_native_8(doc, rule_text), quotes, "“认可情况”须有且仅有一个选项被勾选，“批准”时提交结果须全部勾选")


def psw_rule_9(doc: Original, batch: GroupContextInput | None, rule_text: str, *, today: date | None = None) -> Proof:
    quotes = ("继续识别文件右下角日期和当前日期是否在3个月之内", "“条件批准”")
    return _fact_or_native(doc, batch, 9, rule_text, lambda: _psw_native_9(doc, rule_text, today=today), quotes, "条件批准时，文件右下角日期须在3个月之内")


def psw_rule_10(doc: Original, batch: GroupContextInput | None, rule_text: str) -> Proof:
    quotes = ("补充评论内容须不为空", "“条件批准”")
    return _fact_or_native(doc, batch, 10, rule_text, lambda: _psw_native_10(doc, rule_text), quotes, "条件批准时，补充评论内容须不为空")


def psw_key_fields(doc: Original) -> dict[str, str]:
    """The weight and supplier a warrant states, as its first readable workbook or converted PDF writes them."""
    with open_psw(doc) as (carrier, view):
        if carrier.issue is not None or view.sheet is None:
            return {}
        facts, _scope = carrier.bind_fields(view.ws, {"重量": FieldBindSpec(_PSW_FIELDS["重量(kg)"], directions=("right",), max_offset=10)}, max_rows=60, max_cols=30)
        weight = facts["重量"]
        _table, supplier = _supplier(carrier, view)
        return {"weight": str(weight.raw).strip() if isinstance(weight, Read) else "", "supplier": psw_flat(supplier.raw) if supplier is not None else ""}
