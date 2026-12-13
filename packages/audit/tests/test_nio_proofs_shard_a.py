"""Original-backed proof checks for each migrated NIO clause."""

from __future__ import annotations

from importlib import import_module

import fitz
import pytest
from audit.checker_core import ProofChecker
from audit.checker_core import proof_text_reader as _proof_text_reader
from audit.clauses import UnreadableOriginal
from audit.contracts import GroupContextInput, RuleInput
from audit.customer_leaves import leaf_rules
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, PdfCell, PdfPage
from audit.proofs import ClauseProof, DecimalPlaces, UnreadGap
from audit.standard_suites import predefined_directory_suites
from audit.tools.carrier_proofs import decimal_places
from documents.contracts import ConversionArtifact
from documents.original import Original
from openpyxl import Workbook

_DIMENSION_HEADER = ("测点号", "坐标X", "坐标Y", "坐标Z", "名义值", "上公差", "下公差", "主要控制方向", "类型", "测量偏差值", "Part2", "IQG", "Centering", "Range", "Drawing/Section")
_SUPPLIER_HEADER = (
    "零件号",
    "单件重量",
    "材料执行标准",
    "材料类型",
    "材料牌号",
    "材料规格/尺寸",
    "材料供应商名称（包括生产地点）",
    "通过何种质量管理体系认证",
    "自制",
    "国产",
    "进口",
    "领用件",
    "完成PPAP",
)
_PLAN_HEADER = ("NO", "零件名称", "零件号", "被测参数", "基准值", "公差", "量具名称", "量具编号", "测量周期", "测量人数", "产品数量", "测量次数每人", "计划日期", "实际测量日期")
_EQUIPMENT_HEADER = ("产线/工序", "设备", "供应商", "设备型号", "利旧设备数量", "新采购设备数量", "设备通用情况", "计划到位时间", "验收结果", "整改措施", "整改计划")


def _dimension(book, failure):
    sheet = book.active
    sheet.title = "Hole&Slot"
    sheet.append(_DIMENSION_HEADER)
    sheet.append(["P1", 1, 2, 3, None, 1, -1, "X", "SC", 0.1, 0.3, None, 0.1, 0.1, "P1"])
    sheet.append(["P2", 1, 2, 3, 0, "NA", "n/a", " nD ", None, 0.1, None, None, None, None, "P2"])
    cover = book.create_sheet("Cover Sheet")
    cover.append(["零件号 Part No.", "123"])
    cover.append(["Part Name", "支架"])
    cover.append(["Project", "/"])
    cover.append(["项目阶段", "P"])
    cover.append(["Date"])
    cover.append(["2026-11-02"])
    if failure == 1:
        cover["A3"] = "Project phase only"
    changes = {2: ("D2", None), 3: ("F3", 0.5), 4: ("E2", 0.2), 5: ("I2", "[SC]"), 6: ("O2", "P999"), 7: ("K2", 1.3), 8: ("M2", 0.2), 9: ("M2", -0.67), 10: ("N2", 0.5), 11: ("N2", 0.67)}
    if failure in changes:
        coordinate, value = changes[failure]
        sheet[coordinate] = value


def _supplier(book, failure):
    sheet = book.active
    sheet.title = "材料清单"
    sheet.append(_SUPPLIER_HEADER)
    sheet.append(["P-1", 0.12, "/", "NA", "PP-T20", "2mm", "供应商A", "IATF16949", "N", "☒", "/", None, " y "])
    sheet.append([None, "0.1800", "GB", "PP", "PP-T20", "2mm", "供应商A", "/", None, "×", None, None, "Y"])
    sheet.merge_cells("A2:A3")
    sheet["B2"].number_format = "0.0000"
    changes = {1: ("B3", "0.180"), 2: ("E3", "—"), 3: ("I3", "√"), 4: ("M3", "Yes")}
    if failure in changes:
        coordinate, value = changes[failure]
        sheet[coordinate] = value


def _msa(book, failure):
    plan = book.active
    plan.title = "测量系统分析计划"
    plan.append(_PLAN_HEADER)
    plan.append([1, "支架", "P-1", "孔径", 10, "±0.1", "卡尺", "G-01", "年", 3, 10, 3, "2026-11-01", "2026-11-03"])
    book.create_sheet("MSA说明").append(["MSA 第四版"])
    summary = book.create_sheet("Summary")
    summary.append(["任务项一 测量系统分析计划&监控", "O K" if failure != 1 else "ok"])
    summary.append(["任务项二 测量系统分析报告", "OK"])
    rr = book.create_sheet("量具重复性和再现性数据")
    for start in (8, 13, 18):
        for row in range(start, start + 3):
            for col in range(3, 13):
                rr.cell(row, col, 0.01)
    rr["A23"] = "√" if failure != 4 else "■"
    rr["B23"] = "%R&R<10%:该量具可接受。"
    if failure == 2:
        plan["M2"] = None
    if failure == 3:
        rr["L20"] = None
        book.create_sheet("量具重复性和再现性数据2")["L20"] = 0.01


def _capacity(book, failure):
    sheet = book.active
    sheet.title = "产品过程CCSC特性管理清单"
    sheet.append(["工序/流程编号", "P阶段\nCpk结果", "P阶段\n结果判定"])
    sheet.append(["OP10", "nA", "达 标"])
    sheet.append([None, 1.34 if failure != 1 else 1.33, "达标" if failure != 2 else "不达标"])
    sheet.merge_cells("A2:A3")
    sheet.append([None, "", None])
    sheet.append(["OP20", 0.1, "不达标"])
    for name in ("I-MR单值移动控制图", "Xbar-R控制图", "Xbar-S控制图"):
        chart = book.create_sheet(name)
        chart.append(["短期过程能力", "Cpk", None, 1.34])
    if failure == 3:
        chart["D1"] = 1.33


def _equipment(book, failure):
    sheet = book.active
    sheet.title = "设备验收清单"
    sheet.append(["产线/工序", "设备开发", None, None, None, None, None, None, "设备验收"])
    sheet.append([None, *_EQUIPMENT_HEADER[1:]])
    sheet.merge_cells("A1:A2")
    sheet.merge_cells("B1:H1")
    sheet.merge_cells("I1:K1")
    sheet.append(["OP10", "装配机", "供应商A", "EQ-1", 0, 1, "/", "2026-11-01", " 条件通过 ", "调试", "2026-11-10"])
    sheet.append([None, "卡尺", "供应商B", "EQ-2", 1, 0, "专用", "2026-11-01", "通过", None, None])
    sheet.merge_cells("A3:A4")
    sheet.append(["编制/日期"])
    if failure == 1:
        sheet["C4"] = "nA"
    if failure == 2:
        sheet["J3"] = None


_BUILDERS = {"N01": _dimension, "N08": _supplier, "N09": _msa, "N10": _capacity, "N13": _equipment}
_CLAUSES = [pytest.param(entry, number, id=f"{entry}:{number}") for entry, count in (("N01", 11), ("N08", 4), ("N09", 4), ("N10", 3), ("N13", 2)) for number in range(1, count + 1)]


def _read_proof(original, entry, number, *, rule_text=None):
    identifier = f"{entry}:{number}"
    directory, customer = ("li", "理想") if entry.startswith("L") else ("nio", "蔚来")
    suite = next(suite for suite in predefined_directory_suites() if suite.source_path == f"{directory}/{entry}")
    function = suite.entrypoints[identifier].split(":", 1)[1]
    clause = getattr(import_module(f"audit.checkers.{directory}.{entry}.checker"), function)
    assert clause.formats == ({".xls", ".xlsx", ".xlsm", ".pdf", ".docx"} if entry.endswith("13") else {".xls", ".xlsx", ".xlsm", ".pdf"})
    frozen = leaf_rules(customer, entry)
    expected_text = next(row["rule_to_check"] for row in frozen["rules"] if row["id"] == identifier)
    if rule_text is None:
        batch = GroupContextInput()
    else:
        bound = RuleInput(rule_id="rule", type=frozen["type"], rules=[{"id": identifier, "rule_to_check": rule_text}])
        batch = GroupContextInput(rules_by_id={original.file_version_id: bound})
    proof = clause(original, batch).proof
    assert isinstance(proof, ClauseProof)
    checked = ProofChecker.verify_clause_proof(
        proof,
        target_version=original.file_version_id,
        allowed_versions=(original.file_version_id,),
        rule_text=rule_text or expected_text,
        field_criteria=clause.criteria_at(batch.audit_at),
        text_reader=_proof_text_reader({original.file_version_id: original.path}),
    )
    assert checked.ok, (proof.derive_reason(), checked.errors)
    return proof


def _save(tmp_path, entry, failure=None):
    book = Workbook()
    _BUILDERS[entry](book, failure)
    path = tmp_path / f"{entry}.xlsx"
    book.save(path)
    book.close()
    return Original("target", path)


@pytest.mark.parametrize(("entry", "number"), _CLAUSES)
@pytest.mark.parametrize("complies", [True, False], ids=["pass", "defect"])
def test_nio_clause_proof(tmp_path, entry, number, complies):
    original = _save(tmp_path, entry, None if complies else number)
    proof = _read_proof(original, entry, number)
    assert proof.status == ("PASS" if complies else "NG"), proof.derive_reason()
    assert proof.cited_sources()
    assert bool(proof.proof_points()) != complies


@pytest.mark.parametrize(
    ("rows", "status", "cells"),
    [
        ([("任务项一 测量系统分析计划", None), ("任务项二 测量系统分析报告", "OK")], "NG", ("B1", "B2")),
        ([("任务项一 测量系统分析计划", "是否完成"), (None, "O K"), ("任务项二 测量系统分析报告", "OK")], "PASS", ("B2", "B3")),
        ([("任务项一 测量系统分析计划", None), ("其他项目", "OK"), ("任务项二 测量系统分析报告", "OK")], "NG", ("B1", "B3")),
        ([("任务项一 测量系统分析计划", "=B9"), ("任务项二 测量系统分析报告", "OK")], "UNABLE", ("B1", "B2")),
    ],
)
@pytest.mark.parametrize("entry", ["L05", "N09"])
def test_msa_each_task_owns_its_completion_cell(tmp_path, entry, rows, status, cells):
    path = tmp_path / "tasks.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "Summary"
    for row in rows:
        sheet.append(row)
    book.save(path)
    book.close()

    proof = _read_proof(Original("target", path), entry, 1)
    assert proof.status == status
    assert {check.field: check.locator.cell for check in proof.target_checks} == dict(zip(("任务项一", "任务项二"), cells, strict=True))
    assert all(check.expect.allowed == ("OK",) and not check.expect.case_insensitive for check in proof.target_checks)


@pytest.mark.parametrize("entry", ["L05", "N09"])
def test_msa_unread_task_label_cannot_assign_its_status_to_the_previous_task(tmp_path, entry):
    path = tmp_path / "unread-label.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "Summary"
    sheet.append(["任务项一 测量系统分析计划", None])
    sheet.append(["=A12", "OK"])
    sheet.append(["任务项二 测量系统分析报告", "OK"])
    book.save(path)
    book.close()

    proof = _read_proof(Original("target", path), entry, 1)
    assert proof.status == "UNABLE"
    assert [(check.field, check.locator.cell) for check in proof.target_checks] == [("任务项二", "B3")]
    (gap,) = proof.proof_points()
    assert gap.kind == "unread_gap"
    assert [(source.locator.sheet, source.locator.cell) for source in gap.sources] == [("Summary", "A2")]


@pytest.mark.parametrize("change", ["other_task", "ignore_case"])
def test_n09_proof_cannot_change_the_completion_cell_or_frozen_predicate(tmp_path, change):
    from audit.checkers.nio.N09.checker import clause_1

    original = _save(tmp_path, "N09")
    proof = _read_proof(original, "N09", 1)
    first, second = proof.target_checks
    first_met, second_met = proof.outcomes
    if change == "other_task":
        first = first.model_copy(update={"locator": second.locator})
        first_met = first_met.model_copy(update={"witnesses": second_met.witnesses})
        error = "checkpoint_mismatch"
    else:
        first = first.model_copy(update={"expect": first.expect.model_copy(update={"case_insensitive": True})})
        error = "field_criterion_mismatch"
    forged = proof.model_copy(update={"outcomes": (first_met, second_met), "target_checks": (first, second)})
    verified = ProofChecker.verify_clause_proof(
        forged,
        target_version=original.file_version_id,
        allowed_versions={original.file_version_id},
        rule_text=first.rule_quote,
        text_reader=_proof_text_reader({original.file_version_id: original.path}),
        field_criteria=clause_1.field_criteria,
        review_of=proof if change == "other_task" else None,
    )
    assert not verified.ok and error in verified.errors


def test_n01_threshold_warning_and_independent_unread(tmp_path):
    book = Workbook()
    _dimension(book, None)
    book.active["M2"] = 0.33
    book.active["M3"] = -0.66
    path = tmp_path / "threshold.xlsx"
    book.save(path)
    proof = _read_proof(Original("target", path), "N01", 9)
    assert proof.status == "PASS"
    assert "P2" in proof.notes[0]
    assert len(proof.notes) == 1

    assert {check.locator.cell for check in proof.target_checks} == {"M2", "M3"}
    book.active["M2"] = None
    book.active["M3"] = "NA"
    book.save(path)
    skipped = _read_proof(Original("target", path), "N01", 9)
    assert skipped.status == "PASS" and len(skipped.target_checks) == 2

    book.active["M2"] = "#DIV/0!"
    book.active["M3"] = -0.67
    book.save(path)
    book.close()
    proof = _read_proof(Original("target", path), "N01", 9)
    assert proof.status == "NG"
    assert any(isinstance(point, UnreadGap) for point in proof.proof_points())
    assert any(source.locator == ExcelCell(sheet="Hole&Slot", cell="M3") for source in proof.cited_sources())


@pytest.mark.parametrize(
    ("leaf", "changes", "expected"),
    [
        (7, {"J2": "1.0000000005"}, "NG"),
        (7, {"J2": "1.00000"}, "PASS"),
        (7, {"J2": "测量位置2", "K2": "P10"}, "NG"),
        (7, {"E2": "名义值2"}, "UNABLE"),
        (7, {"F2": "NA", "G2": None}, "NG"),
        (8, {"F2": "0.0000000005", "G2": 0, "M2": 0}, "NG"),
        (8, {"M2": "0.12"}, "PASS"),
        (8, {"M2": "0.1200000001"}, "NG"),
        (10, {"N2": "0.08"}, "PASS"),
        (10, {"N2": "0.0799999999"}, "NG"),
        (10, {"N2": "NA"}, "UNABLE"),
        (10, {"N2": None}, "NG"),
        (10, {"F2": 1, "G2": 1, "N2": None}, "PASS"),
    ],
)
def test_measurement_formula_boundary_and_applicability(tmp_path, leaf, changes, expected):
    book = Workbook()
    _dimension(book, None)
    for cell, value in changes.items():
        book.active[cell] = value
    path = tmp_path / "measurement.xlsx"
    book.save(path)
    book.close()
    proof = _read_proof(Original("target", path), "N01", leaf)
    assert proof.status == expected, proof.derive_reason()


@pytest.mark.parametrize(
    ("number", "changes", "expected"),
    [
        (2, {"A3": "null", "B3": None}, "NG"),
        (2, {"B3": "null"}, "PASS"),
        (4, {"E2": "位置0"}, "NG"),
        (4, {"E2": "0.0000000005"}, "NG"),
        (4, {"J2": "#DIV/0!", "K2": None}, "NG"),
        (4, {"J2": "#DIV/0!", "K2": 0}, "PASS"),
        (7, {"J2": "#DIV/0!", "K2": None}, "NG"),
        (8, {"J2": "#DIV/0!", "K2": 0.2, "M2": 0.1}, "PASS"),
    ],
)
def test_measurement_uses_the_whole_cell_and_distinguishes_written_errors(tmp_path, number, changes, expected):
    book = Workbook()
    _dimension(book, None)
    for address, value in changes.items():
        book.active[address] = value
    path = tmp_path / "measurements.xlsx"
    book.save(path)
    book.close()
    assert _read_proof(Original("target", path), "N01", number).status == expected


@pytest.mark.parametrize("number", [2, 3, 4, 5, 6, 7, 8, 9, 10, 11])
def test_measurements_cannot_omit_an_additional_sheet(tmp_path, number):
    from audit.checkers.nio.N01 import checker

    book = Workbook()
    _dimension(book, None)
    path = tmp_path / "measurements.xlsx"
    book.save(path)
    first = _read_proof(Original("target", path), "N01", number)
    assert first.status == "PASS"
    second = book.copy_worksheet(book.active)
    second.title = "Surface"
    cell, value = {2: ("C2", None), 3: ("F3", 0.5), 4: ("E2", 0.2), 5: ("I2", "CC1"), 6: ("A2", "P3"), 7: ("K2", 2), 8: ("M2", 0.2), 9: ("M2", 1), 10: ("N2", 0.5), 11: ("N2", 1)}[number]
    second[cell] = value
    book.save(path)
    book.close()
    assert _read_proof(Original("target", path), "N01", number).status == "NG"
    rule = leaf_rules("蔚来", "N01")["rules"][number - 1]["rule_to_check"]
    criteria = getattr(checker, f"clause_{number}").criteria_at(GroupContextInput().audit_at)
    result = ProofChecker.verify_clause_proof(first, target_version="target", allowed_versions={"target"}, rule_text=rule, field_criteria=criteria, text_reader=_proof_text_reader({"target": path}))
    assert not result.ok


def test_measurement_formula_is_bound_to_the_row_and_the_complete_original_inputs(tmp_path):
    book = Workbook()
    _dimension(book, None)
    sheet = book.active
    sheet["F3"] = 1
    path = tmp_path / "dimension.xlsx"
    book.save(path)
    original = Original("target", path)
    proof = _read_proof(original, "N01", 8)
    (check,) = proof.target_checks
    operands = check.expect.operands
    assert {source.locator.cell for source in operands.sources()} == {"F2", "G2", "E2", "J2", "K2"}
    assert set(operands.sources()) <= set(proof.cited_sources())

    def verify(candidate, **kwargs):
        return ProofChecker.verify_clause_proof(candidate, target_version="target", allowed_versions={"target"}, rule_text=check.rule_quote, text_reader=_proof_text_reader({"target": path}), **kwargs)

    other_row = operands.upper.model_copy(update={"locator": ExcelCell(sheet=sheet.title, cell="F3")})
    wrong_basis = operands.model_copy(update={"upper": other_row})
    wrong_check = check.model_copy(update={"expect": check.expect.model_copy(update={"operands": wrong_basis})})
    candidate = proof.model_copy(update={"target_checks": (wrong_check,)})
    assert "measurement_formula_operand_mismatch" in verify(candidate).errors
    assert "checkpoint_mismatch" in verify(candidate, review_of=proof).errors

    sheet["F2"] = 10
    book.save(path)
    book.close()
    # The single character in the excerpt still exists in '10'.
    assert "measurement_formula_bounds_mismatch" in verify(proof).errors


def test_measurement_formula_needs_original_cell_locations_in_a_pdf(tmp_path, monkeypatch):
    original = tmp_path / "measurement.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((50, 50), "P1 X 1 -1 0.1 0.3")
        document.save(original)

    def convert(*_args, **_kwargs):
        from tempfile import NamedTemporaryFile

        book = Workbook()
        _dimension(book, None)
        book.active.delete_rows(3)
        with NamedTemporaryFile(dir=tmp_path, suffix=".xlsx", delete=False) as output:
            book.save(output)
        book.close()
        return ConversionArtifact(success=True, xlsx_path=output.name, temp_files=[output.name])

    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", convert)
    proof = _read_proof(Original("target", original), "N01", 8)
    assert proof.status == "UNABLE"
    assert proof.proof_points() and all(isinstance(point, UnreadGap) for point in proof.proof_points())
    assert any(isinstance(source.locator, PdfPage) for source in proof.cited_sources())


def test_n01_proof_uses_bound_rule_text(tmp_path):
    original = _save(tmp_path, "N01", 1)
    proof = _read_proof(original, "N01", 1, rule_text="封面的项目字段必须填写。")
    assert proof.status == "NG"
    assert proof.proof_points()[0].rule_quote == "封面的项目字段必须填写。"


@pytest.mark.parametrize(("weight", "heading", "expected"), [(3.1897, "单件重量", "PASS"), (3.189, "单件重量", "NG"), (3.1897, "无关字段", "UNABLE")])
def test_n08_pdf_uses_carrier_conversion_and_original_location(tmp_path, monkeypatch, native_table_pdf, weight, heading, expected):
    source = tmp_path / "original.pdf"
    regions = native_table_pdf(source, [("零件号", heading), ("PART-001", str(weight))])
    converted = tmp_path / "table.xlsx"
    auxiliary = tmp_path / "table.html"

    def convert(file_ref, *, enable_cache, doc_type):
        assert file_ref.location == str(source)
        assert enable_cache
        assert doc_type is PpapDocumentType.SUB_SUPPLIER_LIST
        book = Workbook()
        book.active.title = "材料产品及分供方清单"
        book.active.append(["零件号", "单件重量"])
        book.active.append(["PART-001", weight])
        book.save(converted)
        book.close()
        auxiliary.write_text("conversion receipt")

        return ConversionArtifact(success=True, xlsx_path=str(converted), temp_files=[str(converted), str(auxiliary)], cell_regions={0: regions})

    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", convert)
    proof = _read_proof(Original("target", source), "N08", 1)
    assert proof.status == expected
    if expected == "NG":
        assert "单件重量必须是四位小数格式" in proof.derive_reason()
    if expected != "UNABLE":
        assert any(witness.locator == PdfCell(page=1, row=2, column=2) and witness.excerpt == str(weight) for witness in proof.cited_sources())
    assert not converted.exists()
    assert not auxiliary.exists()


def test_n08_graphic_over_a_status_keeps_the_other_parts_failure(tmp_path):
    from openpyxl.drawing.image import Image
    from PIL import Image as Bitmap

    path = tmp_path / "supplier.xlsx"
    image_path = tmp_path / "status.png"
    Bitmap.new("RGB", (8, 8), "black").save(image_path)
    book = Workbook()
    _supplier(book, 4)
    book.active["M2"] = None
    book.active.add_image(Image(image_path), "M2")
    book.save(path)
    book.close()

    proof = _read_proof(Original("target", path), "N08", 4)
    assert proof.status == "NG"
    (defect,) = (p for p in proof.proof_points() if p.kind == "target_defect")
    (gap,) = (p for p in proof.proof_points() if p.kind == "unread_gap")
    assert defect.source.locator.cell == "M3"
    assert [source.locator.cell for source in gap.sources] == ["M2"]


def test_n08_note_between_parts_does_not_hide_the_next_weight(tmp_path):
    book = Workbook()
    sheet = book.active
    sheet.title = "分供清单"
    for row in [("序号", "零件号", "单件重量"), (1, "A-1", 0.5555), ("注：下面是另一规格", None, None), (2, "B-2", 0.125)]:
        sheet.append(row)
    sheet.merge_cells("A3:C3")
    sheet.append(("供应商签字", None, None))
    sheet.merge_cells("A5:C5")
    path = tmp_path / "sectioned.xlsx"
    book.save(path)
    book.close()

    proof = _read_proof(Original("target", path), "N08", 1)
    assert proof.status == "NG"
    assert {source.locator for point in proof.outcomes if point.kind == "violated" for source in point.defect.sources} == {ExcelCell(sheet="分供清单", cell="C4")}


@pytest.mark.parametrize(
    ("number", "fields", "expected"),
    [
        (1, {"A4": "None", "B4": 0.125}, "NG"),
        (2, {"E3": "null"}, "PASS"),
        (3, {"I3": "N/A"}, "NG"),
        (4, {"J3": "null", "M3": "No"}, "NG"),
    ],
)
def test_n08_uses_the_placeholders_of_each_frozen_field(tmp_path, number, fields, expected):
    book = Workbook()
    _supplier(book, None)
    for cell, value in fields.items():
        book.active[cell] = value
    path = tmp_path / "field-placeholders.xlsx"
    book.save(path)
    book.close()
    assert _read_proof(Original("target", path), "N08", number).status == expected


def test_n13_corrupt_original_is_a_read_error(tmp_path):
    path = tmp_path / "equipment.docx"
    path.write_bytes(b"not a Word archive")
    clause = import_module("audit.checkers.nio.N13.checker").clause_1
    with pytest.raises(UnreadableOriginal):
        clause.check(Original("target", path), GroupContextInput())


@pytest.mark.parametrize(
    ("value", "number_format", "places"),
    [("0.1200", "General", 4), (0.12, "0.0000", 4), (0.1201, "0.00000", 4), (0.12, "0.00000", 2), ("-", "0.0000", None), (0.12, "0.0000%", 2)],
)
def test_n08_weight_precision(value, number_format, places):
    assert decimal_places(value, number_format, DecimalPlaces(4, "numeric_cell")) == places


@pytest.mark.parametrize(("stage", "expected"), [("P阶段", "PASS"), ("EP阶段", "NG")])
def test_n10_binds_only_the_requested_phase(tmp_path, stage, expected):
    book = Workbook()
    sheet = book.active
    sheet.title = "产品过程CCSC特性管理清单"
    sheet.append(("工序/流程编号", "PP阶段 Cpk结果", f"{stage} Cpk结果", "SOP阶段 Cpk结果", "PP阶段 结果判定", f"{stage} 结果判定", "SOP阶段 结果判定"))
    sheet.append(("OP10", 0.60, 1.50, 1.90, "不达标", "达标", "达标"))
    path = tmp_path / "stages.xlsx"
    book.save(path)
    book.close()

    for number, cell in [(1, "C2"), (2, "F2")]:
        proof = _read_proof(Original("target", path), "N10", number)
        assert proof.status == expected
        if expected == "PASS":
            assert {check.locator for check in proof.target_checks} == {ExcelCell(sheet=sheet.title, cell=cell)}


@pytest.mark.parametrize("number", [1, 3])
@pytest.mark.parametrize(("cpk", "expected"), [(1.33, "NG"), (1.34, "PASS"), (1.50, "PASS"), ("待定", "NG"), ("na", "PASS"), ("1_5", "NG"), ("1.50无量纲", "NG"), ("1.50E+0", "PASS")])
def test_n10_published_cpk_requirement_and_checker_agree(tmp_path, number, cpk, expected):
    from decimal import Decimal

    from audit.checker_lib.nio.proof_shard_a import CAPACITY_CHARTS

    clause_id = f"N10:{number}"
    wording = next(rule["rule_to_check"] for rule in leaf_rules("蔚来", "N10")["rules"] if rule["id"] == clause_id)
    book = Workbook()
    _capacity(book, None)
    book.active["B3"] = cpk
    for chart in CAPACITY_CHARTS:
        book[chart]["D1"] = cpk
    path = tmp_path / "capability.xlsx"
    book.save(path)
    book.close()

    proof = _read_proof(Original("target", path), "N10", number)
    assert proof.status == ("NG" if number == 3 and cpk == "na" else expected)
    locations = {(c.locator.sheet, c.locator.cell) for c in proof.target_checks}
    assert locations == ({("产品过程CCSC特性管理清单", "B2"), ("产品过程CCSC特性管理清单", "B3")} if number == 1 else {(chart, "D1") for chart in CAPACITY_CHARTS})
    for check in proof.target_checks:
        assert check.rule_quote == wording
        assert check.expect.lower == Decimal("1.33") and not check.expect.lower_inclusive
        assert check.expect.upper is None


def test_n10_binds_cpk_within_short_term_capability_block_and_only_the_frozen_window(tmp_path):
    from audit.checker_lib.nio.proof_shard_a import CAPACITY_CHARTS

    # 1. A long-term capability Cpk (1.80) above "短期过程能力" must not mask a failing short-term Cpk (1.00).
    wb = Workbook()
    wb.remove(wb.active)
    for chart in CAPACITY_CHARTS:
        ws = wb.create_sheet(chart)
        ws["B2"], ws["B3"], ws["C3"] = "长期过程能力", "Cpk", 1.80
        ws["B10"], ws["B11"], ws["C11"] = "短期过程能力", "Cpk", 1.00
    masked_path = tmp_path / "n10_block.xlsx"
    wb.save(masked_path)
    wb.close()
    assert _read_proof(Original("target", masked_path), "N10", 3).status == "NG"

    # 2. The frozen section ends at row 80. A short-term header below it cannot qualify.
    wb2 = Workbook()
    wb2.remove(wb2.active)
    for chart in CAPACITY_CHARTS:
        ws = wb2.create_sheet(chart)
        ws["A1"] = chart
        ws["B81"], ws["B82"], ws["C82"] = "短期过程能力", "Cpk", 1.67
    trunc_path = tmp_path / "n10_trunc.xlsx"
    wb2.save(trunc_path)
    wb2.close()
    assert _read_proof(Original("target", trunc_path), "N10", 3).status == "NG"


@pytest.mark.parametrize("sibling", [False, True])
def test_n10_chart_checks_every_cell_in_the_frozen_window_and_allows_separate_chart_sheets(tmp_path, sibling):
    from audit.checker_lib.nio.proof_shard_a import CAPACITY_CHARTS

    book = Workbook()
    book.remove(book.active)
    for chart in CAPACITY_CHARTS:
        sheet = book.create_sheet(chart)
        sheet["A1"] = "短期过程能力"
        values = book.create_sheet(chart + "(2)") if sibling else sheet
        values["AN80"], values["AT80"] = "Cpk", 1.50
    path = tmp_path / "within-window.xlsx"
    book.save(path)
    book.close()
    proof = _read_proof(Original("target", path), "N10", 3)
    assert proof.status == "PASS"
    assert {check.locator for check in proof.target_checks} == {ExcelCell(sheet=chart + ("(2)" if sibling else ""), cell="AT80") for chart in CAPACITY_CHARTS}


def test_n10_chart_uses_the_first_written_value_even_if_it_is_not_numeric(tmp_path):
    from audit.checker_lib.nio.proof_shard_a import CAPACITY_CHARTS

    book = Workbook()
    _capacity(book, None)
    for chart in CAPACITY_CHARTS:
        book[chart]["C1"] = "none"
    path = tmp_path / "first-value.xlsx"
    book.save(path)
    book.close()

    proof = _read_proof(Original("target", path), "N10", 3)
    assert proof.status == "NG"
    assert {check.locator for check in proof.target_checks} == {ExcelCell(sheet=chart, cell="C1") for chart in CAPACITY_CHARTS}


def test_n01_readable_header_cannot_make_a_bound_centering_value_unread(tmp_path):
    from audit.checker_core import proof_text_reader
    from audit.customer_leaves import leaf_rules
    from audit.proofs import Met, Undetermined

    path = tmp_path / "dimensions.xlsx"
    book = Workbook()
    _dimension(book, None)
    book.active["M2"], book.active["M3"] = 0.33, -0.66
    book.save(path)
    book.close()
    baseline = _read_proof(Original("target", path), "N01", 9)
    first, second = baseline.target_checks
    (header,) = first.unit_sources
    assert baseline.status == "PASS" and header.locator.cell == "M1" and header.excerpt == "Centering"
    assert (first.locator.cell, second.locator.cell) == ("M2", "M3")
    last_value = next(source for source in baseline.cited_sources() if source.locator == second.locator)
    gap = UnreadGap(point_id=first.point_id, scope_label=first.field, reason="第一行 Centering 无法读取", sources=(header,))
    proposed = ClauseProof(outcomes=(Undetermined(gap=gap), Met(witnesses=(last_value, *second.unit_sources), summary="第二行 Centering 符合要求")))
    rule = next(rule["rule_to_check"] for rule in leaf_rules("蔚来", "N01")["rules"] if rule["id"] == "N01:9")
    checked = ProofChecker.verify_clause_proof(proposed, target_version="target", allowed_versions={"target"}, rule_text=rule, text_reader=proof_text_reader({"target": path}), review_of=baseline)
    assert not checked.ok


@pytest.mark.parametrize(("value", "fmt"), [("0.12", "0.0000"), (0.12, '0.00".0000"'), (0.12, "0.00;0.0000")])
def test_supplier_number_format_cannot_add_digits_to_text_or_other_sections(tmp_path, value, fmt):
    book = Workbook()
    _supplier(book, None)
    book.active["B2"].value = value
    book.active["B2"].number_format = fmt
    path = tmp_path / "precision.xlsx"
    book.save(path)
    book.close()
    assert _read_proof(Original("target", path), "N08", 1).status == "NG"


@pytest.mark.parametrize("entry", ["L05", "N09"])
@pytest.mark.parametrize("number", [1, 2, 3, 4])
def test_msa_host_reselects_all_required_cells(tmp_path, entry, number):
    book = Workbook()
    _msa(book, None)
    if entry == "L05":
        del book["MSA说明"]
        book["Summary"]["A1"] = "任务项一 测量系统分析计划"
    path = tmp_path / "msa.xlsx"
    book.save(path)
    original = Original("target", path)
    proof = _read_proof(original, entry, number)
    assert proof.status == "PASS"
    if number == 1:
        book["Summary"]["A1"] = "无关任务"
    elif number == 2:
        book.active.append(["2"])
    elif number == 3 and entry == "L05":
        book.create_sheet("量具重复性和再现性数据2")["L20"] = 1
    else:
        book["量具重复性和再现性数据"]["L20" if number == 3 else "B23"] = None
    changed = tmp_path / "changed.xlsx"
    book.save(changed)
    book.close()
    assert _read_proof(Original("target", changed), entry, number).status == "NG"
    _reject_old_proof(proof, changed, entry, number)


@pytest.mark.parametrize("entry", ["L13", "N13"])
@pytest.mark.parametrize(("number", "missing"), [(1, "C4"), (2, "I3"), (2, "J3")])
def test_additional_equipment_sheet_cannot_be_omitted(tmp_path, entry, number, missing):
    book = Workbook()
    _equipment(book, None)
    path = tmp_path / "first.xlsx"
    book.save(path)
    proof = _read_proof(Original("target", path), entry, number)
    assert proof.status == "PASS"
    extra = book.copy_worksheet(book.active)
    extra.title = "第二张设备开发计划"
    extra[missing] = None
    changed = tmp_path / "added.xlsx"
    book.save(changed)
    book.close()
    assert _read_proof(Original("target", changed), entry, number).status == "NG"
    _reject_old_proof(proof, changed, entry, number)


@pytest.mark.parametrize(("entry", "status"), [("L13", "NG"), ("N13", "PASS")])
def test_unassigned_equipment_follows_the_frozen_row_scope(tmp_path, entry, status):
    book = Workbook()
    _equipment(book, None)
    sheet = book.active
    sheet.insert_rows(5)
    sheet["B5"] = "备用设备"
    path = tmp_path / "unassigned.xlsx"
    book.save(path)
    book.close()
    assert _read_proof(Original("target", path), entry, 1).status == status


def _reject_old_proof(proof, changed, entry, number):
    customer, package = ("理想", "li") if entry.startswith("L") else ("蔚来", "nio")
    clause = getattr(import_module(f"audit.checkers.{package}.{entry}.checker"), f"clause_{number}")
    rule = next(row["rule_to_check"] for row in leaf_rules(customer, entry)["rules"] if row["id"] == clause.identifier)
    checked = ProofChecker.verify_clause_proof(
        proof,
        target_version="target",
        allowed_versions=("target",),
        rule_text=rule,
        text_reader=_proof_text_reader({"target": changed}),
        field_criteria=clause.obligations,
    )
    assert "selected_field_mismatch" in checked.errors


@pytest.mark.parametrize(("entry", "expected"), [("L05", "NG"), ("N09", "PASS")])
def test_msa_quantifier_applies_to_whole_sheets(tmp_path, entry, expected):
    book = Workbook()
    _msa(book, None)
    sheet = book["量具重复性和再现性数据"]
    other = book.copy_worksheet(sheet)
    sheet["L20"] = None
    path = tmp_path / "whole.xlsx"
    book.save(path)
    assert _read_proof(Original("target", path), entry, 3).status == expected
    other["D9"] = None
    path = tmp_path / "split.xlsx"
    book.save(path)
    assert _read_proof(Original("target", path), entry, 3).status == "NG"
    other["D9"] = "=Z100"
    path = tmp_path / "unknown.xlsx"
    book.save(path)
    book.close()
    assert _read_proof(Original("target", path), entry, 3).status == ("UNABLE" if entry == "N09" else "NG")


def test_a_shared_reader_cannot_end_the_process_domain_at_a_falsely_blank_key(tmp_path, monkeypatch):
    from audit.tools.audit_ir import Read
    from audit.tools.layout_extractors import WorksheetFacts

    book = Workbook()
    _capacity(book, 1)
    path = tmp_path / "process.xlsx"
    book.save(path)
    original = WorksheetFacts.read

    def omit_key(grid, row, col, **kwargs):
        fact = original(grid, row, col, **kwargs)
        if (row, col) == (3, 1):
            return Read("", fact.source)
        return fact

    monkeypatch.setattr(WorksheetFacts, "read", omit_key)
    proof = _read_proof(Original("target", path), "N10", 1)
    assert proof.status == "NG"
    assert {point.locator.cell for point in proof.target_checks} == {"B2", "B3"}


def test_duplicate_phase_columns_do_not_allow_one_to_be_chosen_silently(tmp_path):
    book = Workbook()
    _capacity(book, 0)
    book.active["D1"] = "P阶段Cpk结果"
    book.active["D2"] = 0.2
    path = tmp_path / "ambiguous.xlsx"
    book.save(path)
    proof = _read_proof(Original("target", path), "N10", 1)
    assert proof.status == "UNABLE"


def test_first_blank_ends_the_process_scope_even_before_a_reprinted_header(tmp_path):
    book = Workbook()
    _capacity(book, 0)
    sheet = book.active
    sheet.append([cell.value for cell in sheet[1]])
    sheet.append(["OP30", 0.8, "不达标"])
    path = tmp_path / "continued.xlsx"
    book.save(path)
    proof = _read_proof(Original("target", path), "N10", 1)
    assert proof.status == "PASS"
    assert {point.locator.cell for point in proof.target_checks} == {"B2", "B3"}
