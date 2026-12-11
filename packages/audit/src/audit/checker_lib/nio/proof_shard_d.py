"""Pure readers shared by NIO N14, N15, N16 and N17: every decision is a ``ClauseProof`` over located original facts.

The table leaves (N14 产能评估, N15 项目问题清单, N16 年度试验要求) read one worksheet view of an Excel original or of a
converted PDF through the declarative layout extractors; N17 (零件提交保证书) adds the Word and original-page visual
carriers. Nothing here opens a document format itself except the PSW-only reader at the end of the module.
"""

from __future__ import annotations

import base64
import hashlib
import math
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from functools import cache
from io import BytesIO
from typing import Any, Literal, cast

from documents.model_access import ModelUnavailable
from documents.original import Original
from documents.table.address import ref
from documents.word import WordBlock, WordDocument, WordParagraphBlock, WordTableBlock
from openpyxl.utils.cell import coordinate_to_tuple, get_column_letter, range_boundaries
from openpyxl.worksheet.worksheet import Worksheet
from PIL import Image

from audit.clauses import PreparedProof, UnreadableOriginal, clause_rule_text, quote_clause
from audit.contracts import AuditEvidence, AuditInput, EvidenceDiagnostic, EvidenceSource, GroupContextInput
from audit.engine.checkers import psw_scope
from audit.engine.checkers.excel_field_evidence import observe_excel_region
from audit.engine.checkers.psw_docx_evidence import _no_opaque_docx_graphics as no_opaque_docx_graphics
from audit.engine.checkers.psw_evidence_trace import required_psw_evidence
from audit.engine.checkers.psw_pdf_evidence import _original_pdf_sources as original_pdf_sources
from audit.engine.checkers.psw_visual_evidence import PSW_RULE_FIELDS, evaluate_psw_observation
from audit.engine.rule_engine.excel_ops import DefaultExcelOps
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, ExcelRange, FileSpan
from audit.proofs import ClauseProof, Met, PointOutcome, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated, is_blank_token
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import (
    DOCX_TABLE_FORMATS,
    PSW_DOCX_CONTRACT,
    CarrierWorkbook,
    finish_carrier,
    issue_proof,
    met_outcome,
    open_carrier_workbook,
    undetermined_unread,
    unique_point_id,
    violated_in_set,
    violated_non_empty,
    violated_scope,
)
from audit.tools.compare import compact
from audit.tools.layout_extractors import ColumnBindSpec, DetailRow, FieldBindSpec
from audit.tools.layout_extractors import bind_fields as bind_raw
from audit.tools.read import evidence_source
from audit.tools.visual import VisualFactsUnavailable

Proof = ClauseProof | PreparedProof

CAPACITY_BLANK = ("none", "nan")
ISSUE_BLANK = ("none", "na", "nan")


@cache
def frozen_text(clause_id: str) -> str:
    """The frozen clause text of an NIO clause, used only when a standalone call carries no rule input."""
    from audit.customer_leaves import leaf_rules

    try:
        for row in leaf_rules("蔚来", clause_id.partition(":")[0])["rules"]:
            if row.get("id") == clause_id:
                return str(row.get("rule_to_check") or "")
    except Exception:
        return ""
    return ""


def rule_text_of(doc: Original, batch: GroupContextInput, clause_id: str) -> str:
    return clause_rule_text(doc, batch, default=frozen_text(clause_id))


def is_blank(raw: object, tokens: Sequence[str] = ()) -> bool:
    return is_blank_token(raw, blank_tokens=tokens)


def merge_scopes(*scopes: ReadScope | None) -> ReadScope | None:
    found = [scope for scope in scopes if scope is not None]
    if not found:
        return None
    empty = "；".join(dict.fromkeys(scope.empty_basis for scope in found if scope.empty_basis))
    return ReadScope(
        total=sum(scope.total for scope in found),
        checked=sum(scope.checked for scope in found),
        unread=tuple(dict.fromkeys(gap for scope in found for gap in scope.unread)),
        empty_basis=empty or None,
        searched_sources=tuple(dict.fromkeys(source for scope in found for source in scope.searched_sources)),
    )


def complete(scope: ReadScope) -> ReadScope:
    """The searched region of a scope, as a finished read (used when a defect rests on an absence)."""
    return ReadScope(total=1, checked=1, unread=(), searched_sources=scope.searched_sources)


@dataclass
class Draft:
    """Collects the outcomes of one clause over one or more worksheets of one carrier."""

    carrier: CarrierWorkbook
    rule_text: str
    quotes: tuple[str, ...] = ()
    limit: int = 30
    outcomes: list[PointOutcome] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)
    defects: int = 0
    dropped: int = 0
    gaps: int = 0
    witnesses: list[EvidenceSource] = field(default_factory=list)

    def pid(self, base: str) -> str:
        return unique_point_id(self.seen, base)

    def _defect(self, outcome: PointOutcome) -> None:
        if self.defects >= self.limit:
            self.dropped += 1
            return
        self.defects += 1
        self.outcomes.append(outcome)

    @property
    def clean(self) -> bool:
        return self.defects + self.dropped + self.gaps == 0

    def witness(self, *sources: EvidenceSource | None) -> None:
        for source in sources:
            if source is not None and len(self.witnesses) < 12 and source not in self.witnesses:
                self.witnesses.append(source)

    def gap(self, base: str, label: str, reason: str, sources: Sequence[EvidenceSource | None] = ()) -> None:
        self.gaps += 1
        self.outcomes.append(
            undetermined_unread(self.carrier, point_id=self.pid(base), scope_label=label, reason=reason.strip() or "原件内容无法读取", sources=tuple(s for s in sources if s is not None))
        )

    def fail(
        self,
        base: str,
        requirement: str,
        observation: str,
        sources: Sequence[EvidenceSource | None] = (),
        *,
        quotes: Sequence[str] = (),
        scope: ReadScope | None = None,
    ) -> None:
        self._defect(
            violated_scope(
                self.carrier,
                point_id=self.pid(base),
                requirement=requirement,
                observation=observation,
                rule_text=self.rule_text,
                preferred_quotes=(*quotes, *self.quotes),
                sources=tuple(s for s in sources if s is not None),
                scope=scope,
            )
        )

    def blank(self, base: str, name: str, source: EvidenceSource, tokens: Sequence[str] = (), *, quotes: Sequence[str] = (), scope: ReadScope | None = None) -> None:
        self._defect(
            violated_non_empty(
                self.carrier,
                point_id=self.pid(base),
                field=name,
                source=source,
                blank_tokens=tokens,
                rule_text=self.rule_text,
                preferred_quotes=(*quotes, *self.quotes),
                scope=scope,
            )
        )

    def not_in(self, base: str, name: str, source: EvidenceSource, allowed: Sequence[str], *, quotes: Sequence[str] = (), scope: ReadScope | None = None) -> None:
        self._defect(
            violated_in_set(
                self.carrier,
                point_id=self.pid(base),
                field=name,
                source=source,
                allowed=allowed,
                rule_text=self.rule_text,
                preferred_quotes=(*quotes, *self.quotes),
                scope=scope,
            )
        )

    def filled(
        self,
        base: str,
        name: str,
        fact: RawFact[Any],
        tokens: Sequence[str] = (),
        *,
        quotes: Sequence[str] = (),
        scope: ReadScope | None = None,
        absent: str | None = None,
    ) -> bool | None:
        """True when ``fact`` holds a value, False after reporting a missing or blank field, None after reporting a gap."""
        if isinstance(fact, MissingSlot):
            self.fail(base, absent or f"表中须含“{name}”字段", f"表中未找到“{name}”字段", fact.searched.searched_sources, quotes=quotes, scope=complete(fact.searched))
            return False
        if isinstance(fact, Unread):
            self.gap(base, f"“{name}”", fact.reason, (fact.source,))
            return None
        if is_blank(fact.raw, tokens):
            self.blank(base, name, fact.source, tokens, quotes=quotes, scope=scope)
            return False
        self.witness(fact.source)
        return True

    def finish(self, scope: ReadScope | None = None, *, notes: Sequence[str] = (), summary: str = "") -> Proof:
        extra = list(notes)
        if scope is not None and scope.unread:
            # A region that holds an unreadable cell cannot itself be cited as read text.
            scope = scope.model_copy(update={"searched_sources": ()})
        if self.dropped:
            extra.append(f"另有{self.dropped}处同类问题未逐一列出")
        outcomes = list(self.outcomes)
        if self.clean:
            outcomes.append(met_outcome(self.carrier, *self.witnesses, summary=summary))
        if not outcomes:
            outcomes.append(undetermined_unread(self.carrier, point_id=self.pid("unread"), scope_label="检查范围", reason="未取得可判断的原件内容"))
        return finish_carrier(self.carrier, outcomes, scope=scope, notes=extra)


@contextmanager
def opened(doc: Original, batch: GroupContextInput, clause_id: str, doc_type: PpapDocumentType, requirement: str) -> Iterator[tuple[CarrierWorkbook, str, Proof | None]]:
    """The carrier of ``doc`` and its frozen clause text; an unconfirmed PDF table yields a ready ``Undetermined`` proof."""
    rule_text = rule_text_of(doc, batch, clause_id)
    with open_carrier_workbook(doc, doc_type=doc_type) as carrier:
        if carrier.issue is not None or carrier.workbook is None:
            yield carrier, rule_text, issue_proof(carrier, rule_text=rule_text, requirement=requirement)
        else:
            yield carrier, rule_text, None


# ── Table scanning ────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class TableRead:
    rows: tuple[DetailRow, ...]
    headers: dict[str, EvidenceSource]
    scope: ReadScope
    failure: Literal["missing", "ambiguous"] | None = None
    reason: str = ""


def scan_table(carrier: CarrierWorkbook, sheet: Worksheet, columns: dict[str, ColumnBindSpec], required: Sequence[str], *, bands: Sequence[int] = (1, 2), **options: Any) -> TableRead:
    """One header row first, then a two-row header; the first reading that finds every required column wins."""
    first: TableRead | None = None
    for band in bands:
        rows, headers, scope = carrier.scan_detail_rows(sheet, columns=columns, required_columns=tuple(required), header_band=band, **options)
        failure: Literal["missing", "ambiguous"] | None = None
        reason = ""
        if not rows and scope.total == 0 and len(scope.unread) == 1 and scope.unread[0].point_id.endswith("!表头"):
            reason = scope.unread[0].reason
            failure = "ambiguous" if "出现多处" in reason else "missing"
        result = TableRead(rows, headers, scope, failure, reason)
        if failure is None:
            return result
        first = first or result
    assert first is not None
    return first


def header_failure(draft: Draft, table: TableRead, sheet: Worksheet, requirement: str, *, quotes: Sequence[str] = ()) -> bool:
    """Report a table whose header cannot be settled. True when the clause cannot go on."""
    if table.failure is None:
        return False
    if table.failure == "ambiguous":
        draft.gap(f"{sheet.title}!表头", "明细表表头", table.reason, table.scope.searched_sources)
    else:
        draft.fail(f"{sheet.title}!表头", requirement, table.reason, table.scope.searched_sources, quotes=quotes, scope=complete(table.scope))
    return True


def row_gaps(draft: Draft, sheet: Worksheet, row: DetailRow, roles: Sequence[str]) -> bool:
    """Report a row whose needed cells cannot be observed. True when it did."""
    unread = [row.fields[role] for role in roles if isinstance(row.fields.get(role), Unread)]
    if not unread:
        return False
    first = unread[0]
    assert isinstance(first, Unread)
    draft.gap(
        f"{sheet.title}!R{row.row_index}",
        f"第{row.row_index}行",
        "；".join(dict.fromkeys(item.reason for item in unread if isinstance(item, Unread))),
        [i.source for i in unread if isinstance(i, Unread)],
    )
    return True


def read_of(row: DetailRow, role: str) -> Read[Any] | None:
    fact = row.fields.get(role)
    return fact if isinstance(fact, Read) else None


def text_of(row: DetailRow, role: str) -> str:
    fact = read_of(row, role)
    return "" if fact is None or fact.raw is None else str(fact.raw)


def after_blank_run(rows: Sequence[DetailRow], run: int = 6) -> tuple[DetailRow, ...]:
    """Rows up to the first stretch of ``run`` skipped (blank) rows: the table ends there."""
    kept: list[DetailRow] = []
    for row in rows:
        if kept and row.row_index - kept[-1].row_index - 1 >= run:
            break
        kept.append(row)
    return tuple(kept)


def sheet_ref(sheet: Worksheet) -> str:
    return f"工作表“{sheet.title}”"


def first_sheet(carrier: CarrierWorkbook, include: Sequence[str], exclude: Sequence[str] = ()) -> tuple[Worksheet | None, ReadScope]:
    sheets, scope = carrier.select_sheets(include=include, exclude=exclude)
    if sheets:
        return sheets[0], scope
    assert carrier.workbook is not None
    return (carrier.workbook.worksheets[0] if carrier.workbook.worksheets else None), scope


def no_sheet(draft: Draft, requirement: str, scope: ReadScope) -> Proof:
    draft.fail("no-sheet", requirement, "原件没有可读取的工作表", scope.searched_sources, scope=complete(scope))
    return draft.finish()


def ocr_table(carrier: CarrierWorkbook, sheet: Worksheet) -> bool:
    return carrier.source_format == "pdf" or sheet.title.lower().startswith("table_")


def _spec(*aliases: str) -> ColumnBindSpec:
    return ColumnBindSpec(tuple(aliases), exact=True)


def field_spec(*aliases: str, directions: tuple[Literal["inline", "right", "below"], ...] = ("inline", "right"), max_offset: int = 8, stop_labels: tuple[str, ...] = ()) -> FieldBindSpec:
    return FieldBindSpec(tuple(aliases), directions=directions, max_offset=max_offset, stop_labels=stop_labels)


# ── N14 生产系统产能评估报告 ──────────────────────────────────────────────────────────────────────

_CAPACITY = PpapDocumentType.PLANT_CAPACITY_EVALUATION_REPORT
_CAPACITY_SHEET_EXCLUDE = ("封面", "目录", "变更", "填写指南", "指南")
CAPACITY_ANCHOR = "线体/工序类别"
CAPACITY_COLUMNS: dict[str, ColumnBindSpec] = {
    "线体/工序类别": _spec("线体/工序类别"),
    "参与测试线体数量": _spec("参与测试线体数量"),
    "测试总时间（h）": _spec("测试总时间（h）", "测试总时间(h)", "测试总时间"),
    "净利用时间（h）": _spec("净利用时间（h）", "净利用时间(h)", "净利用时间"),
    "产出数量": _spec("产出数量"),
    "合格品数": _spec("合格品数"),
    "良率": _spec("良率"),
    "单线体/工序总产出JPH": _spec("单线体/工序总产出JPH"),
    "现有线体数": _spec("现有线体数"),
    "班次/天": _spec("班次/天"),
    "小时/班（h）": _spec("小时/班（h）", "小时/班(h)", "小时/班"),
    "每班净利用时间（h）": _spec("每班净利用时间（h）", "每班净利用时间(h)", "每班净利用时间"),
    "每月标准工作天数": _spec("每月标准工作天数"),
    "累积良率": _spec("累积良率"),
    "线体/工序预估月度产能": _spec("线体/工序预估月度产能"),
    "SOP+1量纲": _spec("SOP+1量纲"),
    "SOP+1达成风险": _spec("SOP+1达成风险"),
    "SOP+2预估产能": _spec("SOP+2预估产能"),
    "SOP+2量纲": _spec("SOP+2量纲"),
    "SOP+2达成风险": _spec("SOP+2达成风险"),
    "SOP+3预估产能": _spec("SOP+3预估产能"),
    "SOP+3量纲": _spec("SOP+3量纲"),
    "SOP+3达成风险": _spec("SOP+3达成风险"),
}
CAPACITY_ALL_COLUMNS = tuple(CAPACITY_COLUMNS)
CAPACITY_HEADER = {
    "零件名称": field_spec("零件名称：", "零件名称"),
    "零件号": field_spec("零件号：", "零件号"),
    "供应商名称": field_spec("供应商名称：", "供应商名称"),
    "供应商编码": field_spec("供应商编码：", "供应商编码"),
    "产能评估总体结论": field_spec("产能评估总体结论：", "产能评估总体结论", max_offset=12),
    "后续措施": field_spec("后续措施：", "后续措施", max_offset=20),
}
_NO_CAPACITY_ROWS = "产能数据区没有任何“线体/工序类别”数据行"


@contextmanager
def capacity(doc: Original, batch: GroupContextInput, clause_id: str, *quotes: str) -> Iterator[tuple[Draft | None, Worksheet | None, Proof | None, ReadScope | None]]:
    with opened(doc, batch, clause_id, _CAPACITY, "产能评估表") as (carrier, rule_text, early):
        draft = Draft(carrier, rule_text, quotes)
        if early is not None:
            yield None, None, early, None
            return
        sheet, scope = first_sheet(carrier, ("产能测试及评估",), _CAPACITY_SHEET_EXCLUDE)
        if sheet is None:
            yield None, None, no_sheet(draft, "产能评估表须为含“产能测试及评估”的工作表", scope), scope
            return
        yield draft, sheet, None, scope


def capacity_header(doc: Original, batch: GroupContextInput, clause_id: str, roles: Sequence[str], *quotes: str) -> Proof:
    with capacity(doc, batch, clause_id, *quotes) as (draft, sheet, early, _):
        if early is not None:
            return early
        assert draft is not None and sheet is not None
        facts, scope = draft.carrier.bind_fields(sheet, {role: CAPACITY_HEADER[role] for role in roles}, max_rows=20, max_cols=40)
        for role in roles:
            draft.filled(f"{sheet.title}!{role}", role, facts[role], CAPACITY_BLANK, absent=f"零件产能评估表表头区域须含“{role}”字段", scope=scope)
        return draft.finish(scope, summary="零件产能评估表表头字段齐全且均有内容")


def capacity_table(draft: Draft, sheet: Worksheet, roles: Sequence[str], *, quotes: Sequence[str] = ()) -> TableRead | None:
    """The rows of the capacity section, or None after the reason they cannot be judged has been reported."""
    columns = {role: CAPACITY_COLUMNS[role] for role in dict.fromkeys((CAPACITY_ANCHOR, *roles))}
    anchors = (CAPACITY_ANCHOR, *roles) if ocr_table(draft.carrier, sheet) else (CAPACITY_ANCHOR,)
    table = scan_table(
        draft.carrier,
        sheet,
        columns,
        tuple(columns),
        inherit_merged=(CAPACITY_ANCHOR,),
        anchor_columns=anchors,
        stop_tokens=(),
    )
    if header_failure(draft, table, sheet, f"产能数据区须含{'、'.join(roles)}列", quotes=quotes):
        return None
    if not table.rows and not table.scope.unread:
        if ocr_table(draft.carrier, sheet):
            draft.gap(f"{sheet.title}!数据行", "产能数据行", "PDF识别表中未识别到“线体/工序类别”数据行，不能确认产能数据。", table.scope.searched_sources)
        else:
            draft.fail(f"{sheet.title}!数据行", "产能数据区须有“线体/工序类别”数据行", _NO_CAPACITY_ROWS, table.scope.searched_sources, quotes=quotes, scope=complete(table.scope))
        return None
    return table


def capacity_complete(doc: Original, batch: GroupContextInput, clause_id: str) -> Proof:
    with capacity(doc, batch, clause_id, "这些行的所有列均不为空则通过") as (draft, sheet, early, _):
        if early is not None:
            return early
        assert draft is not None and sheet is not None
        table = capacity_table(draft, sheet, CAPACITY_ALL_COLUMNS)
        if table is None:
            return draft.finish()
        for row in table.rows:
            if row_gaps(draft, sheet, row, CAPACITY_ALL_COLUMNS):
                continue
            for role in CAPACITY_ALL_COLUMNS:
                fact = row.fields[role]
                if isinstance(fact, Read):
                    draft.filled(f"{sheet.title}!R{row.row_index}:{role}", role, fact, CAPACITY_BLANK, scope=table.scope)
        return draft.finish(table.scope, summary="线体/工序类别有内容的各行所有列均有内容")


def capacity_risk(doc: Original, batch: GroupContextInput, clause_id: str) -> Proof:
    roles = ("SOP+1达成风险", "SOP+2达成风险", "SOP+3达成风险")
    with capacity(doc, batch, clause_id, "各行均没有“中风险”或“高风险”时通过") as (draft, sheet, early, _):
        if early is not None:
            return early
        assert draft is not None and sheet is not None
        facts, head_scope = draft.carrier.bind_fields(sheet, {role: CAPACITY_HEADER[role] for role in ("产能评估总体结论", "后续措施")}, max_rows=20, max_cols=40)
        for role in ("产能评估总体结论", "后续措施"):
            draft.filled(f"{sheet.title}!{role}", role, facts[role], CAPACITY_BLANK, absent=f"零件产能评估表表头区域须含“{role}”字段", scope=head_scope)
        table = capacity_table(draft, sheet, roles)
        if table is None:
            return draft.finish(head_scope)
        conclusion = facts["产能评估总体结论"]
        conclusion_text = compact(conclusion.raw) if isinstance(conclusion, Read) else None
        for row in table.rows:
            if row_gaps(draft, sheet, row, roles):
                continue
            marked = [role for role in roles if compact(text_of(row, role)) in {"中风险", "高风险"}]
            if not marked:
                continue
            cells = [fact.source for role in marked if (fact := read_of(row, role)) is not None]
            if conclusion_text is None:
                continue  # an unreadable or missing conclusion is already reported above
            if "条件通过" not in conclusion_text and "未通过" not in conclusion_text:
                draft.fail(
                    f"{sheet.title}!R{row.row_index}:风险结论",
                    "存在“中风险”或“高风险”时，“产能评估总体结论”须包含“条件通过”或“未通过”",
                    f"第{row.row_index}行存在中/高风险，但“产能评估总体结论”未体现“条件通过”或“未通过”",
                    [*cells, conclusion.source if isinstance(conclusion, Read) else None],
                    quotes=("则“产能评估总体结论”对应内容须包含“条件通过”或“未通过”",),
                    scope=table.scope,
                )
            else:
                draft.witness(*cells)
        return draft.finish(merge_scopes(head_scope, table.scope), summary="中/高风险行的总体结论与后续措施一致，或各行没有中/高风险")


def _number(text: str) -> bool:
    try:
        return bool(text) and math.isfinite(float(text))
    except ValueError:
        return False


def _blank_text(text: str) -> bool:
    return text in {"", "none", "nan"}


def capacity_formula(
    doc: Original,
    batch: GroupContextInput,
    clause_id: str,
    roles: Sequence[str],
    evaluate: Callable[[dict[str, str]], tuple[str, str] | None],
    requirement: str,
    *quotes: str,
) -> Proof:
    """Each capacity row's numbers must satisfy ``evaluate`` (None = holds, else observation and kind)."""
    with capacity(doc, batch, clause_id, *quotes) as (draft, sheet, early, _):
        if early is not None:
            return early
        assert draft is not None and sheet is not None
        table = capacity_table(draft, sheet, roles, quotes=quotes)
        if table is None:
            return draft.finish()
        ocr = ocr_table(draft.carrier, sheet)
        for row in table.rows:
            if row_gaps(draft, sheet, row, roles):
                continue
            values = {role: compact(text_of(row, role)).lower() for role in roles}
            sources = [fact.source for role in roles if (fact := read_of(row, role)) is not None]
            base = f"{sheet.title}!R{row.row_index}"
            if all(_number(value) for value in values.values()):
                problem = evaluate(values)
                if problem is not None:
                    draft.fail(base, requirement, f"第{row.row_index}行{problem[0]}", sources, scope=table.scope)
                else:
                    draft.witness(*sources)
            elif all(_blank_text(value) for value in values.values()):
                continue
            elif ocr:
                # A converted PDF table may have misread this row; it cannot pass unseen.
                draft.gap(base, f"第{row.row_index}行", "PDF识别表数值无法识别，不能核对计算", sources)
            else:
                draft.fail(base, requirement, f"第{row.row_index}行{'、'.join(roles)}存在空白或非数字的值", sources, scope=table.scope)
        return draft.finish(table.scope, summary="各行数值满足计算关系")


def yield_problem(values: dict[str, str]) -> tuple[str, str] | None:
    output = float(values["产出数量"])
    if output == 0:
        return "产出数量为0，无法计算良率", "zero"
    if abs(float(values["合格品数"]) / output - float(values["良率"])) > 0.0001:
        return "良率与“合格品数÷产出数量”不一致", "mismatch"
    return None


def jph_problem(values: dict[str, str]) -> tuple[str, str] | None:
    hours, lines = float(values["净利用时间（h）"]), float(values["参与测试线体数量"])
    if hours == 0 or lines == 0:
        return "净利用时间或参与测试线体数量为0，无法计算JPH", "zero"
    if abs(float(values["产出数量"]) / hours / lines - float(values["单线体/工序总产出JPH"])) > 0.0001:
        return "JPH与“产出数量÷净利用时间÷参与测试线体数量”不一致", "mismatch"
    return None


MONTHLY_FACTORS = ("单线体/工序总产出JPH", "现有线体数", "班次/天", "每班净利用时间（h）", "每月标准工作天数", "累积良率")


def monthly_problem(values: dict[str, str]) -> tuple[str, str] | None:
    try:
        calculated = Decimal(1)
        for role in MONTHLY_FACTORS:
            calculated *= Decimal(values[role])
        stated = Decimal(values["线体/工序预估月度产能"])
    except (InvalidOperation, ValueError):
        return "月度产能计算相关字段存在无效值", "invalid"
    if not calculated.to_integral_value(rounding=ROUND_FLOOR) <= stated <= calculated.to_integral_value(rounding=ROUND_CEILING):
        return "预估月度产能与计算结果不一致", "mismatch"
    return None


# ── N15 项目问题清单 ──────────────────────────────────────────────────────────────────────────────

_ISSUES = PpapDocumentType.XIR_ASSEMBLY_ISSUE_REPORT
ISSUE_SHEET = "项目问题清单汇总"
ISSUE_HEADER = {
    "车型": field_spec("车型"),
    "供应商名称": field_spec("供应商名称"),
    "零件编号": field_spec("零件编号", "零件号"),
    "零件名称": field_spec("零件名称"),
}
ISSUE_STATUS = {
    "过程审核问题是否完全关闭？": field_spec("过程审核问题是否完全关闭？", "过程审核问题是否完全关闭?", "过程审核问题是否完全关闭", directions=("below",), max_offset=6),
    "检验体系审核问题是否完全关闭？": field_spec("检验体系审核问题是否完全关闭？", "检验体系审核问题是否完全关闭?", "检验体系审核问题是否完全关闭", directions=("below",), max_offset=6),
    "供应商追溯体系评审问题是否完全关闭？": field_spec(
        "供应商追溯体系评审问题是否完全关闭？", "供应商追溯体系评审问题是否完全关闭?", "供应商追溯体系评审问题是否完全关闭", directions=("below",), max_offset=6
    ),
    "其他专项问题": field_spec("其他专项问题", directions=("below",), max_offset=6),
}
ISSUE_COLUMNS: dict[str, ColumnBindSpec] = {
    "问题描述": ColumnBindSpec(("问题描述",)),
    "对应措施": ColumnBindSpec(("对应措施",)),
    "时间节点": ColumnBindSpec(("时间节点",)),
    "负责人": ColumnBindSpec(("负责人",)),
    "风险评估": ColumnBindSpec(("整车/总成功/性能性、SOP+3产能风险、安全性、法律法规风险", "SOP+3产能风险")),
}
ISSUE_STOP = ("理想PTC工程师", "PPAP通过条件")


def now() -> datetime:
    return datetime.now()


def deadline_dates(raw: object) -> tuple[datetime, ...]:
    if isinstance(raw, datetime):
        return (raw,)
    if isinstance(raw, date):
        return (datetime.combine(raw, datetime.min.time()),)
    text = "" if raw is None else str(raw)
    found: list[datetime] = []
    for year, month, day in re.findall(r"(?<!\d)(\d{4})[/.-](\d{1,2})[/.-](\d{1,2})(?!\d)", text):
        try:
            found.append(datetime(int(year), int(month), int(day)))
        except ValueError:
            continue
    return tuple(found)


@contextmanager
def issues(doc: Original, batch: GroupContextInput, clause_id: str, *quotes: str) -> Iterator[tuple[Draft | None, Worksheet | None, Proof | None]]:
    with opened(doc, batch, clause_id, _ISSUES, "项目问题清单汇总表") as (carrier, rule_text, early):
        draft = Draft(carrier, rule_text, quotes)
        if early is not None:
            yield None, None, early
            return
        sheets, scope = carrier.select_sheets(include=(ISSUE_SHEET,), content_anchors=(ISSUE_SHEET,), fallback_all=carrier.source_format == "pdf")
        if not sheets:
            draft.fail("no-sheet", "原件须含“项目问题清单汇总”表", "原件没有“项目问题清单汇总”工作表", scope.searched_sources, scope=complete(scope))
            yield None, None, draft.finish()
            return
        yield draft, sheets[0], None


def issue_header(doc: Original, batch: GroupContextInput, clause_id: str) -> Proof:
    with issues(doc, batch, clause_id, "字段右侧填写的内容是否均不为空") as (draft, sheet, early):
        if early is not None:
            return early
        assert draft is not None and sheet is not None
        facts, scope = draft.carrier.bind_fields(sheet, ISSUE_HEADER, max_rows=120, max_cols=50)
        for role in ISSUE_HEADER:
            draft.filled(f"{sheet.title}!{role}", role, facts[role], ISSUE_BLANK, absent=f"“项目问题清单汇总”表须含“{role}”字段", scope=scope)
        return draft.finish(scope, summary="车型、供应商名称、零件编号、零件名称均有内容")


def issue_rows(draft: Draft, sheet: Worksheet, roles: Sequence[str], basis: str, quotes: Sequence[str] = ()) -> TableRead | None:
    columns = {role: ISSUE_COLUMNS[role] for role in dict.fromkeys(("问题描述", *roles))}

    def has_issue(fields: Any) -> bool:
        fact = fields.get("问题描述")
        return not (isinstance(fact, Read) and is_blank(fact.raw, ISSUE_BLANK))

    table = scan_table(draft.carrier, sheet, columns, tuple(columns), stop_tokens=ISSUE_STOP, row_filter=has_issue, empty_basis=basis)
    if header_failure(draft, table, sheet, f"问题跟踪区须含{'、'.join(columns)}列", quotes=quotes):
        return None
    return table


def issue_closure(doc: Original, batch: GroupContextInput, clause_id: str) -> Proof:
    with issues(doc, batch, clause_id, "识别“问题描述”列下是否存在内容不为空的行") as (draft, sheet, early):
        if early is not None:
            return early
        assert draft is not None and sheet is not None
        facts, scope = draft.carrier.bind_fields(sheet, ISSUE_STATUS, max_rows=260, max_cols=80)
        closed = True
        for role in ISSUE_STATUS:
            fact = facts[role]
            if not draft.filled(f"{sheet.title}!{role}", role, fact, (), absent=f"“项目问题清单汇总”表须含“{role}”字段", scope=scope) and not isinstance(fact, Read):
                closed = False
        if not draft.clean:
            return draft.finish(scope)
        statuses = {role: fact for role, fact in facts.items() if isinstance(fact, Read)}
        opened_roles = [role for role, fact in statuses.items() if compact(fact.raw).lower() == "no"]
        if not opened_roles:
            draft.witness(*(fact.source for fact in statuses.values()))
            return draft.finish(scope, summary="四个关闭状态字段均不为“No”，无需问题描述")
        columns = {"问题描述": ISSUE_COLUMNS["问题描述"]}
        table = scan_table(draft.carrier, sheet, columns, ("问题描述",), stop_tokens=ISSUE_STOP)
        if header_failure(draft, table, sheet, "问题跟踪区须含“问题描述”列"):
            return draft.finish(scope)
        described = [row for row in table.rows if (cell := read_of(row, "问题描述")) is not None and not is_blank(cell.raw, ISSUE_BLANK)]
        unread = [row for row in table.rows if isinstance(row.fields["问题描述"], Unread)]
        if described:
            draft.witness(*(cell.source for row in described[:3] if (cell := read_of(row, "问题描述")) is not None), *(statuses[role].source for role in opened_roles))
        elif unread:
            for row in unread:
                row_gaps(draft, sheet, row, ("问题描述",))
        else:
            names = "、".join(opened_roles)
            draft.fail(
                f"{sheet.title}!问题描述",
                "关闭状态为“No”时，“问题描述”列下须有内容不为空的行",
                f"{names}为“No”，但“问题描述”列下没有内容不为空的行",
                [statuses[role].source for role in opened_roles],
                scope=complete(table.scope),
            )
        del closed
        return draft.finish(merge_scopes(scope, table.scope), summary="关闭状态为“No”时问题描述列下有内容")


def issue_actions(doc: Original, batch: GroupContextInput, clause_id: str) -> Proof:
    roles = ("问题描述", "对应措施", "时间节点", "负责人")
    with issues(doc, batch, clause_id, "对应行的“对应措施”、“时间节点”、“负责人”均须不为空") as (draft, sheet, early):
        if early is not None:
            return early
        assert draft is not None and sheet is not None
        table = issue_rows(draft, sheet, roles, "没有“问题描述”不为空的行", ("缺少“问题描述”“对应措施”“时间节点”“负责人”任一列时不通过",))
        if table is None:
            return draft.finish()
        current = now()
        for row in table.rows:
            if row_gaps(draft, sheet, row, roles):
                continue
            base = f"{sheet.title}!R{row.row_index}"
            for role in ("对应措施", "负责人"):
                fact = read_of(row, role)
                if fact is not None:
                    draft.filled(f"{base}:{role}", role, fact, ISSUE_BLANK, scope=table.scope)
            stamp = read_of(row, "时间节点")
            if stamp is None:
                continue
            if not draft.filled(f"{base}:时间节点", "时间节点", stamp, ISSUE_BLANK, scope=table.scope):
                continue
            dates = deadline_dates(stamp.raw)
            if not dates:
                draft.fail(f"{base}:时间节点", "“时间节点”须为日期", f"第{row.row_index}行“时间节点”不是有效日期", [stamp.source], scope=table.scope)
            elif not all(item > current for item in dates):
                draft.fail(
                    f"{base}:时间节点",
                    "“时间节点”须晚于当前时间",
                    f"第{row.row_index}行“时间节点”不晚于当前时间",
                    [stamp.source],
                    quotes=("“时间节点”下的内容须比当前时间（审核执行时刻）晚",),
                    scope=table.scope,
                )
        return draft.finish(table.scope, summary="有问题描述的各行措施、时间节点、负责人齐全且时间节点未过期")


def issue_risk(doc: Original, batch: GroupContextInput, clause_id: str) -> Proof:
    roles = ("问题描述", "风险评估")
    with issues(doc, batch, clause_id, "下内容是否为“Yes”或“No”") as (draft, sheet, early):
        if early is not None:
            return early
        assert draft is not None and sheet is not None
        table = issue_rows(draft, sheet, roles, "没有“问题描述”不为空的行", ("缺少“问题描述”列或下述风险列时不通过",))
        if table is None:
            return draft.finish()
        for row in table.rows:
            if row_gaps(draft, sheet, row, roles):
                continue
            fact = read_of(row, "风险评估")
            if fact is None:
                continue
            if compact(fact.raw) not in {"yes", "no"}:
                draft.not_in(f"{sheet.title}!R{row.row_index}:风险评估", "整车/总成功/性能性、SOP+3产能风险、安全性、法律法规风险", fact.source, ("Yes", "No"), scope=table.scope)
            else:
                draft.witness(fact.source)
        return draft.finish(table.scope, summary="有问题描述的各行风险分类均为Yes或No")


# ── N16 零部件年度试验要求 ────────────────────────────────────────────────────────────────────────

_ANNUAL = PpapDocumentType.ANNUAL_TEST_REQUIREMENTS
ANNUAL_ANCHORS = ("质量等级", "试验项目", "测试频率", "供应商代码-全称", "供应商名称", "样本数量", "车型")
ANNUAL_LABELS = (*ANNUAL_ANCHORS, "试验要求", "试验标准/方法", "试验要求栏", "签署栏")
QUALITY_LEVELS = ("关键件", "重要件", "一般件")
BIENNIAL_ITEMS = {"ELV试验", "禁限用", "EMC试验"}


@contextmanager
def annual(doc: Original, batch: GroupContextInput, clause_id: str, *quotes: str) -> Iterator[tuple[Draft | None, tuple[Worksheet, ...], Proof | None, ReadScope | None]]:
    with opened(doc, batch, clause_id, _ANNUAL, "年度试验要求表格") as (carrier, rule_text, early):
        draft = Draft(carrier, rule_text, quotes)
        if early is not None:
            yield None, (), early, None
            return
        assert carrier.workbook is not None
        named = tuple(sheet for sheet in carrier.workbook.worksheets if compact(sheet.title) == "表格")
        sheets, scope = carrier.select_sheets(content_anchors=ANNUAL_ANCHORS)
        found = named or sheets
        if not found:
            draft.fail("no-sheet", "原件须含年度试验要求表格", "原件没有名称为“表格”的工作表，也没有含年度试验要求表头的工作表", scope.searched_sources, scope=complete(scope))
            yield None, (), draft.finish(), scope
            return
        yield draft, found, None, scope


def annual_field(
    doc: Original, batch: GroupContextInput, clause_id: str, role: str, aliases: Sequence[str], check: Callable[[Draft, Worksheet, Read[Any], ReadScope], None], absent: str, *quotes: str
) -> Proof:
    with annual(doc, batch, clause_id, *quotes) as (draft, sheets, early, _):
        if early is not None:
            return early
        assert draft is not None
        scopes: list[ReadScope] = []
        for sheet in sheets:
            spec = field_spec(*aliases, directions=("below",), max_offset=12, stop_labels=ANNUAL_LABELS)
            facts, scope = draft.carrier.bind_fields(sheet, {role: spec}, max_rows=200, max_cols=60)
            scopes.append(scope)
            fact = facts[role]
            if draft.filled(f"{sheet.title}!{role}", role, fact, ISSUE_BLANK, absent=absent, scope=scope):
                assert isinstance(fact, Read)
                check(draft, sheet, fact, scope)
        return draft.finish(merge_scopes(*scopes), summary=f"{role}符合要求")


def check_quality_level(draft: Draft, sheet: Worksheet, fact: Read[Any], scope: ReadScope) -> None:
    if "".join(str(fact.raw).split()) in QUALITY_LEVELS:
        draft.witness(fact.source)
    else:
        draft.not_in(f"{sheet.title}!质量等级值", "质量等级", fact.source, QUALITY_LEVELS, quotes=("须与其中之一完全一致",), scope=scope)


def check_supplier_format(draft: Draft, sheet: Worksheet, fact: Read[Any], scope: ReadScope) -> None:
    text = "".join(str(fact.raw).split())
    if re.fullmatch(r"[A-Za-z0-9]+-.+", text):
        draft.witness(fact.source)
    else:
        draft.fail(
            f"{sheet.title}!供应商名称",
            "供应商名称须为“供应商代码-供应商全称”",
            f"供应商名称“{text}”不符合“供应商代码-供应商全称”格式",
            [fact.source],
            quotes=("且填写格式必须是：供应商代码-供应商全称",),
            scope=scope,
        )


def check_vehicle_filled(draft: Draft, sheet: Worksheet, fact: Read[Any], scope: ReadScope) -> None:
    draft.witness(fact.source)


def annual_columns(
    doc: Original,
    batch: GroupContextInput,
    clause_id: str,
    columns: dict[str, ColumnBindSpec],
    row_check: Callable[[Draft, Worksheet, DetailRow, ReadScope], None],
    *,
    empty: str,
    quotes: Sequence[str] = (),
    stop: Sequence[str] = (),
    keep: Callable[[DetailRow], bool] | None = None,
) -> Proof:
    with annual(doc, batch, clause_id, *quotes) as (draft, sheets, early, _):
        if early is not None:
            return early
        assert draft is not None
        scopes: list[ReadScope] = []
        for sheet in sheets:
            table = scan_table(draft.carrier, sheet, columns, tuple(columns), stop_tokens=stop)
            scopes.append(table.scope)
            if header_failure(draft, table, sheet, f"年度试验要求表格须含{'、'.join(columns)}列", quotes=quotes):
                continue
            rows = after_blank_run(tuple(row for row in table.rows if keep is None or keep(row)))
            if not rows:
                if table.scope.unread:
                    for row in table.rows:
                        row_gaps(draft, sheet, row, tuple(columns))
                else:
                    draft.fail(f"{sheet.title}!数据行", f"年度试验要求表格须有{empty}", f"{sheet_ref(sheet)}没有{empty}", table.scope.searched_sources, quotes=quotes, scope=complete(table.scope))
                continue
            for row in rows:
                if not row_gaps(draft, sheet, row, tuple(columns)):
                    row_check(draft, sheet, row, table.scope)
        return draft.finish(merge_scopes(*scopes), summary="各行符合要求")


def filled_either(*roles: str) -> Callable[[DetailRow], bool]:
    def keep(row: DetailRow) -> bool:
        return any((fact := read_of(row, role)) is not None and not is_blank(fact.raw, ISSUE_BLANK) for role in roles)

    return keep


def check_frequency(draft: Draft, sheet: Worksheet, row: DetailRow, scope: ReadScope) -> None:
    base = f"{sheet.title}!R{row.row_index}"
    item, frequency = read_of(row, "试验项目"), read_of(row, "测试频率")
    assert item is not None and frequency is not None
    item_ok = draft.filled(f"{base}:试验项目", "试验项目", item, ISSUE_BLANK, scope=scope)
    freq_ok = draft.filled(f"{base}:测试频率", "测试频率", frequency, ISSUE_BLANK, scope=scope)
    if not (item_ok and freq_ok):
        return
    name = "".join(str(item.raw).split())
    freq = "".join(str(frequency.raw).split())
    if name in BIENNIAL_ITEMS:
        if freq != "每两年":
            draft.not_in(f"{base}:测试频率", "测试频率", frequency.source, ("每两年",), quotes=("对应行的“测试频率”列内容必须为“每两年”",), scope=scope)
    elif freq not in {"每年", "每半年"}:
        draft.not_in(f"{base}:测试频率", "测试频率", frequency.source, ("每年", "每半年"), quotes=("对应行的“测试频率”列内容必须为“每年”或“每半年”",), scope=scope)
    else:
        draft.witness(item.source, frequency.source)


def check_sample_count(draft: Draft, sheet: Worksheet, row: DetailRow, scope: ReadScope) -> None:
    fact = read_of(row, "样本数量")
    assert fact is not None
    if is_blank(fact.raw, ISSUE_BLANK):
        return
    if re.search(r"\d", "".join(str(fact.raw).split())):
        draft.witness(fact.source)
    else:
        draft.fail(
            f"{sheet.title}!R{row.row_index}:样本数量",
            "“样本数量”须包含阿拉伯数字",
            f"“样本数量”为“{fact.raw}”，不含阿拉伯数字",
            [fact.source],
            quotes=("每个填写的单元格都须包含阿拉伯数字",),
            scope=scope,
        )


def check_requirement_columns(draft: Draft, sheet: Worksheet, row: DetailRow, scope: ReadScope) -> None:
    for role in ("试验项目", "试验要求", "试验标准/方法"):
        fact = read_of(row, role)
        assert fact is not None
        draft.filled(f"{sheet.title}!R{row.row_index}:{role}", role, fact, ISSUE_BLANK, quotes=("这三列下的内容均须不为空",), scope=scope)


ANNUAL_FREQUENCY = {"试验项目": _spec("试验项目"), "测试频率": _spec("测试频率")}
ANNUAL_REQUIREMENTS = {"试验项目": _spec("试验项目"), "试验要求": _spec("试验要求"), "试验标准/方法": _spec("试验标准/方法", "试验标准方法")}
ANNUAL_SAMPLES = {"样本数量": ColumnBindSpec(("样本数量",))}


# ── N17 零件提交保证书 ────────────────────────────────────────────────────────────────────────────

PSW_TYPE = PpapDocumentType.PSW
PSW_FORMATS = DOCX_TABLE_FORMATS
_NOTHING = {"", "none", "nan"}
_MARK_OPTIONS = re.compile(r"([☑☒✓✔√■□☐])([^☑☒✓✔√■□☐]*)")
_SIGNATURE_LABELS = ("经授权的供方代表签字", "经授权签字", "organization authorized signature", "authorized signature")
_STAMP_LABELS = ("公司名称（公司章）", "公司名称(公司章)", "公司章", "company stamp")
_SIGNATURE_STOPS = ("日期", "date", "代表印刷体姓名", "print name", "电话", "phone", "传真", "fax", "职务", "title", "顾客签字", "customer signature", "公司名称", "认可情况")
_STAMP_STOPS = ("认可情况", "仅供理想使用", "warrant disposition", "for li use only")
_REASON_STOPS = ("提交结果", "submission results", "供方声明", "declaration", "认可情况", "warrant disposition", *_SIGNATURE_LABELS)
_WEIGHT_ALIASES = ("重量(kg):", "重量(kg)", "weight (kg）", "weight (kg)", "weight(kg)", "重量")
PSW_FIELDS: dict[str, tuple[str, ...]] = {
    "重量(kg)": _WEIGHT_ALIASES,
    "零件名称": ("零件名称", "product"),
    "理想汽车零件号": ("理想汽车零件号", "lipartnumber"),
    "供方料号": ("供方料号", "vendorpartnumber", "vendorpar"),
    "图纸号": ("图纸号", "drawingnumber", "shownondrawingnumber"),
    "模具穴号": ("模具穴号", "toolcavity"),
    "工程更改版本": ("工程更改版本", "工程更改", "改版", "changerevision"),
    "版本日期": ("版本日期", "ecdated"),
    "街道地址": ("街道地址", "streetaddress"),
    "城市": ("城市", "city"),
    "省": ("省", "province"),
    "国家": ("国家", "country"),
    "顾客名称": ("顾客名称", "customername", "customername/customer"),
    "设计开发": ("设计开发", "dre"),
    "采购工程": ("采购工程", "pur"),
    "PTC": ("PTC", "tpm"),
}
_BELOW_TOO = frozenset({"顾客名称", "设计开发", "采购工程", "PTC"})
_LABEL_NOISE = (
    *PSW_FIELDS["重量(kg)"],
    "重量(kg)",
    "重量",
    "零件名称",
    "理想汽车零件号",
    "供方料号",
    "图纸号",
    "模具穴号",
    "工程更改版本",
    "版本日期",
    "供应商名称/供应商代码",
    "街道地址",
    "城市",
    "省",
    "国家",
    "顾客名称",
    "设计开发",
    "采购工程",
    "PTC",
    "customername",
    "streetaddress",
    "city",
    "province",
    "country",
    "dre",
    "pur",
    "tpm",
)
_DRAWING_NOISE = frozenset({"模具穴号", "模具穴号:", "模具穴号：", "toolcavity", "tool cavity", "toolcavity:", "tool cavity #", "tool cavity#", "toolcavity#", "shown on drawing number"})
PSW_REQUIREMENT = {
    1: "“生产件批准交付物文件清单”各项目行的“附件”列须不为空",
    2: "“重量”须为数值且保留小数点后四位",
    3: "保证书印章文字须以“公司”结尾，否则须有盖有公司章的部门章授权声明",
    4: "“供应商名称/供应商代码”须为“总公司名称/代码”格式",
    5: "“经授权的供方代表签字”和“盖章”缺一不可",
    6: "保证书各关键字段须不为空",
    7: "“提交原因”至少一个选项被选中，或“其他-请在下方说明”下的内容不为空",
    8: "“认可情况”有且仅有一个选项被勾选，批准时提交结果须全部勾选且“这些结果均满足所有图纸和规范要求”为“是”",
    9: "条件批准的日期须在3个月之内",
    10: "条件批准须填写补充评论",
}
PSW_QUOTES = {
    1: ("对应的“附件”列内容是否为空",),
    2: ("“重量”对应的内容必须为数值",),
    3: ("识别“零件提交保证书”中是否包含印章",),
    4: ("“供应商名称/供应商代码”的内容是否为“总公司名称/代码”这种格式",),
    5: ("“经授权的供方代表签字”和“盖章”缺一不可",),
    6: ("的内容均不为空则通过",),
    7: ("的选项至少有一个选项被选中",),
    8: ("是否有且仅有一个选项被勾选",),
    9: ("在3个月之内",),
    10: ("补充评论内容",),
}


def blank_token(value: object) -> str:
    return re.sub(r"\s+", "", str(value or "")).lower()


def label_token(value: object) -> str:
    return re.sub(r"[:：()（）\\/_.\-]", "", blank_token(value))


def label_key(value: object) -> str:
    text = str(value or "").replace("\n", "").replace("\r", "").strip().lower()
    for token in (" ", "\t", ":", "：", "(", ")", "（", "）", "-", "_", "/", "\\", "&", ".", ",", "，", ";", "；"):
        text = text.replace(token, "")
    return text


_NOISE = frozenset(label_token(label) for label in _LABEL_NOISE)


def effective_value(value: object, missing: frozenset[str] = frozenset()) -> bool:
    compacted = blank_token(value)
    if compacted in _NOTHING:
        return False
    if str(value or "").strip().lower() in missing or compacted in missing:
        return False
    return label_token(value) not in _NOISE


def displayed_places(number_format: str) -> int | None:
    """Decimal places Excel shows for a stored number; None when the format does not fix them."""
    section = str(number_format or "").split(";", 1)[0]
    section = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]', "", section)
    if not section or section.lower() == "general" or "%" in section or "e" in section.lower():
        return None
    if "." not in section:
        return 0 if re.search(r"[0#?]", section) else None
    return len(section.split(".", 1)[1]) - len(section.split(".", 1)[1].lstrip("0#?"))


class Grid:
    """One worksheet with merged ranges resolved: every cell of a merge reads as its top-left cell."""

    def __init__(self, sheet: Worksheet) -> None:
        self.sheet = sheet
        self.rows = sheet.max_row or 1
        self.cols = sheet.max_column or 1
        self._merged: dict[tuple[int, int], tuple[int, int, int, int]] = {}
        for area in sheet.merged_cells.ranges:
            bounds = (area.min_row, area.min_col, area.max_row, area.max_col)
            for row in range(area.min_row, area.max_row + 1):
                for col in range(area.min_col, area.max_col + 1):
                    self._merged[row, col] = bounds

    def bounds(self, row: int, col: int) -> tuple[int, int, int, int]:
        return self._merged.get((row, col), (row, col, row, col))

    def value(self, row: int, col: int) -> Any:
        top, left, _, _ = self.bounds(row, col)
        return None if top > self.rows or left > self.cols else self.sheet.cell(top, left).value

    def text(self, row: int, col: int) -> str:
        value = self.value(row, col)
        return "" if value is None else str(value)

    def filled(self, row: int, col: int) -> bool:
        value = self.value(row, col)
        return value is not None and str(value).replace(" ", "").strip().lower() not in _NOTHING

    def error(self, row: int, col: int) -> bool:
        top, left, _, _ = self.bounds(row, col)
        return top <= self.rows and left <= self.cols and getattr(self.sheet.cell(top, left), "data_type", None) == "e"

    def find_label(self, groups: Sequence[Sequence[str]], *, row_max: int, col_max: int, row_min: int = 1, col_min: int = 1) -> tuple[int, int] | None:
        wanted = [tuple(key for token in group if (key := label_key(token))) for group in groups]
        wanted = [group for group in wanted if group]
        for row in range(row_min, min(self.rows, row_max) + 1):
            parts: list[str] = []
            for col in range(col_min, min(self.cols, col_max) + 1):
                key = label_key(self.text(row, col))
                if key:
                    parts.append(key)
                    if any(all(anchor in key for anchor in group) for group in wanted):
                        return row, col
            joined = "".join(parts)
            if joined and any(all(anchor in joined for anchor in group) for group in wanted):
                return next((row, col) for col in range(col_min, min(self.cols, col_max) + 1) if self.text(row, col).strip() and self.text(row, col).strip().lower() not in _NOTHING)
        return None

    def right_of(self, row: int, col: int, offset: int) -> tuple[int, int] | None:
        start = self.bounds(row, col)[3] + 1
        for step in range(offset + 1):
            if start + step > self.cols:
                break
            if self.filled(row, start + step):
                return row, start + step
        return None

    def nearby(self, row: int, col: int, *, row_span: int, col_span: int) -> list[tuple[int, int]]:
        own = self.bounds(row, col)
        found: list[tuple[int, int]] = []
        for r in range(row, min(self.rows, row + row_span) + 1):
            for c in range(max(1, col - 1), min(self.cols, col + col_span) + 1):
                if (r == row and c <= col) or self.bounds(r, c) == own:
                    continue
                if self.filled(r, c):
                    found.append((r, c))
        return found

    def below(self, row: int, col: int, limit: int, stops: Sequence[str] = ()) -> Iterator[tuple[int, int]]:
        bottom = self.bounds(row, col)[2]
        for r in range(bottom + 1, min(self.rows, bottom + limit) + 1):
            key = label_key(self.text(r, col))
            if key and any(key.startswith(label_key(stop)) for stop in stops):
                return
            if self.filled(r, col):
                yield r, col


@dataclass
class Psw:
    """One opened PSW original: its carrier, main sheet and the clause draft."""

    doc: Original
    audit: AuditInput
    carrier: CarrierWorkbook
    sheet: Worksheet
    draft: Draft
    rule_no: int
    cache: dict[Any, Any]
    _grid: Grid | None = None
    _controls: list[tuple[int, int, bool]] | None = None

    @property
    def grid(self) -> Grid:
        if self._grid is None:
            self._grid = Grid(self.sheet)
        return self._grid

    def source(self, row: int, col: int, sheet: Worksheet | None = None) -> EvidenceSource:
        target = sheet or self.sheet
        grid = self.grid if target is self.sheet else Grid(target)
        top, left, _, _ = grid.bounds(row, col)
        locator = ExcelCell(sheet=target.title, cell=ref(top, left))
        return self.carrier.translate_source(EvidenceSource(file_version_id=self.carrier.file_version_id, kind="structure", locator=locator, excerpt=grid.text(top, left)[:500]))

    def region(self, first: tuple[int, int], last: tuple[int, int], sheet: Worksheet | None = None) -> EvidenceSource:
        target = sheet or self.sheet
        locator = ExcelRange(sheet=target.title, start=ref(*first), end=ref(*last))
        return self.carrier.translate_source(EvidenceSource(file_version_id=self.carrier.file_version_id, kind="structure", locator=locator))

    def whole(self, rows: int = 120, cols: int = 30) -> EvidenceSource:
        return self.region((1, 1), (max(1, min(self.grid.rows, rows)), max(1, min(self.grid.cols, cols))))

    def controls(self) -> list[tuple[int, int, bool]]:
        if self._controls is None:
            if self.carrier.docx_map is not None:
                self._controls = self.carrier.docx_map.checkbox_controls(self.sheet)
            else:
                path = str(self.doc.path) if self.carrier.source_format in {"xlsx", "xlsm"} else None
                self._controls = DefaultExcelOps().get_checkbox_controls(self.sheet, source_path=path)
        return self._controls

    def checked(self) -> list[tuple[int, int]]:
        return [(row, col) for row, col, on in self.controls() if on]


def shared_cache(doc: Original, name: str) -> dict[Any, Any]:
    store = cast("dict[Any, Any]", doc.read_cache)
    return cast("dict[Any, Any]", store.setdefault(("nio-psw", name), {}))


def audit_of(doc: Original, batch: GroupContextInput) -> AuditInput:
    return batch.by_audit_id.get(doc.file_version_id) or AuditInput(audit_id=doc.file_version_id, file_url=str(doc.path))


def psw_main_sheet(carrier: CarrierWorkbook) -> Worksheet:
    assert carrier.workbook is not None
    visible = [sheet for sheet in carrier.workbook.worksheets if sheet.sheet_state == "visible"] or list(carrier.workbook.worksheets)
    for sheet in visible:
        key = compact(sheet.title)
        if any(token in key for token in ("psw", "零件提交保证书", "partsubmissionwarrant")) and not any(token in key for token in ("指南", "清单")):
            return sheet
    return visible[0]


def sheets_titled(carrier: CarrierWorkbook, token: str) -> list[Worksheet]:
    assert carrier.workbook is not None
    return [sheet for sheet in carrier.workbook.worksheets if sheet.sheet_state == "visible" and token in compact(sheet.title)]


def sheet_text(sheet: Worksheet) -> str:
    return compact("\n".join(str(cell.value) for row in sheet.iter_rows() for cell in row if cell.value is not None))


def delivery_sheet(carrier: CarrierWorkbook, main: Worksheet) -> tuple[Worksheet | None, list[Worksheet]]:
    """The 生产件批准交付物文件清单 sheet: by name, or in a Word or converted original by what the table says."""
    named = sheets_titled(carrier, "生产件批准交付物文件清单")
    if len(named) == 1:
        return named[0], []
    if named:
        return None, named
    if carrier.source_format not in {"docx", "pdf"} or carrier.workbook is None:
        return None, []
    anchors = tuple(compact(item) for item in ("生产件批准交付物文件清单", "项目", "附件"))
    scored = [(sum(anchor in sheet_text(sheet) for anchor in anchors), sheet) for sheet in carrier.workbook.worksheets if sheet is not main]
    best = max((score for score, _ in scored), default=0)
    if best < 2:
        return None, []
    top = [sheet for score, sheet in scored if score == best]
    return (top[0], []) if len(top) == 1 else (None, top)


def field_region(sheet: Worksheet, labels: Sequence[str], stops: Sequence[str], *, block: bool = False) -> str | None:
    """The cells that belong to one labelled field: from its label to the next field on its row or below it."""
    keys = tuple(label_token(label) for label in labels)
    anchors = [cell for row in sheet.iter_rows(max_row=min(sheet.max_row, 200), max_col=min(sheet.max_column, 60)) for cell in row if any(label_token(cell.value).startswith(key) for key in keys)]
    if not anchors:
        return None
    first = anchors[0]
    if any(cell.column != first.column or abs(cell.row - first.row) > 1 for cell in anchors):
        return None
    merged = next((area for area in sheet.merged_cells.ranges if first.coordinate in area), None)
    left, top = first.column, first.row
    label_right = merged.max_col if merged else first.column
    bottom = min(sheet.max_row, 200) if block else max((next((area.max_row for area in sheet.merged_cells.ranges if cell.coordinate in area), cell.row) for cell in anchors))
    right = sheet.max_column
    if not block and right == label_right:
        return None
    stop_keys = tuple(label_token(label) for label in stops)
    for row in sheet.iter_rows(min_row=top, max_row=bottom, min_col=left, max_col=right):
        for cell in row:
            if not any(label_token(cell.value).startswith(stop) for stop in stop_keys):
                continue
            if cell.row == top and cell.column > label_right:
                right = min(right, cell.column - 1)
            elif cell.row > top and cell.column <= right:
                bottom = min(bottom, cell.row - 1)
    if block and sheet.max_row > 200 and bottom == 200:
        return None  # A search limit does not close the business field.
    return f"{get_column_letter(left)}{top}:{get_column_letter(max(label_right, right))}{max(top, bottom)}"


def region_sources(p: Psw, sheet: Worksheet, region: str) -> EvidenceSource:
    left, top, right, bottom = range_boundaries(region)
    return p.region((top, left), (bottom, right), sheet)


def native_signature(sheet: Worksheet, region: str) -> tuple[bool | None, list[tuple[int, int]]]:
    """Whether the signature field holds a typed value, and which cells hold it. None when a cell is an Excel error."""
    found: list[tuple[int, int]] = []
    unknown = False
    for row in sheet[region]:
        for cell in row:
            if cell.data_type == "e":
                unknown = True
                continue
            text = label_token(cell.value)
            for label in _SIGNATURE_LABELS:
                if text.startswith(label_token(label)):
                    text = text.removeprefix(label_token(label))
            if text and text not in {"/", "na", "n/a", "none", "nan"} and re.fullmatch(r"[_\-—.]+", text) is None:
                found.append((cell.row, cell.column))
    return (None if unknown else bool(found)), found


# ── N17 clause bodies over a workbook view ────────────────────────────────────────────────────────


def psw_gap(p: Psw, base: str, reason: str, *sources: EvidenceSource | None) -> None:
    p.draft.gap(base, PSW_REQUIREMENT[p.rule_no], reason, sources)


def psw_fail(p: Psw, base: str, observation: str, sources: Sequence[EvidenceSource | None] = (), *, scope: ReadScope | None = None) -> None:
    searched = tuple(source for source in sources if source is not None) or (p.whole(),)
    p.draft.fail(base, PSW_REQUIREMENT[p.rule_no], observation, searched, quotes=PSW_QUOTES[p.rule_no], scope=scope)


def psw_delivery(p: Psw) -> Proof:
    sheet, ambiguous = delivery_sheet(p.carrier, p.sheet)
    if sheet is None:
        reason = "DOCX 表格[PSW交付物清单]候选存在歧义: " + ", ".join(item.title for item in ambiguous) if ambiguous else "原件没有“生产件批准交付物文件清单”表"
        psw_fail(p, "delivery", reason, [p.whole()])
        return p.draft.finish()
    columns = {"项目": ColumnBindSpec(("项目", "项目item", "item"), exact=True), "附件": ColumnBindSpec(("附件", "附件attachment", "attachment"), exact=True)}

    def project_rows(fields: Any) -> bool:
        fact = fields.get("项目")
        return not isinstance(fact, Read) or (not is_blank(fact.raw, ("none", "nan")) and compact(fact.raw) != compact("零件认证相关"))

    table = scan_table(p.carrier, sheet, columns, ("项目", "附件"), header_max_row=40, stop_tokens=("备注", "remarks"), row_filter=project_rows)
    if header_failure(p.draft, table, sheet, "“生产件批准交付物文件清单”表须含“项目”“附件”列", quotes=("缺少“生产件批准交付物文件清单”表或其“项目”“附件”列时不通过",)):
        return p.draft.finish()
    if not table.rows:
        p.draft.fail(
            "delivery!rows", PSW_REQUIREMENT[1], "生产件批准交付物文件清单没有任何项目行", table.scope.searched_sources, quotes=("表中没有任何需检查的项目行时不通过",), scope=complete(table.scope)
        )
        return p.draft.finish()
    for row in table.rows:
        if row_gaps(p.draft, sheet, row, ("项目", "附件")):
            continue
        fact = read_of(row, "附件")
        if fact is not None:
            item = read_of(row, "项目")
            p.draft.filled(f"{sheet.title}!R{row.row_index}:附件", "附件", fact, ("none", "nan"), quotes=PSW_QUOTES[1], scope=table.scope)
            p.draft.witness(item.source if item is not None else None)
    return p.draft.finish(table.scope, summary="除“零件认证相关”外各项目行的附件列均有内容")


def bind_weight(p: Psw) -> tuple[RawFact[Any], RawFact[Any], ReadScope]:
    spec = {"重量": field_spec(*_WEIGHT_ALIASES, max_offset=10)}
    raw, _ = bind_raw(p.sheet, spec, file_version_id=p.carrier.file_version_id, max_rows=60, max_cols=30, uncomputed=p.carrier.uncomputed)
    facts, scope = p.carrier.bind_fields(p.sheet, spec, max_rows=60, max_cols=30)
    return raw["重量"], facts["重量"], scope


def psw_weight(p: Psw) -> Proof:
    raw_fact, fact, scope = bind_weight(p)
    if not p.draft.filled("weight", "重量", fact, ("none", "nan"), quotes=PSW_QUOTES[2], scope=scope, absent="“零件提交保证书”须含“重量”字段"):
        return p.draft.finish(scope)
    assert isinstance(fact, Read) and isinstance(raw_fact, Read)
    value = raw_fact.raw
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isinstance(raw_fact.source.locator, ExcelCell):
        row, col = coordinate_to_tuple(raw_fact.source.locator.cell)
        places = displayed_places(p.sheet.cell(row, col).number_format)
        if places is not None:
            if places == 4:
                p.draft.witness(fact.source)
            else:
                psw_fail(p, "weight", f"重量小数位数应为4位，识别值={value:.{places}f}，小数位={places}", [fact.source], scope=complete(scope))
            return p.draft.finish(scope, summary="重量为数值且保留小数点后四位")
    shown = str(value or "").replace("\n", "").replace("\r", "").strip()
    number = re.search(r"[-+]?\d+(?:\.\d+)?", shown.replace(",", ""))
    if number is None:
        psw_fail(p, "weight", f"重量字段非数值，识别值={shown or '空'}", [fact.source], scope=complete(scope))
    else:
        digits = number.group(0).split(".", 1)[1] if "." in number.group(0) else ""
        if len(digits) == 4:
            p.draft.witness(fact.source)
        else:
            psw_fail(p, "weight", f"重量小数位数应为4位，识别值={number.group(0)}，小数位={len(digits)}", [fact.source], scope=complete(scope))
    return p.draft.finish(scope, summary="重量为数值且保留小数点后四位")


def supplier_cell(p: Psw) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    """The 供应商名称/供应商代码 label and the first real value written below it (a printed English sub-label is skipped)."""
    grid = p.grid
    label = grid.find_label((("供应商名称", "供应商代码"),), row_max=40, col_max=30)
    if label is None:
        return None, None
    for row, col in grid.below(*label, limit=12, stops=("街道地址", "street address", "材料报告", "materials reporting")):
        key = blank_token(grid.text(row, col))
        if "organizationname" in key and "vendorcode" in key:
            continue
        return label, (row, col)
    return label, None


def psw_supplier(p: Psw) -> Proof:
    label, value = supplier_cell(p)
    if label is None:
        psw_fail(p, "supplier", "原件没有“供应商名称/供应商代码”字段", [p.whole(40, 30)], scope=ReadScope(total=1, checked=1, searched_sources=(p.whole(40, 30),)))
        return p.draft.finish()
    if value is None:
        p.draft.blank("supplier", "供应商名称/供应商代码", p.source(*label), ("none", "nan"), quotes=PSW_QUOTES[4])
        return p.draft.finish()
    text = blank_token(p.grid.text(*value))
    source = p.source(*value)
    parts = [part.strip() for part in text.split("/")]
    if len(parts) == 2 and all(parts):
        p.draft.witness(source)
    else:
        psw_fail(p, "supplier", f"供应商名称/供应商代码格式错误，识别值={text}", [source], scope=ReadScope(total=1, checked=1, searched_sources=(source,)))
    return p.draft.finish(summary="供应商名称/供应商代码为“总公司名称/代码”格式")


def psw_required(p: Psw) -> Proof:
    specs = {
        role: field_spec(*aliases, directions=("inline", "right", "below") if role in _BELOW_TOO else ("inline", "right"), max_offset=12 if role not in _BELOW_TOO else 4)
        for role, aliases in PSW_FIELDS.items()
    }
    facts, scope = p.carrier.bind_fields(p.sheet, specs, max_rows=120, max_cols=45)
    for role in PSW_FIELDS:
        fact = facts[role]
        missing = frozenset(token.lower() for token in _DRAWING_NOISE) if role == "图纸号" else frozenset()
        base = f"required:{role}"
        if isinstance(fact, MissingSlot):
            psw_fail(p, base, f"必填字段缺失或为空：{role}", fact.searched.searched_sources, scope=complete(fact.searched))
        elif isinstance(fact, Unread):
            psw_gap(p, base, fact.reason, fact.source)
        elif effective_value(fact.raw, missing):
            p.draft.witness(fact.source)
        else:
            p.draft.blank(base, role, fact.source, tuple(missing), quotes=PSW_QUOTES[6], scope=scope)
    label, value = supplier_cell(p)
    if label is None:
        psw_fail(p, "required:供应商名称/供应商代码", "必填字段缺失或为空：供应商名称/供应商代码", [p.whole(40, 30)])
    elif value is None:
        p.draft.blank("required:供应商名称/供应商代码", "供应商名称/供应商代码", p.source(*label), ("none", "nan"), quotes=PSW_QUOTES[6])
    else:
        p.draft.witness(p.source(*value))
    return p.draft.finish(scope, summary="保证书各关键字段均有内容")


def psw_reason(p: Psw) -> Proof:
    """Structure-only submission reason: a checked control, a mark in the area, or text under 其他-请在下方说明."""
    region = field_region(p.sheet, ("提交原因", "reason for submission"), _REASON_STOPS, block=True)
    if region is None:
        psw_gap(p, "reason", "无法确定“提交原因”的完整区域。", p.whole(120, 30))
        return p.draft.finish()
    facts, witnesses = reason_facts(p, region)
    if True not in facts.values():
        facts.update(graphic_reason_facts(p, region, witnesses))
    status, reason = psw_decision(7, facts)
    area = region_sources(p, p.sheet, region)
    return psw_outcome(p, status, reason, witnesses or [area], [area])


def reason_facts(p: Psw, region: str) -> tuple[dict[str, object], list[EvidenceSource]]:
    left, top, right, bottom = range_boundaries(region)
    facts: dict[str, object] = {"submission_any_checked": False, "submission_other_present": False}
    witnesses: list[EvidenceSource] = []
    for row, column, checked in p.controls():
        if left <= column <= right and top <= row <= bottom and checked:
            facts["submission_any_checked"] = True
            witnesses.append(p.source(row, column))
    other = re.compile(r"其他\s*[-—:：]?\s*请在下方说明|other\s*[-:]?\s*specify\s*below", re.I)
    for row in p.sheet[region]:
        for cell in row:
            if cell.data_type == "e":
                facts["submission_other_present"] = None
                continue
            text = str(cell.value or "")
            if any(mark in text for mark in "☑☒✓✔√"):
                facts["submission_any_checked"] = True
                witnesses.append(p.source(cell.row, cell.column))
            label = other.search(text)
            if label is None:
                continue
            area = next((area for area in p.sheet.merged_cells.ranges if cell.coordinate in area), None)
            positions = [(cell.row, (area.max_col if area else cell.column) + 1), ((area.max_row if area else cell.row) + 1, cell.column)]
            notes = [text[label.end() :]]
            for number, column in positions:
                if left <= column <= right and top <= number <= bottom:
                    candidate = p.sheet.cell(number, column)
                    if candidate.data_type == "e":
                        facts["submission_other_present"] = None
                    else:
                        notes.append(str(candidate.value or ""))
            if any(other.sub("", value).strip(" \r\n:-：—_/□☐") for value in notes):
                facts["submission_other_present"] = True
                witnesses.append(p.source(cell.row, cell.column))
    return facts, witnesses


def graphic_reason_facts(p: Psw, region: str, witnesses: list[EvidenceSource]) -> dict[str, object]:
    """A spreadsheet's submission reason can be drawn: read the rendered region when it holds graphics."""
    if p.carrier.source_format not in {"xls", "xlsx", "xlsm"}:
        return {}
    from documents.excel.visual import has_region_graphics, renderable_xlsx

    normalized = renderable_xlsx(p.doc.content)
    if not normalized.startswith(b"PK") or not has_region_graphics(normalized, sheet_name=p.sheet.title, cell_range=region):
        return {}
    sources: list[EvidenceSource] = []

    def witness(locator: dict[str, Any], excerpt: str, *, visual: bool = False) -> None:
        sources.append(evidence_source(locator.get("file_version_id") or p.audit.audit_id, locator, excerpt, visual=visual))

    facts = observe_excel_region(p.audit, p.sheet, region, PSW_RULE_FIELDS[7], ("提交原因", "reason for submission"), cache=shared_cache(p.doc, "excel-fields"), witness=witness, whole_field=True)
    witnesses.extend(source if source.kind == "visual" else source.model_copy(update={"excerpt": ""}) for source in sources)
    return facts


def psw_decision(rule_no: int, facts: dict[str, object]) -> tuple[str, str]:
    result = evaluate_psw_observation(rule_no, facts)
    return result.status, result.suggestions


def psw_outcome(p: Psw, status: str, reason: str, witnesses: Sequence[EvidenceSource], searched: Sequence[EvidenceSource] = ()) -> Proof:
    """One rule decision over located facts: PASS cites its witnesses, NG the place it looked, UNABLE what it could not settle."""
    unique = tuple(dict.fromkeys(witnesses))
    if status == "PASS":
        p.draft.witness(*unique)
    elif status == "NG":
        psw_fail(p, f"psw-{p.rule_no}", reason, unique or searched, scope=ReadScope(total=1, checked=1, searched_sources=tuple(searched or unique)))
    else:
        psw_gap(p, f"psw-{p.rule_no}", reason, *unique)
    return p.draft.finish(summary=PSW_REQUIREMENT[p.rule_no])


# ── Disposition (认可情况) ────────────────────────────────────────────────────────────────────────


@dataclass
class Disposition:
    option: str
    row: int | None
    sources: list[EvidenceSource]


def classify_control(p: Psw, row: int, col: int, disposition_row: int) -> tuple[str, list[EvidenceSource]]:
    """Bind a checked control or bare mark to the nearest 批准 / 条件批准 / 拒绝 label; column numbers carry no meaning."""
    grid = p.grid
    choices: list[tuple[int, str, tuple[int, int]]] = []
    for r in range(max(1, disposition_row - 1), min(grid.rows, disposition_row + 2) + 1):
        for c in range(1, min(grid.cols, 30) + 1):
            text = blank_token(grid.text(r, c))
            ordinary = re.sub(r"条件批准|conditional(?:approved)?", "", text)
            options = [
                name
                for name, hit in (
                    ("conditional", "条件批准" in text or "conditional" in text),
                    ("rejected", "拒绝" in text or "rejected" in text),
                    ("approved", "批准" in ordinary or "approved" in ordinary),
                )
                if hit
            ]
            if len(options) != 1:
                continue
            top, left, bottom, right = grid.bounds(r, c)
            row_distance, col_distance = max(top - row, row - bottom, 0), max(left - col, col - right, 0)
            if row_distance <= 1 and col_distance <= 3:
                choices.append((row_distance * 10 + col_distance, options[0], (top, left)))
    if not choices:
        return "unknown", []
    nearest = min(item[0] for item in choices)
    matched = [item for item in choices if item[0] == nearest]
    if len({item[1] for item in matched}) != 1:
        return "unknown", []
    return matched[0][1], [p.source(*item[2]) for item in matched]


def marked_dispositions(p: Psw, disposition_row: int) -> list[tuple[str, list[EvidenceSource]]]:
    """Options selected by a checked mark typed in a cell near the label (☑批准), as a form control would."""
    found: list[tuple[str, list[EvidenceSource]]] = []
    controls = {(row, col) for row, col, _ in p.controls()}
    sheet = p.sheet
    for cells in sheet.iter_rows(min_row=max(1, disposition_row - 2), max_row=disposition_row + 3, max_col=min(sheet.max_column, 30)):
        for cell in cells:
            if cell.data_type == "e" or not isinstance(cell.value, str) or (cell.row, cell.column) in controls:
                continue
            for mark, label in _MARK_OPTIONS.findall(cell.value):
                if mark in "□☐":
                    continue
                text = blank_token(label)
                if text:
                    ordinary = re.sub(r"条件批准|conditional(?:approved)?", "", text)
                    hits = [
                        name
                        for name, hit in (
                            ("conditional", "条件批准" in text or "conditional" in text),
                            ("rejected", "拒绝" in text or "rejected" in text),
                            ("approved", "批准" in ordinary or "approved" in ordinary),
                        )
                        if hit
                    ]
                    if not hits:
                        continue
                    option, extra = (hits[0] if len(hits) == 1 else "unknown"), cast("list[EvidenceSource]", [])
                else:
                    option, extra = classify_control(p, cell.row, cell.column, disposition_row)
                found.append((option, [p.source(cell.row, cell.column), *extra]))
    return found


def resolve_disposition(p: Psw) -> Disposition:
    label = p.grid.find_label((("认可", "情况"), ("warrant", "disposition")), row_max=120, col_max=25)
    if label is None:
        return Disposition("missing_field", None, [])
    row = label[0]
    anchor = p.source(*label)
    checks = [(r, c) for r, c in p.checked() if max(1, row - 2) <= r <= row + 3]
    marked = marked_dispositions(p, row)
    selected = [p.source(r, c) for r, c in checks] + [source for _, sources in marked for source in sources[:1]]
    if len(checks) + len(marked) != 1:
        return Disposition("invalid_selection", row, [anchor, *selected])
    if marked:
        return Disposition(marked[0][0], row, [anchor, *marked[0][1]])
    option, extra = classify_control(p, checks[0][0], checks[0][1], row)
    return Disposition(option, row, [anchor, p.source(*checks[0]), *extra])


def submission_results(p: Psw) -> tuple[bool | None, list[EvidenceSource]]:
    """Whether 尺寸测量, 外观标准, 材料和功能试验, 统计过程数据 and “满足图纸和规范要求：是” are each marked, from their own marks."""
    grid = p.grid
    aliases = {
        "dimension": ("尺寸测量", "dimensionalmeasurement"),
        "appearance": ("外观标准", "appearancecriteria"),
        "material": ("材料和功能试验", "材料及功能试验", "materialandfunctionaltests", "materialfunctionaltests"),
        "statistics": ("统计过程数据", "statisticalprocesspackage", "statisticalprocessdata"),
    }
    labels: dict[str, tuple[int, int]] = {}
    overall: list[tuple[int, int]] = []
    for row in range(1, min(grid.rows, 200) + 1):
        for col in range(1, min(grid.cols, 60) + 1):
            text = label_token(grid.text(row, col))
            if "这些结果均满足" in text or ("theseresult" in text and "meetall" in text):
                overall.append((row, col))
            for name, options in aliases.items():
                if any(option in text for option in options):
                    if name in labels:
                        return None, []
                    labels[name] = (row, col)
    if len(overall) != 1 or any(name not in labels for name in aliases):
        return None, []
    anchor = overall[0]
    for row in range(anchor[0], min(grid.rows, anchor[0] + 1) + 1):
        for col in range(anchor[1], min(grid.cols, anchor[1] + 15) + 1):
            text = re.sub(r"^[☑☒✓✔√□☐\s]+", "", grid.text(row, col)).strip().casefold()
            option = "yes" if text in {"是", "yes", "是yes"} else "no" if text in {"否", "no", "否no"} else None
            if option is not None:
                if option in labels:
                    return None, []
                labels[option] = (row, col)
    if "yes" not in labels or max(row for row, _ in labels.values()) - min(row for row, _ in labels.values()) > 20:
        return None, []
    observed: dict[str, list[bool]] = {name: [] for name in labels}
    for name, (row, col) in labels.items():
        marks = re.findall(r"[☑☒✓✔√□☐]", grid.text(row, col))
        if len(marks) == 1:
            observed[name].append(marks[0] not in "□☐")
    for row, col, checked in p.controls():
        near: list[tuple[int, str]] = []
        for name, (label_row, label_col) in labels.items():
            top, left, bottom, right = grid.bounds(label_row, label_col)
            row_distance, col_distance = max(top - row, row - bottom, 0), max(left - col, col - right, 0)
            if row_distance <= 1 and col_distance <= 3:
                near.append((row_distance * 10 + col_distance, name))
        if near:
            best = min(distance for distance, _ in near)
            owners = [name for distance, name in near if distance == best]
            if len(owners) == 1:
                observed[owners[0]].append(checked)
    sources = [p.source(*cell) for cell in (anchor, *labels.values())]
    values = [set(observed[name]) for name in (*aliases, "yes")]
    if any(value == {False} for value in values):
        return False, sources
    return (True if all(value == {True} for value in values) else None), sources


def approval_date(p: Psw, row: int) -> tuple[date | str | None, list[EvidenceSource]]:
    """The date written beside the conditional approval: a date, "invalid", "blank" (a 日期 label with no value) or None."""
    from audit.engine.checkers.date_utils import normalize_excel_date

    grid = p.grid
    first_row, last_row, first_col = max(1, row), row + 8, 15
    cells: list[tuple[int, int]] = []
    label = grid.find_label((("日期",), ("date",)), row_max=last_row, col_max=50, row_min=first_row, col_min=first_col)
    blank = False
    if label is not None:
        right = grid.right_of(*label, 8)
        near = grid.nearby(*label, row_span=2, col_span=8)
        for candidate in ([right] if right is not None else []) + near:
            if candidate not in cells:
                cells.append(candidate)
        blank = right is None and not near
    for r in range(first_row, min(grid.rows, last_row) + 1):
        for c in range(first_col, min(grid.cols, 50) + 1):
            if grid.filled(r, c) and (r, c) not in cells:
                cells.append((r, c))
    sources = [p.source(*cell) for cell in cells]

    def parse(text: str) -> date | None:
        found = normalize_excel_date(text)
        if found is not None:
            return found
        flat = text.replace("\n", "").replace("\r", "").strip()
        for pattern in (r"(20\d{2})\D{0,3}(1[0-2]|0?[1-9])\D{0,3}(3[01]|[12]\d|0?[1-9])", r"(20\d{2})[./-](1[0-2]|0?[1-9])[./-](3[01]|[12]\d|0?[1-9])"):
            hit = re.search(pattern, flat)
            if hit:
                try:
                    year, month, day = (int(part) for part in hit.groups())
                    return datetime(year, month, day).date()
                except ValueError:
                    continue
        return None

    texts = [str(grid.value(*cell) or "") for cell in cells]
    for text, source in zip(texts, sources, strict=True):
        found = parse(text)
        if found is not None:
            return found, [source]
    if any(re.search(r"20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|20\d{2}[./-]\d{1,2}[./-]\d{1,2}", text) for text in texts):
        return "invalid", sources
    return ("blank" if blank else None), sources


def comments(p: Psw) -> tuple[str, list[EvidenceSource]]:
    grid = p.grid
    label = grid.find_label((("补充评论",), ("comments",)), row_max=120, col_max=25)
    if label is None:
        return "", []
    right = grid.right_of(*label, 15)
    for cell in ([right] if right is not None else []) + grid.nearby(*label, row_span=2, col_span=16):
        value = grid.text(*cell).replace("\n", "").replace("\r", "").strip()
        if value:
            return value, [p.source(*label), p.source(*cell)]
    return "", [p.source(*label)]


def psw_disposition(p: Psw) -> Proof:
    state = resolve_disposition(p)
    searched = [p.whole(120, 25)]
    if state.option == "missing_field":
        psw_fail(p, "disposition", "未找到“认可情况”字段。", searched, scope=ReadScope(total=1, checked=1, searched_sources=tuple(searched)))
        return p.draft.finish()
    if state.option == "invalid_selection":
        return psw_outcome(p, "NG", "“认可情况”需且仅需勾选一个选项。", state.sources, searched)
    if state.option == "unknown":
        return psw_outcome(p, "UNABLE", "无法确定控件对应的“认可情况”选项。", state.sources)
    rule_no = p.rule_no
    if rule_no == 8:
        if state.option != "approved":
            return psw_outcome(p, "PASS", "", state.sources)
        full, sources = submission_results(p)
        if full is True:
            return psw_outcome(p, "PASS", "", [*state.sources, *sources])
        if full is None:
            return psw_outcome(p, "UNABLE", "无法将提交结果的全部选项与各自的勾选状态绑定。", [*state.sources, *sources])
        return psw_outcome(p, "NG", "“批准”状态下提交结果勾选不完整。", [*state.sources, *sources], searched)
    if state.option != "conditional":
        return psw_outcome(p, "PASS", "", state.sources)
    assert state.row is not None
    if rule_no == 9:
        found, sources = approval_date(p, state.row)
        if found == "invalid":
            return psw_outcome(p, "NG", "条件批准日期不是有效日期，无法识别条件批准日期。", [*state.sources, *sources[:3]], searched)
        if found == "blank":
            return psw_outcome(p, "NG", "条件批准日期为空。", [*state.sources, *sources[:3]], searched)
        if not isinstance(found, date):
            return psw_outcome(p, "UNABLE", "无法识别条件批准日期。", state.sources)
        delta = (now().date() - found).days
        if 0 <= delta <= 92:
            return psw_outcome(p, "PASS", "", [*state.sources, *sources[:1]])
        return psw_outcome(p, "NG", "条件批准日期超出3个月。", [*state.sources, *sources[:1]], searched)
    text, sources = comments(p)
    if text.strip().lower() not in _NOTHING:
        return psw_outcome(p, "PASS", "", [*state.sources, *sources])
    return psw_outcome(p, "NG", "条件批准需填写补充评论。", [*state.sources, *sources], searched)


# ── N17 visual carriers ───────────────────────────────────────────────────────────────────────────


class Unconfirmed(RuntimeError):
    """A visual fact cannot be confirmed from the original: the clause stays open rather than failing."""


def prepared(
    proof: Proof,
    rule_no: int,
    *,
    source_format: str,
    prepared_format: str,
    strategies: Sequence[str] = (),
    diagnostics: Sequence[EvidenceDiagnostic] = (),
) -> PreparedProof:
    """The proof with the format and conversion receipt of the original reader that produced its facts."""
    core = proof.proof if isinstance(proof, PreparedProof) else proof
    sources = core.cited_sources()
    kinds = {source.kind for source in sources}
    used: Literal["none", "structure", "visual", "both"] = "both" if len(kinds) == 2 else "visual" if "visual" in kinds else "structure" if kinds else "none"
    evidence = AuditEvidence(
        required=required_psw_evidence(rule_no),
        used=used,
        source_format=cast(Any, source_format),
        prepared_format=cast(Any, prepared_format),
        conversion_strategies=tuple(strategies),
        sources=sources,
        diagnostics=tuple(diagnostics),
    )
    return PreparedProof(proof=core, evidence=evidence)


def unconfirmed_visual() -> EvidenceDiagnostic:
    return EvidenceDiagnostic(code="psw.visual.unconfirmed", stage="visual", severity="warning", message="原件视觉事实尚不能确认，请核对原件。")


def excel_visual(p: Psw, *, typed_text_signs: bool) -> Proof:
    """Rules 3 and 5 on a spreadsheet: the stamp and signature are drawn, so the labelled field is read as rendered."""
    from documents.excel.visual import has_region_graphics, renderable_xlsx

    rule_no, audit = p.rule_no, p.audit
    original = p.doc.content
    normalized = renderable_xlsx(original)
    cache = shared_cache(p.doc, "excel-fields")
    digest = hashlib.sha256(original).hexdigest()
    expected = (audit.file_metadata or {}).get("source_sha256") or (audit.file_metadata or {}).get("sha256")
    if (expected and expected != digest) or cache.get("source_sha256", digest) != digest:
        raise UnreadableOriginal("冻结的 Excel 原件在审核中发生变化。", None)
    cache["source_sha256"] = digest
    facts: dict[str, Any] = dict.fromkeys(PSW_RULE_FIELDS[rule_no])
    sources: list[EvidenceSource] = []
    version = str((audit.file_metadata or {}).get("file_version_id") or audit.audit_id)

    def witness(locator: dict[str, Any], excerpt: str, *, visual: bool = False) -> None:
        source = evidence_source(locator.get("file_version_id") or audit.audit_id, locator, excerpt, visual=visual)
        if source.kind == "structure":
            source = source.model_copy(update={"excerpt": ""})
        if source not in sources:
            sources.append(source)

    def read(target: Worksheet, labels: Sequence[str], stops: Sequence[str], fields: dict[str, str], *, signature: bool = False) -> dict[str, object]:
        region = field_region(target, labels, stops, block=not signature)
        if not normalized.startswith(b"PK"):
            return dict.fromkeys(fields)
        if region is None:
            # Some originals have no printed stamp box. Absence then requires the complete warrant worksheet.
            if has_region_graphics(normalized, sheet_name=target.title, cell_range=None):
                return observe_excel_region(audit, target, None, fields, (*labels, *_SIGNATURE_LABELS), cache=cache, witness=witness, whole_field=True)
            region = f"A1:{get_column_letter(target.max_column)}{target.max_row}"
            if signature:
                return dict.fromkeys(fields)
        if has_region_graphics(normalized, sheet_name=target.title, cell_range=region):
            return observe_excel_region(audit, target, region, fields, tuple(labels), cache=cache, witness=witness, whole_field=True)
        locator = {"kind": "xlsx_field", "sheet": target.title, "cell_range": region, "source_sha256": digest, "file_version_id": version}
        value: bool | None = False
        if signature:
            value, _ = native_signature(target, region)
            if value and not typed_text_signs:
                value = False
        witness(locator, "")
        return dict.fromkeys(fields, value)

    if rule_no == 5:
        fields = {"authorized_signature_present": PSW_RULE_FIELDS[5]["authorized_signature_present"]}
        facts.update(read(p.sheet, _SIGNATURE_LABELS, _SIGNATURE_STOPS, fields, signature=True))
    if facts.get("authorized_signature_present") is not False:
        stamp = {field: text for field, text in PSW_RULE_FIELDS[rule_no].items() if field in {"psw_stamp_present", "psw_stamp_ends_with_company"}}
        facts.update(read(p.sheet, _STAMP_LABELS, _STAMP_STOPS, stamp))
        decision = evaluate_psw_observation(rule_no, facts)
        if rule_no == 3 and decision.status == "UNABLE":
            declarations = sheets_titled(p.carrier, "部门章授权声明")
            facts["authorization_table_present"] = bool(declarations)
            if len(declarations) == 1:
                authorization = {"authorization_company_stamp_present": PSW_RULE_FIELDS[3]["authorization_company_stamp_present"]}
                facts.update(read(declarations[0], _STAMP_LABELS, (), authorization))
    status, reason = psw_decision(rule_no, facts)
    kinds = {source.kind for source in sources}
    proof = psw_outcome(p, status, reason, sources, sources)
    suffix = p.carrier.source_format
    return prepared(proof, rule_no, source_format=suffix, prepared_format="png" if "visual" in kinds else suffix, diagnostics=(unconfirmed_visual(),) if status == "UNABLE" else ())


def docx_text(document: WordDocument) -> str:
    lines: list[str] = []

    def visit(blocks: Sequence[WordBlock]) -> None:
        for block in blocks:
            if isinstance(block, WordParagraphBlock):
                if block.text.strip():
                    lines.append(f"{block.source.part}:{block.source.path}: {block.text}")
            elif isinstance(block, WordTableBlock):
                for cell in block.cells:
                    if cell.origin:
                        visit(cell.blocks)

    visit((*document.blocks, *document.headers, *document.footers))
    return "\n".join(lines)


def docx_observations(p: Psw) -> tuple[dict[str, object], list[tuple[str, EvidenceSource]]]:
    """Facts read once from every embedded image of a Word original, shared by rules 3 and 5."""
    from audit.engine.checkers.ocr_visual_facts import OcrImage, observe_ocr_images

    dmap = p.carrier.docx_map
    assert dmap is not None
    audit = p.audit
    digest = hashlib.sha256(p.doc.content).hexdigest()
    images: list[OcrImage] = []
    for item in dmap.images:
        payload = base64.b64decode(item.data_url.split(",", 1)[-1], validate=True)
        with Image.open(BytesIO(payload)) as original:
            width, height = original.size
            if width * height > 12_000_000:
                raise Unconfirmed("原件图像超出本次有界读取范围，尚不能确认视觉事实。")
            original.load()
            output = BytesIO()
            original.convert("RGB").save(output, format="PNG")
        locator = {
            "kind": "docx_image",
            "part": item.evidence.source.part,
            "path": item.evidence.source.path,
            "file_version_id": audit.audit_id,
            "source_sha256": digest,
            "coordinate_system": "image_pixels",
            "bbox": [0, 0, width, height],
            "scope": "docx:psw",
            "context": True,
        }
        images.append(OcrImage(output.getvalue(), locator, width, height))
    fields = {field: description for number in (3, 5) for field, description in PSW_RULE_FIELDS[number].items()}
    seen: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    facts = observe_ocr_images(images, fields, lambda *args, **kwargs: seen.append((args, kwargs)), context=docx_text(dmap.document))
    located: list[tuple[str, EvidenceSource]] = []
    for args, kwargs in seen:
        raw, excerpt = args
        locator_value = dmap.source_locator(raw["part"], raw["path"]) if raw.get("kind") == "docx_image" else raw
        source = evidence_source(raw.get("file_version_id") or audit.audit_id, locator_value or FileSpan(), excerpt, visual=bool(kwargs.get("visual")))
        if raw.get("source_sha256"):
            source = source.model_copy(update={"source_sha256": raw["source_sha256"]})
        located.append((str(raw.get("fact") or ""), p.carrier.translate_source(source) if source.kind == "structure" else source))
    # A typed value in the signature field is a source-located native fact; another printed name is not.
    region = field_region(p.sheet, _SIGNATURE_LABELS, _SIGNATURE_STOPS)
    if region is not None:
        native, cells = native_signature(p.sheet, region)
        if native is True:
            facts["authorized_signature_present"] = True
            located.extend(("authorized_signature_present", p.source(row, col)) for row, col in cells)
    if hashlib.sha256(p.doc.path.read_bytes()).hexdigest() != digest:
        raise UnreadableOriginal("冻结的 Word 原件在审核中发生变化。", None)
    return facts, located


def docx_visual(p: Psw) -> Proof:
    """Rules 3 and 5 on a Word original: its embedded images are read, and no image is no proof of a missing stamp."""
    rule_no = p.rule_no
    dmap = p.carrier.docx_map
    assert dmap is not None
    document = dmap.document
    if not dmap.images:
        if not any(item.kind in {"embedded_image", "drawing"} for item in document.visual_evidence) and no_opaque_docx_graphics(str(p.doc.path)):
            facts: dict[str, object] = {"psw_stamp_ends_with_company": False, "authorization_table_present": False, "authorization_company_stamp_present": False, "psw_stamp_present": False}
            status, reason = psw_decision(rule_no, facts)
            source = EvidenceSource(file_version_id=p.carrier.file_version_id, kind="structure", locator=FileSpan(), excerpt="完整原件未包含图形、绘图或内嵌图片。")
            return prepared(psw_outcome(p, status, reason, [source], [source]), rule_no, source_format="docx", prepared_format="docx", strategies=("docx_ooxml",))
        proof = psw_outcome(p, "UNABLE", "未找到可验证的印章或签字事实，请核对原件", [])
        missing = EvidenceDiagnostic(code="psw.visual.missing", stage="visual", severity="warning", message="DOCX 未找到可验证的内嵌视觉证据；缺少证据不证明缺少印章或签字。")
        return prepared(proof, rule_no, source_format="docx", prepared_format="docx", strategies=("docx_ooxml",), diagnostics=(missing,))
    store = shared_cache(p.doc, "docx-visual")
    if "facts" not in store:
        try:
            store["facts"] = docx_observations(p)
        except Exception as exc:
            store["facts"] = exc
    cached = store["facts"]
    if isinstance(cached, UnreadableOriginal):
        raise cached
    if isinstance(cached, ModelUnavailable):
        return unavailable_model(p, cached)
    if isinstance(cached, Unconfirmed):
        return prepared(psw_outcome(p, "UNABLE", str(cached), []), rule_no, source_format="docx", prepared_format="docx", strategies=("docx_ooxml",), diagnostics=(unconfirmed_visual(),))
    if isinstance(cached, Exception):
        raise UnreadableOriginal(f"DOCX证据处理失败（{type(cached).__name__}）。", None) from cached
    facts, located = cached
    sources = tuple(dict.fromkeys(source for fact, source in located if fact in PSW_RULE_FIELDS[rule_no]))
    status, reason = psw_decision(rule_no, facts)
    proof = psw_outcome(p, status, reason, sources, sources)
    return prepared(proof, rule_no, source_format="docx", prepared_format="docx", strategies=("docx_ooxml",), diagnostics=(unconfirmed_visual(),) if status == "UNABLE" else ())


def unavailable_model(p: Psw, error: ModelUnavailable) -> Proof:
    if error.code in ModelUnavailable.UNGRANTED:
        return psw_outcome(p, "UNABLE", "当前没有可用的模型，所需原件事实尚未核实。", [])
    raise UnreadableOriginal("原件模型请求失败或结果尚未确认，尚未取得业务结论。", None) from error


def pdf_facts(doc: Original, batch: GroupContextInput, rule_no: int, rule_text: str) -> Proof:
    """Rules 3, 5 and 7-10 on a PDF: the stamp, signature and checkboxes are read from the original pages."""
    audit = audit_of(doc, batch)
    observations: list[tuple[dict[str, Any], str, bool]] = []

    def witness(locator: dict[str, object], excerpt: str, *, visual: bool = False) -> None:
        if locator.get("fact") and locator["fact"] not in {*PSW_RULE_FIELDS[rule_no], "psw_reference_content"}:
            return
        observations.append((cast("dict[str, Any]", locator), excerpt, visual))

    def unreadable_single() -> dict[str, object]:
        raise VisualFactsUnavailable("当前原件不能提供可确认的视觉事实。")

    diagnostics: list[EvidenceDiagnostic] = []
    try:
        _, result = psw_scope.evaluate_psw_pdf_rule(audit, rule_no, witness, shared_cache(doc, "pdf-pages"), unreadable_single)
        status, reason = result.status, result.suggestions
    except VisualFactsUnavailable:
        status, reason = psw_decision(rule_no, {})
        status = "UNABLE"
    except ModelUnavailable as exc:
        if exc.code not in ModelUnavailable.UNGRANTED:
            raise UnreadableOriginal("原件模型请求失败或结果尚未确认，尚未取得业务结论。", None) from exc
        status, reason = "UNABLE", "当前没有可用的模型，所需原件事实尚未核实。"
    except UnreadableOriginal:
        raise
    except Exception as exc:
        raise UnreadableOriginal(f"视觉证据读取失败（{type(exc).__name__}）。", None) from exc
    if status == "UNABLE":
        diagnostics.append(EvidenceDiagnostic(code="psw.visual.fact_unconfirmed", stage="visual", severity="warning", message="原生或OCR模型证据未能确认所需事实，请核对原件。"))
    sources, located = original_pdf_sources(audit, observations)
    diagnostics.extend(located)
    if status == "PASS" and (not sources or any(item.blocks_pass for item in diagnostics)):
        status, reason = "UNABLE", "未取得已验证的原件位置，不能判为通过。"
    visual = any(item[2] for item in observations)
    proof = fact_proof(doc, rule_text, rule_no, status, reason, sources)
    return prepared(proof, rule_no, source_format="pdf", prepared_format="pdf", strategies=("native_pdf", "ocr_llm") if visual else ("native_pdf",), diagnostics=diagnostics)


def fact_proof(doc: Original, rule_text: str, rule_no: int, status: str, reason: str, sources: Sequence[EvidenceSource]) -> ClauseProof:
    """A decision over source-located visual facts, without any worksheet behind it."""
    cited = tuple(dict.fromkeys(sources))
    fallback = (EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=FileSpan()),)
    point = f"psw-{rule_no}"
    outcome: PointOutcome
    if status == "PASS" and cited:
        outcome = Met(witnesses=cited, summary=reason)
    elif status == "PASS":
        outcome = Undetermined(gap=UnreadGap(point_id=point, scope_label=PSW_REQUIREMENT[rule_no], reason="未取得已验证的原件位置，不能判为通过。"))
    elif status == "NG":
        scope = ReadScope(total=1, checked=1, searched_sources=cited)
        outcome = Violated(
            defect=ScopeDefect(
                point_id=point,
                requirement=PSW_REQUIREMENT[rule_no],
                observation=reason.strip() or PSW_REQUIREMENT[rule_no],
                rule_quote=quote_clause(rule_text, *PSW_QUOTES[rule_no]),
                scope=scope,
                sources=cited or fallback,
            )
        )
    else:
        outcome = Undetermined(gap=UnreadGap(point_id=point, scope_label=PSW_REQUIREMENT[rule_no], reason=reason.strip() or "原件事实尚未确认", sources=cited))
    return ClauseProof(outcomes=(outcome,))


# ── N17 dispatch ──────────────────────────────────────────────────────────────────────────────────

_PDF_FACT_RULES = frozenset({3, 5, 8, 9, 10})


def psw_rule(p: Psw) -> Proof:
    rule_no = p.rule_no
    if rule_no == 1:
        return psw_delivery(p)
    if rule_no == 2:
        return psw_weight(p)
    if rule_no in {3, 5}:
        return docx_visual(p) if p.carrier.source_format == "docx" else excel_visual(p, typed_text_signs=rule_no == 3)
    if rule_no == 4:
        return psw_supplier(p)
    if rule_no == 6:
        return psw_required(p)
    if rule_no == 7:
        return psw_reason(p)
    return psw_disposition(p)


def psw_structure(doc: Original, batch: GroupContextInput, clause_id: str, rule_no: int, rule_text: str) -> Proof:
    contract = PSW_DOCX_CONTRACT if doc.path.suffix.lower() == ".docx" else None
    with open_carrier_workbook(doc, doc_type=PSW_TYPE, docx_contract=contract) as carrier:
        if carrier.issue is not None or carrier.workbook is None:
            if carrier.source_format == "docx" and rule_no in {3, 5}:
                gap = Undetermined(
                    gap=UnreadGap(point_id=f"psw-{rule_no}", scope_label=PSW_REQUIREMENT[rule_no], reason=carrier.issue.reason if carrier.issue else "DOCX 结构不足，无法定位 PSW 视觉证据。")
                )
                return prepared(ClauseProof(outcomes=(gap,)), rule_no, source_format="docx", prepared_format="docx", strategies=("docx_ooxml",))
            return issue_proof(carrier, rule_text=rule_text, requirement=PSW_REQUIREMENT[rule_no], preferred_quotes=PSW_QUOTES[rule_no])
        if carrier.source_format == "docx" and rule_no not in {3, 5}:
            try:
                doc.snapshot  # noqa: B018 - every located cell is cited against this snapshot
            except Exception as exc:
                raise UnreadableOriginal("DOCX 原件无法逐格定位，尚未取得业务结论。", None) from exc
        draft = Draft(carrier, rule_text, PSW_QUOTES[rule_no])
        return psw_rule(Psw(doc, audit_of(doc, batch), carrier, psw_main_sheet(carrier), draft, rule_no, shared_cache(doc, "state")))


def psw_clause(doc: Original, batch: GroupContextInput, clause_id: str, rule_no: int) -> Proof:
    """One PSW clause over whichever carrier the original is: spreadsheet, Word table, converted or original PDF pages."""
    rule_text = rule_text_of(doc, batch, clause_id)
    if doc.path.suffix.lower() != ".pdf":
        return psw_structure(doc, batch, clause_id, rule_no, rule_text)
    if rule_no in _PDF_FACT_RULES:
        return pdf_facts(doc, batch, rule_no, rule_text)
    if rule_no == 7:
        # A converted table is trusted only when it settles the clause; a failed or unclear conversion falls back to the pages.
        try:
            structured = psw_structure(doc, batch, clause_id, rule_no, rule_text)
        except UnreadableOriginal:
            structured = None
        core = structured.proof if isinstance(structured, PreparedProof) else structured
        if structured is not None and core is not None and core.status == "PASS":
            return structured
        return pdf_facts(doc, batch, rule_no, rule_text)
    return psw_structure(doc, batch, clause_id, rule_no, rule_text)
