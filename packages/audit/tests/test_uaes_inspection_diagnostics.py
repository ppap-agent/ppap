"""Business counterexamples stay tied to their operands across alternate layouts and independent repairs."""

import fitz
import pytest
from audit.checkers.uaes.U01 import checker as inspection
from audit.checkers.uaes.U02.checker import clause_1 as comparison
from audit.checkers.uaes.U03.checker import clause_1 as certificate
from audit.contracts import AuditInput, GroupContextInput
from openpyxl import Workbook, load_workbook


def reports(path):
    book = Workbook()
    for i, title in enumerate(("尺寸报告", "材料报告", "功能报告", "可靠性报告")):
        sheet = book.active if i == 0 else book.create_sheet()
        sheet.title = title
        sheet.append(["Part Number/零件号：XJ2", "Part Name/零件名称：法兰件"])
        sheet.append(["No.", "Requirements/要求", "Actual-Value Supplier/供应商实测值", None, None, "Evaluation"])
        sheet.merge_cells("C2:E2")
        sheet.append([1, "25±1", 25, 25, 25, "OK"])
        sheet.append(["Supplier responsible signature", None, None, "Customer"])
    book.save(path)
    book.close()
    return path


def points_with(result, key):
    return [point for point in result.diagnostic_points if point.point_id.split(":")[0] == key]


def test_measurement_and_disposition_have_separate_source_bound_lifetimes(tmp_path):
    path = reports(tmp_path / "report.xlsx")
    for edits, expected in [({"D3": 28, "F3": "NG"}, {"measurement-outside", "evaluation-not-ok"}), ({"D3": 25}, {"evaluation-not-ok"}), ({"F3": "OK"}, set())]:
        book = load_workbook(path)
        for key, value in edits.items():
            book.active[key] = value
        book.save(path)
        book.close()
        result = inspection.clause_2(path)
        assert {p.point_id.split(":")[0] for p in result.diagnostic_points} == expected
        for point in points_with(result, "measurement-outside"):
            assert point.kind == "condition_failed"
            assert [(s.locator.cell, s.excerpt) for s in point.sources] == [("B3", "25±1"), ("D3", "28")]
        assert (result.status == "PASS") == (not expected)


def test_same_number_drawing_inscription_mismatch_preserves_both_originals(tmp_path, monkeypatch):
    report = reports(tmp_path / "report.xlsx")
    pdf_path = tmp_path / "气泡图.pdf"
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 100), "Drawing no. 1 nominal tolerance.")
        pdf.save(pdf_path)
    monkeypatch.setattr(
        "audit.checker_lib.uaes.inspection_drawing.transcribe",
        lambda *_a, **_kw: {
            "part": "XJ2",
            "drawing_number": None,
            "name": "法兰件",
            "subject_bbox": [650, 750, 950, 950],
            "drawing": True,
            "fully_examined": True,
            "entries": [{"index": "1", "requirement": "25±2", "bbox": [200, 300, 500, 400]}],
        },
    )
    peer = AuditInput(audit_id="drawing", file_url=str(pdf_path))
    batch = GroupContextInput(by_doc_type={"气泡图": [peer]}, by_audit_id={"drawing": peer})
    result = inspection.clause_4(report, batch)
    assert result.status == "NG", result.suggestions
    (point,) = result.diagnostic_points
    assert (point.kind, point.expected, point.actual) == ("mismatch", "25±2", "25±1")
    expected, actual = [{**s.locator.model_dump(mode="json"), "file_version_id": s.file_version_id} for s in point.sources]
    assert (expected["file_version_id"], expected["kind"], expected["page"]) == ("drawing", "pdf_page", 1)
    assert (actual["file_version_id"], actual["cell"]) == (report.name, "B3")


def test_deadline_witness_is_bound_to_role_not_first_equal_date(tmp_path):
    path = tmp_path / "certificate.xlsx"
    book = Workbook()
    book.active.append(["颁发日期", "2000-03-04"])
    book.active.append(["截止日期", "2000-03-04"])
    book.save(path)
    book.close()
    result = certificate(path)
    assert result.status == "NG"
    (point,) = result.diagnostic_points
    assert [s.locator.cell for s in point.sources] == ["B2"]
    assert point.kind == "condition_failed" and "2000-03-04" in point.observation


def test_signature_and_seal_observations_need_their_own_typed_witness(tmp_path, monkeypatch):
    path = tmp_path / "comparison.xlsx"
    book = Workbook()
    book.active.append(["测量比较报告"])
    book.active.append(["供应商", "UAES技术中心", "UAES测量部门", "UAES供应商质量开发工程师"])
    for cell in ("A3", "A4"):
        book.active[cell].style = "Input"  # Empty printed entry area below the supplier role.
    book.save(path)
    book.close()

    def visual(_item, fields, witness, **_kwargs):
        for field in ("sign_0", "supplier_seal"):
            witness({"kind": "xlsx_cell", "sheet": "Sheet", "cell": "A3" if field == "sign_0" else "A4", "fact": field, "observed_value": False, "coverage": "complete"}, field, visual=True)
        return {key: False if key in {"sign_0", "sign_2", "supplier_seal"} else True for key in fields}

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", visual)
    result = comparison(path)
    assert result.status == "NG" and not result.diagnostic_complete
    assert {point.point_id for point in result.diagnostic_points} == {"sign_0", "supplier_seal"}
    for point in result.diagnostic_points:
        assert {source.locator.cell for source in point.sources} == {{"sign_0": "A3", "supplier_seal": "A4"}[point.point_id]}


@pytest.mark.parametrize(("row", "first_column"), [(10001, 1), (2, 10001)])
def test_native_comparison_finds_signer_labels_outside_pdf_search_window(tmp_path, monkeypatch, row, first_column):
    path = tmp_path / "wide-signoff.xlsx"
    book = Workbook()
    sheet = book.active
    sheet["A1"] = "测量比较报告"
    signer_cells = [sheet.cell(row, column, label).coordinate for column, label in enumerate(("供应商", "UAES技术中心", "UAES测量部门", "UAES供应商质量开发工程师"), first_column)]
    signed_cell = sheet.cell(row + 1, first_column, "签字").coordinate
    book.save(path)
    book.close()

    def visual(_item, fields, witness, **_kwargs):
        witness({"kind": "xlsx_cell", "sheet": "Sheet", "cell": signed_cell, "fact": "sign_0", "observed_value": True, "coverage": "complete"}, "签字", visual=True)
        return dict.fromkeys(fields, True)

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", visual)
    result = comparison(path)
    assert result.status == "PASS", result.suggestions
    assert not result.diagnostic_points
    assert set(signer_cells) <= {getattr(source.locator, "cell", None) for source in result.evidence.sources}


def test_unrecognized_rejection_mark_points_to_nok_not_ok(tmp_path):
    path = reports(tmp_path / "inspection.xlsx")
    book = load_workbook(path)
    sheet = book.active
    sheet.insert_rows(3)
    sheet.merge_cells("F2:G2")
    sheet["F3"] = "OK"
    sheet["G3"] = "NOT OK"
    sheet["F4"] = "√"
    sheet["G4"] = "不知道是否签核"
    book.save(path)
    book.close()

    result = inspection.clause_2(path)
    assert result.status == "UNABLE", result.suggestions
    (point,) = result.diagnostic_points
    assert point.kind == "unread"
    assert [(source.locator.cell, source.excerpt) for source in point.sources] == [("G4", "不知道是否签核")]


def test_located_deviation_does_not_establish_complete_approval_diagnostics(tmp_path):
    path = reports(tmp_path / "inspection.xlsx")
    book = load_workbook(path)
    book.active["D3"] = 30
    book.save(path)
    book.close()

    result = inspection.clause_1(path)
    assert result.status == "NG" and any(p.kind in {"missing_document", "wrong_document"} for p in result.diagnostic_points)
    (point,) = points_with(result, "measurement-outside")
    assert [source.locator.cell for source in point.sources] == ["B3", "D3"]
    assert not result.diagnostic_complete
