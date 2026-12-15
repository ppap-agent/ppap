"""Layout extractors read what is written where the declaration says, and never value it."""

from __future__ import annotations

from typing import Any

import pytest
from audit.contracts import EvidenceSource
from audit.models import ExcelCell, ExcelRange, ExcelSheet
from audit.proofs import NonEmptyExpect
from audit.tools.audit_ir import RowFilter
from audit.tools.layout_extractors import (
    ColumnBindSpec,
    FieldBindSpec,
    MissingSlot,
    MissingTableHeader,
    Read,
    Unread,
    bind_fields,
    observe_checkbox,
    scan_detail_rows,
    select_sheets,
)
from audit.tools.scan_transcription import UNREADABLE
from audit.tools.visual import VisualObservation, VisualReading
from openpyxl import Workbook
from openpyxl.worksheet.worksheet import Worksheet

FV = "fv-1"


def cell(sheet: Worksheet, address: str) -> ExcelCell:
    return ExcelCell(sheet=sheet.title, cell=address)


def at(source: EvidenceSource | None) -> object:
    assert source is not None
    return source.locator


def read(fact: object) -> Read[Any]:
    assert isinstance(fact, Read), fact
    return fact


def unread(fact: object) -> Unread:
    assert isinstance(fact, Unread), fact
    return fact


def sheet_of(*names: str) -> tuple[Workbook, list[Worksheet]]:
    book = Workbook()
    first = book.active
    assert first is not None
    first.title = names[0]
    return book, [first, *(book.create_sheet(name) for name in names[1:])]


def fields_sheet() -> Worksheet:
    book = Workbook()
    ws = book.active
    assert ws is not None
    ws.title = "封面"
    return ws


PART = FieldBindSpec(aliases=("零件号", "零件编号"))
SUPPLIER = FieldBindSpec(aliases=("供应商",))


# ── select_sheets ─────────────────────────────────────────────────────────────────────────────────


def test_select_sheets_by_title_include_and_exclude() -> None:
    book, (cover, plan, hidden) = sheet_of("封面", "控制计划", "控制计划(旧版)")
    plan["K4"] = "=1/0"
    selected, scope = select_sheets(book, file_version_id=FV, include=["控制 计划"], exclude=["旧版"], content_anchors=["工序"])
    assert selected == (plan,)
    assert scope.total == 2 and scope.checked == 2 and scope.is_complete and scope.empty_basis is None
    assert [source.locator for source in scope.searched_sources] == [ExcelSheet(sheet="封面"), ExcelSheet(sheet="控制计划")]
    assert cover not in selected and hidden not in selected


def test_select_sheets_falls_back_to_content_anchors_when_the_tab_is_named_sheet1() -> None:
    book, (first, second) = sheet_of("Sheet1", "Sheet2")
    second["B4"] = "过程流程图"
    selected, scope = select_sheets(book, file_version_id=FV, include=["流程图"], content_anchors=["过程 流程图"])
    assert selected == (second,) and first not in selected
    assert scope.is_complete and scope.empty_basis is None


def test_select_sheets_anchor_scan_stays_inside_its_window() -> None:
    book, (ws,) = sheet_of("Sheet1")
    ws["A40"] = "过程流程图"
    selected, scope = select_sheets(book, file_version_id=FV, content_anchors=["过程流程图"], max_anchor_rows=30, empty_basis="未见流程图")
    assert selected == () and scope.empty_basis == "未见流程图"
    assert scope.searched_sources[0].locator == ExcelRange(sheet="Sheet1", start="A1", end="A30")


def test_select_sheets_fallback_all_keeps_every_eligible_sheet() -> None:
    book, (a, b, c) = sheet_of("甲", "乙", "草稿")
    selected, _ = select_sheets(book, file_version_id=FV, include=["不存在"], exclude=["草稿"], fallback_all=True)
    assert selected == (a, b) and c not in selected


def test_select_sheets_empty_selection_states_its_basis_only_when_empty() -> None:
    book, _ = sheet_of("甲")
    selected, scope = select_sheets(book, file_version_id=FV, include=["乙"], empty_basis="无此表")
    assert selected == () and scope.empty_basis == "无此表" and scope.is_complete
    selected, scope = select_sheets(book, file_version_id=FV, include=["甲"], empty_basis="无此表")
    assert len(selected) == 1 and scope.empty_basis is None


# ── bind_fields ───────────────────────────────────────────────────────────────────────────────────


def test_bind_inline_colon_value_cites_the_label_cell() -> None:
    ws = fields_sheet()
    ws["A1"] = "零件号：P-100"
    facts, scope = bind_fields(ws, {"part": PART}, file_version_id=FV)
    part = read(facts["part"])
    assert part.raw == "P-100"
    assert part.source.locator == cell(ws, "A1") and part.label_source == part.source
    assert scope.is_complete and scope.total == 1


def test_bind_inline_prefix_must_be_a_whole_alias() -> None:
    ws = fields_sheet()
    ws["A1"] = "公司代码：C01"
    facts, scope = bind_fields(ws, {"company": FieldBindSpec(aliases=("公司",)), "code": FieldBindSpec(aliases=("公司代码",))}, file_version_id=FV)
    assert isinstance(facts["company"], MissingSlot)
    assert facts["company"].searched.is_complete
    assert read(facts["code"]).raw == "C01"
    assert scope.is_complete


def test_bind_trailing_colon_label_falls_through_to_the_cell_beside_it() -> None:
    ws = fields_sheet()
    ws["A1"] = "零件号："
    ws["B1"] = "P-7"
    part = read(bind_fields(ws, {"part": PART}, file_version_id=FV)[0]["part"])
    assert part.raw == "P-7" and part.source.locator == cell(ws, "B1") and part.label_source is not None and part.label_source.locator == cell(ws, "A1")


def test_bind_merged_label_reads_the_value_right_of_the_whole_range() -> None:
    ws = fields_sheet()
    ws["A2"] = "零件号"
    ws.merge_cells("A2:B2")
    ws["C2"] = "P-200"
    part = read(bind_fields(ws, {"part": PART}, file_version_id=FV)[0]["part"])
    assert part.raw == "P-200" and part.source.locator == cell(ws, "C2") and part.label_source is not None and part.label_source.locator == cell(ws, "A2")


def test_bind_value_in_a_merged_range_cites_its_top_left_cell() -> None:
    ws = fields_sheet()
    ws["A2"] = "零件号"
    ws["B2"] = "P-300"
    ws.merge_cells("B2:D2")
    part = read(bind_fields(ws, {"part": FieldBindSpec(aliases=("零件号",), directions=("right",))}, file_version_id=FV)[0]["part"])
    assert part.raw == "P-300" and part.source.locator == cell(ws, "B2")


def test_bind_below_direction() -> None:
    ws = fields_sheet()
    ws["A1"] = "零件号"
    ws["A2"] = "P-9"
    part = read(bind_fields(ws, {"part": FieldBindSpec(aliases=("零件号",), directions=("below",))}, file_version_id=FV)[0]["part"])
    assert part.raw == "P-9" and part.source.locator == cell(ws, "A2")


def test_bind_skips_blank_cells_up_to_max_offset() -> None:
    ws = fields_sheet()
    ws["A1"] = "零件号"
    ws["D1"] = "P-3"
    assert read(bind_fields(ws, {"part": PART}, file_version_id=FV)[0]["part"]).raw == "P-3"
    short = FieldBindSpec(aliases=("零件号",), max_offset=2)
    blank = read(bind_fields(ws, {"part": short}, file_version_id=FV)[0]["part"])
    assert blank.raw == "" and blank.source.locator == cell(ws, "B1")


def test_bind_never_steals_a_neighbouring_label() -> None:
    ws = fields_sheet()
    ws["A1"] = "零件号"
    ws["C1"] = "供应商"
    ws["D1"] = "S-1"
    facts, scope = bind_fields(ws, {"part": PART, "supplier": SUPPLIER}, file_version_id=FV)
    part = read(facts["part"])
    assert part.raw == "" and part.source.locator == cell(ws, "B1") and part.label_source is not None and part.label_source.locator == cell(ws, "A1")
    assert read(facts["supplier"]).raw == "S-1" and scope.is_complete


def test_bind_stop_labels_and_a_label_directly_beside_a_label() -> None:
    ws = fields_sheet()
    ws["A1"] = "零件号"
    ws["B1"] = "备注"
    ws["C1"] = "X"
    part = bind_fields(ws, {"part": FieldBindSpec(aliases=("零件号",), stop_labels=("备注",))}, file_version_id=FV)[0]["part"]
    assert isinstance(part, MissingSlot)
    assert [s.locator for s in part.searched.searched_sources] == [cell(ws, "A1"), cell(ws, "B1")]
    ws["B1"] = "供应商：S-1"
    facts, _ = bind_fields(ws, {"part": PART, "supplier": SUPPLIER}, file_version_id=FV)
    assert isinstance(facts["part"], MissingSlot) and read(facts["supplier"]).raw == "S-1"


@pytest.mark.parametrize("written", ["", "   ", "/", "／", "NA", "N/A", "0", 0, False, "待定", 0.0])
def test_bind_written_values_are_read_without_valuation(written: object) -> None:
    ws = fields_sheet()
    ws["A1"] = "零件号"
    ws["B1"] = written
    facts, scope = bind_fields(ws, {"part": PART}, file_version_id=FV)
    part = read(facts["part"])
    assert part.raw == written and type(part.raw) is type(written)
    assert part.source.locator == cell(ws, "B1") and part.label_source is not None and part.label_source.locator == cell(ws, "A1")
    assert part.source.excerpt == str(written)
    assert scope.is_complete


def test_bind_an_unwritten_cell_is_an_empty_read_not_a_gap() -> None:
    ws = fields_sheet()
    ws["A1"] = "零件号"
    part = read(bind_fields(ws, {"part": PART}, file_version_id=FV)[0]["part"])
    assert part.raw == "" and part.source.excerpt == "" and part.source.locator == cell(ws, "B1")


def test_bind_inline_empty_remainder_without_a_direction_is_an_empty_read() -> None:
    ws = fields_sheet()
    ws["A1"] = "零件号："
    part = read(bind_fields(ws, {"part": FieldBindSpec(aliases=("零件号",), directions=("inline",))}, file_version_id=FV)[0]["part"])
    assert part.raw == "" and part.source.locator == cell(ws, "A1")


def test_bind_excel_error_cell_is_unread_with_a_gap() -> None:
    ws = fields_sheet()
    ws["A1"] = "零件号"
    ws["B1"] = "#REF!"
    assert ws["B1"].data_type == "e"
    facts, scope = bind_fields(ws, {"part": PART}, file_version_id=FV)
    part = unread(facts["part"])
    assert part.source is not None and part.source.locator == cell(ws, "B1") and "#REF!" in part.reason
    assert not scope.is_complete and len(scope.unread) == 1 and scope.checked == 0
    assert scope.unread[0].sources == (part.source,) and scope.unread[0].merge_scope == "clause"


def test_bind_uncomputed_formula_is_unread_but_a_cached_value_is_read() -> None:
    ws = fields_sheet()
    ws["A1"] = "零件号"
    ws["B1"] = None
    facts, scope = bind_fields(ws, {"part": PART}, file_version_id=FV, uncomputed=lambda sheet, row, col: (row, col) == (1, 2))
    assert unread(facts["part"]).source is not None and not scope.is_complete
    facts, scope = bind_fields(ws, {"part": PART}, file_version_id=FV, uncomputed=lambda sheet, row, col: False)
    assert read(facts["part"]).raw == "" and scope.is_complete


def test_bind_unreadable_machine_transcription_is_unread() -> None:
    ws = fields_sheet()
    ws["A1"] = "零件号"
    ws["B1"] = f"P-{UNREADABLE}"
    ws["A3"] = f"供应商：S{UNREADABLE}"
    facts, scope = bind_fields(ws, {"part": PART, "supplier": SUPPLIER}, file_version_id=FV)
    assert isinstance(facts["part"], Unread) and isinstance(facts["supplier"], Unread)
    assert len(scope.unread) == 2 and scope.checked == 0


def test_bind_conflicting_duplicate_labels_are_unread_and_agreeing_ones_are_read() -> None:
    ws = fields_sheet()
    ws["A1"] = "零件号：P-1"
    ws["A5"] = "零件号：P-2"
    facts, scope = bind_fields(ws, {"part": PART}, file_version_id=FV)
    part = unread(facts["part"])
    assert "出现多处且取值不一致" in part.reason and part.source is not None and part.source.locator == cell(ws, "A1")
    assert len(scope.unread[0].sources) == 2
    ws["A5"] = "零件编号： p-1"
    facts, scope = bind_fields(ws, {"part": PART}, file_version_id=FV)
    assert read(facts["part"]).raw == "P-1" and scope.is_complete


def test_bind_duplicate_prefers_the_written_value_over_a_blank_one() -> None:
    ws = fields_sheet()
    ws["A1"] = "零件号"
    ws["A5"] = "零件号：P-1"
    assert read(bind_fields(ws, {"part": PART}, file_version_id=FV)[0]["part"]).raw == "P-1"


def test_bind_absent_label_in_a_fully_searched_sheet_is_missing() -> None:
    ws = fields_sheet()
    ws["A1"] = "供应商：S"
    facts, scope = bind_fields(ws, {"part": PART, "supplier": SUPPLIER}, file_version_id=FV)
    missing = facts["part"]
    assert isinstance(missing, MissingSlot) and missing.searched.is_complete
    assert missing.searched.searched_sources == (EvidenceSource(file_version_id=FV, kind="structure", locator=ExcelRange(sheet="封面", start="A1", end="A1")),)
    assert scope.is_complete and scope.total == 2


def test_bind_absent_label_beyond_the_scan_window_is_unread_not_missing() -> None:
    ws = fields_sheet()
    ws["A1"] = "供应商：S"
    ws["A70"] = "零件号：P-9"
    facts, scope = bind_fields(ws, {"part": PART, "supplier": SUPPLIER}, file_version_id=FV, max_rows=60)
    part = unread(facts["part"])
    assert "超出头部字段扫描范围" in part.reason and isinstance(part.source, EvidenceSource) and part.source.locator == ExcelRange(sheet="封面", start="A1", end="A60")
    assert read(facts["supplier"]).raw == "S"
    assert len(scope.unread) == 1 and scope.checked == 1 and scope.unread[0].point_id == "封面!part"
    fields, header = bind_fields(ws, {"part": PART}, file_version_id=FV, max_rows=60, search_area="header")
    missing = fields["part"]
    assert isinstance(missing, MissingSlot) and header.is_complete and missing.searched.searched_sources == header.searched_sources
    assert header.searched_sources == (part.source,)
    wide = fields_sheet()
    wide["AF1"] = "x"
    assert isinstance(bind_fields(wide, {"part": PART}, file_version_id=FV, max_cols=30)[0]["part"], Unread)


# ── scan_detail_rows ──────────────────────────────────────────────────────────────────────────────

PLAN_COLUMNS = {
    "no": ColumnBindSpec(aliases=("序号",), exact=True),
    "item": ColumnBindSpec(aliases=("项目",), exact=True),
    "tol": ColumnBindSpec(aliases=("公差",), exact=True, unit_header=True),
    "start": ColumnBindSpec(aliases=("计划开始",), exact=True),
    "end": ColumnBindSpec(aliases=("计划结束",), exact=True),
}


def plan_sheet() -> Worksheet:
    """Row 1 title; rows 2-3 a two-row header with merged parent / child and vertically merged labels."""
    book = Workbook()
    ws = book.active
    assert ws is not None
    ws.title = "试验计划"
    ws["A1"] = "试验计划表"
    ws.merge_cells("A1:E1")
    for label, col in (("序号", "A"), ("项目", "B"), ("公差 (mm)", "C")):
        ws[f"{col}2"] = label
        ws.merge_cells(f"{col}2:{col}3")
    ws["D2"] = "计划时间"
    ws.merge_cells("D2:E2")
    ws["D3"] = "计划开始"
    ws["E3"] = "计划结束"
    return ws


def test_scan_two_row_header_with_units_and_merged_labels() -> None:
    ws = plan_sheet()
    for row, values in enumerate([(1, "拉伸", 0.5, "2025-01-01", "2025-01-09"), (2, "弯曲", "/", None, "2025-02-01")], start=4):
        for col, value in zip("ABCDE", values):
            ws[f"{col}{row}"] = value
    rows, headers, scope = scan_detail_rows(ws, file_version_id=FV, columns=PLAN_COLUMNS, required_columns=("no", "item", "start", "end"), header_band=2)
    assert [row.row_index for row in rows] == [4, 5]
    assert headers["no"].locator == cell(ws, "A2") and headers["tol"].locator == cell(ws, "C2")
    assert headers["start"].locator == cell(ws, "D3") and headers["end"].locator == cell(ws, "E3")
    first = rows[0]
    assert first.units == {"tol": ("mm", headers["tol"])}
    tol = read(first.fields["tol"])
    assert tol.raw == 0.5 and tol.source.locator == cell(ws, "C4") and tol.label_source == headers["tol"]
    assert read(first.fields["start"]).raw == "2025-01-01"
    assert read(rows[1].fields["tol"]).raw == "/"
    assert read(rows[1].fields["start"]).raw == ""
    assert scope.total == 2 and scope.checked == 2 and scope.is_complete
    assert scope.searched_sources[0].locator == ExcelRange(sheet="试验计划", start="A2", end="E5")


def test_scan_unit_header_roles_only_split_declared_columns() -> None:
    ws = plan_sheet()
    ws["A4"], ws["B4"], ws["C4"] = 1, "拉伸", 1
    columns = {**PLAN_COLUMNS, "tol": ColumnBindSpec(aliases=("公差 (mm)",), exact=True)}
    rows, headers, _ = scan_detail_rows(ws, file_version_id=FV, columns=columns, required_columns=("tol",), header_band=2)
    assert rows[0].units == {} and "tol" in headers


def test_scan_missing_optional_column_is_a_missing_slot_with_the_header_scope() -> None:
    ws = plan_sheet()
    ws["A4"], ws["B4"] = 1, "拉伸"
    rows, _, _ = scan_detail_rows(ws, file_version_id=FV, columns={**PLAN_COLUMNS, "owner": ColumnBindSpec(aliases=("负责人",))}, required_columns=("no",), header_band=2)
    owner = rows[0].fields["owner"]
    assert isinstance(owner, MissingSlot) and owner.searched.is_complete


def test_scan_required_column_missing_or_duplicated_returns_a_header_gap() -> None:
    ws = plan_sheet()
    ws["A4"], ws["B4"] = 1, "拉伸"
    rows, headers, scope = scan_detail_rows(ws, file_version_id=FV, columns={**PLAN_COLUMNS, "owner": ColumnBindSpec(aliases=("负责人",))}, required_columns=("no", "owner"), header_band=2)
    assert rows == () and not scope.is_complete and scope.total == 0 and "owner" in scope.unread[0].reason and "no" in headers

    dup = Workbook().active
    assert dup is not None
    dup["A1"], dup["B1"], dup["C1"] = "序号", "项目", "项目"
    dup["A2"], dup["B2"], dup["C2"] = 1, "a", "b"
    rows, headers, scope = scan_detail_rows(dup, file_version_id=FV, columns=PLAN_COLUMNS, required_columns=("no", "item"))
    assert rows == () and "出现多处" in scope.unread[0].reason and "item" not in headers

    empty = Workbook().active
    assert empty is not None
    rows, _, scope = scan_detail_rows(empty, file_version_id=FV, columns=PLAN_COLUMNS, required_columns=("no",))
    assert rows == () and not scope.is_complete


def test_an_ambiguous_heading_cannot_mask_a_separate_missing_column() -> None:
    ws = Workbook().active
    assert ws is not None
    ws.append(["序号", "序号", "项目"])
    _, _, scope = scan_detail_rows(ws, file_version_id=FV, columns=PLAN_COLUMNS, required_columns=("no", "item", "tol"))
    (gap,) = scope.unread
    assert isinstance(gap, MissingTableHeader) and gap.missing == ("tol",)


def test_required_material_columns_cannot_share_one_heading_or_hide_a_later_table() -> None:
    ws = Workbook().active
    assert ws is not None
    columns = {
        "type": ColumnBindSpec(("材料类型", "材料分类")),
        "grade": ColumnBindSpec(("材料牌号",)),
        "optional": ColumnBindSpec(("材料分类",)),
    }
    ws.append(["材料类型/材料牌号"])
    ws.append(["铜"])
    rows, headers, scope = scan_detail_rows(ws, file_version_id=FV, columns=columns, required_columns=("type", "grade"), header_only=True)
    assert not rows and len(scope.unread) == 1 and isinstance(scope.unread[0], MissingTableHeader)
    assert not {"type", "grade"} <= headers.keys()

    ws.append(["材料分类", "材料牌号"])
    ws.append(["铜", "T2"])
    rows, headers, scope = scan_detail_rows(ws, file_version_id=FV, columns=columns, required_columns=("type", "grade"))
    assert scope.is_complete and len(rows) == 1
    assert headers["type"].locator == headers["optional"].locator == cell(ws, "A3")
    assert read(rows[0].fields["grade"]).source.locator == cell(ws, "B4")


def test_scan_a_header_merged_across_columns_is_one_column() -> None:
    ws = Workbook().active
    assert ws is not None
    ws["A1"] = "序号"
    ws["B1"] = "项目"
    ws.merge_cells("B1:C1")
    ws["A2"], ws["B2"], ws["C2"] = 1, "拉伸", "备"
    rows, headers, scope = scan_detail_rows(ws, file_version_id=FV, columns=PLAN_COLUMNS, required_columns=("no", "item"))
    assert headers["item"].locator == cell(ws, "B1") and read(rows[0].fields["item"]).raw == "拉伸" and scope.is_complete


def test_scan_vertical_merge_inherits_only_for_declared_roles_and_cites_the_top_left_cell() -> None:
    ws = Workbook().active
    assert ws is not None
    ws["A1"], ws["B1"] = "组", "项目"
    ws["A2"] = "环境"
    ws.merge_cells("A2:A4")
    for index, value in zip((2, 3, 4), "xyz"):
        ws[f"B{index}"] = value
    columns = {"group": ColumnBindSpec(aliases=("组",), exact=True), "item": ColumnBindSpec(aliases=("项目",), exact=True)}
    rows, _, _ = scan_detail_rows(ws, file_version_id=FV, columns=columns, required_columns=("item",), inherit_merged=("group",))
    for row in rows:
        group = read(row.fields["group"])
        assert group.raw == "环境" and group.source.locator == cell(ws, "A2")
    plain, _, _ = scan_detail_rows(ws, file_version_id=FV, columns=columns, required_columns=("item",))
    assert [read(row.fields["group"]).raw for row in plain] == ["环境", "", ""]
    assert read(plain[2].fields["group"]).source.locator == cell(ws, "A4")


def test_scan_dvpr_sections_blank_template_rows_and_footer() -> None:
    ws = Workbook().active
    assert ws is not None
    ws["A1"], ws["B1"], ws["C1"] = "序号", "试验项目", "要求"
    ws["A2"] = "一、环境试验"
    ws.merge_cells("A2:C2")
    ws["A3"], ws["B3"], ws["C3"] = 1, "高温", "/"
    ws["A4"] = "二、耐久试验"
    ws.merge_cells("A4:C4")
    ws["A5"], ws["B5"], ws["C5"] = 2, "振动", "合格"
    for row in (6, 7):  # a pre-formatted template row holds empty strings
        ws[f"A{row}"], ws[f"B{row}"], ws[f"C{row}"] = "", "", ""
    ws["A8"] = "编制：张三"
    ws["A9"], ws["B9"] = 3, "不应读到"
    columns = {"no": ColumnBindSpec(aliases=("序号",), exact=True), "item": ColumnBindSpec(aliases=("试验项目",)), "req": ColumnBindSpec(aliases=("要求",))}

    rows, _, scope = scan_detail_rows(
        ws, file_version_id=FV, columns=columns, required_columns=("no", "item"), row_filter=RowFilter(("no",), "numbered"), anchor_columns=("no", "item"), stop_tokens=("编制", "批准", "合计")
    )
    assert [row.row_index for row in rows] == [3, 5]
    assert read(rows[0].fields["req"]).raw == "/"
    assert scope.total == 2 and scope.checked == 2 and scope.is_complete


def test_scan_stop_token_matches_the_first_written_cell_and_anchor_columns() -> None:
    ws = Workbook().active
    assert ws is not None
    ws["A1"], ws["B1"] = "序号", "项目"
    ws["A2"], ws["B2"] = 1, "a"
    ws["C3"] = "批准"
    ws["A4"], ws["B4"] = 2, "b"
    ws["A5"], ws["B5"] = 3, "合计"
    columns = {"no": ColumnBindSpec(aliases=("序号",), exact=True), "item": ColumnBindSpec(aliases=("项目",), exact=True)}
    rows, _, _ = scan_detail_rows(ws, file_version_id=FV, columns=columns, required_columns=("no",), stop_tokens=("批准",))
    assert [row.row_index for row in rows] == [2]
    ws["C3"] = None
    rows, _, _ = scan_detail_rows(ws, file_version_id=FV, columns=columns, required_columns=("no",), anchor_columns=("item",), stop_tokens=("合计",))
    assert [row.row_index for row in rows] == [2, 4]


def test_scan_blank_physical_rows_are_skipped_but_merged_rows_are_not() -> None:
    ws = Workbook().active
    assert ws is not None
    ws["A1"], ws["B1"] = "序号", "项目"
    ws["A2"], ws["B2"] = 1, "a"
    ws["A4"], ws["B4"] = " ", None
    ws["A5"], ws["B5"] = 0, False
    columns = {"no": ColumnBindSpec(aliases=("序号",), exact=True), "item": ColumnBindSpec(aliases=("项目",), exact=True)}
    rows, _, _ = scan_detail_rows(ws, file_version_id=FV, columns=columns, required_columns=("no",))
    assert [row.row_index for row in rows] == [2, 5]
    assert read(rows[1].fields["no"]).raw == 0 and read(rows[1].fields["item"]).raw is False


def test_identical_fields_do_not_make_a_merged_heading() -> None:
    ws = Workbook().active
    assert ws is not None
    ws.append(["序号", "项目"])
    ws.append(["备注"])
    ws.merge_cells("A2:B2")
    ws.append(["相同", "相同"])
    rows, _, scope = scan_detail_rows(ws, file_version_id=FV, columns=PLAN_COLUMNS, required_columns=("no", "item"), skip_merged_heading=True)
    assert [row.row_index for row in rows] == [3] and scope.total == 1


def test_scan_error_uncomputed_and_unreadable_cells_are_unread_and_gap_the_row() -> None:
    ws = Workbook().active
    assert ws is not None
    ws["A1"], ws["B1"] = "序号", "数量"
    ws["A2"], ws["B2"] = 1, "=1/0"
    ws["B2"] = "#DIV/0!"
    ws["A3"], ws["B3"] = 2, None
    ws["A4"], ws["B4"] = 3, f"1{UNREADABLE}"
    ws["A5"], ws["B5"] = 4, 5
    columns = {"no": ColumnBindSpec(aliases=("序号",), exact=True), "qty": ColumnBindSpec(aliases=("数量",), exact=True)}
    rows, _, scope = scan_detail_rows(ws, file_version_id=FV, columns=columns, required_columns=("no",), uncomputed=lambda sheet, row, col: (row, col) == (3, 2))
    assert [row.row_index for row in rows] == [2, 3, 4, 5]
    assert all(isinstance(rows[index].fields["qty"], Unread) for index in range(3)) and read(rows[3].fields["qty"]).raw == 5
    assert scope.total == 4 and scope.checked == 1 and len(scope.unread) == 3 and not scope.is_complete
    assert scope.unread[0].point_id == f"{ws.title}!R2"
    assert scope.unread[0].sources == (unread(rows[0].fields["qty"]).source,)


def test_scan_truncation_at_max_rows_is_a_gap() -> None:
    ws = Workbook().active
    assert ws is not None
    ws["A1"] = "序号"
    for row in range(2, 8):
        ws[f"A{row}"] = row
    rows, _, scope = scan_detail_rows(ws, file_version_id=FV, columns={"no": ColumnBindSpec(aliases=("序号",), exact=True)}, required_columns=("no",), max_rows=4)
    assert [row.row_index for row in rows] == [2, 3, 4]
    assert not scope.is_complete and scope.checked == scope.total == 3 and "超出明细行扫描上限" in scope.unread[0].reason


def test_scan_empty_basis_only_for_a_clean_empty_table() -> None:
    ws = Workbook().active
    assert ws is not None
    ws["A1"] = "序号"
    columns = {"no": ColumnBindSpec(aliases=("序号",), exact=True)}
    rows, _, scope = scan_detail_rows(ws, file_version_id=FV, columns=columns, required_columns=("no",), empty_basis="表内无明细行")
    assert rows == () and scope.empty_basis == "表内无明细行" and scope.is_complete
    ws["A2"] = 1
    _, _, scope = scan_detail_rows(ws, file_version_id=FV, columns=columns, required_columns=("no",), empty_basis="表内无明细行")
    assert scope.empty_basis is None


def test_scan_horizontally_merged_row_reads_as_its_text_in_every_column() -> None:
    ws = Workbook().active
    assert ws is not None
    ws["A1"], ws["B1"] = "序号", "项目"
    ws["A2"] = "说明"
    ws.merge_cells("A2:B2")
    rows, _, _ = scan_detail_rows(
        ws, file_version_id=FV, columns={"no": ColumnBindSpec(aliases=("序号",), exact=True), "item": ColumnBindSpec(aliases=("项目",), exact=True)}, required_columns=("no",)
    )
    assert read(rows[0].fields["item"]).raw == "说明" and read(rows[0].fields["item"]).source.locator == cell(ws, "A2")


# ── observe_checkbox ──────────────────────────────────────────────────────────────────────────────

STAGES = ("量产", "试生产", "样件")


def src(address: str) -> EvidenceSource:
    return EvidenceSource(file_version_id=FV, kind="structure", locator=ExcelCell(sheet="S", cell=address), excerpt=address)


def states(facts: dict[str, Any]) -> dict[str, object]:
    return {option: (fact.raw if isinstance(fact, Read) else type(fact).__name__) for option, fact in facts.items()}


def test_checkbox_multi_option_single_cell() -> None:
    facts, scope = observe_checkbox(STAGES, file_version_id=FV, cell_texts=[("☑ 量产   □ 试生产   □ 样件", src("B5"))])
    assert states(facts) == {"量产": True, "试生产": False, "样件": False}
    assert read(facts["量产"]).source == src("B5") and read(facts["量产"]).label_source == src("B5")
    assert scope.is_complete and scope.total == 3 and scope.checked == 3


@pytest.mark.parametrize(
    "text",
    ["量产☑  试生产□  样件□", "量产 ☑   试生产 □   样件 □", "量产(√) 试生产( ) 样件（ ）", "量产[x] 试生产[ ] 样件[ ]", "(√)量产 ( )试生产 [ ]样件", "✔ 量产 ☐ 试生产 ▢ 样件"],
)
def test_checkbox_glyph_directions_and_bracket_forms(text: str) -> None:
    facts, _ = observe_checkbox(STAGES, file_version_id=FV, cell_texts=[(text, src("A1"))])
    assert states(facts) == {"量产": True, "试生产": False, "样件": False}


def test_checkbox_checked_glyph_set() -> None:
    for glyph in "☑✓✔√■●▣":
        assert states(observe_checkbox(["量产"], file_version_id=FV, cell_texts=[(f"{glyph}量产", src("A1"))])[0]) == {"量产": True}
    for glyph in "□☐▢○":
        assert states(observe_checkbox(["量产"], file_version_id=FV, cell_texts=[(f"{glyph}量产", src("A1"))])[0]) == {"量产": False}
    for text in ("（√）量产", "（✓）量产", "(✓)量产", "[X]量产"):
        assert states(observe_checkbox(["量产"], file_version_id=FV, cell_texts=[(text, src("A1"))])[0]) == {"量产": True}


def test_checkbox_adjacent_cells_glyph_first_and_label_first() -> None:
    facts, scope = observe_checkbox(STAGES, file_version_id=FV, cell_texts=[("☑", src("A5")), ("量产", src("B5")), ("□", src("C5")), ("试生产", src("D5")), ("□", src("E5")), ("样件", src("F5"))])
    assert states(facts) == {"量产": True, "试生产": False, "样件": False} and scope.is_complete
    mark = read(facts["量产"])
    assert mark.source == src("A5") and mark.label_source == src("B5")
    facts, _ = observe_checkbox(STAGES, file_version_id=FV, cell_texts=[("量产", src("A5")), ("□", src("B5")), ("试生产", src("C5")), ("☑", src("D5")), ("样件", src("E5")), ("□", src("F5"))])
    assert states(facts) == {"量产": False, "试生产": True, "样件": False}
    assert read(facts["试生产"]).source == src("D5") and read(facts["试生产"]).label_source == src("C5")


def test_checkbox_bare_label_is_unread_never_false() -> None:
    facts, scope = observe_checkbox(["量产", "试生产"], file_version_id=FV, cell_texts=[("量产", src("A1")), ("☑ 试生产", src("B1"))])
    assert isinstance(facts["量产"], Unread) and read(facts["试生产"]).raw is True
    bare = unread(facts["量产"])
    assert "仅见文字标签" in bare.reason and bare.source == src("A1")
    assert len(scope.unread) == 1 and scope.checked == 1 and scope.total == 2 and not scope.is_complete


def test_checkbox_conflicting_states_are_unread() -> None:
    facts, scope = observe_checkbox(["量产"], file_version_id=FV, cell_texts=[("☑ 量产", src("A1")), ("□ 量产", src("B1"))])
    assert "复选框符号状态冲突" in unread(facts["量产"]).reason and len(scope.unread) == 1
    facts, _ = observe_checkbox(["量产"], file_version_id=FV, cell_texts=[("☑ 量产", src("A1")), ("量产 ☑", src("B1"))])
    assert read(facts["量产"]).raw is True


def test_checkbox_option_never_seen_is_missing_and_unreadable_text_is_unread() -> None:
    facts, scope = observe_checkbox(["量产", "样件"], file_version_id=FV, cell_texts=[("☑ 量产", src("A1"))])
    missing = facts["样件"]
    assert isinstance(missing, MissingSlot) and missing.searched.is_complete and missing.searched.searched_sources == (src("A1"),)
    assert scope.is_complete
    facts, scope = observe_checkbox(["量产", "样件"], file_version_id=FV, cell_texts=[("☑ 量产", src("A1")), (f"样{UNREADABLE}", src("B1"))])
    assert isinstance(facts["样件"], Unread) and not scope.is_complete
    facts, _ = observe_checkbox(["量产"], file_version_id=FV)
    assert isinstance(facts["量产"], MissingSlot)


def reading(values: dict[str, Any], unreadable: frozenset[str] = frozenset(), observations: tuple[VisualObservation, ...] = (), reason: str | None = None) -> VisualReading:
    visual = EvidenceSource(file_version_id=FV, kind="visual", locator=ExcelCell(sheet="S", cell="Z9"), excerpt="图")
    return VisualReading(values, unreadable, (visual, *(item.source for item in observations)), reason, observations)


def test_checkbox_visual_fallback_present_absent_and_unreadable() -> None:
    witness = EvidenceSource(file_version_id=FV, kind="visual", locator=ExcelCell(sheet="S", cell="Y1"), excerpt="勾")
    visual = reading(
        {"is_mass": True, "is_trial": False, "is_sample": None},
        frozenset({"is_sample"}),
        (VisualObservation("is_mass", "complete", True, witness),),
    )
    mapping = {"量产": "is_mass", "试生产": "is_trial", "样件": "is_sample"}
    facts, scope = observe_checkbox(STAGES, file_version_id=FV, cell_texts=[("量产", src("A1"))], visual_reading=visual, visual_field_map=mapping)
    assert read(facts["量产"]).raw is True and read(facts["量产"]).source == witness and read(facts["量产"]).label_source == src("A1")
    assert unread(facts["试生产"]).source is None
    assert "看不清" in unread(facts["样件"]).reason
    assert len(scope.unread) == 2 and scope.checked == 1


@pytest.mark.parametrize("value", [True, False])
def test_checkbox_requires_matching_visual_observation(value):
    witness = EvidenceSource(file_version_id=FV, kind="visual", locator=ExcelCell(sheet="S", cell="Y1"), excerpt="勾选区")

    def observed(field, coverage, state):
        visual = reading({"mark": value}, observations=(VisualObservation(field, coverage, state, witness),))
        facts, _ = observe_checkbox(["量产"], file_version_id=FV, visual_reading=visual, visual_field_map={"量产": "mark"})
        return facts["量产"]

    assert read(observed("mark", "complete", value)).raw is value
    assert isinstance(observed("other", "complete", value), Unread)
    assert isinstance(observed("mark", "partial", value), Unread)
    assert isinstance(observed("mark", "complete", not value), Unread)


def test_checkbox_visual_unknown_and_unavailable_are_unread() -> None:
    facts, _ = observe_checkbox(["量产"], file_version_id=FV, visual_reading=reading({"is_mass": None}), visual_field_map={"量产": "is_mass"})
    assert isinstance(facts["量产"], Unread)
    facts, _ = observe_checkbox(["量产"], file_version_id=FV, visual_reading=reading({"is_mass": None}, reason="原件无法渲染"), visual_field_map={"量产": "is_mass"})
    assert "原件无法渲染" in unread(facts["量产"]).reason


def test_checkbox_native_glyph_wins_over_the_image() -> None:
    facts, _ = observe_checkbox(["量产"], file_version_id=FV, cell_texts=[("□ 量产", src("A1"))], visual_reading=reading({"is_mass": True}), visual_field_map={"量产": "is_mass"})
    assert read(facts["量产"]).raw is False


def test_checkbox_unmapped_option_with_an_image_but_no_field_stays_unread_when_bare() -> None:
    facts, _ = observe_checkbox(["量产"], file_version_id=FV, cell_texts=[("量产", src("A1"))], visual_reading=reading({}), visual_field_map={})
    assert isinstance(facts["量产"], Unread)


def test_checkbox_intervening_cell_flushes_pending_lone_tokens() -> None:
    facts, scope = observe_checkbox(
        ["量产", "试生产"],
        file_version_id=FV,
        cell_texts=[("量产", src("A1")), ("☑ 试生产", src("B1")), ("□", src("C1"))],
    )
    assert isinstance(facts["量产"], Unread)
    assert read(facts["试生产"]).raw is True
    assert not scope.is_complete and len(scope.unread) == 1


def test_checkbox_single_cell_mixed_bare_and_marked_options_respects_proximity_or_ambiguity() -> None:
    facts, scope = observe_checkbox(
        STAGES,
        file_version_id=FV,
        cell_texts=[("量产    ☑ 试生产    □ 样件", src("A1"))],
    )
    assert isinstance(facts["量产"], Unread)
    assert read(facts["试生产"]).raw is True
    assert read(facts["样件"]).raw is False
    assert len(scope.unread) == 1

    ambiguous, amb_scope = observe_checkbox(
        ["量产", "试生产"],
        file_version_id=FV,
        cell_texts=[("量产 ☑ 试生产", src("A1"))],
    )
    assert isinstance(ambiguous["量产"], Unread)
    assert isinstance(ambiguous["试生产"], Unread)
    assert len(amb_scope.unread) == 2


@pytest.mark.parametrize("value", [None, "#DIV/0!"])
def test_unknown_header_cannot_prove_absence(value):
    sheet = Workbook().active
    sheet.append(["车型", "X", value, "P-1"])
    facts, scope = bind_fields(sheet, {"part": PART}, file_version_id=FV, uncomputed=lambda ws, r, c: c == 3)
    assert isinstance(facts["part"], Unread)
    assert facts["part"].source.locator == cell(sheet, "C1")
    assert scope.checked == 0 and scope.unread


def test_later_optional_header_cannot_hide_an_earlier_required_row() -> None:
    book = Workbook()
    ws = book.active
    assert ws is not None
    ws.append(["序号", "项目"])
    ws.append([1, "拉伸"])
    ws.append(["序号", "项目", "公差"])
    ws.append([2, "弯曲", 1])
    rows, headers, _ = scan_detail_rows(ws, file_version_id=FV, columns=PLAN_COLUMNS, required_columns=("no", "item"))
    assert headers["no"].locator == cell(ws, "A1")
    assert {2, 4} <= {row.row_index for row in rows}


def test_a_filter_cannot_infer_non_applicability_from_an_unread_key() -> None:
    book = Workbook()
    ws = book.active
    assert ws is not None
    ws.append(["序号", "项目"])
    ws.append(["#DIV/0!", "拉伸"])
    ws.append([None, "#DIV/0!"])
    rows, _, scope = scan_detail_rows(ws, file_version_id=FV, columns=PLAN_COLUMNS, required_columns=("no", "item"), row_filter=RowFilter(("no",), NonEmptyExpect()))
    assert [row.row_index for row in rows] == [2]
    assert not scope.is_complete
