"""The change table and the delivery records have separate UAES requirements."""

import json

import pytest
from audit.checkers.uaes.U11.checker import change_history_fields, sample_delivery_records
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


@pytest.mark.parametrize(("last", "status"), [("更改日期", "PASS"), ("备注", "UNABLE"), ("联系人", "NG")])
def test_change_fields_use_written_headers_below_the_title(tmp_path, last, status):
    path = history(tmp_path, "记录", [["项目", "零件号", "修订记录", "更改原因", "时间"], ["工程更改一览表"], ["项目", "零件号", "变更说明", "变更原因", last]])
    result = change_history_fields(path)
    assert (result.clause_id, result.status, result.checks_performed) == ("SSH:1", status, 5)
    assert [json.loads(s.locator)["cell"] for s in result.evidence.sources] == ["A3", "B3", "C3", "D3", "E3"]


@pytest.mark.parametrize(("purpose", "status"), [("验证", "PASS"), ("TBD", "NG"), (None, "NG")])
def test_deliveries_accept_past_dates_in_either_order_and_check_each_row(tmp_path, purpose, status):
    path = history(
        tmp_path,
        "样品提交履历",
        [["试制批号", "送样件数", "送样日", "目的", "更改状态"], ["B2", 1, "2021-02-01", "工装验证", "已设变"], ["B1", 3, "2020-01-01", purpose, "未设变"], ["编制人", "张", "审核人", "刘"]],
    )
    result = sample_delivery_records(path)
    assert (result.clause_id, result.status) == ("SSH:2", status)
    if status == "PASS":
        assert "2个有效行" in result.suggestions
    else:
        assert ("占位词" if purpose is not None else "单元格空白") in result.suggestions
        assert "D3" in [json.loads(s.locator)["cell"] for s in result.evidence.sources]


def test_word_input_has_no_table_check_count(tmp_path):
    path = tmp_path / "history.docx"
    Document().save(path)
    for check in (change_history_fields, sample_delivery_records):
        result = check(path)
        assert (result.status, result.checks_performed) == ("UNABLE", None)
        assert "DOCX" in result.suggestions
