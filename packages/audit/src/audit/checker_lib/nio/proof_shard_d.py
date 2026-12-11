"""Pure readers shared by NIO N14, N15, N16 and N17: every decision is a ``ClauseProof`` over located original facts.

The table leaves (N14 产能评估, N15 项目问题清单, N16 年度试验要求) read one worksheet view of an Excel original or of a
converted PDF through the declarative layout extractors; N17 (零件提交保证书) adds the Word and original-page visual
carriers. Nothing here opens a document format itself except the PSW-only reader at the end of the module.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from functools import cache
from typing import Any, Literal

from documents.original import Original
from documents.table.address import ref
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.psw import Form, prove_carrier, prove_pdf, unlocated_warrant
from audit.clauses import PreparedProof, UnreadableOriginal, clause_rule_text
from audit.contracts import AuditInput, EvidenceSource, GroupContextInput
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, ExcelRange
from audit.proofs import ClauseProof, PointOutcome, ReadScope, is_blank_token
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

    carrier: CarrierWorkbook
    sheet: Worksheet
    draft: Draft
    rule_no: int
    _grid: Grid | None = None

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


def psw_structure(doc: Original, batch: GroupContextInput, clause_id: str, rule_no: int, rule_text: str) -> Proof:
    contract = PSW_DOCX_CONTRACT if doc.path.suffix.lower() == ".docx" else None
    with open_carrier_workbook(doc, doc_type=PSW_TYPE, docx_contract=contract) as carrier:
        if carrier.issue is not None or carrier.workbook is None:
            if carrier.source_format == "docx" and (rule_no in {3, 5} or rule_no in {7, 8, 9, 10} and carrier.issue and carrier.issue.kind == "ambiguous_table"):
                return unlocated_warrant(carrier, rule_no)
            return issue_proof(carrier, rule_text=rule_text, requirement=PSW_REQUIREMENT[rule_no], preferred_quotes=PSW_QUOTES[rule_no])
        if carrier.source_format == "docx" and rule_no not in {3, 5}:
            try:
                doc.snapshot  # noqa: B018 - every located cell is cited against this snapshot
            except Exception as exc:
                raise UnreadableOriginal("DOCX 原件无法逐格定位，尚未取得业务结论。", None) from exc
        draft = Draft(carrier, rule_text, PSW_QUOTES[rule_no])
        sheet = psw_main_sheet(carrier)
        audit = audit_of(doc, batch)
        structure = {1: psw_delivery, 2: psw_weight, 4: psw_supplier, 6: psw_required}
        if rule_no in structure:
            return structure[rule_no](Psw(carrier, sheet, draft, rule_no))
        return prove_carrier(
            Form(doc, audit, carrier, sheet), rule_no, rule_text=rule_text, typed_signature=False, date_policy="required_date", comment_below=True, filled_disposition=True, today=batch.audit_date
        )


def psw_clause(doc: Original, batch: GroupContextInput, clause_id: str, rule_no: int) -> Proof:
    """One PSW clause over whichever carrier the original is: spreadsheet, Word table, converted or original PDF pages."""
    rule_text = rule_text_of(doc, batch, clause_id)
    if doc.path.suffix.lower() != ".pdf":
        return psw_structure(doc, batch, clause_id, rule_no, rule_text)
    if rule_no in {3, 5, 8, 9, 10}:
        return prove_pdf(doc, audit_of(doc, batch), rule_no, rule_text=rule_text, date_policy="required_date", signature_image_only=True, today=batch.audit_date)
    if rule_no == 7:
        # A converted table is trusted only when it settles the clause; a failed or unclear conversion falls back to the pages.
        try:
            structured = psw_structure(doc, batch, clause_id, rule_no, rule_text)
        except UnreadableOriginal:
            structured = None
        core = structured.proof if isinstance(structured, PreparedProof) else structured
        if structured is not None and core is not None and core.status == "PASS":
            return structured
        return prove_pdf(doc, audit_of(doc, batch), rule_no, rule_text=rule_text, date_policy="required_date", signature_image_only=True, today=batch.audit_date)
    return psw_structure(doc, batch, clause_id, rule_no, rule_text)
