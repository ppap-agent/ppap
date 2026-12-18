"""Stacking table pages: a later page is stitched onto the first only when its written cells fit the first page's columns,
and its first row is dropped only when it repeats the first page's heading."""

import pymupdf
import pytest
from documents.extractors.pdf import PDFExtractor
from documents.pdf import (
    DEFAULT_SPEC,
    PPAP_2_2_DPVR_SPEC,
    PPAP_3_SUB_SUPPLIER_LIST_SPEC,
    PPAP_4_CHECKING_FIXTURE_APPROVAL_REPORT_SPEC,
    GroupingMode,
    GroupingSpec,
    TitleSectionRule,
    convert_pdf_to_excel,
    extract_pdf_tables,
)
from documents.pdf._grouping import group_pages
from documents.pdf._stitch import stitch_pages_with_outcome
from documents.pdf.observations import converted_cell_sources
from documents.pdf.result import PageExtraction
from documents.pdf.spec import StitchSpec
from documents.table.models import CellRegion, TableGrid
from openpyxl import load_workbook


def page(index: int, rows: list[list[str]]) -> PageExtraction:
    """One page's table, its columns 100 points wide from the same left edge."""
    cells = [CellRegion(r, r, c, c, text) for r, row in enumerate(rows) for c, text in enumerate(row)]
    grid = TableGrid(rows=[20.0 * r for r in range(len(rows) + 1)], cols=[100.0 * c for c in range(len(rows[0]) + 1)], cells=cells)
    return PageExtraction(index, True, grid, [], [], 0, len(cells))


def contents(outcome) -> dict[tuple[int, int], str]:
    return {(cell.row_start, cell.col_start): cell.content for cell in outcome.table_grid.cells}


def test_a_continued_page_with_the_same_columns_is_stitched_without_its_repeated_heading():
    first = page(0, [["序号", "量具名称", "检验项目"], ["1", "卡尺", "长度"]])
    second = page(1, [["序号", "量具名称", "检验项目"], ["2", "塞规", "孔径"]])
    outcome = stitch_pages_with_outcome([first, second], StitchSpec())
    assert (outcome.consumed_page_count, outcome.stop_reason, outcome.dropped_headings) == (2, None, (1,))
    assert contents(outcome)[(2, 1)] == "塞规"


@pytest.mark.parametrize(
    ("first", "second", "dropped"),
    [
        # The next page carries on with data: its first row is a process step, not a heading.
        ([["工序号", "工序名称", "设备"], ["RSC010", "预装", "工作台"]], [["RSC030", "面套结合", "工作台"], ["RSC040", "检验", "目视"]], False),
        # A blank first row is dropped.
        ([["工序号", "工序名称", "设备"], ["RSC010", "预装", "工作台"]], [["", "", ""], ["RSC030", "面套结合", "工作台"]], True),
        # A title then the column heading on the first page; later pages repeat only the column heading.
        ([["PFMEA", "", ""], ["工序号", "工序名称", "设备"], ["10", "下料", "锯床"]], [["工序号", "工序名称", "设备"], ["20", "车削", "车床"]], True),
        # A page counter in the title: the same heading but for its digits.
        ([["1/4 Control Plan", "", ""], ["10", "下料", "锯床"]], [["2/4 Control Plan", "", ""], ["20", "车削", "车床"]], True),
        # Equal but for digits to a data row further down the first page: still data.
        ([["工序号", "工序名称", "设备"], ["RSC010-2", "预装", "工作台"]], [["RSC010-3", "预装", "工作台"], ["RSC030", "面套结合", "工作台"]], False),
    ],
)
def test_a_later_page_loses_its_first_row_only_when_it_repeats_the_heading(first, second, dropped):
    outcome = stitch_pages_with_outcome([page(0, first), page(1, second)], StitchSpec())
    assert outcome.consumed_page_count == 2
    assert outcome.dropped_headings == ((1,) if dropped else ())
    assert len(outcome.table_grid.rows) - 1 == len(first) + len(second) - dropped
    if not dropped:
        assert second[0][1] in contents(outcome).values()


def test_a_wider_table_on_the_next_page_starts_its_own_table_instead_of_losing_its_columns():
    """A gauge list (3 columns) followed by an MSA plan (5): the plan's last columns lie beyond the list's right edge."""
    listing = page(0, [["序号", "量具名称", "检验项目"], ["1", "卡尺", "长度"]])
    plan = page(1, [["序号", "量具名称", "编号", "量具类型", "评价方法"], ["1", "卡尺", "G-1", "计量型", "GR&R"]])
    outcome = stitch_pages_with_outcome([listing, plan], StitchSpec())
    assert (outcome.consumed_page_count, outcome.stop_reason) == (1, "column_overflow")
    assert "GR&R" not in contents(outcome).values()


def test_empty_cells_beyond_the_right_edge_do_not_split_the_table():
    first = page(0, [["序号", "量具名称", "检验项目"], ["1", "卡尺", "长度"]])
    second = page(1, [["序号", "量具名称", "检验项目", "", ""], ["2", "塞规", "孔径", "", ""]])
    outcome = stitch_pages_with_outcome([first, second], StitchSpec())
    assert (outcome.consumed_page_count, outcome.stop_reason) == (2, None)  # nothing written there is lost


# Two ruled pages with the same columns: x = 50/150/250/350, rows 40 points high from y = 50.
_XS = (50, 150, 250, 350)


def _ruled_pages(*pages: list[list[str]]) -> bytes:
    document = pymupdf.open()
    for rows in pages:
        sheet = document.new_page(width=400, height=400)
        ys = [50 + 40 * index for index in range(len(rows) + 1)]
        for x in _XS:
            sheet.draw_line((x, ys[0]), (x, ys[-1]))
        for y in ys:
            sheet.draw_line((_XS[0], y), (_XS[-1], y))
        for r, row in enumerate(rows):
            for c, text in enumerate(row):
                sheet.insert_text((_XS[c] + 5, ys[r] + 15), text)
    data = document.tobytes()
    document.close()
    return data


_HEADING, _CUT, _TURN, _DRILL = ["Op", "Name", "Machine"], ["10", "Cut", "Saw"], ["20", "Turn", "Lathe"], ["30", "Drill", "Press"]


def test_fixture_report_and_guide_keep_their_own_pages_across_title_spacing():
    headings = ("项目检具清单", "", "检具认 可\u3000报告", "检 具 认 可 报 告", "检 具认可报 告\nGD&T图号处填写图", "检具认可报告\nGD&T图号处填写图", "检具认可报告")
    source = _ruled_pages([_HEADING, _CUT], [_HEADING, _TURN], *([_HEADING, _CUT] for _ in headings[2:]))
    with pymupdf.open(stream=source, filetype="pdf") as pdf:
        for sheet, heading in zip(pdf, headings, strict=True):
            sheet.insert_text((50, 20), heading, fontname="china-s")
        result = extract_pdf_tables(pdf.tobytes(), spec=PPAP_4_CHECKING_FIXTURE_APPROVAL_REPORT_SPEC)
    assert [(group.group_label, group.pages) for group in result.groups] == [
        ("检具清单", (0, 1)),
        ("检具认可报告", (2, 3)),
        ("填写指南-检具认可报告", (4, 5)),
        ("检具认可报告", (6,)),
    ]
    assert contents(result.groups[0])[2, 1] == "Turn"
    assert converted_cell_sources(result)[0, 3, 2][0] == 2


def test_supplier_list_restarts_only_with_both_identifying_fields():
    title = "材料产品及分供方清单"
    with pymupdf.open() as pdf:
        for text in (title, title + "\n表单编号", title + "\n零件 / 分部件零件号", title + "\n表单编号\n零件 / 分部件零件号"):
            pdf.new_page().insert_text((30, 30), text, fontname="china-s")
        groups = group_pages(pdf.tobytes(), page_count=len(pdf), grouping=PPAP_3_SUB_SUPPLIER_LIST_SPEC.grouping, pdf_extractor=PDFExtractor())
    assert [(group.label, group.pages) for group in groups] == [("主清单", (0, 1, 2)), ("主清单", (3,))]


def test_fixture_sections_distinguish_continuations_references_and_new_forms():
    report = "检具认可报告\n零件号 检具号\n所附文件 检具清单\n结论"
    pages = (
        "检具认可报告\nGD&T图号处填写图",
        "须附检具清单，另参照W04项目检具清单和检具认可报告。",
        "W04检具清单\n序号 零件号 检具号 检具名称",
        report,
        "检具认 可报告\n所附文件\n结论",
        report,
        report,
    )
    with pymupdf.open() as pdf:
        for text in pages:
            pdf.new_page().insert_text((30, 30), text, fontname="china-s")
        groups = group_pages(pdf.tobytes(), page_count=len(pdf), grouping=PPAP_4_CHECKING_FIXTURE_APPROVAL_REPORT_SPEC.grouping, pdf_extractor=PDFExtractor())
    assert [(group.label, group.pages, group.matched_pages) for group in groups] == [
        ("填写指南-检具认可报告", (0, 1), (0,)),
        ("检具清单", (2,), (2,)),
        ("检具认可报告", (3, 4), (3, 4)),
        ("检具认可报告", (5,), (5,)),
        ("检具认可报告", (6,), (6,)),
    ]


def test_fixture_list_starts_another_form_only_when_the_printed_project_changes():
    titles = (
        "W01项目检 具 清单（填写指南）",
        "W01项目检具清单",
        "Ｗ０１项　目检具清单\n第2页",
        "项目检具清单",
        "第4页",
        "XY09项目检 具清单",
        "填写指南-检具认 可报告",
        "检具认可报告",
    )
    source = _ruled_pages(*([_HEADING, [str(i + 1), "Cut", "Saw"]] for i in range(len(titles))))
    with pymupdf.open(stream=source, filetype="pdf") as pdf:
        for sheet, heading in zip(pdf, titles, strict=True):
            sheet.insert_text((50, 20), heading, fontname="china-s")
        result = extract_pdf_tables(pdf.tobytes(), spec=PPAP_4_CHECKING_FIXTURE_APPROVAL_REPORT_SPEC)
    assert [(group.group_label, group.pages) for group in result.groups] == [
        ("填写指南-检具清单", (0,)),
        ("检具清单", (1, 2, 3, 4)),
        ("检具清单", (5,)),
        ("填写指南-检具认可报告", (6,)),
        ("检具认可报告", (7,)),
    ]
    assert 5 not in result.page_sections  # A page number carries no form identity.
    sources = converted_cell_sources(result)
    assert [sources[1, row, 1][0] for row in range(2, 6)] == [2, 3, 4, 5]
    assert sources[2, 2, 1][0] == 6


def test_report_title_spacing_does_not_join_distinct_fields():
    with pymupdf.open(stream=_ruled_pages([["", "", ""], _CUT]), filetype="pdf") as pdf:
        sheet = pdf[0]
        for x, value in zip(_XS, ("试验", "报告", "编号")):
            sheet.insert_text((x + 5, 65), value, fontname="china-s")
        for text in ("试验\n报告 编号", "试验：报告 编号", "试验  报告 编号", "TE ST REPORT 编号", "试 验报\u3000告 编号"):
            pdf.new_page().insert_text((30, 30), text, fontname="china-s")
        groups = group_pages(pdf.tobytes(), page_count=len(pdf), grouping=PPAP_2_2_DPVR_SPEC.grouping, pdf_extractor=PDFExtractor())
    assert [(group.label, group.pages) for group in groups] == [("Unknown", (0, 1, 2, 3, 4)), ("DPVR报告", (5,))]


def test_title_spacing_preserves_model_codes_and_explicit_separators():
    rules = (TitleSectionRule("清单", any_of=("W04项目清单",)), TitleSectionRule("履历", any_of=("变更履历 版本号",)))
    with pymupdf.open() as pdf:
        for text in ("W 04项目清单", "W0 4项目清单", "W04项 目清单", "变更履历\n版本号"):
            pdf.new_page().insert_text((30, 30), text, fontname="china-s")
        groups = group_pages(pdf.tobytes(), page_count=len(pdf), grouping=GroupingSpec(GroupingMode.TITLE_SECTIONS, section_rules=rules), pdf_extractor=PDFExtractor())
    assert [(group.label, group.matched_pages) for group in groups] == [("Unknown", ()), ("清单", (2,)), ("履历", (3,))]


@pytest.mark.parametrize(
    ("second", "sheet_rows", "row_three_top"),
    [
        # Page 2 carries on with data: sheet row 3 is page 2's first row.
        ([_TURN, _DRILL], [_HEADING, _CUT, _TURN, _DRILL], 50),
        # Page 2 repeats the heading: it is dropped and sheet row 3 is page 2's second row.
        ([_HEADING, _TURN], [_HEADING, _CUT, _TURN], 90),
    ],
)
def test_the_workbook_and_its_cell_sources_follow_which_first_rows_were_dropped(tmp_path, second, sheet_rows, row_three_top):
    """Every converted cell traces back to the page row it was read from."""
    target = tmp_path / "converted.xlsx"
    result = convert_pdf_to_excel(_ruled_pages([_HEADING, _CUT], second), str(target), spec=DEFAULT_SPEC)
    sheet = load_workbook(target).worksheets[0]
    assert [[sheet.cell(r, c).value for c in range(1, 4)] for r in range(1, sheet.max_row + 1)] == sheet_rows
    assert converted_cell_sources(result.extraction)[(0, 3, 2)] == (2, [150.0, float(row_three_top), 250.0, float(row_three_top + 40)])


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_rotated_converter_cell_is_read_in_original_coordinates(tmp_path, rotation):
    source = tmp_path / "source.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=380, height=610)
        for x in (100, 160, 220):
            page.draw_line((x, 140), (x, 240))
        for y in (140, 190, 240):
            page.draw_line((100, y), (220, y))
        for text, at in (("OP10", (107, 165)), ("1.50", (167, 165)), ("OP20", (107, 215)), ("1.20", (167, 215))):
            page.insert_text(at, text)
        page.set_rotation(rotation)
        pdf.save(source)

    converted = tmp_path / "converted.xlsx"
    result = convert_pdf_to_excel(source, str(converted), spec=DEFAULT_SPEC)
    sources = converted_cell_sources(result.extraction)
    book = load_workbook(converted)
    seen = set()
    with pymupdf.open(source) as pdf:
        for index, sheet in enumerate(book):
            for row in sheet.iter_rows():
                for cell in row:
                    if cell.value is None:
                        continue
                    page_number, bounds = sources[index, cell.row, cell.column]
                    original = pdf[page_number - 1]
                    original.set_rotation(0)
                    assert original.get_text(clip=pymupdf.Rect(bounds)).strip() == str(cell.value)
                    seen.add(str(cell.value))
                    if rotation and cell.value == "OP10":
                        extraction = result.extraction.groups[0].page_results[0]
                        top, bottom = extraction.table_grid.rows[cell.row - 1 : cell.row + 1]
                        band = extraction.frame.original_region([None, top, None, bottom])
                        native_cells = original.get_text(clip=pymupdf.Rect(band)).split()
                        assert cell.value in native_cells
                        assert set(native_cells) < {"OP10", "OP20", "1.50", "1.20"}
    book.close()
    assert seen == {"OP10", "OP20", "1.50", "1.20"}


def _draw_thick_ruled_page(pdf, *, width: float, height: float, xs: list[float], ys: list[float], rows: list[list[str]], border_w: float = 2.6) -> None:
    sheet = pdf.new_page(width=width, height=height)
    half = border_w / 2.0
    for x in xs:
        sheet.draw_rect(pymupdf.Rect(x - half, ys[0] - half, x + half, ys[-1] + half), color=None, fill=(0, 0, 0))
    for y in ys:
        sheet.draw_rect(pymupdf.Rect(xs[0] + half, y - half, xs[-1] - half, y + half), color=None, fill=(0, 0, 0))
    for r, row in enumerate(rows):
        for c, text in enumerate(row):
            if text:
                sheet.insert_text((xs[c] + 6, ys[r] + 18), text)


def test_2d_down_then_over_tiled_pages_stitch_horizontally_and_preserve_original_page_sources(tmp_path):
    """A 2x2 Down-then-Over spreadsheet print stitches horizontally+vertically and maps every cell to its own original page."""
    source = tmp_path / "tiled_2x2.pdf"
    top_ys = [60.0, 120.0, 180.0, 240.0, 300.0, 360.0]
    bot_ys = [60.0, 100.0, 140.0]
    left_xs = [40.0, 150.0, 260.0, 360.0]
    right_xs = [40.0, 130.0, 220.0]
    with pymupdf.open() as pdf:
        # Page 1: top-left
        _draw_thick_ruled_page(
            pdf,
            width=400,
            height=420,
            xs=left_xs,
            ys=top_ys,
            rows=[["Seq", "Item", "Sample1"], ["1", "OD", "16.02"], ["2", "ID", "18.52"], ["3", "Wall", "1.25"], ["4", "Length", "90.10"]],
        )
        # Page 2: bottom-left
        _draw_thick_ruled_page(
            pdf,
            width=400,
            height=420,
            xs=left_xs,
            ys=bot_ys,
            rows=[["PartNo", "X04", "Owner"], ["Date", "2026-04", "Supplier"]],
        )
        # Page 3: top-right
        _draw_thick_ruled_page(
            pdf,
            width=400,
            height=420,
            xs=right_xs,
            ys=top_ys,
            rows=[["Sample2", "Result"], ["16.01", "OK"], ["18.51", "OK"], ["1.26", "OK"], ["90.12", "OK"]],
        )
        # Page 4: bottom-right
        _draw_thick_ruled_page(
            pdf,
            width=400,
            height=420,
            xs=right_xs,
            ys=bot_ys,
            rows=[["", "QA-Dept"], ["ACME-Corp", ""]],
        )
        pdf.save(source)

    spec = DEFAULT_SPEC.__class__(
        grouping=DEFAULT_SPEC.grouping,
        stitch=StitchSpec(drop_repeated_header=False, split_on_large_y_gap=False, column_policy=DEFAULT_SPEC.stitch.column_policy.__class__.PAD_TO_MAX),
        output=DEFAULT_SPEC.output,
    )
    converted = tmp_path / "tiled.xlsx"
    result = convert_pdf_to_excel(source, str(converted), spec=spec)
    assert len(result.extraction.groups) == 1
    assert len(result.extraction.groups[0].tile_layouts) == 4
    sources = converted_cell_sources(result.extraction)

    book = load_workbook(converted)
    sheet = book.worksheets[0]
    assert (sheet.max_row, sheet.max_column) == (7, 5)
    assert [sheet.cell(2, c).value for c in range(1, 6)] == ["1", "OD", "16.02", "16.01", "OK"]
    assert [sheet.cell(6, c).value for c in range(1, 6)] == ["PartNo", "X04", "Owner", None, "QA-Dept"]
    assert sources[0, 6, 4][0] == 4  # Empty cell next to Owner still maps to Page 4

    pages_seen = set()
    with pymupdf.open(source) as pdf:
        for row in sheet.iter_rows():
            for cell in row:
                if cell.value is None:
                    continue
                page_number, bounds = sources[0, cell.row, cell.column]
                pages_seen.add(page_number)
                assert pdf[page_number - 1].get_text(clip=pymupdf.Rect(bounds)).strip() == str(cell.value)
    book.close()
    assert pages_seen == {1, 2, 3, 4}


def test_four_page_vertical_table_with_identical_row_bands_never_false_triggers_2d_tiling(tmp_path):
    """Negative control: 4 full-width vertical pages sharing the exact same y-grid must stack vertically, never 2x2."""
    source = tmp_path / "vertical_4p.pdf"
    ys = [60.0, 130.0, 200.0, 270.0, 340.0]
    xs = [40.0, 150.0, 260.0, 360.0]
    with pymupdf.open() as pdf:
        for p in range(4):
            base = p * 4
            _draw_thick_ruled_page(
                pdf,
                width=400,
                height=400,
                xs=xs,
                ys=ys,
                rows=[[f"OP{base + r + 1}", f"Step{base + r + 1}", "OK"] for r in range(4)],
            )
        pdf.save(source)

    spec = DEFAULT_SPEC.__class__(
        grouping=DEFAULT_SPEC.grouping,
        stitch=StitchSpec(drop_repeated_header=False, split_on_large_y_gap=False, column_policy=DEFAULT_SPEC.stitch.column_policy.__class__.PAD_TO_MAX),
        output=DEFAULT_SPEC.output,
    )
    result = extract_pdf_tables(source.read_bytes(), spec=spec)
    assert len(result.groups) == 1
    assert result.groups[0].tile_layouts == ()
    assert len(result.groups[0].table_grid.rows) - 1 == 16
    assert len(result.groups[0].table_grid.cols) - 1 == 3
