"""Sample inspection reports use the measurement, the disposition of that item, and its own signature field."""

import json

import pytest
from audit.checkers.uaes.U01.checker import clause_1, clause_2, clause_3, clause_4
from audit.contracts import GroupContextInput
from openpyxl import Workbook, load_workbook

TITLES = ("尺寸报告", "材料报告", "功能报告", "可靠性报告")


def original(tmp_path, titles=TITLES, *, values=(10, 10.1, 9.9), result="OK", bubble=False):
    book = Workbook()
    for index, title in enumerate(titles):
        sheet = book.active if index == 0 else book.create_sheet()
        sheet.title = title
        sheet.append(["Part Number/零件号：A1", "Part Name/零件名称：壳体"])
        sheet.append(["No.", "Requirements/要求", "Actual-Value Supplier/供应商实测值", None, None, "Evaluation"])
        sheet.merge_cells("C2:E2")
        sheet.append([1, "10±0.2", *values, result])
        sheet.append(["Supplier responsible signature", None, None, "Customer"])
    if bubble:
        book.create_sheet("气泡图")
    path = tmp_path / "ISIR.xlsx"
    book.save(path)
    book.close()
    return path


def test_dimension_column_count_uses_only_columns_with_measured_values(tmp_path):
    valid = clause_1(original(tmp_path))
    assert valid.status == "PASS", valid.suggestions
    assert any(json.loads(src.locator).get("sheet") == TITLES[0] and src.excerpt == "10.1" for src in valid.evidence.sources)
    invalid = clause_1(original(tmp_path, values=(10, None, 9.9)))
    assert invalid.status == "NG" and "列数为2" in invalid.suggestions


def test_out_of_tolerance_item_needs_its_own_release_even_when_row_says_ok(tmp_path):
    path = original(tmp_path, values=(10, 11, 10))
    missing = clause_1(path)
    assert missing.status == "NG" and next(p.document for p in missing.diagnostic_points if p.kind == "missing_document") == "顾客工程批准或偏差许可"
    assert any(src.excerpt == "11" for src in missing.evidence.sources)
    unread = clause_1(path, GroupContextInput(unavailable_files={"reference": "顾客工程批准"}))
    assert unread.status == "UNABLE" and not any(p.kind in {"missing_document", "wrong_document"} for p in unread.diagnostic_points)


def test_all_four_reports_require_conforming_results_and_supplier_signatures(tmp_path):
    path = original(tmp_path)
    assert clause_2(path).status == "PASS"
    signed = clause_3(path)
    assert signed.status == "NG" and all(title in signed.suggestions for title in TITLES)
    assert all(json.loads(source.locator)["file_version_id"] == path.name for source in signed.evidence.sources)


def test_missing_reports_alone_complete_the_signature_diagnosis(tmp_path):
    path = original(tmp_path, TITLES[:2])
    book = load_workbook(path)
    for sheet in book.worksheets:
        sheet["B3"] = None
    book.save(path)
    checked = clause_3(path)
    assert checked.status == "NG" and "缺少功能报告、可靠性报告" in checked.suggestions
    assert checked.diagnostic_complete


def test_a_missing_report_and_a_measured_defect_are_both_reported(tmp_path):
    checked = clause_2(original(tmp_path, TITLES[:-1], values=(10, 12, 10), result="NG"))
    assert checked.status == "NG"
    assert all(text in checked.suggestions for text in ("缺少可靠性报告", "实测值12超出要求范围", "结果不是OK"))


def test_bubble_drawing_absent_unavailable_and_present_but_unread(tmp_path):
    missing = clause_4(original(tmp_path))
    assert missing.status == "NG" and next(p.part_number for p in missing.diagnostic_points if p.kind in {"missing_document", "wrong_document"}) == "A1"
    unread = clause_4(original(tmp_path), GroupContextInput(unavailable_files={"reference": "气泡图"}))
    assert unread.status == "UNABLE" and not any(p.kind in {"missing_document", "wrong_document"} for p in unread.diagnostic_points)
    page = clause_4(original(tmp_path, bubble=True))
    assert page.status == "UNABLE" and "ISIR内工作表“气泡图”" in page.suggestions


@pytest.mark.parametrize("clause", [clause_1, clause_2, clause_3, clause_4])
def test_unreadable_file_identifies_the_actual_clause(clause, tmp_path):
    path = tmp_path / "corrupt.xlsx"
    path.write_bytes(b"not a workbook")
    result = clause(path)
    assert result.status == "ERR" and result.suggestions.startswith(clause.identifier)


@pytest.mark.parametrize(("actual", "expected"), [((9.0, 9.0), True), ((10.0, 10.0), False), ((9.0, 10.0), None), ((6.0, 8.0), None)])
def test_closed_measurement_interval_against_open_upper_limit(actual, expected):
    from audit.tools.compare import Interval

    assert Interval(8.0, 10.0, upper_open=True).holds(*actual) is expected


@pytest.mark.parametrize("value, status", [(12, "NG"), (10, "UNABLE")])
def test_unlocated_evaluation_subcolumns_do_not_mask_measurement(tmp_path, value, status):
    from openpyxl import load_workbook

    path = original(tmp_path, values=(10, value, 10))
    book = load_workbook(path)
    sheet = book["尺寸报告"]
    sheet.merge_cells("F2:G2")
    sheet["G3"] = "其他"  # The NOK field cannot be identified in this layout.
    book.save(path)
    book.close()
    item = clause_2(path)
    assert item.status == status and "未能定位OK与NOT OK两栏" in item.suggestions
    if status == "NG":
        assert "实测值12超出要求范围" in item.suggestions
        assert any(s.excerpt == "12" and json.loads(s.locator).get("cell") == "D3" for s in item.evidence.sources)
