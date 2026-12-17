"""Visible table dividers distinguish data cells from merged labels and redactions."""

import io

import cv2
import fitz
import numpy as np
import pytest
from documents.files.text_rows import page_needs_transcription
from documents.pdf.scan_grid import CellInk, ScanGrid, empty_vector_grid, focused_cell, graphic_covers, labelled_grid, marked_cells, ruled_grids
from PIL import Image, ImageDraw


@pytest.mark.parametrize("extra", ["none", "same_cell", "other_cell", "margin", "covered", "invisible_layer", "watermark"])
def test_raster_frame_with_native_fields_still_requires_unexplained_marks(extra):
    with fitz.open() as pdf, fitz.open() as image:
        grid = image.new_page(width=520, height=320)
        for x in range(0, 481, 60):
            grid.draw_line((x, 0), (x, 320))
        for y in range(20, 301, 40):
            grid.draw_line((0, y), (480, y))
        if extra == "same_cell":
            grid.insert_text((100, 46), "2")
        if extra == "other_cell":
            grid.draw_line((145, 44), (155, 44))
        if extra == "margin":
            grid.insert_text((490, 44), "2")
        if extra == "covered":
            grid.draw_rect((141, 27, 172, 49), fill=(0, 0, 0))
        page = pdf.new_page(width=600, height=800)
        page.insert_text((80, 155), "Report")
        page.insert_image((40, 200, 560, 520), stream=grid.get_pixmap(dpi=150).tobytes("png"))
        page.insert_text((105, 246), "ID", render_mode=3 if extra == "invisible_layer" else 0, fill_opacity=0.3 if extra == "watermark" else 1)
        assert page_needs_transcription(page) == (extra != "none")


@pytest.mark.parametrize("addition", ["outside", "caption", "dash", "checkbox", "signature", "cover", "annotation"])
def test_only_closed_vector_rulings_can_skip_ocr(addition):
    with fitz.open() as doc:
        page = doc.new_page(width=300, height=220)
        ink = (0.1, 0.2, 0.3)
        for x in (20, 90, 160, 230):
            page.draw_rect((x, 40, x + 0.5, 160.5), color=None, fill=ink)
        for y in (40, 80, 120, 160):
            page.draw_rect((20, y, 230.5, y + 0.5), color=None, fill=ink)
        assert empty_vector_grid(page)
        if addition == "outside":
            page.draw_rect((250, 40, 250.5, 160.5), color=None, fill=ink)
        elif addition == "caption":
            page.insert_text((20, 24), "Control plan", color=(0.9,) * 3)
        elif addition == "dash":
            page.draw_rect((25, 60, 36, 60.5), color=None, fill=ink)
        elif addition == "checkbox":
            page.draw_rect((98, 47, 107, 56), color=None, fill=ink)
        elif addition == "signature":
            page.draw_bezier((178, 59), (186, 43), (202, 62), (212, 58), color=None, fill=ink)
        elif addition == "cover":
            page.draw_rect((95, 85, 154, 113), color=None, fill=ink)
        else:
            page.add_text_annot((58, 132), "review")
        assert not empty_vector_grid(page)


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_blank_requires_visible_paper_and_focus_preserves_the_cell(rotation):
    with fitz.open() as pdf:
        page = pdf.new_page(width=120, height=60)
        for x in (0, 40, 80, 120):
            page.draw_line((x, 0), (x, 60), width=1)
        # A watermark crosses the writing area. The last field is covered entirely.
        page.draw_line((42, 17), (55, 1), color=(0.8, 0.3, 0.3), width=3)
        page.draw_rect((80, 0, 120, 60), fill=(0, 0, 0))
        page.set_rotation(rotation)
        turn = (-rotation) % 360
        grid = ScanGrid((0, 80, 160, 240), (0, 120), ((0, 0, 1, 1), (0, 1, 1, 2), (0, 2, 1, 3)))
        (marked,) = marked_cells(page, fitz.Matrix(2, 2).prerotate(turn), (grid,))
        assert marked == {(1, 2): CellInk.TRACES, (1, 3): CellInk.OBSCURED}
        image = focused_cell(page, fitz.Rect(40, 0, 80, 60) * page.rotation_matrix, turn)
        b, g, r = cv2.split(cv2.imdecode(np.frombuffer(image, np.uint8), cv2.IMREAD_COLOR))
        # The guide encloses the mark without covering it or the black neighbour.
        ys, xs = np.where((b > 180) & (r < 50))
        mark_y, mark_x = np.where((r > 140) & (g < 130))
        assert xs.min() < mark_x.min() <= mark_x.max() < xs.max()
        assert ys.min() < mark_y.min() <= mark_y.max() < ys.max()
        assert np.median(r[:, xs.max() + 1 :]) < 30


def test_solid_cover_must_fit_one_field_and_leave_no_visible_line_of_text():
    with fitz.open() as pdf:
        page = pdf.new_page(width=240, height=80)
        for x in (0, 80, 160, 240):
            page.draw_line((x, 0), (x, 80), width=1)
        page.draw_rect((10, 10, 70, 70), fill=(0, 0, 0))
        page.draw_rect((90, 5, 150, 62), fill=(0, 0, 0))
        page.insert_text((98, 73), "visible", fontsize=8)
        page.draw_rect((160, 10, 230, 70), fill=(0, 0, 0))
        grid = ScanGrid((0, 160, 320, 480), (0, 160), ((0, 0, 1, 1), (0, 1, 1, 2), (0, 2, 1, 3)))
        (marked,) = marked_cells(page, fitz.Matrix(2, 2), (grid,))
        assert marked == {(1, 1): CellInk.BLOCK, (1, 2): CellInk.OBSCURED, (1, 3): CellInk.OBSCURED}


@pytest.mark.parametrize("width,height,thickness", [(160, 160, 12), (116, 240, 24)])
@pytest.mark.parametrize("transpose", [False, True])
def test_a_redacted_line_prevents_reading_the_remaining_words_as_a_complete_control(width, height, thickness, transpose):
    with fitz.open() as pdf:
        page = pdf.new_page(width=width, height=height)
        page.insert_text((20, 38), "None", fontsize=16)
        page.draw_rect((10, 62, width - 10, 62 + thickness), color=None, fill=(0, 0, 0))
        if transpose:
            width, height = height, width
        grid = ScanGrid((0, width), (0, height), ((0, 0, 1, 1),))
        (marked,) = marked_cells(page, fitz.Matrix(90 if transpose else 0), (grid,))
        assert marked[1, 1] is CellInk.OBSCURED


def test_rulings_shading_dashes_and_solid_glyphs_remain_readable_marks():
    with fitz.open() as pdf:
        page = pdf.new_page(width=800, height=160)
        page.draw_line((0, 90), (160, 90), width=2)
        page.draw_rect((160, 0, 320, 160), color=None, fill=(0.8,) * 3)
        page.draw_line((344, 90), (456, 90), width=4)
        page.draw_line((520, 90), (531, 90), width=1)
        page.insert_text((678, 90), "I", fontname="hebo", fontsize=48)
        page.draw_rect((700, 75, 714, 89), color=None, fill=(0, 0, 0))
        grid = ScanGrid(tuple(range(0, 801, 160)), (0, 160), tuple((0, i, 1, i + 1) for i in range(5)))
        (marked,) = marked_cells(page, fitz.Matrix(0), (grid,))
        assert marked == {(1, i): CellInk.TRACES for i in range(1, 6)}


@pytest.mark.parametrize("shade", [127, 128, 180])
def test_opaque_patch_cannot_leave_a_partial_number_readable(shade):
    with fitz.open() as pdf:
        page = pdf.new_page(width=240, height=80)
        for x in (0, 80, 160, 240):
            page.draw_line((x, 0), (x, 80), width=1)
        # Cover the leading digit in one field and the decimal point in another.
        page.insert_text((26, 48), "17", fontsize=18)
        page.draw_rect((12, 28, 36, 52), color=None, fill=(shade / 255,))
        page.insert_text((98, 48), "1    .    7", fontsize=18)
        page.draw_rect((112, 30, 136, 52), color=None, fill=(shade / 255,))
        page.insert_text((186, 48), "1.7", fontsize=18)
        grid = ScanGrid((0, 160, 320, 480), (0, 160), tuple((0, i, 1, i + 1) for i in range(3)))
        (marks,) = marked_cells(page, fitz.Matrix(2, 2), (grid,))
        assert marks == {(1, 1): CellInk.OBSCURED, (1, 2): CellInk.OBSCURED, (1, 3): CellInk.TRACES}


def test_light_text_on_dark_paper_and_marks_on_tinted_paper_remain_visible():
    with fitz.open() as pdf:
        page = pdf.new_page(width=240, height=80)
        page.draw_rect((0, 0, 80, 80), color=None, fill=(0.1,))
        page.insert_text((21, 48), "1.7", color=(1,), fontsize=18)
        page.draw_rect((80, 0, 160, 80), color=None, fill=(0.85,))
        page.draw_line((92, 48), (133, 48), color=(0.5,), width=1)
        page.draw_rect((160, 0, 240, 80), color=None, fill=(0,))
        grid = ScanGrid((0, 160, 320, 480), (0, 160), tuple((0, i, 1, i + 1) for i in range(3)))
        (marks,) = marked_cells(page, fitz.Matrix(2, 2), (grid,))
        assert marks == {(1, 1): CellInk.TRACES, (1, 2): CellInk.TRACES, (1, 3): CellInk.OBSCURED}


def test_dark_picture_detail_keeps_the_graphic_inspectable_without_exposing_a_text_value():
    grid = ScanGrid((0, 120, 240), (0, 120), ((0, 0, 1, 1), (0, 1, 1, 2)))
    with fitz.open() as pdf:
        page = pdf.new_page(width=240, height=120)
        page.draw_rect((10, 10, 110, 110), color=None, fill=(0, 0, 0))
        image = io.BytesIO()
        Image.radial_gradient("L").point(lambda p: p // 3).save(image, format="PNG")
        page.insert_image((130, 10, 230, 110), stream=image.getvalue())
        (marks,) = marked_cells(page, fitz.Matrix(0), (grid,))
        assert marks == {(1, 1): CellInk.BLOCK, (1, 2): CellInk.BLOCK}
        assert graphic_covers(page.get_pixmap(), grid, marks) == {(1, 1): grid.box(grid.spans[0])}


def _grid(paper):
    image = np.asarray(paper)
    height, width = image.shape
    with fitz.open() as document:
        page = document.new_page(width=width, height=height)
        (grid,) = ruled_grids(page, 0, cv2.imencode(".png", image)[1].tobytes())
        return grid


def _boxes(paper):
    grid = _grid(paper)
    return {grid.box(span) for span in grid.spans}


@pytest.mark.parametrize("divider", [True, False])
@pytest.mark.parametrize("gap", [1, 2])
def test_paper_next_to_a_redaction_preserves_only_a_visible_divider(divider, gap):
    paper = Image.new("L", (360, 380), 255)
    pen = ImageDraw.Draw(paper)
    for y in range(30, 351, 40):
        pen.line((20, y, 340, y), fill=0)
    for x in range(20, 341, 40):
        if x != 180:
            pen.line((x, 30, x, 350), fill=0)
    for y in range(30, 350, 40):
        pen.rectangle((145, y + 5, 179 - gap, y + 35), fill=0)
    if divider:
        pen.line((180, 30, 180, 350), fill=226)
    grid = _grid(paper)
    assert len(grid.xs) - 1 == (8 if divider else 7)
    boxes = {grid.box(span) for span in grid.spans}
    if divider:
        assert (140, 70, 180, 110) in boxes and (180, 70, 220, 110) in boxes
    else:
        assert (140, 70, 220, 110) in boxes


@pytest.mark.parametrize("transpose", [True, False])
def test_opaque_block_spanning_a_divider_cannot_merge_visible_neighbours(transpose):
    paper = np.full((300, 360), 255, np.uint8)
    for x in range(20, 341, 40):
        cv2.line(paper, (x, 20), (x, 280), 91)
    for y in range(20, 281, 26):
        cv2.line(paper, (20, y), (340, y), 91)
    cv2.rectangle(paper, (99, 74), (141, 122), 25, -1)
    if transpose:
        paper = paper.T
    boxes = _boxes(paper)
    if transpose:
        boxes = {(y, x, b, r) for x, y, r, b in boxes}
    assert {(100, 46, 140, 72), (100, 124, 140, 150)} <= boxes
    assert (100, 72, 140, 98) not in boxes and (100, 98, 140, 124) not in boxes


@pytest.mark.parametrize("shift", [-6, 6])
@pytest.mark.parametrize("mark", ["ruling", "two_junctions", "stroke", "double"])
def test_neighbouring_crops_share_the_local_ruling_without_swapping_ink(shift, mark):
    paper = np.full((400, 960), 255, np.uint8)
    for x in range(20, 941, 40):
        cv2.line(paper, (x, 20), (x, 380), 87)
    for y in range(20, 381, 40):
        cv2.line(paper, (20, y), (940, y), 110)
    moved = 180 + shift
    boundary = moved if mark in ("ruling", "two_junctions") else 180
    if mark == "ruling":
        paper[180, 122:199] = 255
        cv2.line(paper, (122, moved), (198, moved), 112)
    elif mark == "two_junctions":
        # A local division between two vertically merged fields stops at both ends.
        paper[180, 101:220] = 255
        paper[180, [140, 180]] = 87
        cv2.line(paper, (140, moved), (180, moved), 112)
    elif mark == "stroke":
        cv2.line(paper, (140, moved), (173, moved), 113)
    else:
        cv2.line(paper, (95, moved), (201, moved), 113)
    # A mark close to either side of the divider belongs to one cell only.
    paper[boundary - 4 : boundary - 1, 150:153] = 40
    paper[boundary + 2 : boundary + 5, 166:169] = 70
    grid = _grid(paper)
    crops = [paper[t:b, x:r] for x, t, r, b in (grid.box(span) for span in grid.spans) if x == 140 and r == 180 and t >= 140 and b <= 220]
    assert [(np.count_nonzero(cell == 40), np.count_nonzero(cell == 70)) for cell in crops] == [(9, 0), (0, 9)]
    if mark == "two_junctions":
        assert {(100, 140, 140, 220), (180, 140, 220, 220)} <= {grid.box(span) for span in grid.spans}


@pytest.mark.parametrize("merged", [True, False])
def test_heading_keeps_its_last_glyph_and_labels_each_visible_row(merged):
    right = ((0, 1, 2, 2),) if merged else ((0, 1, 1, 2), (1, 1, 2, 2))
    spans = ((0, 0, 1, 1), (1, 0, 2, 1), *right, (2, 0, 3, 1), (2, 1, 3, 2))
    grid = ScanGrid((10, 70, 130), (10, 50, 90, 130), spans, ((), (6, 0), (), ()))
    paper = np.full((140, 140), 255, np.uint8)
    paper[51:55, 20:25] = 15
    paper[75:80, 20:25] = 20
    paper[105:110, 20:25] = 25
    raw = cv2.imencode(".png", paper)[1].tobytes()
    header = labelled_grid(raw, grid, 1, through_row=1)
    if merged:
        assert header == labelled_grid(raw, grid, 1, through_row=2)
    pixels = cv2.imdecode(np.frombuffer(header, np.uint8), cv2.IMREAD_COLOR)
    assert np.count_nonzero((pixels == 15).all(axis=2)) == 20
    assert np.count_nonzero((pixels == 20).all(axis=2)) == (25 if merged else 0)
    assert not (pixels == 25).all(axis=2).any()


@pytest.mark.parametrize("tilt", [-3, 3])
def test_skewed_row_dividers_keep_an_operation_separate_but_its_continuation_merged(tilt):
    paper = Image.new("L", (420, 400), 255)
    pen = ImageDraw.Draw(paper)
    for x in range(20, 401, 38):
        pen.line((x, 12, x, 380), fill=0)
    for i, y in enumerate(range(28, 362, 40)):
        start = 58 if i == 3 else 20
        pen.line((start, y + tilt, 100, y, 400, y), fill=0)
    grid = _grid(paper)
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
    boxes = _boxes(paper)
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
    boxes = _boxes(paper)
    assert (20, 100, 70, 140) in boxes
    assert ((20, 60, 120, 100) in boxes) is not divider
    assert ((20, 60, 70, 100) in boxes and (70, 60, 120, 100) in boxes) is divider


def test_local_divider_is_independent_of_table_width_and_nearby_text():
    # A two-column subdivision occupies less than a tenth of the sheet.
    paper = Image.new("L", (1160, 445), 255)
    pen = ImageDraw.Draw(paper)
    for x in range(25, 1126, 44):
        pen.line((x, 30, x, 414), fill=65)
        pen.line((x + 8, 155, x + 36, 155), fill=60)
    for y in range(30, 415, 64):
        pen.line((25, y, 1125, y), fill=65)
    pen.line((157, 125, 245, 125), fill=65)
    pen.line((465, 252, 509, 252), fill=65)
    boxes = _boxes(paper)
    assert {(157, 94, 201, 125), (157, 125, 201, 158), (201, 125, 245, 158), (245, 94, 289, 158)} <= boxes
    assert {(465, 222, 509, 252), (465, 252, 509, 286), (509, 222, 553, 286)} <= boxes


def test_crossing_ink_does_not_hide_a_ruling_or_create_a_line_along_a_redaction():
    paper = Image.new("L", (540, 440), 255)
    pen = ImageDraw.Draw(paper)
    for x in (20, 85, 153, 175, 279, 361, 417, 518):
        pen.line((x, 20, x, 420), fill=185)
    for y in range(20, 421, 50):
        pen.line((20, y, 518, y), fill=185)
    pen.line((125, 130, 205, 210), fill=70, width=12)
    pen.rectangle((282, 128, 358, 143), fill=40)
    pen.line((281, 147, 359, 147), fill=155)
    boxes = _boxes(paper)
    assert {(153, 120, 175, 170), (153, 170, 175, 220), (279, 120, 361, 170)} <= boxes


@pytest.mark.parametrize("divider", [True, False])
def test_compression_gap_inside_a_faint_ruling_between_two_overlays(divider):
    paper = np.full((320, 480), 255, np.uint8)
    for x in range(20, 461, 55):
        cv2.line(paper, (x, 20), (x, 300), 190)
    for y in range(20, 301, 40):
        cv2.line(paper, (20, y), (460, y), 190)
    if not divider:
        paper[101:140, 185] = 255
    paper[119:121, 185] = 255
    for y in (105, 134):
        cv2.line(paper, (171, y - 4), (199, y + 4), 74, 10)
    boxes = _boxes(paper)
    assert ((130, 100, 240, 140) in boxes) is not divider
    assert ({(130, 100, 185, 140), (185, 100, 240, 140)} <= boxes) is divider


@pytest.mark.parametrize("pattern", ["fade", "drift", "gap", "stem", "stamp", "merged", "shaded"])
def test_local_divider_needs_its_own_stroke_even_when_the_next_row_has_one(pattern):
    paper = np.full((640, 440), 255, np.uint8)
    for x in range(20, 421, 50):
        cv2.line(paper, (x, 20), (x, 620), 108)
    for y in range(20, 621, 40):
        cv2.line(paper, (20, y), (420, y), 108)
    paper[181:220, 220] = 255
    if pattern in ("fade", "gap"):
        paper[181:192, 220] = 248 if pattern == "fade" else 255
        paper[192:220, 220] = 162
    elif pattern == "shaded":
        paper[181:220, 171:270] = 222
    elif pattern != "merged":
        # A local offset. The lower row always has a line; only the full
        # divider continues through the upper row behind the diagonal.
        paper[221:260, 220] = 255
        cv2.line(paper, (225, 220), (225, 260), 168)
        if pattern != "stamp":
            cv2.line(paper, (225, 180 if pattern == "drift" else 196), (225, 220), 168)
        cv2.line(paper, (188, 169), (255, 202), 69, 8)
    boxes = _boxes(paper)
    if pattern in ("fade", "drift"):
        assert {(170, 180, 220, 220), (220, 180, 270, 220)} <= boxes
    else:
        assert (170, 180, 270, 220) in boxes


@pytest.mark.parametrize("divider", [True, False])
def test_diagonal_over_a_partial_divider_preserves_real_merges(divider):
    paper = np.full((180, 376), 255, np.uint8)
    for x in range(20, 357, 42):
        cv2.line(paper, (x, 20), (x, 160), 105)
    for y in range(20, 161, 28):
        cv2.line(paper, (20, y), (356, y), 105)
    if not divider:
        paper[132, 63:104] = 255
    cv2.line(paper, (28, 150), (348, 30), 48, 3, cv2.LINE_AA)
    boxes = _boxes(paper)
    assert ((62, 104, 104, 160) in boxes) is not divider
    assert ({(62, 104, 104, 132), (62, 132, 104, 160)} <= boxes) is divider


@pytest.mark.parametrize("divider", [True, False])
def test_short_dividers_require_grid_support_through_labels_and_shading(divider):
    paper = np.full((360, 620), 255, np.uint8)
    for x in (20, 90, 160, 230, 252, 320, 390, 460, 530, 600):
        cv2.line(paper, (x, 20), (x, 340), 130)
    for y in range(20, 341, 40):
        cv2.line(paper, (20, y), (600, y), 130)
    # A label touches the right border. A darker mark crosses a sloping band.
    paper[100, 231:252] = 255
    paper[180, 231:252] = 255
    cv2.line(paper, (236, 100), (251, 100), 70)
    cv2.line(paper, (244, 94), (244, 106), 70)
    cv2.line(paper, (219, 175), (263, 191), 160, 10)
    cv2.line(paper, (237, 182), (245, 184), 70)
    if divider:
        for y in (100, 180):
            cv2.line(paper, (230, y), (252, y), 65)
    boxes = _boxes(paper)
    for y in (100, 180):
        assert ((230, y - 40, 252, y + 40) in boxes) is not divider
        assert ({(230, y - 40, 252, y), (230, y, 252, y + 40)} <= boxes) is divider
