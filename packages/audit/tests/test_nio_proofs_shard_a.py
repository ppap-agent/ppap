"""Original-backed proof checks for each migrated NIO clause."""

from __future__ import annotations

from importlib import import_module

import fitz
import pytest
from audit.checker_core import ProofChecker
from audit.checker_core import proof_text_reader as _proof_text_reader
from audit.checker_lib.nio.proof_shard_a import weight_decimal_places
from audit.clauses import PreparedProof, UnreadableOriginal
from audit.contracts import GroupContextInput, RuleInput
from audit.customer_leaves import leaf_rules
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, PdfPage
from audit.proofs import ClauseProof, UnreadGap
from audit.standard_suites import predefined_directory_suites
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
    suite = next(suite for suite in predefined_directory_suites() if suite.source_path == f"nio/{entry}")
    assert set(suite.program_files) == {"checker.py"}
    function = suite.entrypoints[identifier].split(":", 1)[1]
    clause = getattr(import_module(f"audit.checkers.nio.{entry}.checker"), function)
    assert clause.formats == ({".xls", ".xlsx", ".xlsm", ".pdf", ".docx"} if entry == "N13" else {".xls", ".xlsx", ".xlsm", ".pdf"})
    frozen = leaf_rules("蔚来", entry)
    expected_text = next(row["rule_to_check"] for row in frozen["rules"] if row["id"] == identifier)
    if rule_text is None:
        batch = GroupContextInput()
    else:
        bound = RuleInput(rule_id="rule", type=frozen["type"], rules=[{"id": identifier, "rule_to_check": rule_text}])
        batch = GroupContextInput(rules_by_id={original.file_version_id: bound})
    if rule_text is None:
        result = clause.check(original, batch)
        proof = result.proof if isinstance(result, PreparedProof) else result
    else:
        proof = clause(original, batch).proof
    assert isinstance(proof, ClauseProof)
    checked = ProofChecker.verify_clause_proof(
        proof,
        target_version=original.file_version_id,
        allowed_versions=(original.file_version_id,),
        rule_text=rule_text or expected_text,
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

    book.active["M2"] = "#DIV/0!"
    book.active["M3"] = -0.67
    book.save(path)
    book.close()
    proof = _read_proof(Original("target", path), "N01", 9)
    assert proof.status == "NG"
    assert any(isinstance(point, UnreadGap) for point in proof.proof_points())
    assert any(source.locator == ExcelCell(sheet="Hole&Slot", cell="M3") for source in proof.cited_sources())


def test_n01_proof_uses_bound_rule_text(tmp_path):
    original = _save(tmp_path, "N01", 1)
    proof = _read_proof(original, "N01", 1, rule_text="封面的项目字段必须填写。")
    assert proof.status == "NG"
    assert proof.proof_points()[0].rule_quote == "封面的项目字段必须填写。"


@pytest.mark.parametrize(("weight", "expected"), [(3.1897, "PASS"), (3.189, "NG")])
def test_n08_pdf_uses_carrier_conversion_and_original_location(tmp_path, monkeypatch, weight, expected):
    source = tmp_path / "original.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((50, 50), f"PART-001 {weight}")
        document.save(source)
    converted = tmp_path / "table.xlsx"
    auxiliary = tmp_path / "table.html"
    book = Workbook()
    book.active.title = "材料产品及分供方清单"
    book.active.append(["零件号", "单件重量"])
    book.active.append(["PART-001", weight])
    book.save(converted)
    book.close()
    auxiliary.write_text("conversion receipt")

    def convert(file_ref, *, enable_cache, doc_type):
        assert file_ref.location == str(source)
        assert enable_cache
        assert doc_type is PpapDocumentType.SUB_SUPPLIER_LIST
        return ConversionArtifact(success=True, xlsx_path=str(converted), temp_files=[str(converted), str(auxiliary)])

    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", convert)
    proof = _read_proof(Original("target", source), "N08", 1)
    assert proof.status == expected
    if expected == "NG":
        assert "单件重量必须是四位小数格式" in proof.derive_reason()
    assert any(isinstance(witness.locator, PdfPage) and witness.excerpt == str(weight) for witness in proof.cited_sources())
    assert not converted.exists()
    assert not auxiliary.exists()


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
    assert weight_decimal_places(value, number_format) == places


@pytest.mark.parametrize("number", [1, 3])
@pytest.mark.parametrize(("cpk", "expected"), [(1.33, "NG"), (1.34, "PASS"), (1.50, "PASS")])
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
    assert proof.status == expected
    locations = {(c.locator.sheet, c.locator.cell) for c in proof.target_checks}
    assert locations == ({("产品过程CCSC特性管理清单", "B3")} if number == 1 else {(chart, "D1") for chart in CAPACITY_CHARTS})
    for check in proof.target_checks:
        assert check.rule_quote == wording
        assert check.expect.lower == Decimal("1.33") and not check.expect.lower_inclusive
        assert check.expect.upper is None


def test_n10_binds_cpk_within_short_term_capability_block_and_reports_gap_when_truncated(tmp_path):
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

    # 2. When a chart sheet exceeds the scan window and "短期过程能力" lies beyond row 200, report UNABLE rather than NG.
    wb2 = Workbook()
    wb2.remove(wb2.active)
    for chart in CAPACITY_CHARTS:
        ws = wb2.create_sheet(chart)
        ws["A1"] = chart
        ws["B220"], ws["B221"], ws["C221"] = "短期过程能力", "Cpk", 1.67
    trunc_path = tmp_path / "n10_trunc.xlsx"
    wb2.save(trunc_path)
    wb2.close()
    assert _read_proof(Original("target", trunc_path), "N10", 3).status == "UNABLE"
