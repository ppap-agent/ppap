"""Vector marks on a PDF page become pictures on the converted sheet; table rulings do not."""

from __future__ import annotations

from dataclasses import replace

import pymupdf
import pytest
from documents.files.printed import printed_text
from documents.pdf import DEFAULT_SPEC, OutputSpec, PdfSpec, convert_pdf_to_excel, validate_pdf_spec
from documents.pdf.observations import native_form_text
from openpyxl import load_workbook

# A 3 x 3 ruled table: columns at x = 50/150/250/350, rows at y = 50/90/130/170.
_XS = (50, 150, 250, 350)
_YS = (50, 90, 130, 170)


def _ruled_table_pdf(*, circle: bool) -> bytes:
    document = pymupdf.open()
    page = document.new_page(width=400, height=300)
    for x in _XS:
        page.draw_line((x, _YS[0]), (x, _YS[-1]))
    for y in _YS:
        page.draw_line((_XS[0], y), (_XS[-1], y))
    # A shaded cell is a ruling as well (an axis-aligned rectangle).
    page.draw_rect(pymupdf.Rect(_XS[2] + 2, _YS[2] + 2, _XS[3] - 2, _YS[3] - 2), color=None, fill=(0.9, 0.9, 0.9))
    for row, y in enumerate(_YS[:-1]):
        for col, x in enumerate(_XS[:-1]):
            page.insert_text((x + 5, y + 15), f"R{row}C{col}")
    if circle:
        # Drawn in the middle cell (row 2, column 2 on the sheet).
        page.draw_circle((200, 115), 10, color=(1, 0, 0), width=1.5)
    data = document.tobytes()
    document.close()
    return data


def _convert(tmp_path, pdf: bytes, **output) -> list:
    spec = replace(DEFAULT_SPEC, output=OutputSpec(**output))
    target = tmp_path / "converted.xlsx"
    convert_pdf_to_excel(pdf, str(target), spec=spec)
    workbook = load_workbook(target)
    assert workbook.worksheets[0]["A1"].value == "R0C0"
    return workbook.worksheets[0]._images


def test_same_image_at_two_sites_respects_a_local_mask_in_the_converted_sheet(tmp_path):
    from io import BytesIO

    from PIL import Image

    with pymupdf.open(stream=_ruled_table_pdf(circle=False), filetype="pdf") as document:
        page = document[0]
        image = pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 60, 60), False)
        image.clear_with(230)
        first = pymupdf.Rect(205, 96, 235, 126)
        ref = page.insert_image(first, pixmap=image)
        page.insert_image(first + (100, 0, 100, 0), xref=ref)
        page.draw_rect(first, fill=(0, 0, 0))
        data = document.tobytes()

    pictures = _convert(tmp_path, data, preserve_pdf_embedded_images=True, embedded_image_min_bytes=0)
    assert len(pictures) == 2
    colors = []
    for picture in pictures:
        with Image.open(BytesIO(picture._data())) as pixels:
            colors.append(pixels.getpixel((pixels.width // 2, pixels.height // 2)))
    assert colors == [(0, 0, 0), (230, 230, 230)]


def test_a_drawn_circle_becomes_one_picture_anchored_at_its_cell(tmp_path):
    images = _convert(tmp_path, _ruled_table_pdf(circle=True), rasterize_vector_graphics=True)

    assert len(images) == 1
    anchor = images[0].anchor._from
    assert (anchor.row + 1, anchor.col + 1) == (2, 2)


def test_table_rulings_and_shading_produce_no_picture(tmp_path):
    assert _convert(tmp_path, _ruled_table_pdf(circle=False), rasterize_vector_graphics=True) == []


def test_cropped_drawing_keeps_reading_order_and_masks_the_full_vertical_number():
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=320, height=700)
        page.insert_text((80, 550), "outside")
        page.insert_text((120, 235), "75")
        page.insert_text((40, 225), "124.6789", fontsize=18, rotate=90)
        page.insert_text((120, 180), "21")
        page.insert_text((120, 210), "85")
        # Cover the bottom of the vertical number, below the shorter adjacent spans.
        page.draw_rect((19, 214, 44, 228), color=None, fill=(0, 0, 0))
        page.set_cropbox(pymupdf.Rect(10, 110, 310, 320))
        page.set_rotation(90)
        hidden = []
        assert printed_text(page, obscured=hidden).split() == ["75", "21", "85"]
        assert len(hidden) == 1


@pytest.mark.parametrize("graphic", ["background", "outlined-letter", "white-letter", "detached-block", "image"])
def test_printed_labels_accept_only_backgrounds_bounded_by_independent_grid_lines(graphic):
    with pymupdf.open(stream=_ruled_table_pdf(circle=False), filetype="pdf") as document:
        page = document[0]
        if graphic == "outlined-letter":
            page.draw_polyline([(165, 118), (165, 100), (180, 100), (180, 104), (169, 104), (169, 118)], color=None, fill=(0, 0, 0))
        elif graphic == "white-letter":
            page.draw_rect((150, 90, 250, 130), color=None, fill=(0, 0, 0))
            for stroke in [(160, 95, 163, 120), (160, 95, 177, 98), (160, 106, 173, 109)]:
                page.draw_rect(stroke, color=None, fill=(1, 1, 1))
        elif graphic == "detached-block":
            page.draw_rect((160, 100, 200, 118), color=None, fill=(0, 0, 0))
        elif graphic == "image":
            pix = pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 16, 8), 0)
            pix.clear_with(0)
            page.insert_image((10, 10, 26, 18), pixmap=pix)
        text = native_form_text(page, printed_labels=True)
        assert ("R0C0" in (text or "")) == (graphic == "background")
        assert native_form_text(page) is None


@pytest.mark.parametrize("variant", ["field", "no_label", "short_rule", "overpaint", "white_letters", "clipped_rule", "native_title"])
def test_native_input_cell_needs_a_label_visible_value_and_independent_underline(variant):
    with pymupdf.open() as document:
        page = document.new_page()
        if variant == "overpaint":
            page.insert_text((121, 64), "earlier text")
        page.draw_rect((40, 50, 120, 70), color=None, fill=(1, 1, 1))
        page.draw_rect((120, 50, 240, 70), color=None, fill=(0.9, 0.8, 0.7))
        if variant != "no_label":
            page.insert_text((45, 64), "Type")
        page.insert_text((125, 64), "Process flow" if variant == "native_title" else "Record")
        if variant == "white_letters":
            page.draw_rect((202, 54, 204, 64), color=None, fill=(1, 1, 1))
        page.draw_rect((120, 69, 210 if variant == "short_rule" else 240, 70), color=None, fill=(0, 0, 0))
        if variant == "clipped_rule":
            # The PDF paints the nominal full-width rectangle through a triangular clip.
            xref = page.get_contents()[-1]
            document.update_stream(xref, b"q 120 772 m 240 772 l 120 790 l h W n " + document.xref_stream(xref) + b" Q")
        unread = []
        text = native_form_text(page, printed_labels=True, unread_regions=unread)
        assert text is not None
        assert (not unread) == (variant in {"field", "native_title"})
        if variant == "native_title":
            assert "Process flow" in text


def test_printed_label_search_can_exclude_a_title_on_a_blank_ruled_page():
    with pymupdf.open() as document:
        page = document.new_page()
        for x in _XS:
            page.draw_line((x, _YS[0]), (x, _YS[-1]))
        for y in _YS:
            page.draw_line((_XS[0], y), (_XS[-1], y))
        assert native_form_text(page, printed_labels=True) == ""
        assert native_form_text(page) is None
        page.draw_line((155, 98), (170, 98))
        assert native_form_text(page, printed_labels=True) is None


def test_vector_marks_stay_off_by_default(tmp_path):
    assert _convert(tmp_path, _ruled_table_pdf(circle=True)) == []
    assert _convert(tmp_path, _ruled_table_pdf(circle=True), preserve_pdf_embedded_images=True) == []


@pytest.mark.parametrize("dpi", [0, 1201])
def test_vector_graphic_dpi_is_validated(dpi):
    with pytest.raises(ValueError, match="vector_graphic_dpi"):
        validate_pdf_spec(PdfSpec(output=OutputSpec(rasterize_vector_graphics=True, vector_graphic_dpi=dpi)))
