"""Sample inspection reports use the measurement, the disposition of that item, and its own signature field."""

import json

import pytest
from audit.checkers.uaes.U01.checker import bubble_drawing, dimension_measurements, reported_results, supplier_signatures
from audit.contracts import GroupContextInput
from openpyxl import Workbook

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
    valid = dimension_measurements(original(tmp_path))
    assert valid.status == "PASS", valid.suggestions
    assert any(json.loads(src.locator).get("sheet") == TITLES[0] and src.excerpt == "10.1" for src in valid.evidence.sources)
    invalid = dimension_measurements(original(tmp_path, values=(10, None, 9.9)))
    assert invalid.status == "NG" and "列数为2" in invalid.suggestions


def test_out_of_tolerance_item_needs_its_own_release_even_when_row_says_ok(tmp_path):
    path = original(tmp_path, values=(10, 11, 10))
    missing = dimension_measurements(path)
    assert missing.status == "NG" and missing.supply.document == "顾客工程批准或偏差许可"
    assert any(src.excerpt == "11" for src in missing.evidence.sources)
    unread = dimension_measurements(path, GroupContextInput(unavailable_files={"reference": "顾客工程批准"}))
    assert unread.status == "UNABLE" and unread.supply is None


def test_all_four_reports_require_conforming_results_and_supplier_signatures(tmp_path):
    path = original(tmp_path)
    assert reported_results(path).status == "PASS"
    signed = supplier_signatures(path)
    assert signed.status == "NG" and all(title in signed.suggestions for title in TITLES)
    assert all(json.loads(source.locator)["file_version_id"] == path.name for source in signed.evidence.sources)


def test_a_missing_report_and_a_measured_defect_are_both_reported(tmp_path):
    checked = reported_results(original(tmp_path, TITLES[:-1], values=(10, 12, 10), result="NG"))
    assert checked.status == "NG"
    assert all(text in checked.suggestions for text in ("缺少可靠性报告", "实测值12超出要求范围", "结果不是OK"))


def test_bubble_drawing_absent_unavailable_and_present_but_unread(tmp_path):
    missing = bubble_drawing(original(tmp_path))
    assert missing.status == "NG" and missing.supply.part_number == "A1"
    unread = bubble_drawing(original(tmp_path), GroupContextInput(unavailable_files={"reference": "气泡图"}))
    assert unread.status == "UNABLE" and unread.supply is None
    page = bubble_drawing(original(tmp_path, bubble=True))
    assert page.status == "UNABLE" and "ISIR内工作表“气泡图”" in page.suggestions


@pytest.mark.parametrize("clause", [dimension_measurements, reported_results, supplier_signatures, bubble_drawing])
def test_unreadable_file_identifies_the_actual_clause(clause, tmp_path):
    path = tmp_path / "corrupt.xlsx"
    path.write_bytes(b"not a workbook")
    result = clause(path)
    assert result.status == "ERR" and result.suggestions.startswith(clause.identifier)
