"""Li Auto shard A proofs use frozen rule text and verifiable original locations."""

import importlib

import fitz
import pytest
from audit.checker_core import ProofChecker
from audit.clauses import PreparedProof
from audit.contracts import GroupContextInput, RuleInput
from audit.evidence import resolve
from audit.models import PdfPage
from audit.proofs import ClauseProof
from audit.standard_suites import predefined_directory_suites
from documents.contracts import ConversionArtifact
from documents.original import Original
from openpyxl import Workbook

_LEAVES = {"L01": 8, "L04": 4, "L05": 4, "L06": 3, "L13": 2}
_CLAUSES = [f"{leaf}:{number}" for leaf, count in _LEAVES.items() for number in range(1, count + 1)]


def _dimension(book, failure):
    sheet = book.active
    sheet.title = "尺寸检验报告"
    sheet.append(["错误标题" if failure == 1 else "全功能检验报告"])
    sheet.append(["重要度区分", "√√" if failure == 2 else "√"])
    sheet.append(["序号", "检查项目", "判定标准", "供方检查方法/检查工具", "检查数据", None, "判定结果"])
    sheet.append(["尺寸"])
    sheet.append([1, "长度", "10±1", "千分尺或卡尺" if failure == 4 else "卡尺", 12 if failure == 3 else 10, 10 if failure == 5 else 10.1, "OK"])
    sheet.append([2, "孔径", "Φ10", "卡尺" if failure == 7 else "通止规", "OK", "合格", "OK"])
    sheet.append(["非尺寸"])
    sheet.append([3, "外观", "无裂痕", "目视", "PASS" if failure == 6 else "OK", "合格", "OK"])
    sheet.append(["车型", "车型A", "零件名称", "零件A", "零件号", "A001"])
    sheet.append(["供应商", "供应商A", "责任人", "张三", "日期", None if failure == 8 else "2026-09-01"])


def _supplier(book, failure):
    sheet = book.active
    sheet.title = "分供清单"
    sheet.append(["零件号", "单件重量", "材料标准", "材料分类", "材料牌号", "材料规格尺寸", "材料供应商", "通过何种质量体系认证", "自制", "国产", "进口", "领用件", "完成PPAP"])
    sheet.append(
        [
            "A001",
            0.123 if failure == 1 else 0.1234,
            "/",
            "金属",
            "NA",
            "N/A",
            "供应商A",
            None if failure == 2 else "ISO9001",
            "√" if failure == 3 else "N",
            "×",
            "-",
            None,
            "N" if failure == 4 else " y ",
        ]
    )


def _msa(book, failure):
    summary = book.active
    summary.title = "汇总任务页"
    summary.append(["任务项一 测量系统分析计划&监控", "是否完成"])
    summary.append([None, "ok" if failure == 1 else "O K"])
    summary.append(["任务项二 测量系统分析报告", "OK"])
    plan = book.create_sheet("测量系统分析计划")
    plan.append(["NO.", "零件名称", "零件号", "被测参数", "基准值", "公差", "量具名称", "量具编号", "测量周期", "测量人数", "产品数量", "测量次数每人", "计划日期", "实际测量日期"])
    plan.append([1, "零件A", "A001", "尺寸", 0, 1, "卡尺", "1", "/", 3, 10, 3, "2026-07-01", None if failure == 2 else "2026-07-02"])
    rr = book.create_sheet("量具重复性和再现性数据")
    for starting_row in (8, 13, 18):
        for row in range(starting_row, starting_row + 3):
            for col in range(3, 13):
                rr.cell(row, col, row + col)
    if failure == 3:
        rr["C8"] = None
    rr["B22"] = "■" if failure == 4 else "☑"
    rr["C22"] = "R&R<10%:该量具可接受。"


def _capacity(book, failure):
    sheet = book.active
    sheet.title = "产品过程CCSC特性管理清单"
    sheet.append(["工序/流程编号", "P阶段\nCPK结果", "P阶段\n结果判定"])
    sheet.append(["OP10", " N A ", "达 标"])
    sheet.append(["NA", 0, "无效"])
    sheet.append([])
    sheet.append(["OP20", 1.33 if failure == 1 else 1.34, "未达标" if failure == 2 else "达标"])
    for name in ("I-MR单值移动控制图", "Xbar-R控制图", "Xbar-S控制图"):
        chart = book.create_sheet(name)
        chart.append(["短期过程能力"])
        chart.append(["Cpk", 1.33 if failure == 3 else 1.34])


def _equipment(book, failure):
    sheet = book.active
    sheet.title = "设备开发计划"
    sheet.append(["产线/工序", "设备开发", "设备", "供应商", "设备型号", "利旧设备数量", "新采购设备数量", "设备通用情况", "计划到位时间", "设备验收", "验收结果", "整改措施", "整改计划"])
    sheet.append(["OP10", None, "卡尺", "NA" if failure == 1 else "供应商A", "A", 0, 1, "专用", "/", None, "条件 通过", "更换", None if failure == 2 else "明天"])


def _proof(doc, clause_id, rule_text):
    leaf = clause_id.split(":")[0]
    suite = next(suite for suite in predefined_directory_suites() if suite.source_path == f"li/{leaf}")
    assert set(suite.program_files) == {"checker.py"}
    module_name, function = suite.entrypoints[clause_id].split(":")
    entry = getattr(importlib.import_module(f"audit.checkers.li.{leaf}.{module_name}"), function)
    assert entry.identifier == clause_id
    rules = RuleInput(rule_id="test", type=suite.document_type, rules=[{"id": clause_id, "rule_to_check": rule_text}])
    batch = GroupContextInput(rules_by_id={doc.file_version_id: rules})
    result = entry.check(doc, batch)
    proof = result.proof if isinstance(result, PreparedProof) else result
    assert isinstance(proof, ClauseProof)

    def text_reader(version, locator):
        assert version == doc.file_version_id
        if isinstance(locator, PdfPage):
            return doc.snapshot["pages"][locator.page - 1]["text"]
        resolved = resolve(doc.snapshot, locator)
        return "\n".join(resolved.values) if resolved.known else "\0"

    checked = ProofChecker.verify_clause_proof(proof, target_version=doc.file_version_id, allowed_versions={doc.file_version_id}, rule_text=rule_text, text_reader=text_reader)
    assert checked.ok, checked.errors
    assert proof.cited_sources()
    return proof


@pytest.mark.parametrize("clause_id", _CLAUSES)
@pytest.mark.parametrize("failure", [False, True], ids=["satisfied", "violated"])
def test_each_clause_returns_a_verified_proof(tmp_path, clause_id, failure):
    leaf, number = clause_id.split(":")
    source = tmp_path / "original.xlsx"
    with_book = {"L01": _dimension, "L04": _supplier, "L05": _msa, "L06": _capacity, "L13": _equipment}[leaf]
    book = Workbook()
    with_book(book, int(number) if failure else 0)
    book.save(source)
    book.close()

    proof = _proof(Original("frozen-original", source), clause_id, "规则 1")
    assert proof.status == ("NG" if failure else "PASS"), proof.derive_reason()
    if failure:
        assert all(point.rule_quote == "规则 1" for point in proof.proof_points())


def test_capacity_proof_keeps_a_known_failure_with_an_unread_formula(tmp_path):
    source = tmp_path / "original.xlsx"
    book = Workbook()
    _capacity(book, 1)
    book.active["B2"] = "=1+1"
    book.save(source)
    book.close()

    proof = _proof(Original("frozen-original", source), "L06:1", "Cpk 必须大于 1.33")
    assert proof.status == "NG"
    assert {point.kind for point in proof.proof_points()} == {"target_defect", "unread_gap"}


def test_merged_rr_reading_counts_as_one_sample_cell(tmp_path):
    source = tmp_path / "original.xlsx"
    book = Workbook()
    _msa(book, 0)
    book["量具重复性和再现性数据"].merge_cells("C8:D8")
    book.save(source)
    book.close()

    proof = _proof(Original("frozen-original", source), "L05:3", "三名测量人各填 30 个读数")
    assert proof.status == "NG"
    assert "评价人A缺少 1 个独立读数" in proof.derive_reason()


def test_pdf_supplier_proof_uses_carrier_and_closes_temporary_files(tmp_path, monkeypatch):
    source = tmp_path / "supplier.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((72, 72), "A001 0.123")
        pdf.save(source)
    converted = tmp_path / "converted.xlsx"
    book = Workbook()
    _supplier(book, 1)
    book.save(converted)
    book.close()
    auxiliary = tmp_path / "converter.html"
    auxiliary.touch()

    calls = []

    def convert(file_ref, *, enable_cache, doc_type):
        calls.append(file_ref.location)
        assert file_ref.location == str(source)
        assert enable_cache
        assert doc_type.get_type_name() == "材料产品及分供清单"
        return ConversionArtifact(success=True, xlsx_path=str(converted), temp_files=[str(converted), str(auxiliary)])

    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", convert)
    doc = Original("frozen-original", source)
    proof = _proof(doc, "L04:1", "规则 1")
    assert proof.status == "NG"
    assert "单件重量必须是四位小数格式" in proof.derive_reason()
    assert any(isinstance(item.locator, PdfPage) and item.excerpt == "0.123" for item in proof.cited_sources())
    assert not converted.exists()
    assert not auxiliary.exists()
    assert _proof(doc, "L04:4", "规则 4").status == "PASS"
    assert calls == [str(source)]


def test_dimension_tolerance_preserves_space_separated_measurements_without_concatenating_digits():
    from audit.engine.checkers.dimension_measurement_policy import check_tolerance

    assert check_tolerance("10±1", ("10 11",), "OK", "卡尺").status == "PASS"
    assert check_tolerance("10±1 mm", ("10 mm 11 mm",), "OK", "卡尺").status == "PASS"
    assert check_tolerance("10±1", ("10 12.5",), "OK", "卡尺").status == "NG"
