"""Written explanations on separate flow-chart pages are native evidence even when no table can be converted."""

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
    assert {(s.locator.page, s.excerpt) for s in result.evidence.sources if getattr(s.locator, "region", None)} == set(enumerate(lines, 1))


@pytest.mark.parametrize(
    "reads",
    [
        [{"box": None, "fully_examined": False}],
        [{"box": [10, 10, 200, 150], "fully_examined": True}, {"condition": "", "destination": "", "arrow": False}],
        [{"box": [10, 10, 200, 150], "fully_examined": True}, {"condition": "OK", "destination": "包装", "arrow": True}],
    ],
)
def test_unobserved_drawings_do_not_prove_absence(tmp_path, monkeypatch, reads):
    path = tmp_path / "flow.pdf"
    lines = ("不设来料检验", "不设发运控制", "无独立成品仓储段")
    with fitz.open() as doc:
        page = doc.new_page()
        for i, text in enumerate(lines):
            page.insert_text((45, 72 + i * 20), text, fontname="china-s")
        doc.save(path)
    observed = iter(reads)
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **_: next(observed))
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
        assert any(getattr(s.locator, "cell", None) == "D3" and s.excerpt == "成品码放" for s in result.evidence.sources)
    else:
        # An integrated test station drawn with the processing symbol satisfies item 4 without its counterparts: the
        # three-file correspondence is a further way to pass, not a condition (product owner, 2026-12-05).
        assert result.status == "PASS", result.suggestions
        assert "集成式测试工位" in result.suggestions


def test_every_symbol_defect_of_a_chart_is_its_own_point_and_a_fix_clears_only_its_own(tmp_path):
    from audit.checkers.uaes.U16.checker import compare_symbols
    from openpyxl import Workbook

    def chart(rows):
        path = tmp_path / "flow.xlsx"
        book = Workbook()
        book.active.title = "过程流程图"
        for row in rows:
            book.active.append(row)
        book.save(path)
        book.close()
        return compare_symbols(path)

    rows = [
        ["STP工序号", "加工", "检验", "过程描述\nProcess description"],
        ["10", "○", None, "最终检验"],
        ["20", None, None, "装配"],
        ["30", "○", None, "进货检验"],
        ["注释Notes", "○加工", "□检验"],
    ]
    result = chart(rows)
    assert result.status == "NG" and result.proof.scope.unread, result.suggestions
    found = {point.sources[0].excerpt: point.point_id.split(":")[0] for point in result.proof.proof_points() if point.kind == "scope_defect"}
    assert found == {"最终检验": "inspection-symbol", "装配": "operation-symbol", "进货检验": "inspection-symbol"}
    rows[2][1] = "○"
    result = chart(rows)
    assert result.status == "NG" and result.proof.scope.unread, result.suggestions
    assert {point.sources[0].excerpt for point in result.proof.proof_points() if point.kind == "scope_defect"} == {"最终检验", "进货检验"}


@pytest.mark.parametrize(("first_read", "last_arrow", "expected"), [(True, True, "PASS"), (False, True, "PASS"), (False, False, "UNABLE"), (True, False, "NG")])
def test_disposition_search_requires_all_pages_only_for_absence(tmp_path, monkeypatch, first_read, last_arrow, expected):
    path = tmp_path / "flow.pdf"
    with fitz.open() as doc:
        for text in ("不设来料检验", "不设发运控制", "无独立成品仓储段", "加工", "装配", "包装", "判定"):
            doc.new_page().insert_text((45, 72), text, fontname="china-s")
        doc.save(path)
    absent = {"box": None, "fully_examined": True}
    last = [{"box": [10, 10, 200, 150], "fully_examined": True}, {"condition": "NG", "destination": "隔离", "arrow": True}] if last_arrow else [absent]
    observed = iter([{"box": None, "fully_examined": first_read}, *[absent] * 5, *last])
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **kwargs: next(observed))
    result = cover_groups(path)
    assert result.status == expected, result.suggestions
    readings = result.proof.image_readings
    assert [r.frames[0].locator.page for r in readings if r.operation == "BranchSearch"] == list(range(1, 8))
    assert [(r.frames[0].locator.page, r.facts["destination"]) for r in readings if r.operation == "ArrowReading"] == ([(7, "隔离")] if last_arrow else [])
