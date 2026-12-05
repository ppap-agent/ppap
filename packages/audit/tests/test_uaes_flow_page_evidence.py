"""Written explanations on separate flow-chart pages are native evidence even when no table can be converted."""

import json

import fitz
import pytest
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


def test_unobserved_drawings_do_not_prove_absence(tmp_path, monkeypatch):
    path = tmp_path / "flow.pdf"
    lines = ("不设来料检验", "不设发运控制", "无独立成品仓储段")
    with fitz.open() as doc:
        page = doc.new_page()
        for i, text in enumerate(lines):
            page.insert_text((45, 72 + i * 20), text, fontname="china-s")
        doc.save(path)
    observed = iter(({"box": [10, 10, 200, 150]}, {"condition": "", "destination": "", "arrow": False}))
    monkeypatch.setattr("audit.checker_lib.uaes.process_flow.Chart.transcribe", staticmethod(lambda *_: next(observed)))
    result = cover_groups(path)
    assert result.status == "UNABLE"
    assert "异常处理" in result.suggestions


@pytest.mark.parametrize("defective", [False, True])
def test_a_missing_symbol_on_another_step_survives_an_unreadable_counterpart(tmp_path, defective):
    from audit.checkers.uaes.U16.checker import compare_symbols
    from audit.contracts import GroupContextInput
    from openpyxl import Workbook

    path = tmp_path / "flow.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "过程流程图"
    sheet.append(["STP工序号", "加工", "检验", "过程描述\nProcess description"])
    sheet.append(["10", "○", None, "气密性检测"])
    sheet.append(["20", None if defective else "○", None, "成品码放"])
    sheet.append(["注释Notes", "加工○", "检验□"])
    book.save(path)
    book.close()
    batch = GroupContextInput(unavailable_files={"not-downloaded": "潜在过程失效模式及后果分析"})
    result = compare_symbols(path, batch)
    if defective:
        assert result.status == "NG", result.suggestions
        assert "工序20" in result.suggestions and "没有过程分类符号" in result.suggestions
        assert any(json.loads(s.locator).get("cell") == "D3" and s.excerpt == "成品码放" for s in result.evidence.sources)
    else:
        # An integrated test station drawn with the processing symbol satisfies item 4 without its counterparts: the
        # three-file correspondence is a further way to pass, not a condition (product owner, 2026-12-05).
        assert result.status == "PASS", result.suggestions
        assert "集成式测试工位" in result.suggestions
