"""Sample inspection reports use the measurement, the disposition of that item, and its own signature field."""

from pathlib import Path

import fitz
import pytest
from audit.checker_core import ProofChecker, ScalarObservation, review_observations
from audit.checker_core import proof_text_reader as _proof_text_reader
from audit.checkers.uaes.U01.checker import clause_1, clause_2, clause_3, clause_4
from audit.contracts import AuditInput, GroupContextInput, RuleInput
from audit.kernel.inspection import READ
from audit.presets import customer_presets
from audit.proofs import ClauseProof, ConflictDefect, InSetExpect, Met, ScopeDefect, SupplyDefect, TargetDefect, Undetermined, UnreadGap, ValueComparison
from documents.original import Original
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


def rule_text(clause_id):
    return next(item.text for preset in customer_presets() if preset.customer == "UAES" for item in preset.clauses if item.id == clause_id)


def verification(path, clause, group):
    paths = {key: Path(value.file_url) for key, value in group.by_audit_id.items()}
    paths[path.name] = path
    return dict(
        target_version=path.name,
        allowed_versions=set(paths) | set(group.unavailable_files),
        rule_text=rule_text(clause.identifier),
        text_reader=_proof_text_reader(paths, group=group),
        field_criteria=clause.criteria_at(group.audit_at),
    )


def drawing_group(path):
    peer = AuditInput(audit_id="drawing", file_url=str(path))
    return GroupContextInput(by_doc_type={"气泡图": [peer]}, by_audit_id={"drawing": peer})


def sound(result, path, group=None):
    proof = result.proof
    assert proof is not None and not result.diagnostic_points
    clause = next(c for c in (clause_1, clause_2, clause_3, clause_4) if c.identifier == result.clause_id)
    checked = ProofChecker.verify_clause_proof(proof, **verification(path, clause, group or GroupContextInput()))
    assert checked.ok, checked.errors
    assert all(point.sources for point in proof.proof_points() if isinstance(point, ScopeDefect))
    return proof


def points(proof, key):
    return [point for point in proof.proof_points() if point.point_id.split(":")[0] == key]


def test_dimension_column_count_uses_only_columns_with_measured_values(tmp_path):
    path = original(tmp_path)
    valid = clause_1(path)
    assert valid.status == "PASS", valid.suggestions
    proof = sound(valid, path)
    assert isinstance(proof.outcomes[0], Met)
    assert any(getattr(src.locator, "sheet", None) == TITLES[0] and src.excerpt == "10.1" for src in valid.evidence.sources)
    path = original(tmp_path, values=(10, None, 9.9))
    invalid = clause_1(path)
    assert invalid.status == "NG" and "列数为2" in invalid.suggestions
    (point,) = points(sound(invalid, path), "measurement-column-count")
    assert isinstance(point, ScopeDefect) and point.rule_quote == "尺寸报告中“实测值”的列数必须为 3 或 3 的倍数"


def customer_readings(sheet, label, values):
    sheet["F2"] = label
    sheet.merge_cells("F2:G2")
    sheet["H2"], sheet["H3"] = "Evaluation", "OK"
    sheet["F3"], sheet["G3"] = values


@pytest.mark.parametrize(
    ("label", "value", "status"),
    [
        ("Actual-Value Customer 客户实测值", 10.3, "NG"),
        ("Actual-Value Customer/客户实测值", 10.2, "PASS"),
        ("顾客实测值（μm）", 10201, "NG"),
        ("Actual-Value Customer", 9.79, "NG"),
        ("客户实测值 / μm", 9800, "PASS"),
        ("客户实测值 / unknown", 10, "UNABLE"),
        ("客户实测值 (kg)", 10, "UNABLE"),
        ("客户实测值 (mm)", "10 cm", "UNABLE"),
        ("客户实测值", "待确认", "UNABLE"),
        ("客户实测值", "/", "PASS"),
        ("客户实测值 备注", 999, "PASS"),
        ("客户要求", 999, "PASS"),
    ],
)
def test_customer_readings_have_their_own_band_and_do_not_change_supplier_sampling(tmp_path, label, value, status):
    path = original(tmp_path)
    book = load_workbook(path)
    sheet = book.active
    sheet["B3"] = "10±0.2 mm"
    sheet["C2"] = "Actual-Value Supplier/供应商实测值 (mm)"
    customer_readings(sheet, label, (None, value))
    book.save(path)
    book.close()
    for clause in (clause_1, clause_2):
        proof = sound(clause(path), path)
        assert proof.status == status
        assert not points(proof, "measurement-column-count")
        if status == "NG":
            (point,) = points(proof, "measurement-outside")
            assert {s.locator.cell for s in point.sources} == {"B3", "G3", "F2"}
            assert "客户实测值" in point.observation
            assert any(isinstance(p, SupplyDefect) for p in proof.proof_points()) == (clause is clause_1)
        elif status == "UNABLE":
            (gap,) = points(proof, "measurement-unread")
            assert gap.sources[0].locator.cell == "G3"


def test_customer_readings_do_not_fill_an_empty_supplier_row(tmp_path):
    path = original(tmp_path)
    book = load_workbook(path)
    sheet = book.active
    customer_readings(sheet, "客户实测值", (10, 10))
    sheet.insert_rows(4)
    sheet["A4"], sheet["B4"], sheet["G4"], sheet["H4"] = 2, "10±0.2", 10, "OK"
    book.save(path)
    book.close()
    for clause in (clause_1, clause_2):
        proof = sound(clause(path), path)
        assert proof.status == "UNABLE"
        assert "供应商实测值" in points(proof, "measurement-unread")[0].reason


@pytest.mark.parametrize(("next_index", "mark", "status"), [(1, None, "PASS"), (2, None, "UNABLE"), (1, "OK", "UNABLE")])
def test_only_a_section_identifier_before_numbering_restarts_can_be_skipped(tmp_path, next_index, mark, status):
    path = original(tmp_path)
    book = load_workbook(path)
    sheet = book.active
    sheet.insert_rows(4, amount=2)
    sheet.merge_cells("A4:B4")
    sheet["A4"], sheet["F4"] = "AX-22-77", mark
    for column, value in enumerate((next_index, "10±0.2", 10, 10, 10, "OK"), 1):
        sheet.cell(5, column).value = value
    book.save(path)
    book.close()
    for clause in (clause_1, clause_2):
        assert sound(clause(path), path).status == status


def test_release_quotes_the_native_text_of_the_bilingual_signature_field(tmp_path):
    report = original(tmp_path)
    path = tmp_path / "release.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        for x in (40, 320, 500):
            page.draw_line((x, 30), (x, 230))
        for y in (30, 80, 130, 180, 230):
            page.draw_line((40, y), (500, y))
        page.insert_text((50, 55), "C Sample Release Report")
        page.insert_text((50, 105), "Part No.")
        page.insert_text((330, 105), "A1")
        page.insert_text((50, 155), "联合汽车电子有限公司", fontname="china-s")
        # Paint the second line before the signer/date on the first one.
        page.insert_text((50, 200), "批准：", fontname="china-s")
        page.insert_text((50, 220), "Approved by:")
        page.insert_text((95, 200), "Lee 2026-12-01")
        pdf.save(path)
    item = AuditInput(audit_id="release", file_url=str(path))
    with READ(Original(report.name, report), GroupContextInput()) as inspection:
        assert inspection.release(item, "A1") == ("A1", "", "", True)
        (signature,) = (source for source in inspection.tables.reads.sources if "Approved by" in source.excerpt)
    text = _proof_text_reader({"release": path})("release", signature.locator)
    assert signature.excerpt == text
    assert signature.excerpt.index("Approved by") < signature.excerpt.index("Lee")


def test_out_of_tolerance_item_needs_its_own_release_even_when_row_says_ok(tmp_path):
    path = original(tmp_path, values=(10, 11, 10))
    missing = clause_1(path)
    proof = sound(missing, path)
    assert missing.status == "NG"
    (absent,) = (point for point in proof.proof_points() if isinstance(point, SupplyDefect))
    assert (absent.mode, absent.document) == ("missing", "顾客工程批准或偏差许可")
    (outside,) = points(proof, "measurement-outside")
    assert [(source.locator.cell, source.excerpt) for source in outside.sources] == [("B3", "10±0.2"), ("D3", "11")]
    assert any(src.excerpt == "11" for src in missing.evidence.sources)
    group = GroupContextInput(unavailable_files={"reference": "顾客工程批准"})
    unread = clause_1(path, group)
    assert unread.status == "UNABLE" and not any(isinstance(point, SupplyDefect) for point in sound(unread, path, group).proof_points())


def test_all_four_reports_require_conforming_results_and_supplier_signatures(tmp_path):
    path = original(tmp_path)
    assert sound(clause_2(path), path).status == "PASS"
    signed = clause_3(path)
    assert signed.status == "NG" and all(title in signed.suggestions for title in TITLES)
    assert {point.point_id.split(":")[0] for point in sound(signed, path).proof_points()} == {"supplier-signature"}
    assert all(source.file_version_id == path.name for source in signed.evidence.sources)


def test_missing_reports_alone_complete_the_signature_diagnosis(tmp_path):
    path = original(tmp_path, TITLES[:2])
    book = load_workbook(path)
    for sheet in book.worksheets:
        sheet["B3"] = None
    book.save(path)
    checked = clause_3(path)
    proof = sound(checked, path)
    assert checked.status == "NG" and "缺少功能报告" in checked.suggestions and "缺少可靠性报告" in checked.suggestions
    assert {point.point_id for point in proof.proof_points()} == {"missing-report:功能报告", "missing-report:可靠性报告"}
    assert not any(isinstance(outcome, Undetermined) for outcome in proof.outcomes)


def test_a_missing_report_and_a_measured_defect_are_both_reported(tmp_path):
    path = original(tmp_path, TITLES[:-1], values=(10, 12, 10), result="NG")
    checked = clause_2(path)
    proof = sound(checked, path)
    assert checked.status == "NG"
    assert "缺少可靠性报告" in checked.suggestions
    assert {point.point_id.split(":")[0] for point in proof.proof_points()} == {"missing-report", "measurement-outside", "evaluation-not-ok"}
    # Each of the three reports present carries its own deviation and its own rejected result.
    outside = points(proof, "measurement-outside")
    assert len(outside) == 3 and all("12" in point.observation and "10±0.2" in point.observation for point in outside)
    assert {source.locator.sheet for point in outside for source in point.sources} == set(TITLES[:-1])
    # A rejected result is the cell's own value against the allowed set, not a sentence about it.
    rejected = points(proof, "evaluation-not-ok")
    assert len(rejected) == 3
    assert all(isinstance(point, TargetDefect) and point.actual == "NG" and point.source.locator.cell == "F3" for point in rejected)
    assert all(isinstance(point.expect, InSetExpect) and point.expect.evaluate("ok") and point.expect.evaluate("待确认") is None for point in rejected)


def test_bubble_drawing_absent_unavailable_and_present_but_unread(tmp_path):
    path = original(tmp_path)
    missing = clause_4(path)
    (absent,) = (point for point in sound(missing, path).proof_points() if isinstance(point, SupplyDefect))
    assert missing.status == "NG" and (absent.mode, absent.document, absent.part_number) == ("missing", "气泡图", "A1")
    group = GroupContextInput(unavailable_files={"reference": "气泡图"})
    unread = clause_4(path, group)
    assert unread.status == "UNABLE" and not any(isinstance(point, SupplyDefect) for point in sound(unread, path, group).proof_points())
    path = original(tmp_path, bubble=True)
    page = clause_4(path)
    assert page.status == "UNABLE" and "ISIR内工作表“气泡图”" in page.suggestions
    (gap,) = sound(page, path).proof_points()
    assert isinstance(gap, UnreadGap) and any(getattr(source.locator, "sheet", None) == "气泡图" for source in gap.sources)


@pytest.mark.parametrize("clause", [clause_1, clause_2, clause_3, clause_4])
def test_unreadable_file_identifies_the_actual_clause(clause, tmp_path):
    path = tmp_path / "corrupt.xlsx"
    path.write_bytes(b"not a workbook")
    result = clause(path)
    assert result.status == "ERR" and result.suggestions.startswith(clause.identifier)


@pytest.mark.parametrize("number, address", [(2, "C4"), (None, "D4")])
@pytest.mark.parametrize("clause", [clause_1, clause_2])
def test_sample_without_a_requirement_is_not_a_copy_of_the_previous_row(tmp_path, clause, number, address):
    path = original(tmp_path)
    book = load_workbook(path)
    sheet = book["尺寸报告"]
    sheet.insert_rows(4)
    sheet["A4"], sheet[address], sheet["F4"] = number, 11, "OK"
    book.save(path)
    proof = sound(clause(path), path)
    assert proof.status == "UNABLE"
    (gap,) = proof.proof_points()
    assert isinstance(gap, UnreadGap) and gap.sources[0].locator.cell == address
    sheet["B4"] = "11±0.1"
    book.save(path)
    book.close()
    assert sound(clause(path), path).status == "PASS"


def test_wrong_column_count_does_not_discharge_an_independent_deviation(tmp_path):
    path = original(tmp_path, values=(11, None, 10))
    proof = sound(clause_1(path), path)
    assert points(proof, "measurement-column-count")
    (outside,) = points(proof, "measurement-outside")
    assert {source.locator.cell for source in outside.sources} == {"B3", "C3"}
    repaired = sound(clause_1(original(tmp_path, values=(10, None, 10))), path)
    assert points(repaired, "measurement-column-count") and not points(repaired, "measurement-outside")


@pytest.mark.parametrize("layout", ["numbered", "blank", "merged", "unnumbered"])
def test_every_dimension_requirement_is_checked_independently_of_numbering(tmp_path, layout):
    path = original(tmp_path)
    book = load_workbook(path)
    sheet = book.active
    sheet.insert_rows(4, 2)
    for row, nominal in [(4, 20), (5, 30)]:
        for col, value in enumerate([row - 2, f"{nominal}±0.2", nominal, nominal, nominal, "OK"], 1):
            sheet.cell(row, col).value = value
    if layout == "merged":
        sheet.merge_cells("A3:A4")
    elif layout == "blank":
        sheet["A4"] = None
    elif layout == "unnumbered":
        for address in ("A3", "A4", "A5"):
            sheet[address] = None
    sheet.append([None, "页脚 1", 0, 0, 0])
    sheet["D4"] = 21
    book.save(path)
    for clause in (clause_1, clause_2):
        result = clause(path)
        proof = sound(result, path)
        assert proof.status == "NG"
        (outside,) = points(proof, "measurement-outside")
        assert [(s.locator.cell, s.excerpt) for s in outside.sources] == [("B4", "20±0.2"), ("D4", "21")]
        assert "20.2" in outside.observation
        read = {s.locator.cell for s in result.evidence.sources if getattr(s.locator, "sheet", "") == sheet.title}
        assert {"C3", "E3", "C4", "E4", "C5", "E5"} <= read
        if layout == "blank":
            # Genuine readings on both sides of the gap do not prove the entire report.
            partial = tuple(s for s in result.evidence.sources if s.locator.sheet == sheet.title and s.locator.cell in {"B3", "C3", "D3", "E3", "B5", "C5", "D5", "E5"})
            incomplete = ClauseProof.from_points([Met(witnesses=partial)], partial)
            frozen = verification(path, clause, GroupContextInput())
            assert incomplete.status == "PASS"
            assert not ProofChecker.verify_clause_proof(incomplete, **frozen).ok
    if layout == "unnumbered":
        sheet["D4"] = 20
        book.save(path)
        for clause in (clause_1, clause_2):
            assert sound(clause(path), path).status == "PASS"
    book.close()


@pytest.mark.parametrize("note, shared, expected", [("超差0.8", False, "PASS"), ("未超差", False, "UNABLE"), ("超差0.8", True, "UNABLE")])
def test_engineer_countersignature_is_bound_to_the_row_declaring_the_excess(tmp_path, monkeypatch, note, shared, expected):
    from io import BytesIO

    from openpyxl.drawing.image import Image as ExcelImage
    from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, TwoCellAnchor
    from PIL import Image, ImageDraw

    path = original(tmp_path)
    book = load_workbook(path)
    sheet = book.active
    sheet.insert_rows(4)
    sheet["G2"], sheet["H2"] = "顾客工程师", "备注"
    for col, value in enumerate(["20±0.2", 20, 21, 20, "OK", None, note], 2):
        sheet.cell(4, col).value = value
    buf = BytesIO()
    picture = Image.new("RGB", (24, 10), "white")
    ImageDraw.Draw(picture).line([(1, 1), (5, 8), (17, 2)], fill="black")
    picture.save(buf, format="PNG")
    image = ExcelImage(buf)
    image.anchor = TwoCellAnchor(_from=AnchorMarker(col=6, row=2 if shared else 3), to=AnchorMarker(col=6, row=3, colOff=120000, rowOff=80000))
    sheet.add_image(image)
    book.save(path)
    book.close()
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **_: dict(handwritten_signature=True, ink_seal=None, issuer=None, seal_type=None))
    result = clause_1(path)
    proof = sound(result, path)
    assert proof.status == expected
    if expected == "PASS":
        assert "第4行" in result.suggestions and "D4=21" in result.suggestions and "矛盾" in result.suggestions
    assert sound(clause_2(path), path).status == "NG"


def release_group(tmp_path, release_spec):
    release = tmp_path / "顾客工程批准.xlsx"
    book = Workbook()
    book.active.append(["UAES", "A1", "1", release_spec, "同意本次超差放行"])
    book.save(release)
    book.close()
    item = AuditInput(audit_id="release", file_url=str(release))
    return GroupContextInput(by_doc_type={"顾客工程批准": [item]}, by_audit_id={"release": item})


@pytest.mark.parametrize("code", ["not_sent", "receipt_unknown"])
def test_unresolved_release_read_is_a_technical_gap_not_a_missing_release(tmp_path, monkeypatch, code):
    from types import SimpleNamespace

    from audit.proofs import ReadFailure
    from documents.ai import AIError

    def fail(task, **kwargs):
        assert task == "uaes_ir_release"
        raise AIError(code)

    monkeypatch.setattr("audit.tools.text.get_runtime", lambda: SimpleNamespace(allow_model_tools=True))
    monkeypatch.setattr("documents.ai.run_json", fail)
    path = original(tmp_path, values=(10, 11, 10))
    group = release_group(tmp_path, "10±0.2")
    proof = sound(clause_1(path, group), path, group)
    assert proof.status == "UNABLE"
    (gap,) = proof.proof_points()
    assert isinstance(gap, UnreadGap) and gap.failure is ReadFailure(code)
    assert [reading.failure for reading in proof.text_readings] == [gap.failure]


@pytest.mark.parametrize("release_spec, status", [("20±0.2", "PASS"), (None, "UNABLE")])
@pytest.mark.parametrize("customer", [False, True])
def test_shared_number_requires_item_specific_release_and_never_waives_report_results(tmp_path, monkeypatch, release_spec, status, customer):
    path = original(tmp_path)
    book = load_workbook(path)
    sheet = book.active
    sheet.insert_rows(4)
    sheet.merge_cells("A3:A4")
    for column, value in enumerate(["20±0.2", 20, 21, 20, "OK"], 2):
        sheet.cell(4, column).value = value
    if customer:
        customer_readings(sheet, "客户实测值", (10, 10))
        sheet["D4"], sheet["F4"], sheet["G4"], sheet["H4"] = 20, 20, 21, "OK"
    book.save(path)
    book.close()
    group = release_group(tmp_path, release_spec)

    def observe(task, *, sources, result, **kwargs):
        def field(value):
            return {"source": next(key for key, text in sources.items() if text == value), "value": value}

        record = dict(
            issuer=field("UAES"), part=field("A1"), supplier=None, item=field("1"), specification=field(release_spec) if release_spec else None, statement=field("同意本次超差放行"), action="accepted"
        )
        return result.model_validate({"coverage": "complete", "decisions": [record]})

    monkeypatch.setattr("audit.checker_lib.uaes.inspection_release.read_facts", observe)
    result = clause_1(path, group)
    assert sound(result, path, group).status == status
    assert ("G4=21" if customer else "D4=21") in result.suggestions and "矛盾" in result.suggestions
    assert sound(clause_2(path, group), path, group).status == "NG"


@pytest.mark.parametrize(
    "spec, values, requirement_unit, actual_unit, status",
    [
        ("10±0.2mm", (10, 11, 10), "", "", "NG"),
        ("10±0.2 mm", ("9.8 mm", "11 mm", "10.2 mm"), "", "", "NG"),
        ("10±0.2", (9.8, 11, 10.2), "mm", "mm", "NG"),
        ("10±0.2", (9800, 11000, 10200), "mm", "μm", "NG"),
        ("10±0.2 mm", ("0.98 cm", "10000 μm", 10.2), "", "", "PASS"),
        ("10±0.2", (9.8, 10, 10.2), "mm", "毫米", "PASS"),
        ("10±0.2 mm", (10, "11 kg", 10), "", "", "UNABLE"),
        ("10±0.2 mm", (10, "11 cm", 10), "", "mm", "UNABLE"),
        ("10±0.2 mm", (10, 11, 10), "cm", "", "UNABLE"),
        ("10±0.2", (10, 11, 10), "", "unknown", "UNABLE"),
        ("40°", (40, 40, 40), "mm", "", "UNABLE"),
    ],
)
def test_dimensions_use_the_units_of_the_requirement_and_sample_fields(tmp_path, spec, values, requirement_unit, actual_unit, status):
    path = original(tmp_path)
    book = load_workbook(path)
    sheet = book.active
    sheet["B3"] = spec
    sheet["C3"], sheet["D3"], sheet["E3"] = values
    if requirement_unit:
        sheet["B2"] = f"Requirements/要求（{requirement_unit}）"
    if actual_unit:
        sheet["C2"] = f"Actual-Value Supplier/供应商实测值 ({actual_unit})"
    book.save(path)
    book.close()
    for clause in (clause_1, clause_2):
        proof = sound(clause(path), path)
        assert proof.status == status
        if status == "NG":
            (outside,) = points(proof, "measurement-outside")
            assert {s.locator.cell for s in outside.sources} == ({"B3", "D3", "B2", "C2"} if requirement_unit else {"B3", "D3"})
            assert "9.8" in outside.observation and "10.2" in outside.observation and "mm" in outside.observation
        elif status == "UNABLE":
            assert all(isinstance(point, UnreadGap) and "单位" in point.reason for point in proof.proof_points())


def measurement_proof(tmp_path, title, requirement, values, *, percent=False):
    """Keep the other three reports conforming and the supplier's evaluation at OK."""
    path = original(tmp_path)
    book = load_workbook(path)
    sheet = book[title]
    sheet["B3"] = requirement
    for column, value in enumerate(values, start=3):
        cell = sheet.cell(3, column, value)
        if percent and isinstance(value, float):
            cell.number_format = "0.00%"
    book.save(path)
    book.close()
    return sound(clause_2(path), path)


def test_yield_strength_requires_every_reading_to_exceed_the_printed_limit_despite_ok(tmp_path):
    requirement = "屈服强度(Rp0.2)〉130Mpa"
    proof = measurement_proof(tmp_path, "功能报告", requirement, (105, 153, 151))
    assert proof.status == "NG", "Rp0.2 是强度标识，限值是 130 MPa。其余两次合格不能抵消 105。"
    (outside,) = points(proof, "measurement-outside")
    assert {(s.locator.sheet, s.locator.cell, s.excerpt) for s in outside.sources} == {("功能报告", "B3", requirement), ("功能报告", "C3", "105")}
    (conflict,) = points(proof, "measurement-ok-conflict")
    assert {(s.locator.sheet, s.locator.cell) for s in conflict.sources} == {("功能报告", "B3"), ("功能报告", "C3"), ("功能报告", "F3")}


@pytest.mark.parametrize("negative", [None, "√", "NG", "待核"])
def test_reliability_conflict_requires_an_unambiguous_acceptance(tmp_path, negative):
    path = original(tmp_path)
    book = load_workbook(path)
    sheet = book["可靠性报告"]
    sheet.insert_rows(3)
    sheet.merge_cells("F2:G2")
    sheet["F3"], sheet["G3"] = "合格", "不合格"
    sheet["B4"], sheet["C4"], sheet["D4"], sheet["E4"] = "上限 10", 11, 12, 10
    sheet["F4"], sheet["G4"] = "√", negative
    book.save(path)
    book.close()
    proof = sound(clause_2(path), path)
    assert len(points(proof, "measurement-outside")) == 2
    conflicts = points(proof, "measurement-ok-conflict")
    if negative is None:
        (conflict,) = conflicts
        assert {s.locator.cell for s in conflict.sources} == {"B4", "C4", "D4", "F3", "F4"}
    else:
        assert not conflicts
        assert not proof.required_target_checks()
        if negative != "待核":
            (rejected,) = points(proof, "evaluation-not-ok")
            assert {s.locator.cell for s in rejected.sources} == {"G3", "G4"}


def test_nominal_without_tolerance_keeps_each_reading_and_its_own_requirement_pending(tmp_path):
    path = original(tmp_path)
    book = load_workbook(path)
    book.active["B3"] = 10
    book.save(path)
    book.close()
    for clause in (clause_1, clause_2):
        proof = sound(clause(path), path)
        assert proof.status == "UNABLE" and not proof.target_checks
        readings = points(proof, "measurement-unread")
        assert {tuple(s.locator.cell for s in g.sources) for g in readings} == {("D3", "B3"), ("E3", "B3")}
        assert all(g.merge_scope == "file" for g in readings)


@pytest.mark.parametrize("suffix", [" / μm", " μm"])
def test_supplier_header_qualifies_all_samples_in_the_band(tmp_path, suffix):
    path = original(tmp_path, titles=("尺寸报告",))
    book = load_workbook(path)
    book.active["B3"] = "10±0.2 mm"
    book.active["C2"] = "Actual-Value Supplier/供应商实测值" + suffix
    book.save(path)
    book.close()
    proof = sound(clause_1(path), path)
    assert {p.sources[1].locator.cell for p in points(proof, "measurement-outside")} == {"C3", "D3", "E3"}


@pytest.mark.parametrize(("caption", "expected"), [("Dimension check/尺寸检查", "NG"), ("Inspection report/检验报告", "UNABLE")])
def test_dimension_section_requires_an_unambiguous_heading(tmp_path, caption, expected):
    path = original(tmp_path, titles=("Table_1",), values=(10, 11, 10))
    book = load_workbook(path)
    sheet = book.active
    sheet["A1"] = caption
    sheet["C2"] = "Actual-Value\u00a0Supplier 供应商实测值"
    book.save(path)
    book.close()
    result = clause_1(path)
    proof = sound(result, path)
    assert result.status == expected
    assert bool(points(proof, "measurement-outside")) is (expected == "NG")


@pytest.mark.parametrize(
    "requirement, value, expected",
    [
        ("⊥ Φ0.15 A-B", 0.15, "PASS"),
        ("⊥ Φ0.15 A-B 且 ∥0.03", 0.15, "UNABLE"),
        ("Ra max 1.6 μm", 1.7, "NG"),
        ("RZmax1.6丨F", 1.6, "PASS"),
        ("Ra max 1.6 且 Rz max 1.2", 1.6, "UNABLE"),
        (10, 10, "PASS"),
        (10, "/", "NG"),
        ("10 （ 0.1/-0.2 ）", 9.8, "PASS"),
        ("10 （ 0.1/-0.2 ）", 9.79, "NG"),
        ("10 （ 0.1/0 ）mm", 10.11, "NG"),
        ("10 （ -0.2/0.1 ）", 10, "UNABLE"),
        ("10 （ 0.1/-0.2 ）另有公差", 10, "UNABLE"),
    ],
)
def test_dimension_result_needs_the_entire_standard_and_a_reading(tmp_path, requirement, value, expected):
    proof = measurement_proof(tmp_path, "尺寸报告", requirement, (value,) * 3)
    assert proof.status == expected, "不能截取第一项标准放行，也不能把空读数解释为等于名义值。"


@pytest.mark.parametrize(
    "requirement, value, status",
    [
        ("≥2000", 2000, "PASS"),
        (">2000", 2000, "NG"),
        ("上限 0.2 mm", "200 μm", "PASS"),
        ("下限: 0.2 mm", "199 μm", "NG"),
        ("小于等于 2", 2, "PASS"),
        ("大于 2", 2, "NG"),
        ("<2", 2, "NG"),
        ("2000 MIN", 1902, "NG"),
        ("max 2", -1, "PASS"),
        ("下限 ≤2", 3, "UNABLE"),
        ("上限 2 且另有公差", 3, "UNABLE"),
    ],
)
def test_one_sided_dimension_preserves_its_written_boundary(tmp_path, requirement, value, status):
    proof = measurement_proof(tmp_path, "尺寸报告", requirement, (value,) * 3)
    assert proof.status == status
    assert len(points(proof, "measurement-outside")) == (3 if status == "NG" else 0)
    assert len(points(proof, "measurement-ok-conflict")) == (1 if status == "NG" else 0)


@pytest.mark.parametrize("low, high, value, delta", [(2000, None, 2402, None), (2000, None, 1902, "低于下限 98"), (None, 2500, 2501, "高于上限 1"), (2000, 2500, 2500, None)])
def test_explicit_limits_and_checked_result_use_their_own_cells(tmp_path, low, high, value, delta):
    path = original(tmp_path)
    book = load_workbook(path)
    book.remove(book.active)
    sheet = book.create_sheet("尺寸检验表", 0)
    for area in ("A6:A7", "C6:C7", "D6:D7", "E6:E7", "F6:O6", "Q6:R6"):
        sheet.merge_cells(area)
    sheet["A6"], sheet["C6"], sheet["D6"], sheet["E6"] = "序号", "名义值", "下限(N)", "上限(N)"
    sheet["F6"], sheet["Q6"], sheet["Q7"], sheet["R7"] = "供应商实测值(N)", "判定", "合格", "不合格"
    sheet["A8"], sheet["C8"], sheet["D8"], sheet["E8"] = 1, 2200, low, high
    sheet["F8"], sheet["G8"], sheet["H8"], sheet["Q8"] = value, 2100, 2200, "√"
    book.save(path)
    book.close()
    for clause in (clause_1, clause_2):
        proof = sound(clause(path), path)
        assert proof.status == ("NG" if delta else "PASS")
        if delta:
            (outside,) = points(proof, "measurement-outside")
            assert delta in outside.observation
            (conflict,) = points(proof, "measurement-ok-conflict")
            assert "矛盾" in conflict.observation
            assert {"F8", "Q8", "D6" if low else "E6", "D8" if low else "E8"} <= {source.locator.cell for source in conflict.sources}


@pytest.mark.parametrize("requirement", ["10±0.2", "⌀10", 10])
def test_checked_dimension_without_readings_needs_an_actual_measurement(tmp_path, requirement):
    path = original(tmp_path, values=(None, "/", None))
    book = load_workbook(path)
    book["尺寸报告"]["B3"] = requirement
    book.save(path)
    book.close()
    proof = sound(clause_2(path), path)
    assert proof.status == "NG"
    (point,) = points(proof, "measurement-missing")
    assert {"B3", "F3"} <= {getattr(s.locator, "cell", None) for s in point.sources}
    assert any(getattr(s.locator, "start", None) == "C3" and s.locator.end == "E3" for s in point.sources)
    assert not points(proof, "measurement-outside")
    assert {s.locator.sheet for s in point.sources} == {"尺寸报告"}
    assert {g.sources[0].locator.sheet for g in points(proof, "measurement-unread")} == set(TITLES[1:])


def test_uncomputed_measurement_cannot_prove_an_empty_dimension(tmp_path):
    path = original(tmp_path)
    book = load_workbook(path)
    sheet = book.active
    sheet["B3"], sheet["C3"], sheet["D3"], sheet["E3"] = 10, "=5+5", None, None
    book.save(path)
    book.close()
    proof = sound(clause_2(path), path)
    assert proof.status == "UNABLE"
    assert not points(proof, "measurement-missing")


def cavity_report(tmp_path):
    path = original(tmp_path)
    book = load_workbook(path)
    book.remove(book.active)
    sheet = book.create_sheet("尺寸报告(2穴)", 0)
    for area in ("A4:A6", "B4:B6", "C4:E5", "F4:J5", "K4:O5", "P4:P5"):
        sheet.merge_cells(area)
    sheet["A4"], sheet["B4"], sheet["C4"] = "序号\nID", "样件号", "额定值\nRating Value"
    sheet["C6"], sheet["D6"], sheet["E6"] = "名义值\nDim.", "上差\nUSL", "下差\nLSL"
    sheet["F4"], sheet["K4"], sheet["P4"] = "实测值(供应商)\nPractice value(supplier)", "实测值(UAES)\nPractice value(UAES)", "结果\nResult"
    for index in range(5):
        sheet.cell(6, 6 + index, index + 1)
        sheet.cell(6, 11 + index, index + 1)
    sheet.append([8, "A31", 10, 0.2, -0.1, 9.9, 9.8, 10.2, 10, 10, 10, 10, 10, 10, 10.3, "OK"])
    book.save(path)
    book.close()
    return path


def test_numbered_cavity_report_uses_signed_offsets_and_both_parties(tmp_path):
    path = cavity_report(tmp_path)
    for clause in (clause_1, clause_2):
        proof = sound(clause(path), path)
        outside = points(proof, "measurement-outside")
        assert len(outside) == 2
        for item in outside:
            sources = {s.locator.cell for s in item.sources}
            assert {"C7", "D7", "E7", "B7"} <= sources
            assert "穴号2" in item.observation and "样件号A31" in item.observation
            assert ("供应商实测值" in item.observation and "G7" in sources) or ("客户实测值" in item.observation and "O7" in sources)


def shared_grid(tmp_path, instruction):
    from openpyxl.comments import Comment

    path = original(tmp_path)
    book = load_workbook(path)
    book.remove(book.active)
    sheet = book.create_sheet("尺寸报告", 0)
    for area in ("A5:A6", "B5:E6", "F5:O5", "P5:Q5"):
        sheet.merge_cells(area)
    sheet["A5"], sheet["B5"] = "No.", "Requirements/要求"
    sheet["F5"], sheet["P5"] = "Actual-Value Supplier/供应商实测值/Actual-Value Customer 客户实测值", "Evaluation"
    if instruction:
        sheet["F5"].comment = Comment("供应商每项测量25件，第三行的最后五个数据由客户复测。", "template")
    for index in range(10):
        sheet.cell(6, 6 + index, index + 1)
    sheet["P6"], sheet["Q6"] = "OK", "NOT OK"
    sheet["A7"], sheet["B7"] = 1, "10±0.2"
    for row in (7, 8, 9):
        sheet.cell(row, 16, "√")
        for col in range(6, 16):
            sheet.cell(row, col, 11 if row == 9 and col in (10, 11) else 10)
    book.save(path)
    book.close()
    return path


@pytest.mark.parametrize("instruction", [True, False])
def test_shared_measurement_grid_requires_the_actual_assignment_note(tmp_path, instruction):
    path = shared_grid(tmp_path, instruction)
    for clause in (clause_1, clause_2):
        proof = sound(clause(path), path)
        outside = points(proof, "measurement-outside")
        if instruction:
            assert len(outside) == 2
            for item in outside:
                cells = {s.locator.cell for s in item.sources}
                assert "B7" in cells and "F5" in cells
                assert ("供应商实测值" in item.observation and "J9" in cells) or ("客户实测值" in item.observation and "K9" in cells)
                assert "穴号" not in item.observation
        else:
            assert sum("共用实测区" in gap.reason for gap in points(proof, "measurement-unread")) == 1
            assert not outside


@pytest.mark.parametrize(("instruction", "last", "status"), [(True, None, "NG"), (True, 10, "UNABLE"), (False, None, "UNABLE")])
def test_missing_shared_dimension_requires_a_whole_known_empty_group(tmp_path, instruction, last, status):
    path = shared_grid(tmp_path, instruction)
    book = load_workbook(path)
    sheet = book.active
    sheet["B7"] = 10
    for row in sheet["F7:O9"]:
        for cell in row:
            cell.value = None
    sheet["O9"] = last
    book.save(path)
    book.close()
    result = clause_2(path)
    assert result.status == status, result.suggestions
    proof = sound(result, path)
    assert not points(proof, "measurement-outside")
    if status == "NG":
        (point,) = points(proof, "measurement-missing")
        assert any(getattr(s.locator, "start", None) == "F7" and s.locator.end == "O9" for s in point.sources)
        assert {"B7", "P7", "P8", "P9"} <= {getattr(s.locator, "cell", None) for s in point.sources}
        assert not points(proof, "measurement-unread")
    else:
        assert not points(proof, "measurement-missing")


def test_native_pdf_preserves_both_measurement_bands_and_original_regions(tmp_path):
    path = tmp_path / "dimensions.pdf"
    with fitz.open() as document:
        page = document.new_page(width=700, height=200)
        xs = [20, 68, 180, 240, 300, 360, 420, 480, 540, 660]
        for y in (20, 50, 80, 110):
            page.draw_line((20, y), (660, y))
        for col, x in enumerate(xs):
            start = 20 if col in (0, 9) else 50 if col in (1, 2, 5, 8) else 80
            page.draw_line((x, start), (x, 110))
        page.insert_text((24, 40), "Dimension Report")
        for col, label in enumerate(("No.", "要求", "供应商实测值", "", "", "客户实测值", "", "", "Evaluation")):
            if label:
                page.insert_text((xs[col] + 3, 70), label, fontsize=8, fontname="china-s" if col in (1, 2, 5) else "helv")
        for col, value in enumerate(("1", "10±0.2", "10", "9.8", "9.75", "10.25", "10.2", "10", "OK")):
            page.insert_text((xs[col] + 3, 100), value, fontsize=9)
        document.save(path)
    for clause in (clause_1, clause_2):
        proof = sound(clause(path), path)
        outside = points(proof, "measurement-outside")
        assert len(outside) == 2
        for point in outside:
            assert all(s.locator.kind in {"pdf_cell", "pdf_region"} and s.locator.page == 1 for s in point.sources)
            value = "9.75" if "供应商实测值" in point.observation else "10.25"
            assert value in point.observation and value in {s.excerpt for s in point.sources}
        assert len(points(proof, "measurement-ok-conflict")) == 1


@pytest.mark.parametrize("last, expected", [("〈0.05%", "PASS"), ("≤0.05%", "UNABLE"), ("0.05%", "NG"), (0.0005, "NG")])
def test_material_percentage_uses_excel_scale_and_the_printed_open_bound(tmp_path, last, expected):
    proof = measurement_proof(tmp_path, "材料报告", "Mg〈0.05%", (0.0001, "〈0.01%", last), percent=True)
    assert proof.status == expected, "0.05% 超差，≤0.05% 同时包含合格和超差的可能值。"
    if expected == "NG":
        (outside,) = points(proof, "measurement-outside")
        assert {(s.locator.cell, s.excerpt) for s in outside.sources} == {("B3", "Mg〈0.05%"), ("E3", str(last))}
        (conflict,) = points(proof, "measurement-ok-conflict")
        assert {s.locator.cell for s in conflict.sources} == {"B3", "E3", "F3"}


@pytest.mark.parametrize(
    "requirement, values, expected",
    [
        ("≥8且<10", (8, 9, 9.99), "PASS"),
        ("≥8且<10", (8, 9, 10), "NG"),
        ("0.8±0.1", (0.7, 0.8, 0.9), "PASS"),
        ("0.8±0.1", (0.7, 0.8, 0.9001), "NG"),
        ("压力〉130MPa", ("151 MPa", 153, 151), "PASS"),
        ("压力〉130MPa", ("151 mPa", 153, 151), "NG"),
        ("压力〉130MPa", ("151 mm", 153, 151), "UNABLE"),
        ("下限 >130 MPa", (130, 153, 151), "NG"),
        ("下限 130 MPa", (130, 153, 151), "PASS"),
        ("30 min", (29, 30, 30), "UNABLE"),
        ("压力〉130MPa，温度〈60℃", (151, 153, 151), "UNABLE"),
        ("≥8且<10或≤2", (8, 9, 1), "UNABLE"),
    ],
)
def test_functional_report_requires_an_unambiguous_range_and_compatible_units(tmp_path, requirement, values, expected):
    proof = measurement_proof(tmp_path, "功能报告", requirement, values)
    assert proof.status == expected, "每个读数须满足完整判准。不能截取某个数字或忽略冲突单位。"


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
    proof = sound(item, path)
    assert item.status == status and "未能定位OK与NOT OK两栏" in item.suggestions
    assert any(isinstance(point, UnreadGap) and "未能定位OK与NOT OK两栏" in point.reason for point in proof.proof_points())
    if status == "NG":
        (outside,) = (point for point in points(proof, "measurement-outside") if point.sources[0].locator.sheet == TITLES[0])
        assert [(s.locator.cell, s.excerpt) for s in outside.sources] == [("B3", "10±0.2"), ("D3", "12")]
        assert any(s.excerpt == "12" and getattr(s.locator, "cell", None) == "D3" for s in item.evidence.sources)


def test_measurement_and_disposition_have_separate_source_bound_lifetimes(tmp_path):
    path = original(tmp_path)
    for edits, expected in [({"D3": 12, "F3": "NG"}, {"measurement-outside", "evaluation-not-ok"}), ({"D3": 10}, {"evaluation-not-ok"}), ({"F3": "OK"}, set())]:
        book = load_workbook(path)
        for key, value in edits.items():
            book.active[key] = value
        book.save(path)
        book.close()
        result = clause_2(path)
        proof = sound(result, path)
        assert {point.point_id.split(":")[0] for point in proof.proof_points()} == expected
        for point in points(proof, "measurement-outside"):
            assert isinstance(point, ScopeDefect)
            assert [(s.locator.cell, s.excerpt) for s in point.sources] == [("B3", "10±0.2"), ("D3", "12")]
        assert (result.status == "PASS") == (not expected)


def test_located_deviation_without_an_approval_files_the_missing_document_and_the_located_deviation(tmp_path):
    path = original(tmp_path, values=(10, 10, 12))
    result = clause_1(path)
    proof = sound(result, path)
    assert result.status == "NG"
    assert [point.document for point in proof.proof_points() if isinstance(point, SupplyDefect)] == ["顾客工程批准或偏差许可"]
    (outside,) = points(proof, "measurement-outside")
    assert [source.locator.cell for source in outside.sources] == ["B3", "E3"]


def test_unrecognized_rejection_mark_points_to_nok_not_ok(tmp_path):
    path = original(tmp_path)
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
    result = clause_2(path)
    assert result.status == "UNABLE", result.suggestions
    proof = sound(result, path)
    assert not proof.target_checks
    (gap,) = proof.proof_points()
    assert isinstance(gap, UnreadGap) and gap.point_id.startswith("measurement-unread")
    assert gap.merge_scope == "clause"
    assert [(source.locator.cell, source.excerpt) for source in gap.sources] == [("G4", "不知道是否签核")]


@pytest.mark.parametrize("value", [None, "待确认"])
def test_single_evaluation_reread_requires_an_explicit_result_in_the_original(tmp_path, value):
    path = original(tmp_path)
    book = load_workbook(path)
    book["功能报告"]["F3"] = value
    book.save(path)
    book.close()
    proof = sound(clause_2(path), path)
    assert proof.status == "UNABLE"
    (gap,) = proof.proof_points()
    (check,) = proof.target_checks
    assert gap.point_id == check.point_id and gap.merge_scope == "clause"
    assert (check.locator.sheet, check.locator.cell) == ("功能报告", "F3")
    assert check.expect.evaluate("OK") is True
    assert all(check.expect.evaluate(s) is False for s in ("NG", "NOK", "Not OK"))
    reader = _proof_text_reader({path.name: path}, group=GroupContextInput())
    reviewed = review_observations(proof, [ScalarObservation(point_id=check.point_id, excerpt=value or "")], reader)
    assert reviewed.status == "UNABLE"
    assert [g.point_id for g in reviewed.scope.unread] == [gap.point_id]


def test_unknown_evaluation_cannot_be_reviewed_independently_of_an_out_of_range_reading(tmp_path):
    path = original(tmp_path)
    book = load_workbook(path)
    sheet = book["材料报告"]
    sheet["E3"], sheet["F3"] = 12, "待确认"
    book.save(path)
    book.close()
    proof = sound(clause_2(path), path)
    assert len(points(proof, "measurement-outside")) == 1
    assert not points(proof, "measurement-ok-conflict")
    (gap,) = points(proof, "measurement-unread")
    assert gap.sources[0].locator.cell == "F3" and not proof.required_target_checks()


def drawing_comparison(tmp_path, monkeypatch, inscription, report, *additional, revision=...):
    pdf_path = tmp_path / "气泡图.pdf"
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 100), "Drawing no. 1 nominal tolerance.")
        pdf.save(pdf_path)
    monkeypatch.setattr(
        "audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts",
        lambda *_a, **_kw: {
            "part": "A1",
            **({"drawing_revision": revision} if revision is not ... else {}),
            "drawing_number": None,
            "name": "壳体",
            "subject_bbox": [650, 750, 950, 950],
            "drawing": True,
            "fully_examined": True,
            "entries": [
                {"index": str(i), "cavity": None, "geometry": None, "datum": None, "bbox": [200, 200 + 100 * i, 500, 300 + 100 * i], **(text if isinstance(text, dict) else {"requirement": text})}
                for i, text in enumerate((inscription, *additional), 1)
            ],
        },
    )
    result = clause_4(report, drawing_group(pdf_path))
    return result, pdf_path


@pytest.mark.parametrize(("inscription", "status"), [("10±0.5", "NG"), ("10.00±0.20", "PASS"), ("待定", "UNABLE")])
def test_same_number_drawing_inscription_compares_the_report_specification(tmp_path, monkeypatch, inscription, status):
    report = original(tmp_path)
    result, pdf_path = drawing_comparison(tmp_path, monkeypatch, inscription, report)
    assert result.status == status, result.suggestions
    checked = sound(result, report, drawing_group(pdf_path))
    (relation,) = checked.relation_checks
    assert relation.authority_side == "left"
    assert (relation.point_id, relation.left_value, relation.right_value, relation.comparison) == ("specification:1", inscription, "10±0.2", "specification")
    points = checked.proof_points()
    if status == "PASS":
        assert not points
        return
    (point,) = points
    if status == "UNABLE":
        assert isinstance(point, UnreadGap) and point.point_id == relation.point_id
        return
    assert isinstance(point, ConflictDefect) and point.point_id == "specification:1"
    assert point.comparison == "specification" and point.authority_side == "left" and relation.binds(point)
    assert (point.left_role, point.left_value, point.right_role, point.right_value) == ("气泡图", "10±0.5", "检验报告", "10±0.2")
    assert (point.left_source.file_version_id, point.left_source.locator.kind, point.left_source.locator.page) == ("drawing", "pdf_page", 1)
    assert (point.right_source.file_version_id, point.right_source.locator.cell) == (report.name, "B3")


@pytest.mark.parametrize(
    ("reported", "baseline", "trim_excerpt", "substitute_comparison"),
    [("10", "UNABLE", False, False), ("10±0.2", "NG", False, False), ("10±0.2", "NG", True, False), ("10±0.2", "NG", False, True)],
)
def test_drawing_comparison_cannot_drop_the_tolerances_from_the_original_operands(tmp_path, monkeypatch, reported, baseline, trim_excerpt, substitute_comparison):
    report = original(tmp_path)
    book = load_workbook(report)
    book["尺寸报告"]["B3"] = reported
    book.save(report)
    book.close()
    result, drawing = drawing_comparison(tmp_path, monkeypatch, "10±0.5", report)
    assert result.status == baseline
    proof = result.proof
    (relation,) = proof.relation_checks
    assert relation.left_value == "10±0.5" and relation.right_value == reported
    right = relation.right_source.model_copy(update={"excerpt": "10"}) if trim_excerpt else relation.right_source
    truncated = relation.model_copy(update={"left_value": "10", "right_value": "10", "right_source": right})
    if substitute_comparison:
        truncated = truncated.model_copy(update={"comparison": ValueComparison.TEXT, "left_inline_label": None})
    clean_scope = proof.scope.model_copy(update={"checked": proof.scope.total, "unread": ()}) if proof.scope is not None else None
    forged = proof.model_copy(update={"relation_checks": (truncated,), "outcomes": (Met(witnesses=(truncated.left_source, right)),), "scope": clean_scope})
    assert forged.status == "PASS"
    paths = {report.name: report, "drawing": drawing}
    checked = ProofChecker.check_evidence(
        forged, target_version=report.name, allowed_versions=paths, rule_text=rule_text("IR:4"), text_reader=_proof_text_reader(paths), field_criteria=clause_4.field_criteria
    )
    assert checked.errors == (("relation_comparison_mismatch",) if substitute_comparison else ("relation_operand_mismatch",))


@pytest.mark.parametrize(("second", "status"), [("10.00±0.20", "PASS"), ("10±0.5", "NG")])
def test_drawing_checks_every_identified_cavity_for_a_shared_bubble(tmp_path, monkeypatch, second, status):
    report = original(tmp_path)
    book = load_workbook(report)
    first = book["尺寸报告"]
    first.title = "尺寸报告(1穴)"
    other = book.copy_worksheet(first)
    other.title = "尺寸报告(2穴)"
    other["B3"] = second
    book.save(report)
    book.close()

    result, drawing = drawing_comparison(tmp_path, monkeypatch, "10±0.2", report)
    assert result.status == status, result.suggestions
    checked = sound(result, report, drawing_group(drawing))
    assert [comparison.evaluate() for comparison in checked.relation_checks] == [True, status == "PASS"]
    if status == "NG":
        (conflict,) = checked.proof_points()
        assert isinstance(conflict, ConflictDefect)
        assert (conflict.right_source.locator.sheet, conflict.right_source.locator.cell) == ("尺寸报告(2穴)", "B3")
        assert "穴号 2" in conflict.field


@pytest.mark.parametrize(("inscription", "status"), [("10+0.2/-0.1", "PASS"), ("10+0.1/-0.2", "NG")])
def test_drawing_compares_each_signed_deviation_against_the_split_columns(tmp_path, monkeypatch, inscription, status):
    report = cavity_report(tmp_path)
    book = load_workbook(report)
    sheet = book.active
    sheet["A1"], sheet["B1"], sheet["A7"] = "Part Number/零件号：A1", "Part Name/零件名称：壳体", 1
    book.save(report)
    book.close()

    result, drawing = drawing_comparison(tmp_path, monkeypatch, inscription, report)
    assert result.status == status, result.suggestions
    checked = sound(result, report, drawing_group(drawing))
    if status == "NG":
        (conflict,) = checked.proof_points()
        assert {"C7", "D6", "D7", "E6", "E7"} <= {getattr(source.locator, "cell", None) for source in conflict.sources}
        assert any(source.file_version_id == "drawing" for source in conflict.sources)


@pytest.mark.parametrize(("second", "first_tolerance", "expected"), [("2", "10±0.2", "PASS"), ("3", "10±0.2", "UNABLE"), ("3", "10±0.3", "NG")])
def test_repeated_bubble_uses_only_the_drawing_mark_for_that_cavity(tmp_path, monkeypatch, second, first_tolerance, expected):
    report = original(tmp_path)
    book = load_workbook(report)
    sheet = book.active
    sheet["G2"], sheet["G3"], sheet["B3"] = "穴号", "1", first_tolerance
    sheet.insert_rows(4)
    for col, value in enumerate([1, "10±0.6", 10, 10, 10, "OK", second], 1):
        sheet.cell(4, col, value)
    book.save(report)
    book.close()
    result, drawing = drawing_comparison(tmp_path, monkeypatch, {"index": "1", "cavity": "2", "requirement": "10±0.6"}, report, {"index": "1", "cavity": "1", "requirement": "10±0.2"})
    assert result.status == expected, result.suggestions
    proof = sound(result, report, drawing_group(drawing))
    assert [(r.right_source.locator.cell, r.left_value) for r in proof.relation_checks] == [("B3", "10±0.2")] + ([("B4", "10±0.6")] if second == "2" else [])
    if second == "3":
        (gap,) = points(proof, "cavity")
        assert "G4" in {getattr(s.locator, "cell", None) for s in gap.sources}


def test_blank_optional_controls_do_not_hide_or_invent_drawing_marks(tmp_path, monkeypatch):
    report = original(tmp_path)
    book = load_workbook(report)
    book.active["G2"], book.active["H2"] = "几何公差", "基准"
    book.save(report)
    book.close()
    result, drawing = drawing_comparison(tmp_path, monkeypatch, "10±0.2", report)
    assert sound(result, report, drawing_group(drawing)).status == "PASS"


@pytest.mark.parametrize(("geometry", "datum", "status"), [("⊥0.1", "A|B", "PASS"), ("⊥0.2", "B|A", "NG"), ("", "B|A", "NG"), (None, "A|B", "UNABLE")])
def test_drawing_geometric_controls_have_their_own_sources(tmp_path, monkeypatch, geometry, datum, status):
    report = original(tmp_path)
    book = load_workbook(report)
    sheet = book.active
    sheet["G2"], sheet["H2"], sheet["G3"], sheet["H3"] = "形位公差", "基准", "⊥0.10", "A|B"
    book.save(report)
    book.close()
    result, drawing = drawing_comparison(tmp_path, monkeypatch, {"requirement": "10±0.2", "geometry": geometry, "datum": datum}, report)
    assert result.status == status, result.suggestions
    proof = sound(result, report, drawing_group(drawing))
    if datum == "B|A":
        (conflict,) = points(proof, "datum")
        assert isinstance(conflict, ScopeDefect)
        assert {"H2", "H3"} <= {getattr(s.locator, "cell", None) for s in conflict.sources}
        assert any(s.file_version_id == "drawing" and "B|A" in s.excerpt for s in conflict.sources)
    if geometry != "⊥0.1":
        (point,) = points(proof, "geometry")
        assert isinstance(point, ScopeDefect if geometry else UnreadGap)
        assert {"G2", "G3"} <= {getattr(s.locator, "cell", None) for s in point.sources}


def test_repeated_bubble_without_cavity_mapping_preserves_the_independent_conflict(tmp_path, monkeypatch):
    report = original(tmp_path)
    book = load_workbook(report)
    other = book.copy_worksheet(book["尺寸报告"])
    other.title = "尺寸报告(续)"
    other["B3"] = "10±0.5"
    book.save(report)
    book.close()

    result, drawing = drawing_comparison(tmp_path, monkeypatch, "10±0.2", report)
    assert result.status == "NG", result.suggestions
    checked = sound(result, report, drawing_group(drawing))
    assert len(points(checked, "specification")) == 1
    assert isinstance(points(checked, "cavity")[0], UnreadGap)


@pytest.mark.parametrize(("revision", "expected"), [("B", "NG"), ("A", "UNABLE"), (None, "UNABLE")])
def test_inspection_never_reports_a_dimension_conflict_against_a_different_drawing_revision(tmp_path, monkeypatch, revision, expected):
    report = original(tmp_path)
    book = load_workbook(report)
    book.active["C1"] = "图纸版本：B"
    book.active["D1"] = "表单版本：A"
    book.save(report)
    book.close()
    result, drawing = drawing_comparison(tmp_path, monkeypatch, "10±0.5", report, revision=revision)
    assert result.status == expected, result.suggestions
    (point,) = sound(result, report, drawing_group(drawing)).proof_points()
    if expected == "UNABLE":
        assert isinstance(point, UnreadGap)
        assert {source.file_version_id for source in point.sources} == {report.name, "drawing"}
        assert "版次" in point.reason
    else:
        assert isinstance(point, ConflictDefect)


def test_a_title_block_for_another_part_is_a_conflict_between_the_two_originals(tmp_path, monkeypatch):
    report = original(tmp_path)
    pdf_path = tmp_path / "气泡图.pdf"
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 100), "Drawing no. 1 nominal tolerance.")
        pdf.save(pdf_path)
    monkeypatch.setattr(
        "audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts",
        lambda *_a, **_kw: {
            "part": "B2",
            "drawing_number": None,
            "name": "壳体",
            "subject_bbox": [650, 750, 950, 950],
            "drawing": True,
            "fully_examined": True,
            "entries": [{"index": "1", "requirement": "10±0.2", "cavity": None, "geometry": None, "datum": None, "bbox": [200, 300, 500, 400]}],
        },
    )
    result = clause_4(report, drawing_group(pdf_path))
    assert result.status == "NG", result.suggestions
    (point,) = sound(result, report, drawing_group(pdf_path)).proof_points()
    assert isinstance(point, ConflictDefect) and (point.point_id, point.left_value, point.right_value) == ("part", "A1", "B2")
    assert point.authority_side is None


def test_a_dimension_conflict_does_not_discharge_another_unread_tolerance(tmp_path, monkeypatch):
    report = original(tmp_path)
    book = load_workbook(report)
    sheet = book["尺寸报告"]
    sheet.insert_rows(4)
    for column, value in enumerate([2, "8±0.1", 8, 8.1, 7.9, "OK"], 1):
        sheet.cell(4, column, value)
    book.save(report)
    book.close()
    result, drawing = drawing_comparison(tmp_path, monkeypatch, "10±0.5", report, "待定")
    assert result.status == "NG"
    proof = result.proof
    assert [pair.evaluate() for pair in proof.relation_checks] == [False, None]
    params = verification(report, clause_4, drawing_group(drawing))
    assert ProofChecker.verify_clause_proof(proof, **params).ok
    dropped = proof.model_copy(update={"outcomes": tuple(o for o in proof.outcomes if not isinstance(o, Undetermined))})
    assert dropped.status == "NG"
    assert not ProofChecker.verify_clause_proof(dropped, **params).ok


@pytest.mark.parametrize(("unclear", "gap_id"), [(None, "specification-unread:2"), ("待定", "specification:2")])
def test_drawing_number_inventory_keeps_the_conflict_and_unread_tolerance_of_shared_numbers(tmp_path, monkeypatch, unclear, gap_id):
    report = original(tmp_path)
    book = load_workbook(report)
    sheet = book["尺寸报告"]
    sheet.insert_rows(4, 2)
    for row, number in [(4, 2), (5, 4)]:
        for col, value in enumerate([number, "8±0.1", 8, 8.1, 7.9, "OK"], 1):
            sheet.cell(row, col, value)
    book.save(report)
    book.close()

    result, drawing = drawing_comparison(tmp_path, monkeypatch, "10±0.5", report, unclear, "6±0.1")
    assert result.status == "NG"
    proof = result.proof
    points_by_id = {point.point_id: point for point in proof.proof_points()}
    assert set(points_by_id) == {"missing-drawing-index:4", "missing-report-index:3", "specification:1", gap_id}
    missing_on_drawing = points_by_id["missing-drawing-index:4"].sources
    assert (missing_on_drawing[0].locator.cell, missing_on_drawing[0].excerpt, missing_on_drawing[1].file_version_id) == ("A5", "4", "drawing")
    missing_on_report = points_by_id["missing-report-index:3"].sources
    assert missing_on_report[0].excerpt == "3：6±0.1"
    assert [source.locator.cell for source in missing_on_report[1:]] == ["A3", "A4", "A5"]
    conflict = points_by_id["specification:1"]
    assert isinstance(conflict, ConflictDefect)
    assert (conflict.left_value, conflict.left_source.file_version_id, conflict.right_value, conflict.right_source.locator.cell) == ("10±0.5", "drawing", "10±0.2", "B3")
    unread = points_by_id[gap_id]
    assert isinstance(unread, UnreadGap) and unread.sources[-1].locator.cell == "B4"
    params = verification(report, clause_4, drawing_group(drawing))
    checked = ProofChecker.verify_clause_proof(proof, **params)
    assert checked.ok, checked.errors
    incomplete = proof.model_copy(update={"outcomes": proof.outcomes[:-1]})
    assert not ProofChecker.verify_clause_proof(incomplete, **params).ok


@pytest.mark.parametrize(("last", "status"), [("5", "PASS"), ("6", "NG"), ("1", "UNABLE")])
def test_bubble_inventory_includes_final_scanned_page(tmp_path, monkeypatch, last, status):
    report = original(tmp_path)
    book = load_workbook(report)
    sheet = book["尺寸报告"]
    sheet.insert_rows(4, 4)
    for index in range(2, 6):
        for col, value in enumerate([index, "10±0.2", 10, 10.1, 9.9, "OK"], 1):
            sheet.cell(index + 2, col, value)
    book.save(report)
    book.close()
    pdf_path = tmp_path / "气泡图.pdf"
    numbers = ["1", "2", "3", "4", last]
    with fitz.open() as pdf:
        for number in numbers:
            page = pdf.new_page()
            page.insert_text((50, 100), f"Drawing A1, item {number}, 10 +/- 0.2")
        scan = page.get_pixmap().tobytes("png")
        pdf.delete_page(-1)
        page = pdf.new_page()
        page.insert_image(page.rect, stream=scan)
        pdf.save(pdf_path)
    observed = iter(numbers)

    def observe(**kwargs):
        return {
            "part": "A1",
            "drawing_number": None,
            "name": "壳体",
            "subject_bbox": [50, 40, 240, 130],
            "drawing": True,
            "fully_examined": True,
            "entries": [{"index": next(observed), "requirement": "10±0.2", "cavity": None, "geometry": None, "datum": None, "bbox": [40, 70, 500, 150]}],
        }

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", observe)
    result = clause_4(report, drawing_group(pdf_path))
    assert result.status == status, result.suggestions
    proof = sound(result, report, drawing_group(pdf_path))
    if status == "PASS":
        assert {check.left_source.locator.page for check in proof.relation_checks} == {1, 2, 3, 4, 5}
    if status == "NG":
        assert any(source.locator.page == 5 for point in proof.proof_points() if isinstance(point, ScopeDefect) for source in point.sources if source.file_version_id == "drawing")


def test_drawing_response_cannot_supply_a_verdict(tmp_path, monkeypatch):
    report = original(tmp_path)
    drawing = tmp_path / "气泡图.pdf"
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 100), "Drawing A1")
        pdf.save(drawing)
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **kwargs: {"status": "PASS"})
    peer = AuditInput(audit_id="drawing", file_url=str(drawing))
    result = clause_4(report, GroupContextInput(by_doc_type={"气泡图": [peer]}, by_audit_id={"drawing": peer}))
    assert result.status == "ERR" and result.proof is None


def test_frozen_sample_quantifier_and_counting_unit_govern_the_same_report(tmp_path):
    from dataclasses import replace

    path = original(tmp_path)
    text = rule_text("IR:1")

    def run(clause, rule):
        frozen = RuleInput(rule_id="U01", rules=[dict(id="IR:1", rule_to_check=rule)])
        return clause(path, GroupContextInput(rules_by_id={path.name: frozen}))

    revised = text.replace("3 或 3", "2 或 2")
    assert run(clause_1, revised).status == "ERR"
    assert run(clause_1, text.replace("列数按", "列数逐个模穴按")).status == "ERR"
    by_two = replace(clause_1, obligations=replace(clause_1.obligations, multiple=2))
    answer = run(by_two, revised)
    assert answer.status == "NG"
    (point,) = points(answer.proof, "measurement-column-count")
    assert "2 或 2" in point.rule_quote and point.rule_quote in revised


def test_six_filled_columns_do_not_prove_three_samples_in_each_cavity(tmp_path):
    path = original(tmp_path)
    workbook = load_workbook(path)
    sheet = workbook["尺寸报告"]
    sheet.unmerge_cells("C2:E2")
    sheet["F2"] = None
    sheet.merge_cells("C2:H2")
    sheet["I2"], sheet["I3"] = "Evaluation", "OK"
    for column, cavity in enumerate((1, 1, 1, 1, 2, 2), 3):
        sheet.cell(1, column, f"样件号{column - 2} 穴号{cavity}")
        sheet.cell(3, column, 10)
    workbook.save(path)
    workbook.close()

    result = clause_1(path)
    assert result.status == "PASS"
    previous = sound(result, path)
    revised = rule_text("IR:1") + "\n\n- 在前述实测值列数要求之外，两穴零件每一模穴至少须有三件独立样件的合格读数。"
    frozen = RuleInput(rule_id="U01", rules=[dict(id="IR:1", rule_to_check=revised)])
    group = GroupContextInput(rules_by_id={path.name: frozen})
    assert clause_1(path, group).status == "ERR"
    assert not ProofChecker.verify_clause_proof(previous, **{**verification(path, clause_1, group), "rule_text": revised}).ok


@pytest.mark.parametrize(
    ("clause", "was", "now"),
    [
        (clause_1, "列数与测量件数分开核对", "各模穴另须逐件计数"),
        (clause_2, "所有实测值须", "至少一个实测值须"),
        (clause_3, "合计有一处有效印章即可，不要求每份报告各盖一处", "每份报告均须各盖一处有效印章"),
        (clause_4, "气泡图上每一个气泡号，ISIR 中须有对应尺寸项", "气泡图上多出的气泡号不必核对"),
    ],
)
def test_installing_new_rule_text_does_not_translate_a_new_inspection_scope(monkeypatch, clause, was, now):
    from audit.checker_lib.uaes import inspection_rules
    from audit.clauses import ClauseReadError, check_rule_binding

    revised = rule_text(clause.identifier).replace(was, now)
    monkeypatch.setattr(inspection_rules, "preset_clause_text", lambda customer, identifier: revised)
    with pytest.raises(ClauseReadError):
        check_rule_binding(clause.obligations, revised)
