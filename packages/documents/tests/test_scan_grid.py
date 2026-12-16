"""Visible table dividers distinguish data cells from merged labels and redactions."""

import io

import fitz
import pytest
from documents.pdf.scan_grid import ruled_grids
from PIL import Image, ImageDraw


@pytest.mark.parametrize("divider", [True, False])
def test_two_pixels_of_paper_next_to_a_redaction_preserve_only_a_visible_divider(divider):
    paper = Image.new("L", (360, 380), 255)
    pen = ImageDraw.Draw(paper)
    for y in range(30, 351, 40):
        pen.line((20, y, 340, y), fill=0)
    for x in range(20, 341, 40):
        if x != 180:
            pen.line((x, 30, x, 350), fill=0)
    for y in range(30, 350, 40):
        pen.rectangle((145, y + 5, 177, y + 35), fill=0)
    if divider:
        pen.line((180, 30, 180, 350), fill=226)
    stream = io.BytesIO()
    paper.save(stream, "PNG")
    with fitz.open() as document:
        page = document.new_page(width=paper.width, height=paper.height)
        (grid,) = ruled_grids(page, 0, stream.getvalue())
    assert len(grid.xs) - 1 == (8 if divider else 7)
    boxes = {grid.box(span) for span in grid.spans}
    if divider:
        assert (140, 70, 180, 110) in boxes and (180, 70, 220, 110) in boxes
    else:
        assert (140, 70, 220, 110) in boxes


@pytest.mark.parametrize("tilt", [-3, 3])
def test_skewed_row_dividers_keep_an_operation_separate_but_its_continuation_merged(tilt):
    paper = Image.new("L", (420, 400), 255)
    pen = ImageDraw.Draw(paper)
    for x in range(20, 401, 38):
        pen.line((x, 12, x, 380), fill=0)
    for i, y in enumerate(range(28, 362, 40)):
        start = 58 if i == 3 else 20
        pen.line((start, y + tilt, 100, y, 400, y), fill=0)
    stream = io.BytesIO()
    paper.save(stream, "PNG")
    with fitz.open() as document:
        page = document.new_page(width=paper.width, height=paper.height)
        (grid,) = ruled_grids(page, 0, stream.getvalue())
    operations = [bottom - top for top, left, bottom, right in grid.spans if left == 0 and right == 1]
    assert operations == [1, 1, 2, 1, 1, 1, 1]
    assert sum(1 for _, left, _, right in grid.spans if left == 1 and right == 2) == 8


@pytest.mark.parametrize("divider", [True, False])
def test_pale_header_divider_next_to_a_filled_body_cell(divider):
    paper = Image.new("L", (360, 380), 255)
    pen = ImageDraw.Draw(paper)
    for x in range(20, 341, 40):
        pen.line((x, 30, x, 350), fill=0)
    for y in range(30, 351, 40):
        pen.line((20, y, 340, y), fill=0)
    pen.line((141, 70, 179, 70), fill=213 if divider else 255)
    pen.rectangle((144, 73, 176, 99), fill=0)
    stream = io.BytesIO()
    paper.save(stream, "PNG")
    with fitz.open() as document:
        (grid,) = ruled_grids(document.new_page(width=paper.width, height=paper.height), 0, stream.getvalue())
    boxes = {grid.box(span) for span in grid.spans}
    assert ((140, 30, 180, 70) in boxes and (140, 70, 180, 110) in boxes) is divider
    assert ((140, 30, 180, 110) in boxes) is not divider


@pytest.mark.parametrize("divider", [True, False])
def test_repeated_header_strokes_and_background_changes_do_not_subdivide_the_heading(divider):
    paper = Image.new("L", (640, 360), 255)
    pen = ImageDraw.Draw(paper)
    pen.rectangle((20, 60, 69, 99), fill=218)
    for y in range(20, 341, 40):
        pen.line((20, y, 620, y), fill=80)
    for x in range(20, 621, 50):
        pen.line((x, 20, x, 340), fill=80)
        if x == 70 and not divider:
            pen.line((x, 61, x, 99), fill=255)
            # A short stem in the caption touches neither horizontal ruling.
            pen.line((x, 70, x, 90), fill=90)
    for x in range(20, 620, 50):
        pen.line((x + 9, 120, x + 40, 120), fill=80)
    stream = io.BytesIO()
    paper.save(stream, "PNG")
    with fitz.open() as document:
        (grid,) = ruled_grids(document.new_page(width=paper.width, height=paper.height), 0, stream.getvalue())
    boxes = {grid.box(span) for span in grid.spans}
    assert (20, 100, 70, 140) in boxes
    assert ((20, 60, 120, 100) in boxes) is not divider
    assert ((20, 60, 70, 100) in boxes and (70, 60, 120, 100) in boxes) is divider
