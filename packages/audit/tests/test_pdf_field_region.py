"""Ambiguous labels cannot establish a complete seal inspection region."""

import fitz
import pytest
from audit.engine.checkers.pdf_field_region import pdf_field_region


@pytest.mark.parametrize("reverse", [False, True])
def test_multiple_company_labels_do_not_select_one_by_text_stream_order(reverse):
    with fitz.open() as document:
        page = document.new_page(width=600, height=850)
        for x in (450, 370) if reverse else (370, 450):
            page.insert_text((x, 190), "公司名称", fontname="china-s")
        assert pdf_field_region(page, {"psw_stamp_present", "psw_stamp_ending_text"}) == page.rect


def test_single_company_label_still_keeps_its_complete_focused_region():
    with fitz.open() as document:
        page = document.new_page(width=600, height=850)
        page.insert_text((370, 190), "公司名称", fontname="china-s", render_mode=3)
        page.insert_text((400, 610), "公司名称", fontname="china-s")
        page.insert_text((50, 710), "认可情况", fontname="china-s")
        region = pdf_field_region(page, {"psw_stamp_present", "psw_stamp_ending_text"})
        assert region.contains(fitz.Rect(400, 610, 570, 690))
        assert region.y0 > 500 and region.y1 < 700
