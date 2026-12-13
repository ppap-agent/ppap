"""Sheet and field selectors for capacity, issue and annual reports."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.capacity import CONCLUSION, FOLLOW_UP, RISK
from audit.checker_lib.report_headers import ANNUAL_ANCHORS, absent_header
from audit.proofs import (
    ReadScope,
)
from audit.tools.audit_ir import RawFact
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    SelectedRows,
    undetermined_unread,
    violated_scope,
)
from audit.tools.compare import compact
from audit.tools.layout_extractors import ColumnBindSpec, FieldBindSpec

CAPACITY_BLANK = ("none", "nan")
ISSUE_BLANK = ("none", "na", "nan")


def first_sheet(carrier: CarrierWorkbook, include: Sequence[str], exclude: Sequence[str] = ()) -> tuple[Worksheet | None, ReadScope]:
    sheets, scope = carrier.select_sheets(include=include, exclude=exclude)
    if sheets:
        return sheets[0], scope
    assert carrier.workbook is not None
    return (carrier.workbook.worksheets[0] if carrier.workbook.worksheets else None), scope


def _spec(*aliases: str) -> ColumnBindSpec:
    return ColumnBindSpec(tuple(aliases), exact=True)


def field_spec(*aliases: str, directions: tuple[Literal["inline", "right", "below"], ...] = ("inline", "right"), max_offset: int = 8, stop_labels: tuple[str, ...] = ()) -> FieldBindSpec:
    return FieldBindSpec(tuple(aliases), directions=directions, max_offset=max_offset, stop_labels=stop_labels)


# ── N14 生产系统产能评估报告 ──────────────────────────────────────────────────────────────────────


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


def capacity_fields(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    sheet, scope = first_sheet(carrier, ("产能测试及评估",), _CAPACITY_SHEET_EXCLUDE)
    if sheet is None:
        return absent_header(carrier, roles, scope)
    facts, _ = carrier.bind_fields(sheet, CAPACITY_HEADER, max_rows=20, max_cols=40, search_area="header")
    return {role: facts[role] for role in roles}


def capacity_rows(carrier: CarrierWorkbook, rule: str, roles: tuple[str, ...]) -> SelectedRows:
    sheet, scope = first_sheet(carrier, ("产能测试及评估",), _CAPACITY_SHEET_EXCLUDE)
    if sheet is None:
        return SelectedRows((), (violated_scope(carrier, point_id="sheet", requirement="须有零件产能评估表", observation="未找到产能评估表", rule_text=rule, scope=scope),))
    header = capacity_fields(carrier, (CONCLUSION, FOLLOW_UP)) if roles[1:] == RISK.fields else {}
    table = carrier.required_table(sheet, {role: CAPACITY_COLUMNS[role] for role in roles}, roles, inherit_merged=(CAPACITY_ANCHOR,), anchor_columns=(CAPACITY_ANCHOR,))
    scope = table.scope
    if table.header_failure is not None:
        defect = violated_scope(carrier, point_id="columns", requirement="表中须有" + "、".join(roles) + "列", observation=table.header_failure, rule_text=rule, scope=scope)
        return SelectedRows((), (defect,), header=header)
    if not table.rows:
        if carrier.source_format == "pdf" or not scope.is_complete:
            gap = undetermined_unread(carrier, point_id="rows", scope_label=CAPACITY_ANCHOR, reason="未能确认产能数据行", sources=scope.searched_sources)
            return SelectedRows((), (gap,), header=header)
        outcome = violated_scope(carrier, point_id="rows", requirement="产能数据区须有线体/工序类别数据行", observation=_NO_CAPACITY_ROWS, rule_text=rule, scope=scope)
        return SelectedRows((), (outcome,), header=header)
    return SelectedRows(tuple((f"{sheet.title}!R{row.row_index}", row) for row in table.rows), scope=scope, header=header)


# ── N15 项目问题清单 ──────────────────────────────────────────────────────────────────────────────

ISSUE_SHEET = "项目问题清单汇总"


def issue_sheet(carrier: CarrierWorkbook) -> tuple[Worksheet | None, ReadScope]:
    sheets, scope = carrier.select_sheets(include=(ISSUE_SHEET,), content_anchors=(ISSUE_SHEET,), fallback_all=carrier.source_format == "pdf")
    return (sheets[0] if sheets else None), scope


# ── N16 零部件年度试验要求 ────────────────────────────────────────────────────────────────────────


def annual_sheets(carrier: CarrierWorkbook) -> tuple[tuple[Worksheet, ...], ReadScope]:
    assert carrier.workbook is not None
    named = tuple(sheet for sheet in carrier.workbook.worksheets if compact(sheet.title) == "表格")
    sheets, scope = carrier.select_sheets(content_anchors=ANNUAL_ANCHORS)
    return named or sheets, scope
