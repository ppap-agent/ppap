"""Pure readers and proof builders for the Li Auto capacity, issue list, annual test and PSW leaves (L14-L17).

Every function here is a pure function of one frozen original: it opens a ``CarrierWorkbook`` (Excel, PDF converted to a
workbook, or native DOCX), asks the declarative layout extractors where a field or table is, and turns what it read into
``PointOutcome`` values. Nothing here mutates global state or keeps a document handle open across clauses.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any

from documents.original import Original
from documents.table.address import ref
from documents.table.reader import EvidenceBudget, EvidenceLimitError, TableReader
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.psw import Form, prove_carrier, prove_pdf, unlocated_warrant
from audit.clauses import PreparedProof, UnreadableOriginal
from audit.contracts import AuditInput, EvidenceDiagnostic, EvidenceSource, GroupContextInput
from audit.engine.checkers.psw_visual_evidence import PswPolicy
from audit.evidence import resolve
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, ExcelRange, PdfCell
from audit.proofs import ClauseProof, Met, PointOutcome, ReadScope, Undetermined, Violated
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import (
    PSW_DOCX_CONTRACT,
    CarrierWorkbook,
    DocxTableContract,
    RequiredTable,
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
from audit.tools.layout_extractors import ColumnBindSpec, DetailRow, FieldBindSpec, scan_detail_rows

LI_PSW = PswPolicy(typed_signature=True, date="written_ymd", comment_below=False, filled_disposition=False)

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


def header_defect(ledger: Ledger, table: RequiredTable, base: str, requirement: str, *, quotes: Sequence[str] = ()) -> None:
    assert table.header_failure is not None
    ledger.violate(base, requirement, table.header_failure, *table.scope.searched_sources, quotes=quotes, scope=table.scope)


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


CAPACITY_LINE = "线体/工序类别"


def _empty_line_scope(carrier: CarrierWorkbook, sheet: Worksheet, scope: ReadScope) -> ReadScope | None:
    """An empty converted sheet proves no applicable row only when the original table's process column is empty."""
    _, headers, _ = scan_detail_rows(
        sheet, file_version_id=carrier.file_version_id, columns=capacity_columns(CAPACITY_LINE), required_columns=(CAPACITY_LINE,), header_only=True, uncomputed=carrier.uncomputed
    )
    raw_header = headers.get(CAPACITY_LINE)
    header = carrier.try_translate_source(raw_header) if raw_header else None
    if header is None:
        return None
    loc = header.locator
    snapshot = carrier.doc.snapshot
    if isinstance(loc, ExcelCell):
        table = next(t for t in snapshot["tables"] if t["id"] == loc.sheet)
        start, col = coordinate_to_tuple(loc.cell)
        try:
            reader = TableReader(table, EvidenceBudget())
            for row in range(start + 1, table["rows"] + 1):
                cell = reader.cell(row, col)
                if cell["state"] != "known" or present(cell.get("value"), na_blank=False):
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


def _capacity_lines(ledger: Ledger, sheet: Worksheet, columns: Mapping[str, ColumnBindSpec], required: Sequence[str], requirement: str, quotes: Sequence[str]) -> RequiredTable | None:
    carrier = ledger.carrier

    def possibly_applicable(fields: Mapping[str, RawFact[Any]]) -> bool:
        line = fields[CAPACITY_LINE]
        if isinstance(line, Read) and not present(line.raw, na_blank=False):
            return not isinstance(carrier.translate_fact(line), Read)
        return True

    table = carrier.required_table(sheet, columns, required, row_filter=possibly_applicable, inherit_merged=(CAPACITY_LINE,), empty_basis="没有“线体/工序类别”有内容的行")
    if not table.found:
        header_defect(ledger, table, "table:header", requirement, quotes=quotes)
        return None
    scope = table.scope
    if not table.rows and scope.is_complete:
        checked = _empty_line_scope(carrier, sheet, scope)
        if checked is None:
            ledger.gap("rows", CAPACITY_LINE, "未能从原件核实完整的工序类别列，无法确认没有适用行", *scope.searched_sources)
            return None
        scope = checked
    ledger.scope(scope)
    applicable = []
    for row in table.rows:
        line = row.fields[CAPACITY_LINE]
        if isinstance(line, Unread):
            ledger.unread(f"r{row.row_index}:{CAPACITY_LINE}", CAPACITY_LINE, line)
        elif isinstance(line, MissingSlot):
            ledger.gap(f"r{row.row_index}:{CAPACITY_LINE}", CAPACITY_LINE, "未定位工序类别列，无法确定本行是否适用", *line.searched.searched_sources)
        else:
            ledger.witness(line.source)
            applicable.append(row)
    if table.rows and not applicable:
        return None
    return RequiredTable(tuple(applicable), scope)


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
        table = _capacity_lines(ledger, sheet, capacity_columns(*CAPACITY_ROW_COLUMNS), CAPACITY_ROW_COLUMNS, "表中须有" + "、".join(f"“{role}”" for role in CAPACITY_ROW_COLUMNS) + "列", quotes)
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
        anchors = (CAPACITY_LINE, *risk_roles) if carrier.source_format == "pdf" else (CAPACITY_LINE,)
        table = carrier.required_table(
            sheet, capacity_columns(CAPACITY_LINE, *risk_roles), risk_roles, anchor_columns=anchors, inherit_merged=(CAPACITY_LINE,), empty_basis="没有“线体/工序类别”有内容的行"
        )
        ledger.scope(table.scope)
        if not table.found:
            header_defect(ledger, table, "table:header", "表中须有" + "、".join(f"“{role}”" for role in risk_roles) + "列", quotes=("“SOP+1达成风险”", "达成风险"))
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


def _capacity_sources(row: DetailRow, roles: Sequence[str]) -> list[EvidenceSource]:
    return [fact.source for role in (CAPACITY_LINE, *roles) if isinstance(fact := row.fields[role], Read)]


def _arithmetic(
    doc: Original,
    rule_text: str,
    *,
    roles: Sequence[str],
    quotes: Sequence[str],
    percent: Iterable[str],
    compute: Callable[[Ledger, CarrierWorkbook, RequiredTable, DetailRow, dict[str, Decimal]], None],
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
        columns = capacity_columns(CAPACITY_LINE, *roles, *optional)
        table = _capacity_lines(ledger, sheet, columns, roles, missing_requirement, quotes)
        if table is None:
            return ledger.finish("")
        for row in table.rows:
            kind, numbers, bad = _row_numbers(row, roles, percent)
            if kind == "skip":
                continue
            cells = _capacity_sources(row, roles)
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

    def compute(ledger: Ledger, carrier: CarrierWorkbook, table: RequiredTable, row: DetailRow, n: dict[str, Decimal]) -> None:
        sources = _capacity_sources(row, roles)
        if n["产出数量"] == 0:
            ledger.violate(f"r{row.row_index}:zero", "“产出数量”不得为0", f"第{row.row_index}行产出数量为0，无法计算良率", *sources, quotes=quotes)
            return
        calculated = n["合格品数"] / n["产出数量"]
        if not _approx(text_of(row.fields["良率"]), calculated, carrier.source_format == "pdf"):
            ledger.violate(
                f"r{row.row_index}:yield",
                "“良率”=“合格品数”÷“产出数量”",
                f"第{row.row_index}行“良率”为{text_of(row.fields['良率'])}，“合格品数”{n['合格品数']}÷“产出数量”{n['产出数量']}={calculated.quantize(Decimal('0.000001'))}，不一致",
                *sources,
                quotes=quotes,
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

    def compute(ledger: Ledger, carrier: CarrierWorkbook, table: RequiredTable, row: DetailRow, n: dict[str, Decimal]) -> None:
        sources = _capacity_sources(row, roles)
        if n["净利用时间（h）"] == 0 or n["参与测试线体数量"] == 0:
            ledger.violate(f"r{row.row_index}:zero", "“净利用时间”和“参与测试线体数量”不得为0", f"第{row.row_index}行净利用时间或参与测试线体数量为0，无法计算JPH", *sources, quotes=quotes)
            return
        calculated = n["产出数量"] / n["净利用时间（h）"] / n["参与测试线体数量"]
        if not _approx(text_of(row.fields["单线体/工序总产出JPH"]), calculated, carrier.source_format == "pdf"):
            ledger.violate(
                f"r{row.row_index}:jph",
                "“单线体/工序总产出JPH”=“产出数量”÷“净利用时间”÷“参与测试线体数量”",
                f"第{row.row_index}行JPH为{text_of(row.fields['单线体/工序总产出JPH'])}，按产出数量÷净利用时间÷线体数量计算为{calculated.quantize(Decimal('0.0001'))}，不一致",
                *sources,
                quotes=quotes,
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

    def compute(ledger: Ledger, carrier: CarrierWorkbook, table: RequiredTable, row: DetailRow, n: dict[str, Decimal]) -> None:
        sources = _capacity_sources(row, roles)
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


def _issue_rows(ledger: Ledger, carrier: CarrierWorkbook, sheet: Worksheet, roles: Sequence[str], requirement: str, quotes: Sequence[str]) -> RequiredTable | None:
    table = carrier.required_table(sheet, issue_columns(*roles), roles, anchor_columns=("问题描述",), stop_tokens=_ISSUE_STOP, empty_basis="没有“问题描述”不为空的行", header_max_row=260)
    ledger.scope(table.scope)
    if not table.found:
        header_defect(ledger, table, "table:header", requirement, quotes=quotes)
        return None
    return table


def _described(table: RequiredTable) -> list[DetailRow]:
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
                    )
                elif any(item.date() <= now for item in dates):
                    ledger.violate(
                        f"r{row.row_index}:late",
                        "“时间节点”须晚于当前时间",
                        f"第{row.row_index}行“时间节点”为“{text_of(deadline)}”，不晚于{now.isoformat()}",
                        deadline.source,
                        quotes=quotes,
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
                )

    return _each_annual_sheet(doc, rule_text, body, "供应商名称已填写且为“供应商代码-供应商全称”格式")


def annual_rule_6(doc: Original, rule_text: str) -> Proof:
    quotes = ("“车型”字段对应的内容不为空", "车型")

    def body(ledger: Ledger, carrier: CarrierWorkbook, sheet: Worksheet) -> None:
        fact, scope = _below(carrier, sheet, "车型", ("车型",), reach=8, stops=("试验要求栏", "签署栏"))
        ledger.scope(scope)
        check_filled(ledger, "车型", fact, base=f"{sheet.title}:model", na_blank=True, quotes=quotes, scope=scope)

    return _each_annual_sheet(doc, rule_text, body, "“车型”已填写")


def _annual_table(
    ledger: Ledger, carrier: CarrierWorkbook, sheet: Worksheet, columns: Mapping[str, ColumnBindSpec], required: Sequence[str], requirement: str, quotes: Sequence[str], *, inherit: Sequence[str] = ()
) -> RequiredTable | None:
    table = carrier.required_table(sheet, columns, required, inherit_merged=inherit, stop_tokens=_ANNUAL_STOP, empty_basis="表中没有数据行", header_max_row=220)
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
        table = _annual_table(ledger, carrier, sheet, columns, roles, "表中须有“试验项目”“试验要求”“试验标准/方法”三列", quotes, inherit=roles)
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
    "text_of",
]


# ── L17 零件提交保证书 ─────────────────────────────────────────────────────────────────────────────

PSW_TYPE = PpapDocumentType.PSW
_PSW_MAIN: dict[str, Any] = {"include": ("PSW", "零件提交保证书", "Part Submission Warrant"), "exclude": ("指南", "清单"), "fallback_all": True}
_PSW_LIST: dict[str, Any] = {"include": ("生产件批准交付物文件清单",), "content_anchors": ("生产件批准交付物文件清单",)}
_PSW_EMPTY = frozenset({"", "none", "nan"})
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


@dataclass
class PswView:
    """The main warrant worksheet selected for this carrier."""

    carrier: CarrierWorkbook
    sheet: Worksheet | None

    @classmethod
    def of(cls, carrier: CarrierWorkbook) -> PswView:
        sheets, _ = carrier.select_sheets(**_PSW_MAIN)
        return cls(carrier, sheets[0] if sheets else None)

    @property
    def ws(self) -> Worksheet:
        assert self.sheet is not None
        return self.sheet


def psw_flat(value: object) -> str:
    return re.sub(r"\s+", "", str(value or "")).lower()


@contextmanager
def open_psw(doc: Original) -> Iterator[tuple[CarrierWorkbook, PswView]]:
    contract = PSW_DOCX_CONTRACT if doc.path.suffix.lower() == ".docx" else None
    with open_for(doc, PSW_TYPE, contract) as carrier:
        yield carrier, (PswView.of(carrier) if carrier.workbook is not None and carrier.issue is None else PswView(carrier, None))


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
        table = carrier.required_table(sheets[0], columns, ("项目", "附件"), stop_tokens=("备注", "remarks"), bands=(2, 1), empty_basis="没有需检查的行")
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
                ledger.violate("weight", "“重量”须为数值", f"重量字段非数值，识别值={shown or '空'}", fact.source, quotes=quotes)
            else:
                number = hit.group(0)
                places = len(number.split(".", 1)[1]) if "." in number else 0
                if places == 4:
                    ledger.witness(fact.source)
                else:
                    ledger.violate("weight", "“重量”数值须恰好保留小数点后四位", f"重量小数位数应为4位，识别值={number}，小数位={places}", fact.source, quotes=quotes)

    return _psw_structural(doc, rule_text, body, "“重量”为数值且保留小数点后四位")


# ── L17:4 / L17:6 供应商名称/供应商代码 ──


def _supplier(carrier: CarrierWorkbook, view: PswView) -> tuple[RequiredTable, Read[Any] | None]:
    columns = {
        "供应商": ColumnBindSpec(("供应商名称/供应商代码", "organization name&vendor code", "organization name & vendor code")),
        "顾客": ColumnBindSpec(("顾客名称", "customer name")),
    }
    table = carrier.required_table(view.ws, columns, ("供应商",), stop_tokens=("街道地址", "street address", "材料报告", "materials reporting"), bands=(2, 1), empty_basis="没有供应商信息行")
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
            ledger.violate("supplier", "“供应商名称/供应商代码”须为“总公司名称/代码”格式", f"供应商名称/供应商代码格式错误，识别值={''.join(text.split())}", value.source, quotes=quotes)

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


def _visual_or_form(doc: Original, batch: GroupContextInput | None, rule_no: int, rule_text: str, *, today: date | None = None) -> Proof:
    today = today or (batch.audit_date if batch is not None else None)
    audit = (batch.by_audit_id.get(doc.file_version_id) if batch is not None else None) or AuditInput(audit_id=doc.file_version_id, file_url=str(doc.path))

    def from_form() -> Proof:
        with open_psw(doc) as (carrier, view):
            if carrier.issue is not None or view.sheet is None:
                if carrier.issue is None or carrier.source_format == "docx" and (rule_no in {3, 5} or carrier.issue.kind == "ambiguous_table"):
                    return unlocated_warrant(carrier, rule_no)
                return issue_proof(carrier, rule_text=rule_text, requirement="零件提交保证书读取")
            return prove_carrier(Form(doc, audit, carrier, view.sheet), rule_no, rule_text=rule_text, policy=LI_PSW, today=today)

    if doc.path.suffix.lower() != ".pdf":
        return from_form()
    if rule_no == 7:
        try:
            structured = from_form()
        except UnreadableOriginal:
            pass
        else:
            if (structured.proof if isinstance(structured, PreparedProof) else structured).status == "PASS":
                return structured
    return prove_pdf(doc, audit, rule_no, rule_text=rule_text, policy=LI_PSW, today=today)


def psw_rule_3(doc: Original, batch: GroupContextInput | None, rule_text: str) -> Proof:
    return _visual_or_form(doc, batch, 3, rule_text)


def psw_rule_5(doc: Original, batch: GroupContextInput | None, rule_text: str) -> Proof:
    return _visual_or_form(doc, batch, 5, rule_text)


def psw_rule_7(doc: Original, batch: GroupContextInput | None, rule_text: str) -> Proof:
    return _visual_or_form(doc, batch, 7, rule_text)


def psw_rule_8(doc: Original, batch: GroupContextInput | None, rule_text: str) -> Proof:
    return _visual_or_form(doc, batch, 8, rule_text)


def psw_rule_9(doc: Original, batch: GroupContextInput | None, rule_text: str, *, today: date | None = None) -> Proof:
    return _visual_or_form(doc, batch, 9, rule_text, today=today)


def psw_rule_10(doc: Original, batch: GroupContextInput | None, rule_text: str) -> Proof:
    return _visual_or_form(doc, batch, 10, rule_text)


def psw_key_fields(doc: Original) -> dict[str, str]:
    """The weight and supplier a warrant states, as its first readable workbook or converted PDF writes them."""
    with open_psw(doc) as (carrier, view):
        if carrier.issue is not None or view.sheet is None:
            return {}
        facts, _scope = carrier.bind_fields(view.ws, {"重量": FieldBindSpec(_PSW_FIELDS["重量(kg)"], directions=("right",), max_offset=10)}, max_rows=60, max_cols=30)
        weight = facts["重量"]
        _table, supplier = _supplier(carrier, view)
        return {"weight": str(weight.raw).strip() if isinstance(weight, Read) else "", "supplier": psw_flat(supplier.raw) if supplier is not None else ""}
