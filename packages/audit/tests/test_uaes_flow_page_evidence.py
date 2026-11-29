"""Written explanations on separate flow-chart pages are native evidence even when no table can be converted."""

import json

import fitz
from audit.checkers.uaes.U16.checker import cover_groups


def test_four_written_explanations_have_four_distinct_native_page_locations(tmp_path):
    path = tmp_path / "customer-notes.pdf"
    lines = ("不设来料检验", "不设发运控制", "不设独立异常处理工序", "无独立成品仓储段")
    with fitz.open() as doc:
        for text in lines:
            doc.new_page().insert_text((45, 72), text, fontname="china-s")
        doc.save(path)
    result = cover_groups(path)
    assert result.status == "PASS", result.suggestions
    assert {(json.loads(s.locator)["page"], s.excerpt) for s in result.evidence.sources if json.loads(s.locator).get("bbox")} == set(enumerate(lines, 1))
