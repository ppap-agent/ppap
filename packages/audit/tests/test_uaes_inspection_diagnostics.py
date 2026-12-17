"""Business counterexamples stay tied to their operands across alternate layouts and independent repairs."""

import fitz
import pytest
from audit.checkers.uaes.U01 import checker as inspection
from audit.checkers.uaes.U02.checker import clause_1 as comparison
from audit.checkers.uaes.U03.checker import clause_1 as certificate
from audit.contracts import AuditInput, GroupContextInput
from audit.proofs import ConflictDefect, ScopeDefect, SupplyDefect, TargetDefect, UnreadGap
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
    assert result.proof is not None
    return [point for point in result.proof.proof_points() if point.point_id.split(":")[0] == key]


def test_measurement_and_disposition_have_separate_source_bound_lifetimes(tmp_path):
    path = reports(tmp_path / "report.xlsx")
    for edits, expected in [({"D3": 28, "F3": "NG"}, {"measurement-outside", "evaluation-not-ok"}), ({"D3": 25}, {"evaluation-not-ok"}), ({"F3": "OK"}, set())]:
        book = load_workbook(path)
        for key, value in edits.items():
            book.active[key] = value
        book.save(path)
        book.close()
        result = inspection.clause_2(path)
        assert result.proof is not None
        assert {p.point_id.split(":")[0] for p in result.proof.proof_points()} == expected
        for point in points_with(result, "measurement-outside"):
            assert isinstance(point, ScopeDefect)
            assert [(s.locator.cell, s.excerpt) for s in point.sources] == [("B3", "25±1"), ("D3", "28")]
        for point in points_with(result, "evaluation-not-ok"):
            assert isinstance(point, TargetDefect)
        assert (result.status == "PASS") == (not expected)


def test_same_number_drawing_inscription_mismatch_preserves_both_originals(tmp_path, monkeypatch):
    report = reports(tmp_path / "report.xlsx")
    pdf_path = tmp_path / "气泡图.pdf"
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 100), "Drawing no. 1 nominal tolerance.")
        pdf.save(pdf_path)
    monkeypatch.setattr(
        "audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts",
        lambda *_a, **_kw: {
            "part": "XJ2",
            "drawing_number": None,
            "name": "法兰件",
            "subject_bbox": [650, 750, 950, 950],
            "drawing": True,
            "fully_examined": True,
            "entries": [{"index": "1", "requirement": "25±2", "cavity": None, "geometry": None, "datum": None, "bbox": [200, 300, 500, 400]}],
        },
    )
    peer = AuditInput(audit_id="drawing", file_url=str(pdf_path))
    batch = GroupContextInput(by_doc_type={"气泡图": [peer]}, by_audit_id={"drawing": peer})
    result = inspection.clause_4(report, batch)
    assert result.status == "NG" and result.proof is not None, result.suggestions
    (point,) = result.proof.proof_points()
    assert isinstance(point, ConflictDefect) and (point.left_value, point.right_value) == ("25±2", "25±1")
    expected, actual = [{**s.locator.model_dump(mode="json"), "file_version_id": s.file_version_id} for s in (point.left_source, point.right_source)]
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
    assert result.status == "NG" and result.proof is not None
    (point,) = result.proof.proof_points()
    assert isinstance(point, ScopeDefect)
    assert [s.locator.cell for s in point.sources] == ["B2"]
    assert "2000-03-04" in point.observation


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
    assert result.status == "NG" and result.proof is not None
    defects = [point for point in result.proof.proof_points() if isinstance(point, ScopeDefect)]
    gaps = [point for point in result.proof.proof_points() if isinstance(point, UnreadGap)]
    assert {point.point_id for point in defects} == {"sign_0", "supplier_seal"}
    assert {point.point_id for point in gaps} == {"sign_1", "sign_2", "sign_3"}
    for point in defects:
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
        for field in fields:
            witness({"kind": "xlsx_cell", "sheet": "Sheet", "cell": signed_cell, "fact": field, "observed_value": True, "coverage": "complete"}, "签字", visual=True)
        return dict.fromkeys(fields, True)

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", visual)
    result = comparison(path)
    assert result.status == "PASS" and result.proof is not None, result.suggestions
    assert not result.proof.proof_points()
    assert set(signer_cells) <= {getattr(source.locator, "cell", None) for source in result.evidence.sources}


def test_comparison_read_error_retains_the_actual_read_count(tmp_path, monkeypatch):
    from audit.checker_lib.uaes.resources.measurement_comparison import SIGNERS, TITLE
    from audit.engine.rule_engine import Decision, ReadAbort
    from audit.tools.read import evidence_source
    from audit.tools.visual import VisualReading

    path = tmp_path / "comparison.xlsx"
    book = Workbook()
    book.active.append([TITLE])
    book.active.append(list(SIGNERS))
    book.save(path)
    book.close()
    # Reading a previously located cell a second time adds a read, but not a second source.
    source = evidence_source(path.name, {"kind": "xlsx_cell", "sheet": "Sheet", "cell": "A1"}, TITLE)
    reading = VisualReading({}, frozenset(), (source,))
    monkeypatch.setattr("audit.kernel.signatures.read_visual_fields", lambda *args, **kwargs: (reading, ReadAbort(Decision.ERR, "读取中断")))
    result = comparison(path)
    assert (result.status, result.checks_performed) == ("ERR", 6)
    assert len(result.evidence.sources) == 5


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
    assert result.status == "UNABLE" and result.proof is not None, result.suggestions
    (point,) = result.proof.proof_points()
    assert isinstance(point, UnreadGap)
    assert [(source.locator.cell, source.excerpt) for source in point.sources] == [("G4", "不知道是否签核")]


def test_located_deviation_does_not_establish_complete_approval_diagnostics(tmp_path):
    path = reports(tmp_path / "inspection.xlsx")
    book = load_workbook(path)
    book.active["D3"] = 30
    book.save(path)
    book.close()

    result = inspection.clause_1(path)
    assert result.status == "NG" and result.proof is not None
    assert any(isinstance(p, SupplyDefect) and p.mode == "missing" for p in result.proof.proof_points())
    (point,) = points_with(result, "measurement-outside")
    assert isinstance(point, ScopeDefect)
    assert [source.locator.cell for source in point.sources] == ["B3", "D3"]


def test_unclassified_sheet_cannot_prove_missing_report(tmp_path):
    path = tmp_path / "unknown.xlsx"
    book = Workbook()
    book.active.append(["未分类"])
    book.save(path)
    book.close()
    result = inspection.clause_1(path)
    assert result.status == "UNABLE"


def test_unlocated_measurement_cannot_borrow_its_requirement(tmp_path, monkeypatch):
    path = reports(tmp_path / "report.xlsx")
    book = load_workbook(path)
    book.active["D3"] = 28
    book.save(path)
    book.close()
    from audit.kernel import inspection as inspection_proofs

    original = inspection_proofs.cell_site
    monkeypatch.setattr(inspection_proofs, "cell_site", lambda tables, sheet, row, column: None if (row, column) == (3, 4) else original(tables, sheet, row, column))
    result = inspection.clause_2(path)
    assert result.status == "UNABLE"
    (gap,) = points_with(result, "measurement-outside")
    assert isinstance(gap, UnreadGap)
