"""Sheet and field selectors for capacity, issue and annual reports."""

from __future__ import annotations

from typing import Any

from documents.table.address import ref
from documents.table.reader import EvidenceBudget, EvidenceLimitError, TableReader
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.capacity import JPH, MONTHLY, RISK
from audit.checker_lib.report_headers import absent_header
from audit.contracts import EvidenceSource
from audit.evidence import resolve
from audit.models import ExcelCell, ExcelRange, PdfCell
from audit.proofs import (
    ReadScope,
    is_blank_token,
)
from audit.tools.audit_ir import RawFact, Read, RowFilter
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    SelectedRows,
    undetermined_unread,
    violated_scope,
)
from audit.tools.layout_extractors import ColumnBindSpec, FieldBindSpec, scan_detail_rows

_CAP_SHEET: dict[str, Any] = {"include": ("产能测试及评估",), "exclude": ("封面", "目录", "变更", "填写指南", "指南"), "fallback_all": True}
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


def capacity_columns(*roles: str) -> dict[str, ColumnBindSpec]:
    return {role: ColumnBindSpec(_CAP_ALIASES.get(role, (role,)), exact=True) for role in roles}


def capacity_sheet(carrier: CarrierWorkbook) -> tuple[Worksheet | None, ReadScope]:
    sheets, scope = carrier.select_sheets(**_CAP_SHEET)
    return (sheets[0] if sheets else None), scope


def capacity_header(carrier: CarrierWorkbook, sheet: Worksheet) -> tuple[dict[str, RawFact[Any]], ReadScope]:
    specs = {role: FieldBindSpec((role,), directions=("right",), max_offset=reach) for role, reach in _CAP_HEADER_REACH.items()}
    return carrier.bind_fields(sheet, specs, max_rows=20, max_cols=sheet.max_column, search_area="header")


def capacity_fields(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    sheet, scope = capacity_sheet(carrier)
    if sheet is None:
        return absent_header(carrier, roles, scope)
    facts, _ = capacity_header(carrier, sheet)
    return {role: facts[role] for role in roles}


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


def capacity_rows(carrier: CarrierWorkbook, rule: str, roles: tuple[str, ...]) -> SelectedRows:
    sheet, scope = capacity_sheet(carrier)
    if sheet is None:
        return SelectedRows((), (violated_scope(carrier, point_id="sheet", requirement="须有零件产能评估表", observation="未找到产能评估表", rule_text=rule, scope=scope),))
    summary = roles == RISK.fields
    header = capacity_header(carrier, sheet)[0] if summary else {}
    extra = JPH.operands if carrier.source_format == "pdf" and roles[1:] == (MONTHLY.result, *MONTHLY.operands) else ()

    def applicable(line: Read[Any]) -> bool:
        return not is_blank_token(line.raw) or not isinstance(carrier.translate_fact(line), Read)

    columns = capacity_columns(CAPACITY_LINE, *roles, *extra)
    anchors = (CAPACITY_LINE, *roles) if summary and carrier.source_format == "pdf" else (CAPACITY_LINE,) if summary else ()
    required = roles if summary or roles == CAPACITY_ROW_COLUMNS else roles[1:]
    table = carrier.required_table(
        sheet,
        columns,
        required,
        anchor_columns=anchors,
        row_filter=None if summary else RowFilter((CAPACITY_LINE,), applicable),
        inherit_merged=(CAPACITY_LINE,),
        empty_basis="没有“线体/工序类别”有内容的行",
    )
    scope = table.scope
    if table.header_failure is not None:
        defect = violated_scope(carrier, point_id="columns", requirement="表中须有" + "、".join(required) + "列", observation=table.header_failure, rule_text=rule, scope=scope)
        return SelectedRows((), (defect,), header=header)
    if not table.rows and not summary and scope.is_complete:
        checked = _empty_line_scope(carrier, sheet, scope)
        if checked is None:
            gap = undetermined_unread(carrier, point_id="rows", scope_label=CAPACITY_LINE, reason="无法核实原件的工序类别列是否为空", sources=scope.searched_sources)
            return SelectedRows((), (gap,))
        scope = checked
        if roles == CAPACITY_ROW_COLUMNS:
            defect = violated_scope(carrier, point_id="rows", requirement="线体/工序类别列须有数据行", observation="没有任何“线体/工序类别”有内容的行", rule_text=rule, scope=scope)
            return SelectedRows((), (defect,))
    return SelectedRows(tuple((f"{sheet.title}!R{row.row_index}", row) for row in table.rows), scope=scope, header=header)


# ── L15 项目问题清单 ───────────────────────────────────────────────────────────────────────────────

_ISSUE_SHEET: dict[str, Any] = {"include": ("项目问题清单汇总",), "content_anchors": ("APQP项目问题清单", "项目问题清单"), "fallback_all": True, "exclude": ("指南",)}


def issue_sheet(carrier: CarrierWorkbook) -> tuple[Worksheet | None, ReadScope]:
    sheets, scope = carrier.select_sheets(**_ISSUE_SHEET)
    return (sheets[0] if sheets else None), scope


# ── L16 零部件年度试验要求 ─────────────────────────────────────────────────────────────────────────


def annual_sheets(carrier: CarrierWorkbook) -> tuple[tuple[Worksheet, ...], ReadScope]:
    return carrier.select_sheets(include=("表格",), content_anchors=("零部件年度试验要求", "试验要求栏"), fallback_all=True)
