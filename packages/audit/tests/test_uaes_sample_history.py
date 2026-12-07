"""The change table and the delivery records have separate UAES requirements."""

import json

import pytest
from audit.checkers.uaes.U11.checker import required_columns, required_values_and_dates
from docx import Document
from openpyxl import Workbook


def history(tmp_path, title, rows):
    path = tmp_path / "history.xlsx"
    book = Workbook()
    book.active.title = title
    for row in rows:
        book.active.append(row)
    book.save(path)
    book.close()
    return path


@pytest.mark.parametrize(("last", "status"), [("更改日期", "PASS"), ("变更版本图纸时间", "PASS"), ("备注", "UNABLE"), ("联系人", "NG")])
def test_change_fields_use_written_headers_below_the_title(tmp_path, last, status):
    path = history(tmp_path, "记录", [["项目", "零件号", "修订记录", "更改原因", "时间"], ["工程更改一览表"], ["项目", "零件号", "变更说明", "变更原因", last]])
    result = required_columns(path)
    assert (result.clause_id, result.status, result.checks_performed) == ("SSH:1", status, 5)
    assert [json.loads(s.locator)["cell"] for s in result.evidence.sources] == ["A3", "B3", "C3", "D3", "E3"]


@pytest.mark.parametrize(("purpose", "status"), [("验证", "PASS"), ("TBD", "NG"), (None, "NG")])
def test_deliveries_accept_past_dates_in_either_order_and_check_each_row(tmp_path, purpose, status):
    path = history(
        tmp_path,
        "样品提交履历",
        [["试制批号", "送样件数", "送样日", "目的", "更改状态"], ["B2", 1, "2021-02-01", "工装验证", "已设变"], ["B1", 3, "2020-01-01", purpose, "未设变"], ["编制人", "张", "审核人", "刘"]],
    )
    result = required_values_and_dates(path)
    assert (result.clause_id, result.status) == ("SSH:2", status)
    if status == "PASS":
        assert "2个有效行" in result.suggestions
    else:
        assert ("占位词" if purpose is not None else "单元格空白") in result.suggestions
        assert "D3" in [json.loads(s.locator)["cell"] for s in result.evidence.sources]
        (point,) = result.diagnostic_points
        assert json.loads(point.sources[0].locator)["cell"] == "D3"
        assert point.kind == ("condition_failed" if purpose else "missing_required_field")
        assert result.diagnostic_complete


def test_word_input_has_no_table_check_count(tmp_path):
    path = tmp_path / "history.docx"
    Document().save(path)
    for check in (required_columns, required_values_and_dates):
        result = check(path)
        assert (result.status, result.checks_performed) == ("UNABLE", None)
        assert "DOCX" in result.suggestions


@pytest.mark.parametrize("unknown_first", [True, False])
def test_invalid_date_does_not_hide_a_missing_quantity(tmp_path, unknown_first):
    defect = ["A7", None, "2020-08-11", "试制", "不变"]
    unclear = ["A8", 1, "时间待核", "试制", "不变"]
    path = history(tmp_path, "送样履历", [["批次", "数量", "日期", "目的", "更改状态"], *([unclear, defect] if unknown_first else [defect, unclear])])
    result = required_values_and_dates(path)
    assert result.status == "NG"
    assert "数量" in result.suggestions and "时间待核" in result.suggestions
    sources = {json.loads(s.locator).get("cell") for s in result.evidence.sources}
    assert {"C2", "B3"} <= sources if unknown_first else {"C3", "B2"} <= sources
    assert {point.kind for point in result.diagnostic_points} == {"missing_required_field", "unread"}
