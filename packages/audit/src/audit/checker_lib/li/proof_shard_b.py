"""Li Auto shard B (L02 DVP&R, L03 DV/PV report, L09 fixture approval, L10 tooling approval): pure readers and proof builders.

Every function here reads an original through ``CarrierWorkbook`` (workbook, converted PDF) or the PDF itself and returns a
``ClauseProof`` / ``PreparedProof``; every header and column alias is a plain constant of this module.
A blank, ``/`` or ``NA`` is a written value that the clause text interprets; an unreadable cell is a gap, never a defect.
"""

from __future__ import annotations

import base64
import re
import struct
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import fitz
from documents.original import Original
from documents.table.address import ref
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.worksheet.worksheet import Worksheet

from audit.clauses import PreparedProof, UnreadableOriginal, clause_rule_text, quote_clause
from audit.contracts import AuditInput, EvidenceSource, GroupContextInput
from audit.engine.checkers.document_visual_checks import fixture_pdf_proof
from audit.evidence import native_pdf_cells
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, ExcelRange, FileSpan, PdfCell, PdfPage
from audit.proofs import ClauseProof, InSetExpect, Met, PointOutcome, ReadScope, ScopeDefect, TargetCheckpoint, Undetermined, UnreadGap, Violated
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread, check_scalar
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    finish_carrier,
    issue_proof,
    met_outcome,
    open_carrier_workbook,
    undetermined_unread,
    unique_point_id,
    violated_non_empty,
    violated_scope,
)
from audit.tools.compare import FieldLabel, FollowingLine, compact, inline_field_value
from audit.tools.layout_extractors import ColumnBindSpec, DetailRow, FieldBindSpec
from audit.tools.scan_transcription import UNREADABLE

SLASH_NA = ("/", "NA", "none", "nan")
_WITNESS_LIMIT = 8


# ── Frozen clause text ────────────────────────────────────────────────────────────────────────────


def rule_text_of(doc: Original, batch: GroupContextInput, clause_id: str) -> str:
    return clause_rule_text(doc, batch, customer="理想", clause_id=clause_id)


# ── Text and date helpers ─────────────────────────────────────────────────────────────────────────

_EXCEL_SERIAL_RANGE = (20_000, 80_000)
_EXCEL_EPOCH = datetime(1899, 12, 30)


def written(value: object) -> str:
    return "" if value is None else str(value).strip()


def is_blank(value: object, tokens: Sequence[str] = ()) -> bool:
    text = written(value)
    return not text or compact(text) in {compact(token) for token in tokens if token.strip()}


def parse_date(value: object) -> date | None:
    """Excel date, serial number, or 2024-01-31 / 2024/1/31 / 2024.1.31 / 2024年1月31日 (and a time suffix)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)):
        return _serial_date(float(value))
    text = str(value).strip()
    if not text or "xxxx" in text.lower() or compact(text) in {"/", "na", "none", "nan"}:
        return None
    if re.fullmatch(r"\d+(?:\.0+)?", text):
        parsed = _serial_date(float(text))
        if parsed is not None:
            return parsed
    flattened = re.sub(r"\s+", " ", text.replace("年", "-").replace("月", "-").replace("日", "")).strip()
    flattened = re.sub(r"^(\d{4}[./-]\d{1,2}[./-]\d{1,2})\s+.*$", r"\1", flattened)
    for pattern in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(flattened, pattern).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(flattened).date()
    except ValueError:
        return None


def _serial_date(serial: float) -> date | None:
    if not _EXCEL_SERIAL_RANGE[0] <= serial <= _EXCEL_SERIAL_RANGE[1]:
        return None
    return (_EXCEL_EPOCH + timedelta(days=serial)).date()


# ── Scopes ────────────────────────────────────────────────────────────────────────────────────────


def join_scopes(*scopes: ReadScope | None) -> ReadScope:
    parts = [scope for scope in scopes if scope is not None]
    if not parts:
        return ReadScope(total=1, checked=1)
    return ReadScope(
        total=sum(scope.total for scope in parts),
        checked=sum(scope.checked for scope in parts),
        unread=tuple(gap for scope in parts for gap in scope.unread),
        empty_basis=next((scope.empty_basis for scope in parts if scope.empty_basis), None),
        searched_sources=tuple(dict.fromkeys(source for scope in parts for source in scope.searched_sources)),
    )


def header_failure(scope: ReadScope) -> UnreadGap | None:
    """The gap ``scan_detail_rows`` leaves when the table's header cannot be bound; every row-level gap is something else."""
    return next((gap for gap in scope.unread if gap.point_id.endswith("!表头")), None)


# ── Proof builder ─────────────────────────────────────────────────────────────────────────────────


@dataclass
class Builder:
    """Collects the outcomes of one clause over one opened carrier."""

    carrier: CarrierWorkbook
    rule_text: str
    outcomes: list[PointOutcome] = field(default_factory=list)
    target_checks: list[TargetCheckpoint] = field(default_factory=list)
    witnesses: list[EvidenceSource] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)
    scopes: list[ReadScope] = field(default_factory=list)

    def pid(self, base: str) -> str:
        return unique_point_id(self.seen, base)

    def sources(self, sources: Iterable[EvidenceSource | None]) -> tuple[EvidenceSource, ...]:
        return tuple(dict.fromkeys(self.carrier.translate_source(source) for source in sources if source is not None))

    def add_scope(self, scope: ReadScope | None) -> None:
        if scope is not None:
            self.scopes.append(scope)

    def witness(self, *sources: EvidenceSource | None) -> None:
        self.witnesses.extend(source for source in sources if source is not None)

    def gap(self, base: str, label: str, reason: str, sources: Iterable[EvidenceSource | None] = ()) -> None:
        self.outcomes.append(undetermined_unread(self.carrier, point_id=self.pid(base), scope_label=label, reason=reason, sources=tuple(s for s in sources if s is not None)))

    def scope_gaps(self, scope: ReadScope) -> None:
        """Rows and cells the reader could not observe stay open gaps on this clause."""
        for item in scope.unread:
            self.outcomes.append(undetermined_unread(self.carrier, point_id=self.pid(item.point_id), scope_label=item.scope_label, reason=item.reason, sources=item.sources))

    def violation(self, base: str, requirement: str, observation: str, sources: Sequence[EvidenceSource] = (), *, quotes: Sequence[str] = (), scope: ReadScope | None = None) -> None:
        self.outcomes.append(
            violated_scope(
                self.carrier,
                point_id=self.pid(base),
                requirement=requirement,
                observation=observation,
                rule_text=self.rule_text,
                preferred_quotes=quotes,
                sources=self.sources(sources),
                scope=self.carrier.translate_scope(scope) if scope is not None else None,
            )
        )

    def filled(self, base: str, label: str, fact: Any, *, tokens: Sequence[str] = (), quotes: Sequence[str] = (), scope: ReadScope | None = None) -> bool:
        """Whether a field holds a value; a blank one is a defect cited at the cell, a missing label a defect cited where it was searched."""
        if isinstance(fact, Unread):
            self.gap(base, f"“{label}”", fact.reason, (fact.source,))
            return False
        if isinstance(fact, MissingSlot):
            self.violation(base, f"须填写“{label}”", f"未找到“{label}”字段", fact.searched.searched_sources, quotes=quotes, scope=fact.searched)
            return False
        assert isinstance(fact, Read)
        if is_blank(fact.raw, tokens):
            self.outcomes.append(
                violated_non_empty(
                    self.carrier,
                    point_id=self.pid(base),
                    field=label,
                    source=fact.source,
                    blank_tokens=tokens,
                    rule_text=self.rule_text,
                    preferred_quotes=quotes,
                    scope=self.carrier.translate_scope(scope) if scope is not None else None,
                )
            )
            return False
        self.witness(fact.source)
        return True

    def in_set(self, base: str, field: str, fact: RawFact[Any], criterion: InSetExpect, quotes: Sequence[str]) -> None:
        proof = check_scalar(fact, criterion, point_id=self.pid(base), field=field, rule_quote=quote_clause(self.rule_text, *quotes))
        self.target_checks.extend(proof.target_checks)
        self.outcomes.extend(proof.outcomes)

    def finish(self, summary: str, *, scope: ReadScope | None = None) -> ClauseProof | PreparedProof:
        outcomes = list(self.outcomes)
        if not outcomes or self.witnesses and self.target_checks:
            witnesses = tuple(dict.fromkeys(self.witnesses))[:_WITNESS_LIMIT]
            outcomes.append(met_outcome(self.carrier, *witnesses, summary="" if self.outcomes else summary))
        joined = join_scopes(*self.scopes, scope) if (self.scopes or scope is not None) else None
        if joined is not None and joined.total == 0 and not joined.empty_basis:
            joined = ReadScope(total=1, checked=1, searched_sources=joined.searched_sources)
        return finish_carrier(self.carrier, outcomes, scope=joined, target_checks=self.target_checks)


@contextmanager
def open_for(doc: Original, doc_type: PpapDocumentType) -> Iterator[CarrierWorkbook]:
    with open_carrier_workbook(doc, doc_type=doc_type) as carrier:
        yield carrier


def unconfirmed(carrier: CarrierWorkbook, rule_text: str, requirement: str, quotes: Sequence[str] = ()) -> ClauseProof:
    return issue_proof(carrier, rule_text=rule_text, requirement=requirement, preferred_quotes=quotes)


# ── Detail-table reading shared by DVP&R and the tooling report ───────────────────────────────────


def serial_is_data(value: object) -> bool:
    """A numbered row: ``1``, ``1.0``; a section title (``一、…``) or an empty serial is a whole-row merge and is not checked."""
    text = re.sub(r"\s+", "", written(value))
    return bool(text) and re.fullmatch(r"\d+(?:\.\d+)?", text) is not None


@dataclass(frozen=True)
class Table:
    """The rows of one detail table found on one sheet, or why there is none."""

    sheet: Worksheet | None
    rows: tuple[DetailRow, ...]
    headers: Mapping[str, EvidenceSource]
    scope: ReadScope
    failure: UnreadGap | None


def scan_table(
    carrier: CarrierWorkbook,
    sheet: Worksheet,
    columns: Mapping[str, ColumnBindSpec],
    required: Sequence[str],
    *,
    header_band: int | Sequence[int] = 2,
    inherit: Iterable[str] = (),
    anchor: Sequence[str] = (),
    row_filter: Callable[[Mapping[str, Any]], bool] | None = None,
    skip: Callable[[Mapping[str, Any]], bool] | None = None,
    stop_tokens: Sequence[str] = (),
    header_max_row: int = 40,
) -> Table:
    """Scan one sheet for its numbered rows; ``header_band`` lists the header heights to try, the first that binds every required column wins."""
    bands = (header_band,) if isinstance(header_band, int) else tuple(header_band)
    first: Table | None = None
    for band in bands:
        rows, headers, scope = carrier.scan_detail_rows(
            sheet,
            columns=columns,
            required_columns=tuple(required),
            header_max_row=header_max_row,
            header_band=band,
            inherit_merged=tuple(inherit),
            anchor_columns=tuple(anchor),
            row_filter=row_filter,
            skip_pattern=skip,
            stop_tokens=tuple(stop_tokens),
        )
        table = Table(sheet, rows, headers, scope, header_failure(scope))
        if table.failure is None:
            return table
        first = first or table
    assert first is not None
    return first


# ══════════════════════════════════════════════════════════════════════════════════════════════════
# L02 — 零部件设计验证计划和报告 (DVP&R)
# ══════════════════════════════════════════════════════════════════════════════════════════════════

DVP_SHEET_TERMS = ("dvp&r", "试验项目", "子计划", "工作表", "table")
DVP_SHEET_ANCHORS = ("试验项目", "试验要求", "试验类型")

DVP_HEADER_FIELDS: dict[str, FieldBindSpec] = {
    "版本号": FieldBindSpec(("版本号",), directions=("below",), max_offset=1),
    "修订日期": FieldBindSpec(("修订日期",), directions=("below",), max_offset=1),
    "修订部门/姓名": FieldBindSpec(("修订部门/姓名", "修订部门姓名"), directions=("below",), max_offset=1),
    "零件/总成名称": FieldBindSpec(("零件/总成名称", "零件总成名称"), max_offset=24),
    "适用车型": FieldBindSpec(("适用车型",), max_offset=24),
    "零件/总成编号": FieldBindSpec(("零件/总成编号", "零件总成编号"), max_offset=24),
    "供应商名称": FieldBindSpec(("供应商名称",), max_offset=24),
}

DVP_COLUMNS: dict[str, ColumnBindSpec] = {
    "序号": ColumnBindSpec(("序号", "序列号", "NO", "No."), exact=True),
    "试验项目": ColumnBindSpec(("试验项目",), exact=True),
    "试验要求": ColumnBindSpec(("试验要求",), exact=True),
    "试验标准/方法": ColumnBindSpec(("试验标准/方法", "试验标准方法"), exact=True),
    "试验类型": ColumnBindSpec(("试验类型",), exact=True),
    "完成节点": ColumnBindSpec(("完成节点",), exact=True),
    "试验地点": ColumnBindSpec(("试验地点",), exact=True),
    "数量": ColumnBindSpec(("数量",), exact=True),
    "状态": ColumnBindSpec(("状态",), exact=True),
    "外观属性": ColumnBindSpec(("外观属性",), exact=True),
    "计划开始": ColumnBindSpec(("计划开始",), exact=True),
    "计划结束": ColumnBindSpec(("计划结束",), exact=True),
    "试验实际开始日期": ColumnBindSpec(("试验实际开始日期",), exact=True),
    "试验实际结束日期": ColumnBindSpec(("试验实际结束日期",), exact=True),
    "实际试验结果": ColumnBindSpec(("实际试验结果", "试验结果"), exact=True),
    "试验报告编号": ColumnBindSpec(("试验报告编号", "报告编号", "文件编号"), exact=True),
}

DVP_PLAN_COLUMNS = ("序号", "试验项目", "试验要求", "试验标准/方法", "试验类型", "完成节点", "试验地点", "数量", "状态", "外观属性", "计划开始", "计划结束")
DVP_PV = InSetExpect(allowed=("PV",), case_insensitive=True)
DVP_HARD_TOOLING = InSetExpect(allowed=("硬模件",))
DVP_RESULTS = InSetExpect(allowed=("合格", "视同", "偏差认可"))


def _dvp_row_filter(fields: Mapping[str, Any]) -> bool:
    serial = fields.get("序号")
    return isinstance(serial, Unread) or (isinstance(serial, Read) and serial_is_data(serial.raw))


def dvp_sheets(carrier: CarrierWorkbook) -> tuple[tuple[Worksheet, ...], ReadScope]:
    return carrier.select_sheets(include=DVP_SHEET_TERMS, content_anchors=DVP_SHEET_ANCHORS, fallback_all=True, empty_basis="工作簿中没有DVP&R工作表")


def dvp_table(carrier: CarrierWorkbook, roles: Sequence[str]) -> tuple[Table | None, ReadScope]:
    """The numbered-row table of the first sheet that binds every required column, else the first failure."""
    sheets, sheet_scope = dvp_sheets(carrier)
    first: Table | None = None
    for sheet in sheets:
        columns = {role: DVP_COLUMNS[role] for role in roles}
        table = scan_table(carrier, sheet, columns, roles, header_band=(2, 1), inherit=roles, anchor=("序号",), row_filter=_dvp_row_filter, stop_tokens=("职责说明",))
        if table.failure is None:
            return table, sheet_scope
        first = first or table
    return first, sheet_scope


def _no_table(builder: Builder, table: Table | None, sheet_scope: ReadScope, what: str, quotes: Sequence[str]) -> None:
    carrier = builder.carrier
    if table is None:
        builder.violation("dvp-sheet", f"须有{what}", "原件中没有DVP&R工作表", (carrier.fallback_source(),), quotes=quotes, scope=sheet_scope)
        return
    assert table.failure is not None
    builder.violation(
        f"dvp-header:{table.sheet.title if table.sheet is not None else ''}",
        f"须有{what}",
        table.failure.reason,
        table.failure.sources or (carrier.fallback_source(),),
        quotes=quotes,
        scope=ReadScope(total=1, checked=1, searched_sources=table.failure.sources),
    )


def _no_rows(builder: Builder, table: Table, quotes: Sequence[str]) -> None:
    builder.violation(
        f"dvp-rows:{table.sheet.title if table.sheet is not None else ''}",
        "DVP&R表中须有“序号”为数字的试验项目行",
        "表中没有任何“序号”为数字的行",
        tuple(table.scope.searched_sources) or (builder.carrier.fallback_source(),),
        quotes=quotes,
        scope=ReadScope(total=1, checked=1, searched_sources=table.scope.searched_sources),
    )


def dvp_header_clause(doc: Original, batch: GroupContextInput, clause_id: str) -> ClauseProof | PreparedProof:
    rule_text = rule_text_of(doc, batch, clause_id)
    quotes = ("任一字段找不到即不通过", "内容为“/”“NA”视为空")
    with open_for(doc, PpapDocumentType.DVP_R) as carrier:
        if carrier.issue is not None:
            return unconfirmed(carrier, rule_text, "DVP&R头部字段", quotes)
        builder = Builder(carrier, rule_text)
        sheets, sheet_scope = dvp_sheets(carrier)
        builder.add_scope(sheet_scope)
        if not sheets:
            builder.violation("dvp-sheet", "须有DVP&R工作表", "原件中没有DVP&R工作表", (carrier.fallback_source(),), quotes=quotes, scope=sheet_scope)
            return builder.finish("")
        facts, scope = carrier.bind_fields(sheets[0], DVP_HEADER_FIELDS, max_rows=30)
        builder.add_scope(scope)
        for name in DVP_HEADER_FIELDS:
            builder.filled(f"header:{name}", name, facts[name], tokens=SLASH_NA, quotes=quotes, scope=ReadScope(total=1, checked=1, searched_sources=scope.searched_sources))
        return builder.finish("DVP&R头部七个字段均已填写")


def _dvp_rows_clause(
    doc: Original, batch: GroupContextInput, clause_id: str, roles: Sequence[str], quotes: Sequence[str], check: Callable[[Builder, DetailRow, ReadScope], None], summary: str
) -> ClauseProof | PreparedProof:
    rule_text = rule_text_of(doc, batch, clause_id)
    with open_for(doc, PpapDocumentType.DVP_R) as carrier:
        if carrier.issue is not None:
            return unconfirmed(carrier, rule_text, "DVP&R试验项目表", quotes)
        builder = Builder(carrier, rule_text)
        table, sheet_scope = dvp_table(carrier, roles)
        if table is None or table.failure is not None:
            _no_table(builder, table, sheet_scope, "所需列", quotes)
            return builder.finish("")
        builder.add_scope(table.scope)
        builder.scope_gaps(table.scope)
        if not table.rows:
            _no_rows(builder, table, quotes)
            return builder.finish("")
        row_scope = ReadScope(total=1, checked=1, searched_sources=table.scope.searched_sources)
        for row in table.rows:
            check(builder, row, row_scope)
        return builder.finish(summary)


def _label(row: DetailRow, role: str) -> str:
    return f"{role}（第{row.row_index}行）"


def dvp_plan_complete(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    def check(builder: Builder, row: DetailRow, scope: ReadScope) -> None:
        for role in DVP_PLAN_COLUMNS:
            if role == "序号":
                continue
            builder.filled(f"r{row.row_index}:{role}", _label(row, role), row.fields[role], quotes=("均不为空则通过", "只有空白算空"), scope=scope)

    return _dvp_rows_clause(doc, batch, "L02:2", DVP_PLAN_COLUMNS, ("缺少任一列即不通过", "没有任何序号为数字的行时不通过"), check, "每个编号行的计划栏各列均有内容")


def dvp_pv_hard_tooling(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    def check(builder: Builder, row: DetailRow, scope: ReadScope) -> None:
        kind, state = row.fields["试验类型"], row.fields["状态"]
        if isinstance(kind, Unread):
            builder.gap(f"r{row.row_index}:试验类型", _label(row, "试验类型"), kind.reason, (kind.source,))
            return
        if isinstance(kind, Read):
            builder.witness(kind.source)
            if not DVP_PV.is_violated_by(written(kind.raw)):
                builder.in_set(f"r{row.row_index}:状态", "状态", state, DVP_HARD_TOOLING, ("“状态”列去除空格后须与“硬模件”完全一致",))

    return _dvp_rows_clause(doc, batch, "L02:3", ("序号", "试验类型", "状态"), ("缺少“试验类型”或“状态”列即不通过", "没有任何序号为数字的行时不通过"), check, "试验类型为PV的行状态均为硬模件")


def _date_pair_check(builder: Builder, row: DetailRow, scope: ReadScope, start_role: str, end_role: str, quotes: Sequence[str]) -> None:
    facts = {role: row.fields[role] for role in (start_role, end_role)}
    parsed: dict[str, date] = {}
    for role, fact in facts.items():
        if isinstance(fact, Unread):
            builder.gap(f"r{row.row_index}:{role}", _label(row, role), fact.reason, (fact.source,))
            continue
        assert isinstance(fact, Read)
        if is_blank(fact.raw, SLASH_NA):
            builder.filled(f"r{row.row_index}:{role}", _label(row, role), fact, tokens=SLASH_NA, quotes=quotes, scope=scope)
            continue
        value = parse_date(fact.raw)
        if value is None:
            builder.violation(f"r{row.row_index}:{role}", f"“{role}”须写成可识别的日期", f"{_label(row, role)}为“{written(fact.raw)}”，不是可识别的日期", (fact.source,), quotes=quotes)
            continue
        builder.witness(fact.source)
        parsed[role] = value
    if len(parsed) == 2 and parsed[start_role] > parsed[end_role]:
        builder.violation(
            f"r{row.row_index}:{start_role}>{end_role}",
            f"“{start_role}”须早于或等于同行的“{end_role}”",
            f"第{row.row_index}行“{start_role}”{parsed[start_role]:%Y-%m-%d}晚于“{end_role}”{parsed[end_role]:%Y-%m-%d}",
            tuple(fact.source for fact in facts.values() if isinstance(fact, Read)),
            quotes=quotes,
            scope=scope,
        )


def dvp_planned_dates(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    quotes = ("计划结束与计划开始为同一天也算通过", "任一日期为空、为“/”“NA”或不是可识别的日期")
    return _dvp_rows_clause(
        doc,
        batch,
        "L02:4",
        ("序号", "计划开始", "计划结束"),
        ("缺少任一列即不通过", "没有任何序号为数字的行时不通过"),
        lambda builder, row, scope: _date_pair_check(builder, row, scope, "计划开始", "计划结束", quotes),
        "每个编号行计划开始不晚于计划结束",
    )


def dvp_actual_dates(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    quotes = ("结束日期与开始日期为同一天也算通过", "任一日期为空（包括试验尚未进行）")
    return _dvp_rows_clause(
        doc,
        batch,
        "L02:5",
        ("序号", "试验实际开始日期", "试验实际结束日期"),
        ("缺少任一列即不通过", "没有任何序号为数字的行时不通过"),
        lambda builder, row, scope: _date_pair_check(builder, row, scope, "试验实际开始日期", "试验实际结束日期", quotes),
        "每个编号行实际开始不晚于实际结束",
    )


def dvp_actual_result(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    quotes = ("内容去除空格后须与“合格”“视同”“偏差认可”之一完全一致",)

    def check(builder: Builder, row: DetailRow, scope: ReadScope) -> None:
        builder.in_set(f"r{row.row_index}:实际试验结果", "实际试验结果", row.fields["实际试验结果"], DVP_RESULTS, quotes)

    return _dvp_rows_clause(doc, batch, "L02:6", ("序号", "实际试验结果"), ("缺列即不通过", "没有任何序号为数字的行时不通过"), check, "每个编号行实际试验结果均为合格、视同或偏差认可")


def dvp_report_number(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    quotes = ("内容为“/”“NA”视为空", "“试验报告编号”列的内容不为空则通过")

    def check(builder: Builder, row: DetailRow, scope: ReadScope) -> None:
        builder.filled(f"r{row.row_index}:试验报告编号", _label(row, "试验报告编号"), row.fields["试验报告编号"], tokens=SLASH_NA, quotes=quotes, scope=scope)

    return _dvp_rows_clause(doc, batch, "L02:7", ("序号", "试验报告编号"), ("缺列即不通过", "没有任何序号为数字的行时不通过"), check, "每个编号行均有试验报告编号")


# ── Reading cells one by one (labels, merged blocks, free-form areas) ─────────────────────────────


def _line_label(line: str) -> str:
    return re.split(r"[:：]", line, maxsplit=1)[0]


class Cells:
    """One worksheet read cell by cell: merged blocks resolve to their anchor, and every cell can be cited."""

    def __init__(self, carrier: CarrierWorkbook, sheet: Worksheet) -> None:
        self.carrier = carrier
        self.sheet = sheet
        self.max_row = sheet.max_row or 1
        self.max_col = sheet.max_column or 1
        self._merged: dict[tuple[int, int], tuple[int, int, int, int]] = {}
        for block in sheet.merged_cells.ranges:
            if block.min_row == block.max_row and block.min_col == block.max_col:
                continue
            for row in range(block.min_row, block.max_row + 1):
                for col in range(block.min_col, block.max_col + 1):
                    self._merged[(row, col)] = (block.min_row, block.min_col, block.max_row, block.max_col)

    def bounds(self, row: int, col: int) -> tuple[int, int, int, int]:
        return self._merged.get((row, col), (row, col, row, col))

    def anchor(self, row: int, col: int) -> tuple[int, int]:
        top, left, _, _ = self.bounds(row, col)
        return top, left

    def raw(self, row: int, col: int) -> Any:
        top, left = self.anchor(row, col)
        if top > self.max_row or left > self.max_col:
            return None
        return self.sheet.cell(top, left).value

    def text(self, row: int, col: int) -> str:
        return written(self.raw(row, col))

    def filled(self, row: int, col: int) -> bool:
        return bool(self.text(row, col))

    def unread_reason(self, row: int, col: int) -> str | None:
        top, left = self.anchor(row, col)
        if top > self.max_row or left > self.max_col:
            return None
        cell = self.sheet.cell(top, left)
        where = ref(top, left)
        if getattr(cell, "data_type", None) == "e":
            return f"单元格{where}是Excel错误值“{written(cell.value)}”"
        if cell.value is None and self.carrier.uncomputed(self.sheet, top, left):
            return f"单元格{where}是尚无计算结果的公式"
        if isinstance(cell.value, str) and UNREADABLE in cell.value:
            return f"单元格{where}机器转写看不清"
        if cell.value is not None and written(cell.value) and self.carrier.source_format in {"pdf", "docx"}:
            probe = EvidenceSource(
                file_version_id=self.carrier.file_version_id,
                kind="structure",
                locator=ExcelCell(sheet=self.sheet.title, cell=where),
                excerpt=written(cell.value)[:500],
            )
            if self.carrier.try_translate_source(probe) is None:
                return f"单元格{where}转换文字未能在原件定位核实"
        return None

    def source(self, row: int, col: int) -> EvidenceSource:
        top, left = self.anchor(row, col)
        locator = ExcelCell(sheet=self.sheet.title, cell=ref(top, left))
        return self.carrier.translate_source(EvidenceSource(file_version_id=self.carrier.file_version_id, kind="structure", locator=locator, excerpt=self.text(top, left)[:500]))

    def region(self, first_row: int, first_col: int, last_row: int, last_col: int) -> EvidenceSource:
        last_row, last_col = min(max(1, last_row), self.max_row), min(max(1, last_col), self.max_col)
        locator = ExcelRange(sheet=self.sheet.title, start=ref(max(1, first_row), max(1, first_col)), end=ref(last_row, last_col))
        return self.carrier.translate_source(EvidenceSource(file_version_id=self.carrier.file_version_id, kind="structure", locator=locator))

    def labelled(self, aliases: Sequence[str], *, rows: int, cols: int, contains: bool = False, lines: bool = False) -> list[tuple[int, int]]:
        """Anchors of the cells whose text is (or, with ``contains``, includes) one alias, in reading order.

        With ``lines`` a cell also counts when one of its lines is the label, alone or before a colon (``零件号 ：`` over ``Part #``).
        """
        wanted = [key for alias in aliases if (key := compact(alias))]
        found: list[tuple[int, int]] = []
        for row in range(1, min(self.max_row, rows) + 1):
            for col in range(1, min(self.max_col, cols) + 1):
                if self.anchor(row, col) != (row, col):
                    continue
                text = self.text(row, col)
                key = compact(text)
                if not key:
                    continue
                if any(item in key for item in wanted) if contains else key in wanted:
                    found.append((row, col))
                elif lines and any(compact(_line_label(line)) in wanted for line in text.splitlines()):
                    found.append((row, col))
        return found

    def inline_value(self, row: int, col: int, aliases: Sequence[str]) -> str:
        """What follows ``label：`` inside the label's own cell, empty when the label stands alone."""
        wanted = {compact(alias) for alias in aliases}
        for line in self.text(row, col).splitlines():
            parts = re.split(r"[:：]", line, maxsplit=1)
            if len(parts) == 2 and compact(parts[0]) in wanted and parts[1].strip():
                return parts[1].strip()
        return ""

    def right_value(self, row: int, col: int, width: int) -> tuple[int, int] | None:
        """The first written cell to the right of a label block, within ``width`` columns."""
        _, _, _, last_col = self.bounds(row, col)
        for offset in range(width + 1):
            target = last_col + 1 + offset
            if target > self.max_col:
                break
            if self.filled(row, target):
                return self.anchor(row, target)
        return None


def sheet_cells(carrier: CarrierWorkbook) -> list[Worksheet]:
    return list(carrier.workbook.worksheets) if carrier.workbook is not None else []


def pick_sheets(carrier: CarrierWorkbook, terms: Sequence[str], *, exclude: Sequence[str] = (), identity: Sequence[str] = (), rows: int = 30, cols: int = 20) -> list[Worksheet]:
    """Worksheets named for a document part (a guide sheet never counts); when no name fits, the ones whose header holds every identity text."""
    keys, banned = [compact(term) for term in terms], [compact(word) for word in exclude]
    eligible = [sheet for sheet in sheet_cells(carrier) if not any(word in compact(sheet.title) for word in banned)]
    named = [sheet for sheet in eligible if any(key in compact(sheet.title) for key in keys)]
    if named or not identity:
        return named
    wanted = [compact(item) for item in identity]
    found = []
    for sheet in eligible:
        grid = Cells(carrier, sheet)
        head = "".join(compact(grid.text(row, col)) for row in range(1, min(grid.max_row, rows) + 1) for col in range(1, min(grid.max_col, cols) + 1))
        if all(item in head for item in wanted):
            found.append(sheet)
    return found


# ══════════════════════════════════════════════════════════════════════════════════════════════════
# L09 — 检具验收报告 (检具清单 + 检具认可报告)
# ══════════════════════════════════════════════════════════════════════════════════════════════════

FIXTURE_LIST_TERMS = ("检具清单",)
FIXTURE_REPORT_TERMS = ("检具认可报告",)
FIXTURE_GUIDE = ("指南",)
FIXTURE_LIST_IDENTITY = ("序号", "零件号", "检具号", "检具名称")
FIXTURE_REPORT_IDENTITY = ("检具认可报告", "所附文件")

# (display name, label aliases) of the report fields whose value is the first written cell to the right of the label.
FIXTURE_REPORT_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("零件号", ("零件号",)),
    ("零件名", ("零件名",)),
    ("G.D&T图号", ("g.d&t图号",)),
    ("产品图纸更改级别", ("产品图纸更改级别",)),
    ("总成号", ("总成号",)),
    ("年型", ("年型",)),
    ("设计方", ("设计方",)),
    ("制造方", ("制造方",)),
    ("检具号", ("检具号",)),
    ("三坐标检测机构", ("三坐标检测机构",)),
)
FIXTURE_RESPONSIBLE = ("检具认可负责人：verifiedbytpm", "检具认可负责人", "verifiedbytpm")
FIXTURE_DATE = ("日期date:", "日期date", "日期")
FIXTURE_ATTACHMENT = ("1.所附文件attachment", "所附文件attachment", "所附文件")
FIXTURE_STATUS_HEADERS = ("状态", "结果", "结论", "status")
FIXTURE_ATTACHMENT_STOP = ("备注", "remark", "2.结论", "结论", "conclusion")
FIXTURE_CONCLUSION = ("2.结论conclusion", "结论conclusion", "2.结论", "2. 结论")
FIXTURE_CONCLUSION_PROMPT = "认可状态及后续是否有行动措施"
FIXTURE_CONCLUSION_MISSING = ("", "na", "n/a", "none", "nan")
FIXTURE_NEGATIVE = ("不合格", "未完成", "非完成")
FIXTURE_TICKS = "√✔☑✅"
_NEGATIVE_TICK = re.compile("(?:{words})[（(]?[{marks}]|[{marks}](?:{words})".format(words="|".join(FIXTURE_NEGATIVE), marks=FIXTURE_TICKS))
_RESPONSIBLE_NAME = re.compile(r"检具(?:认可)?负责人\s*[:：]?\s*([^\s_,，。;；:：]{2,40})", re.IGNORECASE)
_RESPONSIBLE_PLACEHOLDERS = {"负责人", "姓名", "签名", "name", "none", "nan"}
_FIXTURE_TITLE = re.compile(r"[A-Za-z]{1,5}\d{1,4}项目检具清单")

FIXTURE_LIST_COLUMNS: dict[str, ColumnBindSpec] = {
    "序号": ColumnBindSpec(("序号", "no."), exact=True),
    "零件号": ColumnBindSpec(("零件号", "part#"), exact=True),
    "零件名称": ColumnBindSpec(("零件名称", "partname"), exact=True),
    "检具号": ColumnBindSpec(("检具号", "tool#"), exact=True),
    "检具名称": ColumnBindSpec(("检具名称",), exact=True),
    "检具数量": ColumnBindSpec(("检具数量",), exact=True),
}
_LIST_END_BLANK_SERIALS = 5
_ATTACHMENT_BLANK_STREAK = 6


def _fixture_sheet(builder: Builder, kind: str, found: Sequence[Worksheet], quotes: Sequence[str]) -> Worksheet | None:
    """The one worksheet of a document part; a missing or repeated part is itself the defect."""
    if len(found) == 1:
        return found[0]
    where = builder.carrier.fallback_source()
    scope = ReadScope(total=1, checked=1, searched_sources=(where,))
    if not found:
        builder.violation(f"missing:{kind}", f"须有“{kind}”工作表", f"原件中没有“{kind}”工作表", (where,), quotes=quotes, scope=scope)
    else:
        names = "、".join(f"“{sheet.title}”" for sheet in found)
        builder.violation(f"repeated:{kind}", f"“{kind}”工作表只能有一张", f"原件中有{len(found)}张“{kind}”工作表：{names}", (where,), quotes=quotes, scope=scope)
    return None


def fixture_list_sheets(carrier: CarrierWorkbook) -> list[Worksheet]:
    return pick_sheets(carrier, FIXTURE_LIST_TERMS, exclude=FIXTURE_GUIDE, identity=FIXTURE_LIST_IDENTITY)


def fixture_report_sheets(carrier: CarrierWorkbook) -> list[Worksheet]:
    return pick_sheets(carrier, FIXTURE_REPORT_TERMS, exclude=FIXTURE_GUIDE, identity=FIXTURE_REPORT_IDENTITY)


def _region_scope(grid: Cells, rows: int, cols: int) -> ReadScope:
    return ReadScope(total=1, checked=1, searched_sources=(grid.region(1, 1, rows, cols),))


def _read_fact(grid: Cells, row: int, col: int) -> Read[str] | Unread:
    top, left = grid.anchor(row, col)
    value = grid.text(top, left)
    source = EvidenceSource(file_version_id=grid.carrier.file_version_id, kind="structure", locator=ExcelCell(sheet=grid.sheet.title, cell=ref(top, left)), excerpt=value[:500])
    reason = grid.unread_reason(row, col)
    if reason is not None:
        return Unread(reason, grid.carrier.translate_source(source, unread=True))
    fact = grid.carrier.translate_fact(Read(value, source))
    assert not isinstance(fact, MissingSlot)
    return fact


def _value_right_of(grid: Cells, label: tuple[int, int], width: int, known: frozenset[str]) -> Read[str] | Unread:
    """The value written right of a label block, never another label; an empty field is read at the cell beside the label."""
    row, col = label
    _, _, _, last_col = grid.bounds(row, col)
    beside: int | None = None
    for offset in range(width):
        target = last_col + 1 + offset
        if target > grid.max_col:
            break
        beside = target if beside is None else beside
        if grid.filled(row, target):
            if compact(grid.text(row, target)) in known:
                break
            return _read_fact(grid, row, target)
        if grid.unread_reason(row, target) is not None:
            return _read_fact(grid, row, target)
    return Read("", grid.source(row, beside if beside is not None else col))


def _missing(grid: Cells, rows: int, cols: int) -> MissingSlot:
    return MissingSlot(_region_scope(grid, rows, cols))


def _report_fact(grid: Cells, aliases: Sequence[str], known: frozenset[str], *, rows: int, cols: int, width: int) -> Read[str] | Unread | MissingSlot:
    positions = grid.labelled(aliases, rows=rows, cols=cols, lines=True)
    if not positions:
        return _missing(grid, rows, cols)
    facts = [Read(inline, grid.source(*position)) if (inline := grid.inline_value(*position, aliases)) else _value_right_of(grid, position, width, known) for position in positions]
    unread = next((fact for fact in facts if isinstance(fact, Unread)), None)
    if unread is not None:
        return unread
    return next((fact for fact in facts if isinstance(fact, Read) and fact.raw), facts[0])


_REPORT_ROWS, _REPORT_COLS = 80, 12


def _report_known() -> frozenset[str]:
    labels = [alias for _, aliases in FIXTURE_REPORT_FIELDS for alias in aliases] + list(FIXTURE_RESPONSIBLE) + list(FIXTURE_DATE) + list(FIXTURE_ATTACHMENT) + list(FIXTURE_CONCLUSION)
    return frozenset(compact(label) for label in labels)


@dataclass(frozen=True)
class Attachment:
    name: str
    status: Read[str] | Unread
    label: Read[str]


def attachment_rows(grid: Cells) -> tuple[list[Attachment], bool]:
    """The files listed under “所附文件”, each with the status written beside it, and whether the area exists at all."""
    headers = grid.labelled(FIXTURE_ATTACHMENT, rows=_REPORT_ROWS, cols=_REPORT_COLS)
    if not headers:
        return [], False
    head_row, head_col = headers[0]
    status_col: int | None = None
    for col in range(1, min(grid.max_col, _REPORT_COLS) + 1):
        if col != head_col and compact(grid.text(head_row, col)) in {compact(item) for item in FIXTURE_STATUS_HEADERS}:
            status_col = col
            break
    stops = tuple(compact(item) for item in FIXTURE_ATTACHMENT_STOP)
    found: list[Attachment] = []
    blank = 0
    for row in range(head_row + 1, grid.max_row + 1):
        name = grid.text(row, head_col)
        key = compact(name)
        if key and any(key.startswith(stop) for stop in stops):
            break
        if not key:
            blank += 1
            if blank >= _ATTACHMENT_BLANK_STREAK:
                break
            continue
        blank = 0
        if key in {compact(item) for item in FIXTURE_ATTACHMENT}:
            continue
        _, _, _, last_col = grid.bounds(row, head_col)
        target = status_col if status_col is not None else last_col + 1
        found.append(Attachment(name, _read_fact(grid, row, target), Read(name, grid.source(row, head_col))))
    return found, True


def conclusion_text(grid: Cells, *, missing_tokens: Sequence[str]) -> tuple[Read[str] | Unread | MissingSlot, str]:
    """The written conclusion: what stands right of, below, and diagonally below the “结论” label, minus the printed prompt."""
    positions = grid.labelled(FIXTURE_CONCLUSION, rows=_REPORT_ROWS, cols=_REPORT_COLS, lines=True)
    if not positions:
        return _missing(grid, _REPORT_ROWS, _REPORT_COLS), ""
    row, col = positions[0]
    top, left, bottom, right = grid.bounds(row, col)
    cells: list[tuple[int, int]] = []
    beside = grid.right_value(row, col, 5)
    if beside is not None:
        cells.append(beside)
    if bottom + 1 <= grid.max_row:
        cells.append(grid.anchor(bottom + 1, left))
        if right + 1 <= grid.max_col:
            cells.append(grid.anchor(bottom + 1, right + 1))
    cells = list(dict.fromkeys(cells))
    for item in cells:
        reason = grid.unread_reason(*item)
        if reason is not None:
            return Unread(reason, grid.source(*item)), ""
    merged = "".join(compact(grid.text(*item)) for item in cells if grid.text(*item))
    merged = re.sub(r"[（）()]+|" + re.escape(FIXTURE_CONCLUSION_PROMPT), "", merged).strip()
    written_value = "" if merged.lower() in {item.lower() for item in missing_tokens} else merged
    witness_cell = next((item for item in cells if grid.text(*item)), None)
    source = grid.source(*witness_cell) if witness_cell is not None else grid.source(row, col)
    return Read(written_value, source, grid.source(row, col)), written_value


def _responsible_ok(grid: Cells) -> tuple[bool, EvidenceSource | None]:
    for row, col in grid.labelled(("技术中心检具负责人",), rows=_REPORT_ROWS, cols=_REPORT_COLS, contains=True):
        match = _RESPONSIBLE_NAME.search(grid.text(row, col))
        if match is not None and match.group(1).strip().lower() not in _RESPONSIBLE_PLACEHOLDERS:
            return True, grid.source(row, col)
    return False, None


def fixture_completeness(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    rule_text = rule_text_of(doc, batch, "L09:1")
    quotes = ("缺任一份则该项判定为NG", "“/”视为已填写")
    with open_for(doc, PpapDocumentType.CHECKING_FIXTURE_APPROVAL_REPORT) as carrier:
        if carrier.issue is not None:
            return fixture_visual_proof(doc, batch, carrier, rule_text, attachments=False, requirement="检具清单及检具认可报告填写完整")
        builder = Builder(carrier, rule_text)
        listing = _fixture_sheet(builder, "检具清单", fixture_list_sheets(carrier), quotes)
        report = _fixture_sheet(builder, "检具认可报告", fixture_report_sheets(carrier), quotes)
        if listing is None or report is None:
            return builder.finish("")
        _check_report_fields(builder, Cells(carrier, report), quotes)
        _check_fixture_list(builder, listing, quotes)
        return builder.finish("检具认可报告与检具清单各项均已填写")


def _check_report_fields(builder: Builder, grid: Cells, quotes: Sequence[str]) -> None:
    known = _report_known()
    scope = _region_scope(grid, _REPORT_ROWS, _REPORT_COLS)
    for name, aliases in FIXTURE_REPORT_FIELDS:
        builder.filled(f"report:{name}", name, _report_fact(grid, aliases, known, rows=_REPORT_ROWS, cols=_REPORT_COLS, width=8), quotes=quotes, scope=scope)
    responsible = _report_fact(grid, FIXTURE_RESPONSIBLE, known, rows=_REPORT_ROWS, cols=_REPORT_COLS, width=8)
    if isinstance(responsible, MissingSlot):
        named, source = _responsible_ok(grid)
        if named:
            builder.witness(source)
        else:
            builder.violation(
                "report:检具认可负责人",
                "检具认可报告须写明检具认可负责人（没有该栏时取“技术中心检具负责人”说明中的姓名）",
                "报告上没有“检具认可负责人”栏，“技术中心检具负责人”说明中也没有写出负责人姓名",
                (grid.region(1, 1, _REPORT_ROWS, _REPORT_COLS),),
                quotes=quotes,
                scope=scope,
            )
    else:
        builder.filled("report:检具认可负责人", "检具认可负责人", responsible, quotes=quotes, scope=scope)
    builder.filled("report:日期", "日期", _report_fact(grid, FIXTURE_DATE, known, rows=_REPORT_ROWS, cols=_REPORT_COLS, width=8), quotes=quotes, scope=scope)

    items, present = attachment_rows(grid)
    if not present or not items:
        builder.violation("report:所附文件", "“所附文件”须列出文件项并写明状态", "“所附文件”一项都没有", (grid.region(1, 1, _REPORT_ROWS, _REPORT_COLS),), quotes=quotes, scope=scope)
    for index, item in enumerate(items, 1):
        builder.filled(f"report:所附文件{index}", f"所附文件“{item.name[:20]}”的状态", item.status, quotes=("状态单元格有文字即算不为空",) + tuple(quotes), scope=scope)
    fact, value = conclusion_text(grid, missing_tokens=FIXTURE_CONCLUSION_MISSING)
    if isinstance(fact, Read) and not value:
        builder.outcomes.append(
            violated_non_empty(
                builder.carrier,
                point_id=builder.pid("report:结论"),
                field="结论",
                source=fact.source,
                rule_text=builder.rule_text,
                preferred_quotes=("“结论”（“NA”“N/A”或只有“认可状态及后续是否有行动措施”提示文字视为空）",) + tuple(quotes),
                scope=builder.carrier.translate_scope(scope),
                observation=f"“结论”为“{fact.source.excerpt.strip() or '空白'}”，只有提示文字或NA，未填写有效结论",
            )
        )
    else:
        builder.filled("report:结论", "结论", fact, quotes=quotes, scope=scope)


def _fixture_list_rows(carrier: CarrierWorkbook, sheet: Worksheet) -> Table:
    roles = tuple(FIXTURE_LIST_COLUMNS)

    def merged_note(fields: Mapping[str, Any]) -> bool:
        """A note or sub-heading merged across the whole row reads as one text in every column; it is not a list row."""
        reads = [fact for fact in fields.values() if isinstance(fact, Read)]
        if len(reads) < len(fields) or not all(written(fact.raw) for fact in reads):
            return False
        return len(reads) > 2 and len({compact(fact.raw) for fact in reads}) == 1

    return scan_table(carrier, sheet, FIXTURE_LIST_COLUMNS, roles, header_band=1, inherit=("序号",), skip=merged_note, header_max_row=20)


def _check_fixture_list(builder: Builder, sheet: Worksheet, quotes: Sequence[str]) -> None:
    table = _fixture_list_rows(builder.carrier, sheet)
    if table.failure is not None:
        builder.violation(
            f"list-header:{sheet.title}",
            "“检具清单”须有序号、零件号、零件名称、检具号、检具名称、检具数量列",
            table.failure.reason,
            table.failure.sources or (builder.carrier.fallback_source(),),
            quotes=quotes,
            scope=ReadScope(total=1, checked=1, searched_sources=table.failure.sources),
        )
        return
    builder.add_scope(table.scope)
    builder.scope_gaps(table.scope)
    scope = ReadScope(total=1, checked=1, searched_sources=table.scope.searched_sources)
    previous: int | None = None
    for row in table.rows:
        serial = row.fields["序号"]
        if not isinstance(serial, Unread) and (not isinstance(serial, Read) or not written(serial.raw)):
            continue
        if previous is not None and row.row_index - previous - 1 >= _LIST_END_BLANK_SERIALS:
            break
        previous = row.row_index
        for role in ("零件号", "零件名称", "检具号", "检具名称", "检具数量"):
            builder.filled(
                f"list:r{row.row_index}:{role}",
                f"{role}（检具清单第{row.row_index}行）",
                row.fields[role],
                quotes=("这些行的“零件号”、“零件名称”、“检具号”、“检具名称”、“检具数量”列内容均须不为空",) + tuple(quotes),
                scope=scope,
            )


def fixture_prefix(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    rule_text = rule_text_of(doc, batch, "L09:2")
    quotes = ("车型代号指1至5个英文字母后接1至4位数字", "标题须写出“项目检具清单”")
    with open_for(doc, PpapDocumentType.CHECKING_FIXTURE_APPROVAL_REPORT) as carrier:
        if carrier.issue is not None:
            return unconfirmed(carrier, rule_text, "检具清单标题前缀", quotes)
        builder = Builder(carrier, rule_text)
        listing = _fixture_sheet(builder, "检具清单", fixture_list_sheets(carrier), quotes)
        if listing is None:
            return builder.finish("")
        grid = Cells(carrier, listing)
        scope = _region_scope(grid, 12, 12)
        titles = grid.labelled(("项目检具清单",), rows=12, cols=12, contains=True)
        if not titles:
            builder.violation("title:missing", "“检具清单”前12行、12列内须有“项目检具清单”标题", "找不到含“项目检具清单”的标题单元格", (grid.region(1, 1, 12, 12),), quotes=quotes, scope=scope)
            return builder.finish("")
        row, col = titles[0]
        own = compact(grid.text(row, col))
        beside = "".join(compact(grid.text(row, other)) for other in range(grid.bounds(row, col)[3] + 1, min(grid.max_col, 12) + 1) if grid.filled(row, other))
        source = grid.source(row, col)
        if _FIXTURE_TITLE.search(own) or _FIXTURE_TITLE.search(own + beside):
            builder.witness(source)
        else:
            builder.violation(
                "title:prefix", "“项目检具清单”之前须紧接车型代号（1至5个英文字母加1至4位数字）", f"标题为“{grid.text(row, col)}”，“项目检具清单”前没有车型代号", (source,), quotes=quotes, scope=scope
            )
        return builder.finish("检具清单标题带有车型代号前缀")


def fixture_conclusion_link(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    rule_text = rule_text_of(doc, batch, "L09:3")
    quotes = ("“结论”取“结论”字段右侧或下一行的内容", "则“结论”区域内容必须不能为空")
    with open_for(doc, PpapDocumentType.CHECKING_FIXTURE_APPROVAL_REPORT) as carrier:
        if carrier.issue is not None:
            return fixture_visual_proof(doc, batch, carrier, rule_text, attachments=True, requirement="不合格或未完成的附件须有对应结论")
        builder = Builder(carrier, rule_text)
        report = _fixture_sheet(builder, "检具认可报告", fixture_report_sheets(carrier), quotes)
        if report is None:
            return builder.finish("")
        grid = Cells(carrier, report)
        scope = _region_scope(grid, _REPORT_ROWS, _REPORT_COLS)
        items, present = attachment_rows(grid)
        if not present or not items:
            builder.violation("report:所附文件", "“所附文件”区域须有文件项", "“所附文件”区域没有任何文件项", (grid.region(1, 1, _REPORT_ROWS, _REPORT_COLS),), quotes=quotes, scope=scope)
            return builder.finish("")
        negative: list[Attachment] = []
        for index, item in enumerate(items, 1):
            if isinstance(item.status, Unread):
                builder.gap(f"report:所附文件{index}", f"所附文件“{item.name[:20]}”的状态", item.status.reason, (item.status.source,))
            elif _NEGATIVE_TICK.search("".join(item.status.raw.split())):
                negative.append(item)
            else:
                builder.witness(item.status.source)
        if negative:
            fact, value = conclusion_text(grid, missing_tokens=("",))
            names = "、".join(item.name[:20] for item in negative[:3])
            if isinstance(fact, Read) and value:
                builder.witness(fact.source, *(item.status.source for item in negative if isinstance(item.status, Read)))
            elif isinstance(fact, Read):
                builder.violation(
                    "report:结论",
                    "有附件勾选“不合格”或“未完成”时，“结论”须填写",
                    f"所附文件“{names}”勾选了不合格或未完成，但“结论”为空白",
                    (fact.source, *(item.status.source for item in negative[:3] if isinstance(item.status, Read))),
                    quotes=quotes,
                    scope=scope,
                )
            elif isinstance(fact, Unread):
                builder.gap("report:结论", "“结论”", fact.reason, (fact.source,))
            else:
                builder.violation(
                    "report:结论",
                    "有附件勾选“不合格”或“未完成”时，“结论”须填写",
                    f"所附文件“{names}”勾选了不合格或未完成，但找不到“结论”字段",
                    fact.searched.searched_sources,
                    quotes=quotes,
                    scope=fact.searched,
                )
        return builder.finish("没有附件勾选不合格或未完成，或其结论已填写")


# ── Visual fallback when a PDF has no table evidence ──────────────────────────────────────────────


def fixture_visual_proof(doc: Original, batch: GroupContextInput, carrier: CarrierWorkbook, rule_text: str, *, attachments: bool, requirement: str) -> PreparedProof | ClauseProof:
    if carrier.source_format != "pdf":
        return unconfirmed(carrier, rule_text, requirement)
    return fixture_pdf_proof(doc, batch, rule_text, attachments=attachments, customer="li")


# ══════════════════════════════════════════════════════════════════════════════════════════════════
# L10 — 模具验收报告
# ══════════════════════════════════════════════════════════════════════════════════════════════════

TOOLING_SHEET_NAMES = ("模具验收文件", "模具验收报告")
TOOLING_SHEET_EXCLUDE = ("变更",)
TOOLING_HEADER_ANCHORS = ("工艺类型", "一级分总成零件名称", "模具制造供应商", "模具存放地点")
TOOLING_STOP = ("编制edit", "编制")
TOOLING_ROLES: dict[str, tuple[str, ...]] = {
    "工艺类型": ("工艺类型",),
    "一级分总成零件名称": ("一级分总成零件名称",),
    "分总成组件或分序模具名称": ("分总成组件或分序模具名称",),
    "模具制造供应商": ("模具制造供应商",),
    "模具存放地点": ("模具存放地点",),
    "零件质量评估": ("零件质量评估",),
    "模具分供方及实物VS数据&标准验收": ("模具分供方及实物VS 数据&标准验收", "模具分供方及实物VS数据&标准验收"),
    "模具量产性能评估": ("模具量产性能评估",),
    "模具维保评估": ("模具维保评估",),
    "模具设计尺寸": ("模具设计尺寸",),
    "实物照片": ("实物照片",),
    "实物确认": ("实物确认(有/无)", "实物确认"),
}
TOOLING_REQUIRED_FILLED = (
    "一级分总成零件名称",
    "分总成组件或分序模具名称",
    "模具制造供应商",
    "模具存放地点",
    "零件质量评估",
    "模具分供方及实物VS数据&标准验收",
    "模具量产性能评估",
    "模具维保评估",
)
TOOLING_HEADER_BAND = 2
TOOLING_HEADER_HIT = 3
TOOLING_HEADER_MAX_ROW = 120
TOOLING_HEADER_MAX_COL = 80
TOOLING_BLANK_STREAK = 6
TOOLING_OBJECT_CONFIRM = InSetExpect(allowed=("有", "无"))
_DIMENSION = re.compile(r"^\d+(\.\d+)?×\d+(\.\d+)?×\d+(\.\d+)?$")
_BOUNDARY = set(" \t\r\n/\\-_—－:：,，;；()（）[]【】")


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in text)


def _flat(text: str) -> str:
    return " ".join(text.split()).lower()


def _boundary_contains(text: str, alias: str) -> bool:
    if len(alias) < 2:
        return False
    start = 0
    while (index := text.find(alias, start)) >= 0:
        end = index + len(alias)
        if (index == 0 or text[index - 1] in _BOUNDARY) and (end == len(text) or text[end] in _BOUNDARY):
            return True
        start = index + 1
    return False


def header_rank(text: str, aliases: Sequence[str]) -> int:
    """How well a header cell names a column: 3 identical, 2 the alias as a whole word, 1 a loose non-CJK containment."""
    flat = _flat(text)
    keys = [_flat(alias) for alias in aliases if alias.strip()]
    if not flat or not keys:
        return 0
    if flat in keys:
        return 3
    if any(_boundary_contains(flat, key) for key in keys):
        return 2
    squeezed = "".join(flat.split())
    for key in keys:
        if not _has_cjk(key) and len("".join(key.split())) >= 2 and "".join(key.split()) in squeezed:
            return 1
    return 0


@dataclass(frozen=True)
class ToolingHeader:
    grid: Cells
    row: int
    columns: Mapping[str, int]
    cells: Mapping[str, tuple[int, int]]

    def source(self, role: str) -> EvidenceSource:
        return self.grid.source(*self.cells[role])


def tooling_header(grid: Cells) -> ToolingHeader | None:
    """The header row (at least three of the four anchor columns) and, for each role, the nearest best-ranked header cell within two rows."""
    last_row, last_col = min(grid.max_row, TOOLING_HEADER_MAX_ROW), min(grid.max_col, TOOLING_HEADER_MAX_COL)
    anchors = [TOOLING_ROLES[role] for role in TOOLING_HEADER_ANCHORS]
    best: tuple[int, int, int] | None = None
    header_row: int | None = None
    for row in range(1, last_row + 1):
        hits = score = 0
        for aliases in anchors:
            rank = max((header_rank(grid.text(row, col), aliases) for col in range(1, last_col + 1)), default=0)
            if rank > 0:
                hits += 1
                score += rank
        if hits < min(TOOLING_HEADER_HIT, len(anchors)):
            continue
        candidate = (hits, score, -row)
        if best is None or candidate > best:
            best, header_row = candidate, row
    if header_row is None:
        return None
    found: dict[str, tuple[int, int, int, int, int, int]] = {}
    for row in range(max(1, header_row - TOOLING_HEADER_BAND), min(grid.max_row, header_row + TOOLING_HEADER_BAND) + 1):
        for col in range(1, last_col + 1):
            text = grid.text(row, col)
            if not text:
                continue
            for role, aliases in TOOLING_ROLES.items():
                rank = header_rank(text, aliases)
                if rank == 0:
                    continue
                key = (rank, -abs(row - header_row), -row, -col)
                if role not in found or key > found[role][:4]:
                    found[role] = (*key, row, col)
    columns = {role: hit[5] for role, hit in found.items()}
    cells = {role: grid.anchor(hit[4], hit[5]) for role, hit in found.items()}
    return ToolingHeader(grid, header_row, columns, cells)


def tooling_sheets(carrier: CarrierWorkbook) -> list[Worksheet]:
    """Visible worksheets named exactly as a mould acceptance report; when no name fits, the ones whose header can be located."""
    banned = [compact(word) for word in TOOLING_SHEET_EXCLUDE]
    visible = [sheet for sheet in sheet_cells(carrier) if sheet.sheet_state == "visible" and not any(word in compact(sheet.title) for word in banned)]
    names = {compact(name) for name in TOOLING_SHEET_NAMES}
    named = [sheet for sheet in visible if compact(sheet.title) in names]
    if named:
        return named
    return [sheet for sheet in visible if tooling_header(Cells(carrier, sheet)) is not None]


@dataclass(frozen=True)
class ToolRow:
    index: int
    process: str


def _is_blank_merged_subrow(grid: Cells, row: int, process_col: int) -> bool:
    if grid.anchor(row, process_col) == (row, process_col):
        return False
    return all(not grid.filled(row, col) for col in range(1, grid.max_col + 1) if col != process_col and grid.anchor(row, col) == (row, col))


def _is_repeated_header(header: ToolingHeader, row: int) -> bool:
    grid = header.grid
    process = header.columns.get("工艺类型")
    if process is None or header_rank(grid.text(row, process), TOOLING_ROLES["工艺类型"]) == 0 or compact(grid.text(row, process)) not in {compact("工艺类型toolingtype"), compact("工艺类型")}:
        return False
    hits = sum(1 for role, col in header.columns.items() if header_rank(grid.text(row, col), TOOLING_ROLES[role]) > 0)
    return hits >= 2


def tooling_data_rows(header: ToolingHeader) -> list[ToolRow]:
    """Rows from the header down while the process type is written; a merged type covers its rows, a template prompt row is not checked."""
    grid = header.grid
    process_col = header.columns["工艺类型"]
    rows: list[ToolRow] = []
    stops = [compact(marker) for marker in TOOLING_STOP]
    for row in range(header.row + 1, grid.max_row + 1):
        if any(any(stop in compact(grid.text(row, col)) for stop in stops) for col in range(1, grid.max_col + 1) if grid.anchor(row, col) == (row, col) and grid.filled(row, col)):
            break
        process = compact(grid.text(row, process_col))
        if not process:
            break
        if _is_repeated_header(header, row):
            continue
        if "请填写" in process or _is_blank_merged_subrow(grid, row, process_col):
            continue
        rows.append(ToolRow(row, process))
    return rows


def _tooling_header_defect(builder: Builder, sheet: Worksheet, grid: Cells, header: ToolingHeader | None, roles: Sequence[str], quotes: Sequence[str]) -> ToolingHeader | None:
    scope = _region_scope(grid, min(grid.max_row, TOOLING_HEADER_MAX_ROW), min(grid.max_col, TOOLING_HEADER_MAX_COL))
    if header is None:
        builder.violation(f"header:{sheet.title}", "模具验收报告须有含“工艺类型”等列的表头", f"工作表“{sheet.title}”未找到模具验收表头", scope.searched_sources, quotes=quotes, scope=scope)
        return None
    missing = [role for role in roles if role not in header.columns]
    if missing:
        names = "、".join(f"“{role}”" for role in missing)
        builder.violation(
            f"header:{sheet.title}",
            f"模具验收报告须包含{'、'.join(f'“{role}”' for role in roles)}列",
            f"工作表“{sheet.title}”表头缺少{names}列",
            (grid.source(header.row, 1),) + scope.searched_sources,
            quotes=quotes,
            scope=scope,
        )
        return None
    return header


def _tooling_report(
    doc: Original, batch: GroupContextInput, clause_id: str, quotes: Sequence[str], requirement: str, check: Callable[[Builder, Worksheet, Cells], None], summary: str
) -> ClauseProof | PreparedProof:
    rule_text = rule_text_of(doc, batch, clause_id)
    with open_for(doc, PpapDocumentType.TOOLING_APPROVAL_REPORT) as carrier:
        if carrier.issue is not None:
            return unconfirmed(carrier, rule_text, requirement, quotes)
        builder = Builder(carrier, rule_text)
        sheets = tooling_sheets(carrier)
        if not sheets:
            where = carrier.fallback_source()
            builder.violation("sheet:missing", "须有模具验收报告工作表", "原件中没有模具验收报告工作表", (where,), quotes=quotes, scope=ReadScope(total=1, checked=1, searched_sources=(where,)))
            return builder.finish("")
        for sheet in sheets:
            check(builder, sheet, Cells(carrier, sheet))
        return builder.finish(summary)


def _row_scope(grid: Cells, header: ToolingHeader, rows: Sequence[ToolRow]) -> ReadScope:
    last = rows[-1].index if rows else header.row
    return ReadScope(total=1, checked=1, searched_sources=(grid.region(header.row, 1, last, min(grid.max_col, TOOLING_HEADER_MAX_COL)),))


def _no_process_rows(builder: Builder, sheet: Worksheet, grid: Cells, header: ToolingHeader, quotes: Sequence[str]) -> None:
    builder.violation(
        f"rows:{sheet.title}",
        "模具验收报告须有“工艺类型”有内容的数据行",
        f"工作表“{sheet.title}”没有任何“工艺类型”有内容的数据行",
        (header.source("工艺类型"),),
        quotes=quotes,
        scope=_row_scope(grid, header, ()),
    )


def tooling_header_fields(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    quotes = ("字段内容取字段名右侧几格内第一个有内容的单元格", "填写“/”或“NA”视为不为空")
    rule_text = rule_text_of(doc, batch, "L10:1")
    with open_for(doc, PpapDocumentType.TOOLING_APPROVAL_REPORT) as carrier:
        if carrier.issue is not None:
            return unconfirmed(carrier, rule_text, "模具验收报告头部字段", quotes)
        builder = Builder(carrier, rule_text)
        sheets = tooling_sheets(carrier)
        if not sheets:
            where = carrier.fallback_source()
            builder.violation("sheet:missing", "须有模具验收报告工作表", "原件中没有模具验收报告工作表", (where,), quotes=quotes, scope=ReadScope(total=1, checked=1, searched_sources=(where,)))
            return builder.finish("")
        grid = Cells(carrier, sheets[0])
        rows, cols = min(grid.max_row, 120), min(grid.max_col, 40)
        scope = _region_scope(grid, rows, cols)
        for name, aliases, width in (("零件供应商名称", ("零件供应商名称(suppliername)", "零件供应商名称"), 4), ("提交日期", ("提交日期(submitdate)", "提交日期"), 3)):
            positions = grid.labelled(aliases, rows=rows, cols=cols, lines=True)
            if not positions:
                builder.violation(f"field:{name}", f"须有“{name}”字段", f"未找到“{name}”字段", scope.searched_sources, quotes=quotes, scope=scope)
                continue
            inline = grid.inline_value(*positions[0], aliases)
            fact = Read(inline, grid.source(*positions[0])) if inline else _value_right_of(grid, positions[0], width, frozenset())
            builder.filled(f"field:{name}", name, fact, quotes=quotes, scope=scope)
        return builder.finish("零件供应商名称与提交日期均已填写")


def tooling_process_fields(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    quotes = ("缺少“工艺类型”", "均须不为空", "填写“/”或“NA”视为不为空")
    roles = ("工艺类型", *TOOLING_REQUIRED_FILLED)

    def check(builder: Builder, sheet: Worksheet, grid: Cells) -> None:
        header = _tooling_header_defect(builder, sheet, grid, tooling_header(grid), roles, quotes)
        if header is None:
            return
        rows = tooling_data_rows(header)
        if not rows:
            _no_process_rows(builder, sheet, grid, header, quotes)
            return
        scope = _row_scope(grid, header, rows)
        for item in rows:
            for role in TOOLING_REQUIRED_FILLED:
                fact = _read_fact(grid, item.index, header.columns[role])
                builder.filled(f"{sheet.title}:r{item.index}:{role}", f"{role}（第{item.index}行）", fact, quotes=quotes, scope=scope)

    return _tooling_report(doc, batch, "L10:2", quotes, "模具验收报告工艺类型行的各评估列", check, "每个工艺类型行的各列均已填写")


def tooling_dimensions(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    quotes = ("分隔符只认“×”", "这些行的“模具设计尺寸”为空也不通过", "缺少“工艺类型”列则不通过")

    def check(builder: Builder, sheet: Worksheet, grid: Cells) -> None:
        header = _tooling_header_defect(builder, sheet, grid, tooling_header(grid), ("工艺类型", "模具设计尺寸"), quotes)
        if header is None:
            return
        rows = tooling_data_rows(header)
        if not rows:
            _no_process_rows(builder, sheet, grid, header, quotes)
            return
        scope = _row_scope(grid, header, rows)
        for item in rows:
            fact = _read_fact(grid, item.index, header.columns["模具设计尺寸"])
            label = f"模具设计尺寸（第{item.index}行）"
            if not builder.filled(f"{sheet.title}:r{item.index}:模具设计尺寸", label, fact, quotes=quotes, scope=scope):
                continue
            assert isinstance(fact, Read)
            if _DIMENSION.match("".join(fact.raw.split())):
                continue
            builder.violation(
                f"{sheet.title}:r{item.index}:模具设计尺寸格式",
                "模具设计尺寸须写成 数字×数字×数字（长×宽×高，分隔符只认“×”，不带单位）",
                f"{label}写的是“{fact.raw.strip()}”，不是 数字×数字×数字 的格式",
                (fact.source,),
                quotes=quotes,
                scope=scope,
            )

    return _tooling_report(doc, batch, "L10:3", quotes, "模具设计尺寸格式", check, "每个工艺类型行的模具设计尺寸均为长×宽×高格式")


def tooling_object_confirm(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    quotes = ("内容去掉空格后须恰好为“有”或“无”", "为空也不通过", "遇到“编制”所在行或连续 6 个空行即视为表格结束")

    def check(builder: Builder, sheet: Worksheet, grid: Cells) -> None:
        header = _tooling_header_defect(builder, sheet, grid, tooling_header(grid), ("工艺类型", "实物确认"), quotes)
        if header is None:
            return
        process_col, confirm_col = header.columns["工艺类型"], header.columns["实物确认"]
        low, high = max(1, min(process_col, confirm_col)), min(grid.max_col, max(process_col, confirm_col))
        stops = [compact(marker) for marker in TOOLING_STOP]
        checked: list[int] = []
        blank = 0
        for row in range(header.row + 1, grid.max_row + 1):
            texts = [compact(grid.text(row, col)) for col in range(low, high + 1)]
            if any(stop in text for text in texts if text for stop in stops):
                break
            written_cells = sum(1 for text in texts if text)
            if written_cells == 0:
                blank += 1
                if blank >= TOOLING_BLANK_STREAK:
                    break
                continue
            blank = 0
            process = compact(grid.text(row, process_col))
            if "请填写" in process or (not process and written_cells < 2):
                continue
            checked.append(row)
        if not checked:
            _no_process_rows(builder, sheet, grid, header, quotes)
            return
        for row in checked:
            builder.in_set(f"{sheet.title}:r{row}:实物确认", "实物确认", _read_fact(grid, row, confirm_col), TOOLING_OBJECT_CONFIRM, quotes)

    return _tooling_report(doc, batch, "L10:6", quotes, "实物确认列", check, "各检查行的实物确认均为有或无")


# ── Pictures placed on a tooling report ───────────────────────────────────────────────────────────

Anchor = tuple[int, int, int, int]  # first row, first column, last row, last column (one-based)


class PicturesUnreadable(RuntimeError):
    """The positions of the pictures of an original could not be read; presence is then unknown, not absent."""


def xls_picture_anchors(path: Path) -> dict[int, list[Anchor]]:
    """One-based BIFF picture anchors of each worksheet of an ``.xls`` file; drawings that are not pictures never count."""
    import olefile

    with olefile.OleFileIO(path) as container:
        name = "Workbook" if container.exists("Workbook") else "Book"
        stream = container.openstream(name).read()
    sheet_index = -1
    active: int | None = None
    pending: list[Anchor] = []
    found: dict[int, list[Anchor]] = {}
    position = 0
    while position + 4 <= len(stream):
        record, length = struct.unpack_from("<HH", stream, position)
        start, end = position + 4, position + 4 + length
        if end > len(stream):
            break
        data = stream[start:end]
        position = end
        if record == 0x0809 and length >= 4:  # BOF
            if struct.unpack_from("<H", data, 2)[0] == 0x0010:
                sheet_index += 1
                active, pending = sheet_index, []
            continue
        if record == 0x000A:  # EOF
            active, pending = None, []
            continue
        if active is None:
            continue
        if record == 0x00EC:  # MSODRAWING
            search = 0
            while True:
                marker = data.find(b"\x10\xf0", search)
                if marker < 2 or marker + 24 > len(data):
                    break
                if struct.unpack_from("<I", data, marker + 2)[0] == 18:
                    _, col_min, _, row_min, _, col_max, _, row_max, _ = struct.unpack_from("<9H", data, marker + 6)
                    pending.append((row_min + 1, col_min + 1, row_max + 1, col_max + 1))
                search = marker + 2
            continue
        if record != 0x005D or length < 10 or not pending:  # OBJ
            continue
        anchor = pending.pop(0)
        if struct.unpack_from("<H", data, 4)[0] == 8:  # picture
            found.setdefault(active, []).append(anchor)
    return found


def picture_anchors(carrier: CarrierWorkbook, sheet: Worksheet) -> list[Anchor]:
    if carrier.source_format in {"xlsx", "xlsm"}:
        anchors: list[Anchor] = []
        for image in getattr(sheet, "_images", ()):
            start = getattr(image.anchor, "_from", None)
            if start is None:
                continue
            end = getattr(image.anchor, "to", None) or start
            anchors.append((start.row + 1, start.col + 1, end.row + 1, end.col + 1))
        return anchors
    if carrier.source_format == "xls":
        try:
            index = list(sheet.parent.worksheets).index(sheet)
            return xls_picture_anchors(carrier.doc.path).get(index, [])
        except (OSError, ValueError, struct.error) as exc:
            raise PicturesUnreadable("无法读取原件中的图片位置") from exc
        except Exception as exc:
            if type(exc).__name__ == "OleFileError":
                raise PicturesUnreadable("无法读取原件中的图片位置") from exc
            raise
    return []


def _pdf_spans(page: Any) -> tuple[list[dict[str, Any]], list[tuple[float, float, float, float]]]:
    blocks = page.get_text("dict").get("blocks", [])
    spans = [span for block in blocks if block.get("type") == 0 for line in block.get("lines", []) for span in line.get("spans", [])]
    images = [tuple(float(value) for value in block.get("bbox", (0, 0, 0, 0))) for block in blocks if block.get("type") == 1]
    return spans, images  # type: ignore[return-value]


def pdf_picture_under_column(path: Path, label: str) -> tuple[int, ...]:
    """Pages where a picture lies below (and overlapping horizontally) the column title ``label``."""
    pages: list[int] = []
    try:
        with fitz.open(path) as document:
            for number, page in enumerate(document, 1):
                spans, images = _pdf_spans(page)
                for span in spans:
                    if label not in "".join(str(span.get("text", "")).split()):
                        continue
                    left, _, right, bottom = (float(value) for value in span.get("bbox", (0, 0, 0, 0)))
                    top = float(span.get("bbox", (0, 0, 0, 0))[3])
                    if any(box[2] >= left and box[0] <= right and box[1] >= top for box in images):
                        pages.append(number)
                        break
    except (OSError, ValueError, RuntimeError) as exc:
        raise PicturesUnreadable(f"无法读取原PDF“{label}”列的图片位置") from exc
    return tuple(dict.fromkeys(pages))


def pdf_signature_pictures(path: Path) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Pages where a picture sits in the 编制 band and in the 审核 band, read from the labels' own positions."""
    compiler_pages: list[int] = []
    reviewer_pages: list[int] = []
    try:
        with fitz.open(path) as document:
            for number, page in enumerate(document, 1):
                spans, images = _pdf_spans(page)

                def label(*tokens: str) -> dict[str, Any] | None:
                    return next((span for span in spans if any(token in "".join(str(span.get("text", "")).lower().split()) for token in tokens)), None)

                compiler, reviewer, approval = label("编制", "edit"), label("审核", "check"), label("批准", "approve")
                if compiler is None or reviewer is None:
                    continue

                def in_band(box: Sequence[float], x_max: float) -> bool:
                    x_min, y_min, y_max = float(box[2]), float(box[1]) - 3, float(box[3]) + 3
                    return any(item[2] >= x_min and item[0] <= x_max and item[3] >= y_min and item[1] <= y_max for item in images)

                if in_band(compiler["bbox"], float(reviewer["bbox"][0])):
                    compiler_pages.append(number)
                if in_band(reviewer["bbox"], float(approval["bbox"][0]) if approval is not None else float(page.rect.width)):
                    reviewer_pages.append(number)
    except (OSError, ValueError, RuntimeError) as exc:
        raise PicturesUnreadable("无法读取原PDF的签名图片位置") from exc
    return tuple(dict.fromkeys(compiler_pages)), tuple(dict.fromkeys(reviewer_pages))


def _pdf_page_source(carrier: CarrierWorkbook, page: int) -> EvidenceSource:
    return EvidenceSource(file_version_id=carrier.file_version_id, kind="structure", locator=PdfPage(page=page), excerpt="")


def tooling_photos(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    quotes = ("不包含“实物照片”列则不通过", "任一位置有一张图片即算存在")

    def check(builder: Builder, sheet: Worksheet, grid: Cells) -> None:
        header = _tooling_header_defect(builder, sheet, grid, tooling_header(grid), ("实物照片",), quotes)
        if header is None:
            return
        carrier = builder.carrier
        column, data_start = header.columns["实物照片"], header.cells["实物照片"][0] + 1
        title = header.source("实物照片")
        scope = ReadScope(total=1, checked=1, searched_sources=(title,))
        try:
            anchors = picture_anchors(carrier, sheet)
            if carrier.source_format == "xls":
                present = any(last_row >= data_start and first_col <= column <= last_col for _, first_col, last_row, last_col in anchors)
                pages: tuple[int, ...] = ()
            else:
                present = any(first_row >= data_start and first_col == column for first_row, first_col, _, _ in anchors)
                pages = ()
            if not present and carrier.source_format == "pdf":
                pages = pdf_picture_under_column(carrier.doc.path, "实物照片")
                present = bool(pages)
        except PicturesUnreadable as exc:
            builder.gap(f"photos:{sheet.title}", "实物照片列下的图片", f"{exc}，尚不能确认是否有图片，需人工复核", (title,))
            return
        if present:
            builder.witness(title, *(_pdf_page_source(carrier, page) for page in pages[:1]))
        else:
            builder.violation(f"photos:{sheet.title}", "“实物照片”列下须有图片", f"工作表“{sheet.title}”的实物照片列下未检测到图片", (title,), quotes=quotes, scope=scope)

    return _tooling_report(doc, batch, "L10:4", quotes, "实物照片列下的图片", check, "实物照片列下有图片")


def _placeholder_signature(text: str) -> bool:
    return "签名" in text and any(word in text for word in ("管理部门", "负责人", "合作伙伴"))


def tooling_signatures(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    quotes = ("不包含，则不通过", "只写有“管理部门负责人签名”等模板提示文字视为空", "字段名右侧放有签名图片的也视为不为空")
    rule_text = rule_text_of(doc, batch, "L10:5")
    with open_for(doc, PpapDocumentType.TOOLING_APPROVAL_REPORT) as carrier:
        if carrier.issue is not None:
            return unconfirmed(carrier, rule_text, "编制与审核签名", quotes)
        builder = Builder(carrier, rule_text)
        sheets = tooling_sheets(carrier)
        if not sheets:
            where = carrier.fallback_source()
            builder.violation("sheet:missing", "须有模具验收报告工作表", "原件中没有模具验收报告工作表", (where,), quotes=quotes, scope=ReadScope(total=1, checked=1, searched_sources=(where,)))
            return builder.finish("")
        sheet = sheets[0]
        grid = Cells(carrier, sheet)
        rows, cols = min(grid.max_row, 120), min(grid.max_col, 40)
        scope = _region_scope(grid, rows, cols)
        compiler = grid.labelled(("编制Edit", "编制"), rows=rows, cols=cols, lines=True)
        reviewer = grid.labelled(("审核Check", "审核"), rows=rows, cols=cols, lines=True)
        missing = [name for name, found in (("编制", compiler), ("审核", reviewer)) if not found]
        if missing:
            builder.violation(
                "fields:missing", "模具验收报告须包含“编制”“审核”字段", f"表头字段区缺少{'、'.join(f'“{name}”' for name in missing)}字段", scope.searched_sources, quotes=quotes, scope=scope
            )
            return builder.finish("")
        (c_row, c_col), (r_row, r_col) = compiler[0], reviewer[0]
        try:
            anchors = picture_anchors(carrier, sheet)
            pdf_compiler, pdf_reviewer = pdf_signature_pictures(carrier.doc.path) if carrier.source_format == "pdf" else ((), ())
        except PicturesUnreadable as exc:
            builder.gap("signatures", "编制与审核签名图片", f"{exc}，尚不能确认是否有签名，需人工复核", (grid.source(c_row, c_col), grid.source(r_row, r_col)))
            return builder.finish("")

        def band(row: int, first_col: int, last_col: int) -> bool:
            return any(top <= row <= bottom and right >= first_col and left <= last_col for top, left, bottom, right in anchors)

        bands = {
            "编制": (band(c_row, c_col + 1, r_col - 1), pdf_compiler, (c_row, c_col), 8),
            "审核": (band(r_row, r_col + 1, r_col + 5), pdf_reviewer, (r_row, r_col), 8),
        }
        for name, (picture, pdf_pages, label, width) in bands.items():
            label_source = grid.source(*label)
            inline = grid.inline_value(*label, ("编制Edit", "编制") if name == "编制" else ("审核Check", "审核"))
            fact = Read(inline, label_source) if inline else _value_right_of(grid, label, width, frozenset())
            if isinstance(fact, Unread):
                builder.gap(f"signature:{name}", f"“{name}”签名", fact.reason, (fact.source,))
                continue
            text = written(fact.raw)
            if picture or pdf_pages:
                builder.witness(label_source, *(_pdf_page_source(carrier, page) for page in pdf_pages[:1]))
            elif text and not _placeholder_signature(text):
                builder.witness(fact.source)
            else:
                shown = f"“{text}”" if text else "空白"
                builder.violation(
                    f"signature:{name}", f"“{name}”须有有效签名（文字或签名图片）", f"“{name}”字段右侧为{shown}，没有签名文字也没有签名图片", (label_source, fact.source), quotes=quotes, scope=scope
                )
        return builder.finish("编制与审核均有有效签名")


# ══════════════════════════════════════════════════════════════════════════════════════════════════
# L03 — DV报告 / PV报告 / 试验报告
# ══════════════════════════════════════════════════════════════════════════════════════════════════

DPVR_SHEET_TERMS = ("试验报告", "检测报告", "dvp", "dpvr", "test report")
DPVR_HEADER_ANCHORS: tuple[tuple[str, ...], ...] = (
    ("序号",),
    ("试验报告编号", "检测报告编号", "报告编号", "文件编号", "编号"),
    ("试验类型", "试验阶段", "测试阶段", "项目阶段"),
    ("实际试验结果", "结果判定", "判定结果", "判定结论", "检测结论", "结论", "试验结果", "判定"),
)
DPVR_PASS_RESULTS = InSetExpect(allowed=("符合", "通过", "合格", "P", "pass"), case_insensitive=True)
DPVR_REPORT_NUMBER_LABELS = frozenset({"试验报告编号", "检测报告编号", "报告编号", "文件编号", "编号", "reportno", "reportnumber"})
DPVR_TEST_TYPE_FIELDS = ("试验类型", "试验阶段", "测试阶段", "项目阶段", "Test type")
DPVR_RESULT_FIELDS = ("结果判定", "判定结果", "判定结论", "检测结论", "结论", "Result judgment", "Conclusion")
DPVR_SAMPLE_FIELDS = ("样品数量", "样本数量", "测试样品数量", "试验样本描述", "Sample quantity")
DPVR_SAMPLE_LABELS = frozenset({"样品数量", "样本数量", "样品数", "样本数", "试验样本描述", "数量"})
DPVR_SAMPLE_PROSE = ("详见", "参见", "说明", "备注", "附件", "附页", "同上")
DPVR_TEST_TYPES = InSetExpect(allowed=("DV", "PV", "DV测试", "DV阶段", "PV测试", "PV阶段"), case_insensitive=True)
DPVR_FOREIGN_LABELS = (
    "样品名称",
    "试验项目",
    "试验标准",
    "试验设备",
    "设备有效日期",
    "试验室温",
    "试验人员",
    "试验地点",
    "试验起止日期",
    "样品状态描述",
    "试验方法",
    "试验要求",
    "试验数据",
    "实际试验结果",
    "试验结果",
    "判定结果",
    "编制",
    "备注",
    "页码",
    "Sample name",
    "Test item",
    "Test standard",
    "Equipment",
    "Test operator",
    "Test site",
    "Start and end date",
    "Test method",
    "Test requirements",
    "Remark",
    "Result",
    "Judgment",
    "Compiler",
    "Page",
)
DPVR_PHASES: tuple[tuple[str, tuple[str, ...]], ...] = (("前", ("试验前", "beforethetest")), ("中", ("试验中", "inprocess")), ("后", ("试验后", "afterthetest", "afterthetes")))
DPVR_PHASE_NAMES = {"前": "试验前", "中": "试验中", "后": "试验后"}
DPVR_COLUMNS: dict[str, ColumnBindSpec] = {
    "序号": ColumnBindSpec(("序号", "序列号", "NO", "No."), exact=True),
    "试验报告编号": ColumnBindSpec(("试验报告编号", "检测报告编号", "报告编号", "文件编号", "编号", "Report No"), exact=True),
    "实际试验结果": ColumnBindSpec(("实际试验结果", "结果判定 Result judgment", "结果判定", "判定结果", "判定结论", "检测结论", "结论", "Conclusion", "试验结果", "判定"), exact=True),
    "试验类型": ColumnBindSpec(("试验类型", "试验阶段", "测试阶段", "项目阶段"), exact=True),
    "试验前图片": ColumnBindSpec(("试验前图片", "测试前照片", "试验前"), exact=True),
    "试验中图片": ColumnBindSpec(("试验中图片", "测试中照片", "试验中", "实验中"), exact=True),
    "试验后图片": ColumnBindSpec(("试验后图片", "测试后照片", "试验后"), exact=True),
    "试验样本描述": ColumnBindSpec(("试验样本描述", "样品数量", "样本数量", "样品数", "样本数"), exact=True),
    "数量": ColumnBindSpec(("数量",), exact=True),
}
DPVR_CELL_ROWS, DPVR_CELL_COLS = 180, 80
DPVR_PHASE_ROWS = 220
SEAL_DESCRIPTION = (
    "原件中是否存在实际印章。本条仅判断是否存在，不要求完整圆形、完整章名、日期或鉴真。"
    "被页面裁切后仍可见的印章弧线及沿弧排列的文字，足以确认印章存在。"
    "单独的红色线条、公司标识或印章字段文字不能代替实际印章。"
)


def label_key(value: object) -> str:
    return re.sub(r"[\s:：()（）/\\._,，;；-]+", "", str(value or "").strip().lower())


def matches_any_label(value: object, labels: Sequence[str]) -> bool:
    key = label_key(value)
    return bool(key) and any(label_key(label) in key for label in labels if label_key(label))


def is_layered_value(value: object, labels: Sequence[str]) -> bool:
    text = written(value)
    return bool(text) and not matches_any_label(text, tuple(dict.fromkeys((*labels, *DPVR_FOREIGN_LABELS))))


_REPORT_SERIAL_HEADERS = {label_key(name) for name in DPVR_COLUMNS["序号"].aliases}
_REPORT_FIELD_HEADERS: dict[tuple[str, ...], tuple[str, ...]] = {
    labels: tuple(sorted((label_key(name) for name in labels), key=len, reverse=True)) for labels in (DPVR_RESULT_FIELDS, DPVR_TEST_TYPE_FIELDS)
}


def field_label_only(value: object, headers: Sequence[str]) -> bool:
    key = label_key(value)
    if not key:
        return False
    for label in headers:
        key = key.replace(label, "")
    return not key


def phase_keys(value: object) -> set[str]:
    key = label_key(value)
    return {phase for phase, tokens in DPVR_PHASES if any(token in key for token in tokens)}


def label_only_value(value: object, labels: frozenset[str]) -> bool:
    return compact(value).rstrip(":：") in labels


def dedupe(items: Iterable[Read[str]]) -> list[Read[str]]:
    return list(dict.fromkeys(item for item in items if item.raw.strip()))


@dataclass(frozen=True)
class Dpvr:
    """What a test report offers the six clauses: its report sheets, the original PDF (when it is one) and its page texts."""

    carrier: CarrierWorkbook
    sheets: tuple[Worksheet, ...]
    pdf: Path | None

    def pdf_text(self) -> str:
        if self.pdf is None:
            return ""
        try:
            with fitz.open(self.pdf) as document:
                return "\n".join(page.get_text("text") for page in document)
        except Exception as exc:
            raise UnreadableOriginal("PDF 文字层读取失败，未能核实报告内容。", None) from exc

    def pdf_source(self, text: str) -> EvidenceSource:
        """Where a text read from the PDF stands: the page that holds it, or the whole file when no page text holds it."""
        return self.carrier.translate_source(EvidenceSource(file_version_id=self.carrier.file_version_id, kind="structure", locator=FileSpan(), excerpt=text.strip()[:500]))


def dpvr_sheets(carrier: CarrierWorkbook) -> tuple[Worksheet, ...]:
    sheets = sheet_cells(carrier)
    named = [sheet for sheet in sheets if any(term in sheet.title.lower() for term in DPVR_SHEET_TERMS)]
    if named:
        return tuple(named)
    found = []
    for sheet in sheets:
        grid = Cells(carrier, sheet)
        for row in range(1, min(grid.max_row, 180) + 1):
            texts = [compact(grid.text(row, col)) for col in range(1, min(grid.max_col, 100) + 1)]
            if sum(1 for aliases in DPVR_HEADER_ANCHORS if any(compact(alias) in text for alias in aliases for text in texts if text)) >= 2:
                found.append(sheet)
                break
    return tuple(found)


def open_dpvr(carrier: CarrierWorkbook) -> Dpvr:
    return Dpvr(carrier, dpvr_sheets(carrier), carrier.doc.path if carrier.source_format == "pdf" else None)


def field_values_at(grid: Cells, row: int, col: int, labels: Sequence[str], *, first_only: bool) -> Iterator[Read[str] | Unread]:
    """Read the first field to the right and the contiguous values below this field label."""
    right = grid.bounds(row, col)[3] + 1
    for target in range(right, min(grid.max_col, right + 8) + 1):
        if grid.filled(row, target) or grid.unread_reason(row, target):
            fact = _read_fact(grid, row, target)
            if isinstance(fact, Unread) or is_layered_value(fact.raw, labels):
                yield fact
                if first_only:
                    return
            break
    blanks = 0
    for below in range(grid.bounds(row, col)[2] + 1, min(grid.max_row, row + 20) + 1):
        if not grid.filled(below, col) and not grid.unread_reason(below, col):
            blanks += 1
            if blanks >= 2:
                break
            continue
        blanks = 0
        fact = _read_fact(grid, below, col)
        if isinstance(fact, Read) and not is_layered_value(fact.raw, labels):
            break
        yield fact
        if first_only:
            return


def _report_header(value: object, aliases: Collection[str]) -> bool:
    return isinstance(value, str) and any(label_key(line) in aliases for line in value.splitlines())


def workbook_summary_fields(grid: Cells, table: Mapping[str, Any], headers: Sequence[str]) -> tuple[list[Read[str] | Unread], set[tuple[int, int]]]:
    """Read the named columns for every numbered row and locate standalone labels in the same sheet."""
    serials: dict[int, list[int]] = {}
    results: dict[int, list[int]] = {}
    labels: set[tuple[int, int]] = set()
    facts: list[Read[str] | Unread] = []
    for address, cell in table["cells"].items():
        value = cell["value"]
        if cell["state"] != "known" or not isinstance(value, str):
            continue
        if _report_header(value, _REPORT_SERIAL_HEADERS):
            row, col = coordinate_to_tuple(address)
            serials.setdefault(row, []).append(col)
        elif _report_header(value, headers) or field_label_only(value, headers):
            row, col = coordinate_to_tuple(address)
            results.setdefault(row, []).append(col)
            labels.add((row, col))
        elif field_label_only(re.split(r"[:：=]", value, maxsplit=1)[0], headers):
            labels.add(coordinate_to_tuple(address))

    sections = sorted(serials)
    for top, end in zip(sections, [*sections[1:], grid.max_row + 1]):
        if len(serials[top]) != 1 or top not in results:
            continue
        serial = serials[top][0]
        columns = sorted(results[top])
        labels.difference_update((top, col) for col in columns)
        for row in range(top + 1, end):
            if serial_is_data(grid.raw(row, serial)):
                facts.extend(_read_fact(grid, row, col) for col in columns)
    return facts, labels


def _cell_phase(grid: Cells, row: int, col: int, text: str, headers: Sequence[str]) -> Read[str] | Unread | None:
    """Read a phase on the label line or the immediately following line within this same original cell."""
    lines = text.splitlines()
    first = re.split(r"[:：=]", lines[0], maxsplit=1)
    label = first[0].strip()
    if not field_label_only(label, headers):
        return None
    selector: FieldLabel
    if len(first) == 2 and first[1].strip():
        selector = label
    elif len(lines) > 1 and not field_label_only(text, headers):
        selector = FollowingLine(after_label=label)
    else:
        return None
    cell = _read_fact(grid, row, col)
    if isinstance(cell, Unread):
        return cell
    value = inline_field_value(cell.raw, selector)
    if value is None:
        return Unread("同一原件格中的试验类型标签不能唯一确定字段值", cell.source)
    return Read(value, cell.source, inline_label=selector)


def workbook_field_facts(report: Dpvr, labels: Sequence[str], *, field_headers: Sequence[str] = (), column_headers: Collection[PdfCell] = (), phase: bool = False) -> list[Read[str] | Unread]:
    facts: list[Read[str] | Unread] = []
    numbered: list[Read[str] | Unread] = []
    tables = {table["id"]: table for table in report.carrier.doc.snapshot["tables"]} if field_headers and report.carrier.source_format in {"xlsx", "xls", "xlsm"} else {}
    for sheet in report.sheets:
        grid = Cells(report.carrier, sheet)
        sites: Iterable[tuple[int, int]]
        if sheet.title in tables:
            values, standalone = workbook_summary_fields(grid, tables[sheet.title], field_headers)
            numbered.extend(values)
            sites = sorted(standalone)
        else:
            sites = ((row, col) for row in range(1, min(grid.max_row, DPVR_CELL_ROWS) + 1) for col in range(1, min(grid.max_col, DPVR_CELL_COLS) + 1))
        for row, col in sites:
            if grid.anchor(row, col) != (row, col):
                continue
            text = grid.text(row, col)
            if not text or len(text.splitlines()) > 4 or len(text) > 160 or not matches_any_label(text, labels):
                continue
            if report.pdf is not None and field_headers and grid.unread_reason(row, col):
                continue
            if column_headers and grid.source(row, col).locator in column_headers:
                continue
            if phase and (same_cell := _cell_phase(grid, row, col, text, field_headers)) is not None:
                facts.append(same_cell)
                continue
            values = list(field_values_at(grid, row, col, labels, first_only=phase))
            if field_headers and not values and field_label_only(text, field_headers):
                # The adjacent blank is an original value only when its own cell can be read.
                right = grid.bounds(row, col)[3] + 1
                if grid.filled(row, right):
                    below = grid.bounds(row, col)[2] + 1
                    if not grid.filled(below, col):
                        values.append(_read_fact(grid, below, col))
                    else:
                        values.append(Unread(f"“{text}”右侧及下方均是其他字段，填写位置未核实。", grid.source(row, col)))
                else:
                    values.append(_read_fact(grid, row, right))
            facts.extend(values)
    return [*numbered, *dict.fromkeys(facts)]


def layered_values(report: Dpvr, labels: Sequence[str]) -> list[Read[str]]:
    values = [fact for fact in workbook_field_facts(report, labels) if isinstance(fact, Read)]
    return values or [fact for fact in pdf_field_values(report, labels) if isinstance(fact, Read)]


def _pdf_column_cell(cells: Sequence[tuple[PdfCell, dict[str, Any]]], bounds: fitz.Rect, tolerance: float) -> tuple[PdfCell, dict[str, Any]] | None:
    matches = []
    for loc, cell in cells:
        left, _, right, _ = cell["source"]["bbox"]
        if abs(left - bounds.x0) <= tolerance and abs(right - bounds.x1) <= tolerance:
            matches.append((loc, cell))
    return matches[0] if len(matches) == 1 else None


def pdf_summary_fields(report: Dpvr, field_headers: Sequence[str]) -> tuple[list[Read[str] | Unread], dict[PdfCell, fitz.Rect]]:
    """Bind numbered summary rows to the original serial and conclusion columns, including continued pages."""
    facts: list[Read[str] | Unread] = []
    headers: dict[PdfCell, fitz.Rect] = {}
    if report.pdf is None:
        return facts, headers
    # Across pages the grid column index may change when an unrelated table ends.
    # Continue only the same physical columns with the next serial at the top of the next page.
    columns: tuple[fitz.Rect, ...] | None = None
    last_page = 0
    last_serial = ""
    for table in report.carrier.doc.snapshot.get("tables", ()):
        page = table["page"]
        if page != last_page + 1:
            columns = None
        tolerance = table["vector_boundary_tolerance"]
        rows: dict[int, list[tuple[PdfCell, dict[str, Any]]]] = {}
        for address, cell in table["cells"].items():
            row, col = coordinate_to_tuple(address)
            loc = PdfCell(page=page, row=row, column=col)
            rows.setdefault(row, []).append((loc, cell))
        for row, cells in sorted(rows.items()):
            serial_heads = [c for _, c in cells if c["state"] == "known" and _report_header(c["value"], _REPORT_SERIAL_HEADERS)]
            if serial_heads:
                result_heads = {
                    loc: fitz.Rect(c["source"]["bbox"]) for loc, c in cells if c["state"] == "known" and (_report_header(c["value"], field_headers) or field_label_only(c["value"], field_headers))
                }
                columns = None
                last_serial = ""
                if len(serial_heads) == 1 and result_heads:
                    headers.update(result_heads)
                    columns = (fitz.Rect(serial_heads[0]["source"]["bbox"]), *sorted(result_heads.values(), key=lambda box: box.x0))
                continue
            if columns is None:
                continue

            serial_cell = _pdf_column_cell(cells, columns[0], tolerance)
            serial = written(serial_cell[1]["value"]) if serial_cell and serial_cell[1]["state"] == "known" else ""
            if row == 1 and (not serial.isdecimal() or not last_serial.isdecimal() or int(serial) != int(last_serial) + 1):
                columns = None
                continue
            results = [_pdf_column_cell(cells, bounds, tolerance) for bounds in columns[1:]]
            if not serial_is_data(serial):
                # A ruled section title or an empty numbered field is still inside the same table.
                # A break in its column structure or another header ends the binding.
                section = any(
                    c["state"] == "known" and c["source"]["bbox"][0] <= min(col.x0 for col in columns) + tolerance and c["source"]["bbox"][2] >= max(col.x1 for col in columns) - tolerance
                    for _, c in cells
                )
                empty_results = all(result is not None and result[1]["state"] == "known" and not written(result[1]["value"]) for result in results)
                if row == table["rows"] or not (section or serial_cell and empty_results):
                    columns = None
                continue
            last_serial = serial
            for index, result in enumerate(results, 1):
                if result is None:
                    facts.append(Unread(f"第{page}页第{row}行已识别序号，第{index}个已声明字段的原件位置未能核实"))
                    continue
                loc, cell = result
                raw = written(cell["value"])
                source = EvidenceSource(file_version_id=report.carrier.file_version_id, kind="structure", locator=loc, excerpt=raw[:500] if cell["state"] == "known" else "")
                facts.append(Read(raw, source) if cell["state"] == "known" else Unread("编号行的字段值未读清", source))
        last_page = page
    return facts, headers


def report_field_facts(report: Dpvr, labels: tuple[str, ...], *, phase: bool = False) -> list[Read[str] | Unread]:
    field_headers = _REPORT_FIELD_HEADERS[labels]
    if report.pdf is None:
        return workbook_field_facts(report, labels, field_headers=field_headers, phase=phase)
    facts, headers = pdf_summary_fields(report, field_headers)
    facts = list(dict.fromkeys((*facts, *workbook_field_facts(report, labels, field_headers=field_headers, column_headers=headers, phase=phase))))
    native = pdf_field_values(report, labels, column_headers=headers, next_line=phase)
    if not native:
        return facts
    # A PDF table cell and a native text rectangle can describe the very same answer.
    cell_bounds = {loc: bounds for (_, bounds), (loc, _) in native_pdf_cells(report.carrier.doc.snapshot).items()} if facts else {}
    covered = []
    for fact in facts:
        if not isinstance(fact, Read) or not isinstance(loc := fact.source.locator, (PdfCell, PdfPage)):
            continue
        bounds = cell_bounds.get(loc) if isinstance(loc, PdfCell) else loc.region
        if bounds:
            covered.append((loc.page, fitz.Rect(bounds), fact.raw))
    for item in native:
        if isinstance(item, Unread):
            facts.append(item)
            continue
        loc = item.source.locator
        if isinstance(loc, PdfPage) and loc.region and any(page == loc.page and value == item.raw and box.contains(fitz.Rect(loc.region)) for page, box, value in covered):
            continue
        facts.append(item)
    return facts


def pdf_field_values(report: Dpvr, labels: Sequence[str], *, column_headers: Mapping[PdfCell, fitz.Rect] | None = None, next_line: bool = False) -> list[Read[str] | Unread]:
    """Read original inline fields, their right-hand value, or the next line when the clause specifies it."""
    if report.pdf is None:
        return []
    values: list[Read[str] | Unread] = []
    names = tuple(sorted((label_key(label) for label in labels), key=len, reverse=True))
    try:
        with fitz.open(report.pdf) as document:
            for page in document:
                page.set_rotation(0)
                text = page.get_text(sort=True)
                if not matches_any_label(text, labels):
                    continue
                inline_boxes = [box for loc, box in (column_headers or {}).items() if loc.page == page.number + 1]
                lines = [
                    (fitz.Rect(line["bbox"]), "".join(span["text"] for span in line["spans"]).strip())
                    for block in page.get_text("dict", flags=fitz.TEXTFLAGS_TEXT)["blocks"]
                    for line in block.get("lines", ())
                ]
                for index, (box, content) in enumerate(lines):
                    parts = re.split(r"[:：]", content, maxsplit=1)
                    label = parts[0].strip()
                    if not field_label_only(label, names) or any(covered.contains(box) for covered in inline_boxes):
                        continue
                    locator = PdfPage(page=page.number + 1, region=tuple(box))
                    source = EvidenceSource(file_version_id=report.carrier.file_version_id, kind="structure", locator=locator, excerpt=content[:500])
                    if len(parts) == 2 and (value := parts[1].strip()):
                        values.append(Read(value, source, inline_label=label))
                        inline_boxes.append(box)
                    elif next_line:
                        # The full bilingual label is one operand; its English half is never a value.
                        inline_boxes.append(box)
                        right = [(area.x0, j) for j, (area, _) in enumerate(lines) if area.x0 >= box.x1 and min(area.y1, box.y1) > max(area.y0, box.y0)]
                        selector: FieldLabel | None = None
                        if right:
                            value_box, value = lines[min(right)[1]]
                        elif index + 1 < len(lines):
                            value_box, value = lines[index + 1]
                            if value_box.y0 <= box.y0 or value_box.x0 >= box.x1 or value_box.x1 <= box.x0:
                                value = ""
                            value_box = box | value_box
                            selector = FollowingLine(after_label=label)
                        else:
                            value_box, value = box, ""
                        if value and not re.search(r"[:：]", value) and is_layered_value(value, labels):
                            excerpt = str(page.get_text(clip=value_box)).strip()
                            if (inline_field_value(excerpt, selector) if selector is not None else excerpt) == value:
                                place = PdfPage(page=page.number + 1, region=tuple(value_box))
                                value_source = EvidenceSource(file_version_id=report.carrier.file_version_id, kind="structure", locator=place, excerpt=excerpt[:500])
                                values.append(Read(value, value_source, label_source=source, inline_label=selector))
                                continue
                        values.append(Unread("试验类型标签后的原件填写位置未读清。", source))
                if next_line:
                    # Every complete phase label was read above. A mention inside a remark is not another field.
                    continue
                words = page.get_text("words")
                for label in labels:
                    for anchor in page.search_for(label):
                        if any(box.contains(anchor) for box in inline_boxes):
                            continue
                        groups: dict[tuple[int, int], list[Any]] = {}
                        for word in words:
                            if word[0] < anchor.x1 + 2 or min(word[3], anchor.y1) <= max(word[1], anchor.y0):
                                continue
                            groups.setdefault((word[5], word[6]), []).append(word)
                        candidates = sorted(groups.values(), key=lambda group: min(word[0] for word in group))
                        if candidates:
                            value = " ".join(word[4] for word in sorted(candidates[0], key=lambda word: word[0]))
                            if is_layered_value(value, labels):
                                words_at_value = candidates[0]
                                box = fitz.Rect(words_at_value[0][:4])
                                for word in words_at_value[1:]:
                                    box |= fitz.Rect(word[:4])
                                locator = PdfPage(page=page.number + 1, region=(box.x0, box.y0, box.x1, box.y1))
                                values.append(Read(value, EvidenceSource(file_version_id=report.carrier.file_version_id, kind="structure", locator=locator, excerpt=value[:500])))
    except Exception as exc:
        raise UnreadableOriginal("PDF 字段读取失败，未能核实全部原件位置。", None) from exc
    return list(dict.fromkeys(values))


def pdf_report_numbers(report: Dpvr) -> list[Read[str]]:
    """Report numbers written after the field name in the original PDF: at least four letters, digits, ``-`` or ``_`` with a digit."""
    text = report.pdf_text()
    if not text:
        return []
    found = re.findall(
        r"(?:试验报告编号|检测报告编号|报告编号|文件编号|(?<![一-鿿])编号)\s*(?:[(（]?\s*Report\s*No\s*[)）]?\s*\.?|No\.?)?\s*[:：]?\s*([A-Za-z0-9][A-Za-z0-9_-]{3,})",
        text,
        flags=re.IGNORECASE,
    )
    return dedupe(Read(value, report.pdf_source(value)) for value in found if re.search(r"\d", value))


def dpvr_rows(report: Dpvr, roles: Sequence[str]) -> tuple[list[tuple[Worksheet, DetailRow]], ReadScope]:
    """The numbered rows of every report sheet that has the required columns; a sheet without the table contributes none."""
    rows: list[tuple[Worksheet, DetailRow]] = []
    scopes: list[ReadScope] = []
    for sheet in report.sheets:
        table = scan_table(
            report.carrier,
            sheet,
            {role: DPVR_COLUMNS[role] for role in roles},
            ("序号",),
            header_band=(1, 2),
            inherit=roles,
            anchor=("序号",),
            row_filter=_dvp_row_filter,
            stop_tokens=("职责说明", "备注", "本页结束"),
            header_max_row=180,
        )
        if table.failure is not None:
            continue
        scopes.append(table.scope)
        rows.extend((sheet, row) for row in table.rows)
    return rows, join_scopes(*scopes) if scopes else ReadScope(total=0, checked=0)


def _dpvr_report(doc: Original, batch: GroupContextInput, clause_id: str, quotes: Sequence[str], requirement: str, build: Callable[[Builder, Dpvr], None]) -> ClauseProof | PreparedProof:
    rule_text = rule_text_of(doc, batch, clause_id)
    with open_for(doc, PpapDocumentType.DPVR) as carrier:
        if carrier.issue is not None:
            return unconfirmed(carrier, rule_text, requirement, quotes)
        builder = Builder(carrier, rule_text)
        report = open_dpvr(carrier)
        build(builder, report)
        return builder.finish(requirement)


def _no_report_rows(builder: Builder, report: Dpvr, what: str, quotes: Sequence[str]) -> None:
    where = report.carrier.fallback_source()
    builder.violation("report:rows", f"须读到{what}", f"报告中读不到{what}，也没有“序号”为数字的试验项目行", (where,), quotes=quotes, scope=ReadScope(total=1, checked=1, searched_sources=(where,)))


def dpvr_report_number(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    quotes = ("字段名后须写有至少 4 位、含数字的字母数字编号", "既读不到编号也没有试验项目行时不通过", "“/”“NA”视为空")

    def build(builder: Builder, report: Dpvr) -> None:
        numbers = pdf_report_numbers(report)
        if numbers:
            for index, item in enumerate(numbers, 1):
                if label_only_value(item.raw, DPVR_REPORT_NUMBER_LABELS):
                    builder.violation(f"number:{index}", "报告编号栏须填写编号，不能只写栏名", f"读到的编号“{item.raw}”只是字段名", (item.source,), quotes=quotes)
                else:
                    builder.witness(item.source)
            return
        rows, scope = dpvr_rows(report, ("序号", "试验报告编号"))
        if not rows:
            _no_report_rows(builder, report, "报告编号", quotes)
            return
        builder.add_scope(scope)
        for sheet, row in rows:
            fact = row.fields["试验报告编号"]
            if isinstance(fact, Read) and label_only_value(fact.raw, DPVR_REPORT_NUMBER_LABELS):
                builder.violation(
                    f"number:{sheet.title}:r{row.row_index}", "报告编号栏须填写编号，不能只写栏名", f"第{row.row_index}行“试验报告编号”只写了“{written(fact.raw)}”", (fact.source,), quotes=quotes
                )
            else:
                builder.filled(f"number:{sheet.title}:r{row.row_index}", f"试验报告编号（第{row.row_index}行）", fact, tokens=SLASH_NA, quotes=quotes)

    return _dpvr_report(doc, batch, "L03:1", quotes, "报告编号已填写", build)


def dpvr_results(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    quotes = ("内容去除空格后须与“符合”“通过”“合格”“P”“pass”之一完全一致", "字段名所在单元格右侧和下方都没有内容的判定或结论视为空，不通过", "判定、结论和试验项目行都找不到时不通过")

    def build(builder: Builder, report: Dpvr) -> None:
        facts = report_field_facts(report, DPVR_RESULT_FIELDS)
        if facts:
            for index, fact in enumerate(facts, 1):
                builder.in_set(f"result:{index}", "判定或结论", fact, DPVR_PASS_RESULTS, quotes)
            return
        rows, scope = dpvr_rows(report, ("序号", "实际试验结果"))
        if not rows:
            _no_report_rows(builder, report, "判定或结论", quotes)
            return
        builder.add_scope(scope)
        for sheet, row in rows:
            builder.in_set(f"result:{sheet.title}:r{row.row_index}", "判定或结论", row.fields["实际试验结果"], DPVR_PASS_RESULTS, quotes)

    return _dpvr_report(doc, batch, "L03:2", quotes, "判定或结论均为符合、通过、合格、P或pass", build)


def dpvr_test_type(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    quotes = ("去除空格后须为“DV”“PV”“DV测试”“DV阶段”“PV测试”“PV阶段”之一", "找不到该字段或没有试验项目行时不通过")

    def build(builder: Builder, report: Dpvr) -> None:
        facts = report_field_facts(report, DPVR_TEST_TYPE_FIELDS, phase=True)
        if not facts:
            _no_report_rows(builder, report, "试验类型", quotes)
        for index, fact in enumerate(facts, 1):
            builder.in_set(f"type:{index}", "试验类型", fact, DPVR_TEST_TYPES, quotes)

    return _dpvr_report(doc, batch, "L03:3", quotes, "试验类型均为DV或PV", build)


def _valid_sample_quantity(value: object) -> bool:
    text = "".join(str(value or "").split()).lower()
    if text.rstrip(":：") in DPVR_SAMPLE_LABELS:
        return False
    return not (any(hint in text for hint in DPVR_SAMPLE_PROSE) and not re.search(r"\d", text))


def dpvr_sample_quantity(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    quotes = ("只写字段名，或只有“详见/参见/说明/备注/附件/附页/同上”等说明文字而不含数字，均视为空", "找不到这些字段即不通过")

    def build(builder: Builder, report: Dpvr) -> None:
        rows, scope = dpvr_rows(report, ("序号", "试验样本描述", "数量"))
        numbered_sources: set[EvidenceSource] = set()
        for sheet, row in rows:
            for role in ("试验样本描述", "数量"):
                fact = row.fields[role]
                if isinstance(fact, MissingSlot):
                    continue
                if fact.source is not None:
                    numbered_sources.add(fact.source)
                label = f"{role}（第{row.row_index}行）"
                base = f"sample:{sheet.title}:r{row.row_index}"
                if builder.filled(base, label, fact, tokens=SLASH_NA, quotes=quotes) and isinstance(fact, Read) and not _valid_sample_quantity(fact.raw):
                    builder.violation(base, "须写明样品数量", f"{label}为“{written(fact.raw)}”，只有字段名或说明文字", (fact.source,), quotes=quotes)
                break
        if rows:
            builder.add_scope(scope)
        values = layered_values(report, DPVR_SAMPLE_FIELDS)
        for index, item in enumerate(values, 1):
            if item.source in numbered_sources:
                continue
            if _valid_sample_quantity(item.raw):
                builder.witness(item.source)
            else:
                builder.violation(f"sample:{index}", "须写明样品数量", f"读到的样品数量为“{item.raw}”，只有字段名或说明文字", (item.source,), quotes=quotes)
        if not (values or numbered_sources or builder.outcomes):
            _no_report_rows(builder, report, "样品数量", quotes)

    return _dpvr_report(doc, batch, "L03:6", quotes, "样品数量已填写", build)


def pdf_seal_presence(doc: Original, batch: GroupContextInput) -> tuple[bool | None, tuple[EvidenceSource, ...]]:
    """Whether the original PDF carries an actual seal on any page, read as located visual facts; unknown stays unknown."""
    from typing import cast

    from audit.engine.checkers.pdf_presence import read_pdf_presence
    from audit.tools.read import evidence_source

    known = batch.by_audit_id.get(doc.file_version_id)
    audit = known.model_copy(update={"file_url": str(doc.path)}) if known is not None else AuditInput(audit_id=doc.file_version_id, file_url=str(doc.path))
    cache = cast(dict[Any, Any], doc.read_cache).setdefault("li-dpvr-pdf-seal", {})
    if "outcome" in cache:
        cached = cache["outcome"]
        if isinstance(cached, Exception):
            raise cached
        return cached
    witnessed: list[tuple[Any, str, bool]] = []

    def witness(locator: Any, excerpt: str, **kwargs: Any) -> None:
        witnessed.append((locator, excerpt, bool(kwargs.get("visual", False))))

    try:
        present = read_pdf_presence(audit, field="seal", description=SEAL_DESCRIPTION, witness=witness, operation="dpvr_seal", cache=cache)
    except Exception as exc:
        cache["outcome"] = exc
        raise
    sources: list[EvidenceSource] = []
    for locator, excerpt, visual in witnessed:
        if isinstance(locator, Mapping) and (locator.get("observed_value") is True or locator.get("element") == "seal" or present is not True):
            source = evidence_source(doc.file_version_id, locator, excerpt, visual=visual)
            if source not in sources:
                sources.append(source)
    result = (present, tuple(sources))
    cache["outcome"] = result
    return result


def _unavailable(exc: Exception) -> bool:
    """A visual read that cannot be completed (no model granted, facts unobtainable, a guard stop of kind UNABLE) leaves the fact open."""
    from documents.model_access import ModelUnavailable

    if isinstance(exc, ModelUnavailable):
        return exc.code in ModelUnavailable.UNGRANTED
    return type(exc).__name__ == "VisualFactsUnavailable" or getattr(exc, "status", None) == "UNABLE"


def dpvr_seal(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    quotes = ("任一页上有实际印章即通过", "PDF 原件上无法确认是否有印章时无法判断，转人工", "Excel 原件看报告工作表中是否有印章图片，没有则不通过")
    rule_text = rule_text_of(doc, batch, "L03:4")
    if doc.path.suffix.lower() == ".pdf":
        fallback = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=FileSpan())
        try:
            present, sources = pdf_seal_presence(doc, batch)
        except Exception as exc:
            if _unavailable(exc):
                gap = UnreadGap(point_id="seal", scope_label="原PDF印章", reason="原PDF印章尚不能确认，请核对原件", sources=(fallback,))
                return ClauseProof(outcomes=(Undetermined(gap=gap),))
            raise UnreadableOriginal("原件模型请求失败或结果尚未确认，尚未取得业务结论。", None) from exc
        cited = sources or (fallback,)
        scope = ReadScope(total=1, checked=1, searched_sources=cited)
        if present is True:
            return ClauseProof(outcomes=(Met(witnesses=cited, summary="原PDF检测到实际印章"),), scope=scope)
        if present is False:
            defect = ScopeDefect(
                point_id="seal",
                requirement="报告须有实际印章",
                observation="完整原PDF中未检测到印章",
                rule_quote=quote_clause(rule_text, *quotes),
                scope=scope,
                sources=cited,
            )
            return ClauseProof(outcomes=(Violated(defect=defect),), scope=scope)
        gap = UnreadGap(point_id="seal", scope_label="原PDF印章", reason="原PDF印章尚不能确认，请核对原件", sources=cited)
        return ClauseProof(outcomes=(Undetermined(gap=gap),), scope=scope)
    with open_for(doc, PpapDocumentType.DPVR) as carrier:
        if carrier.issue is not None:
            return unconfirmed(carrier, rule_text, "报告印章", quotes)
        builder = Builder(carrier, rule_text)
        where = carrier.fallback_source()
        scope = ReadScope(total=1, checked=1, searched_sources=(where,))
        report = open_dpvr(carrier)
        if not report.sheets:
            builder.violation("seal", "报告须有印章", "未找到报告工作表，未检测到可验证的印章证据", (where,), quotes=quotes, scope=scope)
            return builder.finish("")
        for sheet in report.sheets:
            try:
                found = sheet_has_seal(sheet)
            except Exception:
                builder.gap(
                    f"seal:{sheet.title}", f"工作表“{sheet.title}”的印章", f"工作表“{sheet.title}”的图片未能完成印章识别，尚不能确认是否有印章，需人工复核", (Cells(carrier, sheet).source(1, 1),)
                )
                continue
            if found:
                builder.witness(Cells(carrier, sheet).source(1, 1))
                return builder.finish(f"工作表“{sheet.title}”检测到印章")
        if not builder.outcomes:
            builder.violation("seal", "报告工作表须有印章图片", "未检测到可验证的印章证据", (where,), quotes=quotes, scope=scope)
        return builder.finish("")


def sheet_has_seal(sheet: Worksheet) -> bool:
    """Whether any picture on the worksheet is a seal; a detector failure propagates, since it does not prove a seal absent."""
    pictures = []
    for image in getattr(sheet, "_images", None) or ():
        data = getattr(image, "_ppap_cached_data", None)
        if not data and callable(getattr(image, "_data", None)):
            data = image._data()
        if data:
            pictures.append("data:image/jpeg;base64," + base64.b64encode(data).decode("ascii"))
    if not pictures:
        return False
    from documents.images.detectors import detect_seal

    return any(detect_seal(picture) for picture in pictures)


def pdf_phase_pictures(path: Path) -> dict[str, tuple[bool, int | None]] | None:
    """Per phase: whether an original PDF page that writes the phase also carries a picture (and which page), None when unreadable."""
    found: dict[str, tuple[bool, int | None]] = {}
    try:
        with fitz.open(path) as document:
            for number, page in enumerate(document, 1):
                has_picture = bool(page.get_images())
                for phase in phase_keys(page.get_text("text")):
                    previous = found.get(phase, (False, None))
                    found[phase] = (previous[0] or has_picture, previous[1] if previous[0] else (number if has_picture else previous[1]))
    except Exception:
        return None
    return found


def dpvr_phase_pictures(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    quotes = ("三个阶段都须有实际图片", "只有阶段文字、没有图片不算", "PDF 原件中无法确认某阶段的页面和图片时无法判断，转人工")

    def build(builder: Builder, report: Dpvr) -> None:
        carrier = report.carrier
        hits: dict[str, list[tuple[Worksheet, EvidenceSource]]] = {}
        for sheet in report.sheets:
            grid = Cells(carrier, sheet)
            for row in range(1, min(grid.max_row, DPVR_PHASE_ROWS) + 1):
                for col in range(1, min(grid.max_col, DPVR_CELL_COLS) + 1):
                    if grid.anchor(row, col) == (row, col) and grid.filled(row, col):
                        for phase in phase_keys(grid.text(row, col)):
                            hits.setdefault(phase, []).append((sheet, grid.source(row, col)))
        if hits:
            _phase_pictures_from_labels(builder, report, hits, quotes)
        else:
            _phase_pictures_from_columns(builder, report, quotes)

    return _dpvr_report(doc, batch, "L03:5", quotes, "试验前、试验中、试验后均有图片", build)


def _phase_pictures_from_labels(builder: Builder, report: Dpvr, hits: Mapping[str, Sequence[tuple[Worksheet, EvidenceSource]]], quotes: Sequence[str]) -> None:
    carrier = report.carrier
    where = carrier.fallback_source()
    scope = ReadScope(total=1, checked=1, searched_sources=(where,))
    order = ("前", "中", "后")
    missing = [phase for phase in order if phase not in hits]
    if missing:
        names = "、".join(DPVR_PHASE_NAMES[phase] for phase in missing)
        builder.violation("phase:text", "报告须有试验前、试验中、试验后三个阶段", f"报告中找不到{names}阶段文字", (where,), quotes=quotes, scope=scope)
        return
    if report.pdf is not None:
        pictures = pdf_phase_pictures(report.pdf)
        if pictures is None or any(phase not in pictures for phase in order):
            builder.gap("phase:pdf", "原PDF试验阶段图片", "无法在原PDF中定位试验前、中、后阶段图片，需人工核对", tuple(hits[phase][0][1] for phase in order))
            return
        without = [phase for phase in order if not pictures[phase][0]]
        if without:
            builder.violation(
                "phase:picture",
                "三个试验阶段都须有实际图片",
                f"{'、'.join(DPVR_PHASE_NAMES[phase] for phase in without)}阶段只有文字，未见图片",
                tuple(hits[phase][0][1] for phase in without),
                quotes=quotes,
                scope=scope,
            )
            return
        for phase in order:
            page = pictures[phase][1]
            builder.witness(hits[phase][0][1], _pdf_page_source(carrier, page) if page is not None else None)
        return
    drawn = {phase: any(getattr(sheet, "_images", None) for sheet, _ in hits[phase]) for phase in order}
    without = [phase for phase in order if not drawn[phase]]
    if without:
        builder.violation(
            "phase:picture",
            "三个试验阶段都须有实际图片",
            f"{'、'.join(DPVR_PHASE_NAMES[phase] for phase in without)}阶段只有文字，未见图片",
            tuple(hits[phase][0][1] for phase in without),
            quotes=quotes,
            scope=scope,
        )
        return
    builder.witness(*(hits[phase][0][1] for phase in order))


def _phase_pictures_from_columns(builder: Builder, report: Dpvr, quotes: Sequence[str]) -> None:
    from openpyxl.utils.cell import coordinate_to_tuple

    carrier = report.carrier
    where = carrier.fallback_source()
    scope = ReadScope(total=1, checked=1, searched_sources=(where,))
    if not report.sheets:
        builder.violation("phase:sheet", "须有试验报告工作表", "未找到有效工作表", (where,), quotes=quotes, scope=scope)
        return
    columns = {role: DPVR_COLUMNS[role] for role in ("序号", "试验前图片", "试验中图片", "试验后图片")}
    for sheet in report.sheets:
        table = scan_table(
            carrier, sheet, columns, ("序号",), header_band=(1, 2), inherit=("序号",), anchor=("序号",), row_filter=_dvp_row_filter, stop_tokens=("职责说明", "备注", "本页结束"), header_max_row=180
        )
        if table.failure is not None or not table.rows:
            builder.violation(f"phase:{sheet.title}", "试验报告须有“序号”为数字的试验项目行", f"工作表“{sheet.title}”未找到有效数据行", (where,), quotes=quotes, scope=scope)
            continue
        builder.add_scope(table.scope)
        anchors = {(start.row + 1, start.col + 1) for image in getattr(sheet, "_images", None) or () if (start := getattr(getattr(image, "anchor", None), "_from", None)) is not None}
        first, last = min(row.row_index for row in table.rows), max(row.row_index for row in table.rows)
        missing = []
        for phase, role in (("前", "试验前图片"), ("中", "试验中图片"), ("后", "试验后图片")):
            header = table.headers.get(role)
            column = coordinate_to_tuple(header.locator.cell)[1] if header is not None and isinstance(header.locator, ExcelCell) else None
            if column is None or not any(col == column and first <= row <= last for row, col in anchors):
                missing.append(phase)
        if missing:
            builder.violation(
                f"phase:{sheet.title}",
                "三个试验阶段图片列的数据行范围内都须有图片",
                f"工作表“{sheet.title}”缺少{'、'.join(DPVR_PHASE_NAMES[phase] for phase in missing)}阶段图片",
                tuple(source for source in table.headers.values()) or (where,),
                quotes=quotes,
                scope=scope,
            )
        else:
            builder.witness(*table.headers.values())
