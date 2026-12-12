"""A blank cell stays blank under grid rules drawn as one filled path and under a neighbour's rule ending at its edge."""

import fitz
from documents.pdf.observations import graphic_inside


def _page(tmp_path, *, mark: bool):
    path = tmp_path / f"grid-{mark}.pdf"
    with fitz.open() as document:
        page = document.new_page(width=300, height=200)
        shape = page.new_shape()
        # The grid's rules as thin rectangles, each closed back to its start, in one filled path (V040 control plan).
        for x0, y0, x1, y1 in ((20, 20, 280, 20.5), (20, 20, 20.5, 180), (120, 20, 120.5, 180), (20, 179.5, 280, 180)):
            shape.draw_polyline([(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)])
        shape.finish(color=None, fill=(0, 0, 0))
        shape.commit()
        # A neighbour's row rule that starts 0.3 pt inside this cell's right edge, and a white background beside it.
        page.draw_rect(fitz.Rect(119.7, 90, 280, 90.5), color=None, fill=(0, 0, 0))
        page.draw_rect(fitz.Rect(5, 20, 20.2, 180), color=None, fill=(1, 1, 1))
        if mark:
            page.draw_circle((70, 100), 6, fill=(0, 0, 0))
        document.save(path)
    return str(path)


def test_rules_and_spill_are_not_cell_content(tmp_path):
    assert graphic_inside(_page(tmp_path, mark=False), 1, [20, 20, 120, 180], 1.0) is False


def test_a_mark_inside_the_cell_is_content(tmp_path):
    assert graphic_inside(_page(tmp_path, mark=True), 1, [20, 20, 120, 180], 1.0) is True


def test_a_row_divider_is_a_mark_but_not_a_letter(tmp_path):
    path = tmp_path / "divider.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.draw_rect((10, 70, 180, 70.5), color=None, fill=(0, 0, 0))
        page.draw_rect((30, 95, 50, 95.5), color=None, fill=(0, 0, 0))
        pdf.save(path)
    assert graphic_inside(str(path), 1, [20, 50, 120, 80], 1.0)
    assert not graphic_inside(str(path), 1, [20, 50, 120, 80], 1.0, letters_only=True)
    assert graphic_inside(str(path), 1, [20, 50, 120, 100], 1.0, letters_only=True)


def test_a_vertical_rule_near_the_corner_cannot_hide_a_letter_stroke(tmp_path):
    path = tmp_path / "vertical.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.draw_rect((19.75, 20, 20.25, 78.95), color=None, fill=(0, 0, 0))
        page.draw_rect((50, 120, 50.5, 178.95), color=None, fill=(0, 0, 0))
        pdf.save(path)
    assert not graphic_inside(str(path), 1, [20, 50, 120, 80], 1.0, letters_only=True)
    assert graphic_inside(str(path), 1, [20, 150, 120, 180], 1.0, letters_only=True)


def test_full_width_thick_rule_defines_the_row_edge_without_hiding_a_mark(tmp_path):
    path = tmp_path / "thick.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.draw_rect((10, 50, 180, 51.4), color=None, fill=(0, 0, 0))
        page.draw_rect((20, 51.4, 120, 80), color=None, fill=(1, 1, 1))
        page.draw_rect((20, 50.6, 120, 51.4), color=None, fill=(0, 0, 0))
        page.draw_rect((132, 51.4, 141, 52), color=None, fill=(0, 0, 0))
        pdf.save(path)
    assert not graphic_inside(str(path), 1, [20, 50, 120, 80], 1.0)
    assert graphic_inside(str(path), 1, [120, 50, 160, 80], 1.0)
