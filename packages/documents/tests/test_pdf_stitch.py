"""Stacking table pages: a later page is stitched onto the first only when its written cells fit the first page's columns."""

from documents.pdf._stitch import stitch_pages_with_outcome
from documents.pdf.result import PageExtraction
from documents.pdf.spec import StitchSpec
from documents.table.models import CellRegion, TableGrid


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
    assert (outcome.consumed_page_count, outcome.stop_reason) == (2, None)
    assert contents(outcome)[(2, 1)] == "塞规"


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
