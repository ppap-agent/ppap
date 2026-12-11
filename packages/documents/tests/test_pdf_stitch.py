"""Stacking table pages: a later page is stitched onto the first only when its written cells fit the first page's columns,
and its first row is dropped only when it repeats the first page's heading."""

import pymupdf
import pytest
from documents.pdf import DEFAULT_SPEC, convert_pdf_to_excel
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
