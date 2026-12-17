"""Line merging keeps the drawing order and the coordinates used for PDF evidence."""

import pymupdf
import pytest
from documents.pdf import convert_pdf_to_excel
from documents.pdf.observations import converted_cell_sources
from documents.table.linegrid import Line, LineGridReconstructor
from openpyxl import load_workbook


def test_axis_shift_finishes_the_pass_before_revisiting_earlier_lines():
    grid = LineGridReconstructor()
    grid.merge_tolerance = 1.0
    lines = [Line(0, y, 10, y, True) for y in (0.75, 2.25, 1.75, 2.0)]
    # 0.75 → 1.25 → 1.625, then revisit 2.25 on the next pass.
    assert grid._merge_overlapping_lines(lines) == [Line(0, 1.9375, 10, 1.9375, True)]


def test_separate_columns_do_not_require_pairwise_overlap_checks(monkeypatch):
    grid = LineGridReconstructor()
    lines = [Line(x, 0, x, 100, False) for x in range(1000)]
    checks = 0
    overlaps = Line.overlaps_with

    def counted(*args):
        nonlocal checks
        checks += 1
        return overlaps(*args)

    monkeypatch.setattr(Line, "overlaps_with", counted)
    assert grid._merge_overlapping_lines(lines) == lines
    assert checks <= 2 * len(lines)


@pytest.mark.parametrize("side", ["left", "right"])
def test_interrupted_outer_border_preserves_written_cells_and_their_original_bands(tmp_path, side):
    left = side == "left"
    outer, inner, col = (40, 140, 1) if left else (340, 240, 3)
    x = min(outer, inner)
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=400)
        for line in (40, 140, 240, 340):
            if line != outer:
                page.draw_line((line, 40), (line, 280))
        page.draw_line((outer, 40), (outer, 80))
        page.draw_line((outer, 240), (outer, 280))
        for y in (40, 80, 120, 200, 240, 280):
            page.draw_line((40, y), (340, y))
        # The two detail rows share one key. Their separator stops at the key column.
        page.draw_line((140 if left else 40, 160), (340 if left else 240, 160))
        for y, text in ((65, "Key"), (105, "Q"), (165, "R"), (225, "S"), (265, "T")):
            page.insert_text((x + 38, y), text)
        for i in range(6):
            page.insert_text((155, 65 + 40 * i), f"Item {i}")
        page.insert_text((8 if left else 348, 105), "Note")
        source = doc.tobytes()

    target = tmp_path / "open.xlsx"
    result = convert_pdf_to_excel(source, str(target))
    sites = converted_cell_sources(result.extraction)
    book = load_workbook(target)
    sheet = book.worksheets[0]
    assert [sheet.cell(r, col).value for r in range(1, 7)] == ["Key", "Q", "R", None, "S", "T"]
    assert [sheet.cell(r, 2).value for r in range(1, 7)] == [f"Item {i}" for i in range(6)]
    assert any((area.min_row, area.max_row, area.min_col, area.max_col) == (3, 4, col, col) for area in sheet.merged_cells.ranges)
    assert sites[0, 3, col] == (1, [x, 120, x + 100, 200])
    book.close()


@pytest.mark.parametrize("support", ["missing_rule", "no_text", "no_continuation"])
def test_a_margin_does_not_extend_the_grid_without_a_supported_column(support):
    from documents.extractors.pdf import SpanBox

    lines = [Line(100 if y == 60 and support == "missing_rule" else 0, y, 300, y, True) for y in (0, 30, 60, 90)]
    columns = [Line(x, 0, x, 90, False) for x in (100, 200, 300)]
    columns.append(Line(0, 0, 0, 30, False))
    if support != "no_continuation":
        columns.append(Line(0, 60, 0, 90, False))
    text = [] if support == "no_text" else [SpanBox("Note", 25, 38, 50, 49, 1, "Helvetica", 10, 0)]
    grid = LineGridReconstructor().segment_table_grid(lines, columns, text)
    assert not any(cell.col_start == 0 and cell.row_start <= 1 <= cell.row_end for cell in grid.cells)


@pytest.mark.parametrize("layout", ["paired", "margin_note", "short_rule", "crossing"])
def test_last_section_can_have_a_new_column_width_and_an_open_outer_edge(tmp_path, layout):
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=300)
        page.draw_line((40, 40), (40, 200))
        page.draw_line((340, 40), (340, 120))
        page.draw_line((250, 40), (250, 80))
        for y in (40, 80, 120, 160):
            page.draw_line((40, y), (140 if layout == "short_rule" and y == 160 else 340, y))
        # Two written rows under a merged section title. Only the ends of the
        # verticals mark the bottom, as in a print cut at the table edge.
        page.draw_line((140, 120), (140, 200))
        page.draw_line((40, 200), (140, 200))
        page.insert_text((60, 65), "Header")
        page.insert_text((60, 105), "Section")
        page.insert_text((60, 145), "Item")
        page.insert_text((60, 185), "Test")
        if layout != "margin_note":
            page.insert_text((120 if layout == "crossing" else 190, 145), "Requirement")
        page.insert_text((190, 185), "Annual")
        page.insert_text((345, 185), "Note")
        source = doc.tobytes()
    target = tmp_path / "section.xlsx"
    result = convert_pdf_to_excel(source, str(target))
    sheet = load_workbook(target).active
    if layout == "paired":
        assert [sheet.cell(row, 2).value for row in (3, 4)] == ["Requirement", "Annual"]
        assert converted_cell_sources(result.extraction)[0, 4, 2] == (1, [140, 160, 340, 200])
    else:
        assert not any(cell.value == "Annual" for cell in sheet[4])
