"""Reference extraction uses frozen files and preserves source identity."""

import fitz
import pytest
from audit.contracts import (
    AuditInput,
    GroupContextInput,
    RuleInput,
)
from audit.customer_leaves import leaf_rules
from audit.kernel.process_register import cross_rows
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, PdfCell
from audit.tools.carrier_proofs import open_carrier_workbook
from documents.contracts import ConversionArtifact
from documents.original import Original
from openpyxl import Workbook


def save_flow(path, operation=10, *, heading=False):
    workbook = Workbook()
    workbook.active.title = "过程流程图"
    if heading:
        # A PDF's table is the one whose printed heading names it, never the tab a conversion gave it.
        workbook.active.append(["过程流程图"])
    workbook.active.append(["工序号", "工序名称"])
    workbook.active.append([operation, "切割"])
    workbook.active["Z1"] = "零件号"
    workbook.active["AA1"] = "P001"
    workbook.save(path)
    workbook.close()


def save_pdf(path, operation=10):
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((72, 54), "Part Number: P001")
        page.insert_text((72, 72), f"Operation {operation}: 切割", fontname="china-s")
        document.save(path)


def test_two_level_characteristic_headers_preserve_only_data_and_original_row_numbers(tmp_path):
    source = tmp_path / "characteristics.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "特殊特性清单"
    for address, value in {
        "D2": "特殊特性",
        "K2": "特殊特性种类",
        "D3": "特性分类",
        "E3": "特性描述",
        "F3": "特性值",
        "D4": "产品",
        "E4": "External Projection",
        "F4": "预防性防错",
        "K4": "法律法规",
    }.items():
        sheet[address] = value
    workbook.save(source)
    workbook.close()
    fields = {"char_class": ["特性分类"], "char_description": ["特性描述"], "char_value": ["特性值"], "special_type": ["特殊特性种类", "特殊特性类别"]}

    original = source.read_bytes()
    with open_carrier_workbook(Original("scl-version", source)) as carrier:
        table = cross_rows(carrier, fields, tuple(fields))
    assert source.read_bytes() == original
    (row,) = table.rows
    assert row.index == 4
    assert all(item.file_version_id == "scl-version" for item in row.sources())
    assert set(item.locator for item in row.sources()) == {ExcelCell(sheet="特殊特性清单", cell=address) for address in ("D4", "E4", "F4", "K4")}
    assert {key: row.value(key) for key in fields} == {
        "char_class": "产品",
        "char_description": "External Projection",
        "char_value": "预防性防错",
        "special_type": "法律法规",
    }


@pytest.mark.parametrize(
    ("conversion_state", "operation", "expected"),
    # A converted PDF that shows no such table does not prove the original has none.
    [("valid", 10, "PASS"), ("valid", 99, "NG"), ("rejected", 10, "ERR"), ("corrupt", 10, "ERR"), ("raised", 10, "ERR"), ("missing-columns", 10, "UNABLE")],
    ids=["matching-process", "different-process", "conversion-rejected", "corrupt-workbook", "converter-exception", "readable-missing-columns"],
)
def test_actual_pdf_reference_rows_are_compared_and_all_conversion_files_cleaned(tmp_path, monkeypatch, run_checks, native_table_pdf, conversion_state, operation, expected):
    plan_path = tmp_path / "plan.xlsx"
    workbook = Workbook()
    workbook.active.title = "控制计划"
    workbook.active.append(["零件/工序号", "工序名称", "产品", "过程", "特殊特性分类", "控制方法", "频率"])
    workbook.active.append([10, "切割", "外观", None, "SC", "作业指导书", "连续/自检"])
    workbook.active["Z1"] = "零件号"
    workbook.active["AA1"] = "P001"
    workbook.save(plan_path)
    workbook.close()
    source = tmp_path / "flow.pdf"
    header = ["工序号", "工序名称", *([None] * 23), "零件号", "P001"]
    regions = native_table_pdf(source, [["过程流程图"], header, [operation, "切割"]])
    original_bytes = source.read_bytes()
    flow = AuditInput(audit_id="flow", file_url=str(source))
    group = GroupContextInput(task_group_id="submitted-group", by_doc_type={"过程流程图": [flow]}, by_audit_id={"flow": flow})
    converted_paths = []
    seen_sources = []

    def convert(file_ref, *, enable_cache=True, doc_type=None):
        assert enable_cache is True
        seen_sources.append(file_ref.location)
        if conversion_state == "rejected":
            return ConversionArtifact(success=False, diagnostics={"error_code": "conversion_unavailable"})
        if conversion_state == "raised":
            raise OSError(f"private-converter-token: {file_ref.location}")
        converted = tmp_path / f"converted-{len(seen_sources)}.xlsx"
        if conversion_state == "corrupt":
            converted.write_bytes(b"not an Excel workbook")
        elif conversion_state == "missing-columns":
            workbook = Workbook()
            workbook.active.append(["说明"])
            workbook.active.append(["可读文件，但没有工序列"])
            workbook.save(converted)
            workbook.close()
        else:
            save_flow(converted, operation, heading=True)
        auxiliary = converted.with_suffix(".html")
        auxiliary.write_text("conversion diagnostic", encoding="utf-8")
        converted_paths.extend([converted, auxiliary])
        return ConversionArtifact(success=True, xlsx_path=str(converted), cell_regions={0: regions}, temp_files=[str(converted), str(auxiliary)])

    # Use the real pipeline, parser and checker. Only external
    # conversion is controlled; each request gets its own temporary artifact.
    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", convert)
    rules = RuleInput(
        rule_id="confirmed-plan-rules",
        type="控制计划",
        rules=leaf_rules("蔚来", "N03")["rules"],
    )

    results = run_checks(AuditInput(audit_id="plan", file_url=str(plan_path)), rules, group, leaf="nio/N03")

    assert len(results) == 10
    by_clause = {row.clause_id: row for row in results}
    comparison = by_clause["N03:6"]
    assert comparison.status == expected
    # This readable fixture lacks the separate characteristic column. Its
    # independent business NG must survive an unrelated reference failure.
    assert by_clause["N03:2"].status == "NG"
    assert "未找到" in by_clause["N03:2"].suggestions
    if operation == 99:
        assert all(detail in comparison.suggestions for detail in ("99", "切割", "控制计划"))
        assert comparison.evidence is not None
        assert any(item.file_version_id == flow.audit_id and item.locator == PdfCell(page=1, row=3, column=1) and item.excerpt == "99" for item in comparison.evidence.sources)
    elif expected == "ERR":
        assert "本轮冻结关联资料无法读取，不能完成本项核对。" in comparison.suggestions
    elif conversion_state == "missing-columns":
        assert {source.file_version_id for point in comparison.proof.proof_points() for source in point.sources} == {flow.audit_id}
    assert all(str(source) not in row.suggestions and "private-converter-token" not in row.suggestions for row in results)
    assert seen_sources and set(seen_sources) == {str(source)}
    assert all(not path.exists() for path in converted_paths)
    assert source.read_bytes() == original_bytes


@pytest.mark.parametrize(
    ("unavailable", "expected"),
    [({}, "NG"), ({"unreadable-flow": "过程流程图"}, "ERR"), ({"unknown-unreadable": None}, "ERR")],
    ids=["not-provided", "unreadable-related-file", "unreadable-unknown-type"],
)
def test_unavailable_context_is_preserved_without_reclassifying_business_absence(tmp_path, run_checks, unavailable, expected):
    plan_path = tmp_path / "control-plan.xlsx"
    workbook = Workbook()
    workbook.active.title = "控制计划"
    workbook.active.append(["零件/工序号", "工序名称", "产品", "过程", "特殊特性分类", "控制方法", "频率"])
    workbook.active.append([10, "切割", "外观", None, "SC", "作业指导书", "连续/自检"])
    workbook.active["Z1"] = "零件号"
    workbook.active["AA1"] = "P001"
    workbook.save(plan_path)
    workbook.close()
    original = plan_path.read_bytes()
    group = GroupContextInput(task_group_id="frozen-group", unavailable_files=unavailable)
    rules = RuleInput(
        rule_id="confirmed-plan-rules",
        type="控制计划",
        rules=leaf_rules("蔚来", "N03")["rules"],
    )

    results = run_checks(AuditInput(audit_id="plan", file_url=str(plan_path)), rules, group, leaf="nio/N03")

    assert len(results) == 10
    by_clause = {row.clause_id: row for row in results}
    assert by_clause["N03:6"].status == expected
    assert ("本轮冻结关联资料无法读取" if unavailable else "本轮资料缺少过程流程图") in by_clause["N03:6"].suggestions
    assert by_clause["N03:2"].status == "NG"
    assert "未找到" in by_clause["N03:2"].suggestions
    assert group.unavailable_files == unavailable
    assert plan_path.read_bytes() == original


@pytest.mark.parametrize(
    ("document_type", "reference_type", "affected_rules", "rule_count", "independent_rule", "independent_status"),
    [
        ("控制计划", PpapDocumentType.PROCESS_FLOW_CHART, ("N03:6",), 10, "N03:2", "NG"),
        ("控制计划", PpapDocumentType.PFMEA, ("N03:7", "N03:9"), 10, "N03:2", "NG"),
        ("控制计划", PpapDocumentType.PROCESS_SPECIAL_CHARACTERISTIC_LIST, ("N03:8", "N03:10"), 10, "N03:2", "NG"),
        ("潜在过程失效模式及后果分析", PpapDocumentType.PROCESS_FLOW_CHART, ("N02:6", "N02:7"), 7, "N02:1", "NG"),
        ("过程流程图", PpapDocumentType.PROCESS_SPECIAL_CHARACTERISTIC_LIST, ("N05:9",), 9, "N05:4", "PASS"),
    ],
    ids=["plan-flow", "plan-pfmea", "plan-characteristics", "pfmea-flow", "flow-characteristics"],
)
@pytest.mark.parametrize("conversion_state", ["rejected", "corrupt", "raised", "missing-columns", "not-provided"])
def test_reference_read_failures_are_preserved_across_direct_loader_consumers(
    tmp_path, monkeypatch, run_checks, document_type, reference_type, affected_rules, rule_count, independent_rule, independent_status, conversion_state
):
    target = tmp_path / "target.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    if document_type == "控制计划":
        sheet.title = "控制计划"
        sheet.append(["零件/工序号", "工序名称", "产品", "过程", "特殊特性分类", "控制方法", "频率"])
        sheet.append([10, "切割", "外观", None, "SC", "作业指导书", "连续/自检"])
    elif document_type == "过程流程图":
        sheet.title = "过程流程图"
        sheet.append(["工序号", "工序名称", "操作描述", "产品特殊特性", "产品特性类别", "过程特殊特性", "过程特性类别"])
        sheet.append([10, "注塑", "执行注塑", "外观", "SC", "注塑", "CC"])
    else:
        sheet.title = "PFMEA"
        sheet.append(["过程步骤", "特殊特性"])
        sheet.append(["10 注塑", "KPC"])
    workbook.save(target)
    workbook.close()
    original_target = target.read_bytes()
    source = tmp_path / "reference.pdf"
    save_pdf(source)
    original_reference = source.read_bytes()
    reference = AuditInput(audit_id="frozen-reference", file_url=str(source))
    group = GroupContextInput(task_group_id="frozen-group")
    if conversion_state != "not-provided":
        group = GroupContextInput(task_group_id="frozen-group", by_doc_type={reference_type.get_type_name(): [reference]}, by_audit_id={reference.audit_id: reference})
    seen_sources = []
    converted_paths = []

    def convert(file_ref, *, enable_cache=True, doc_type=None):
        assert enable_cache is True
        seen_sources.append(file_ref.location)
        if conversion_state == "rejected":
            return ConversionArtifact(success=False, diagnostics={"error_code": "conversion_unavailable"})
        if conversion_state == "raised":
            raise OSError(f"private-converter-token: {file_ref.location}")
        converted = tmp_path / f"converted-{len(seen_sources)}.xlsx"
        if conversion_state == "corrupt":
            converted.write_bytes(b"not an Excel workbook")
        else:
            workbook = Workbook()
            workbook.active.title = reference_type.get_type_name()
            workbook.active.append(["说明"])
            workbook.active.append(["可读文件，但没有审核所需业务列"])
            workbook.save(converted)
            workbook.close()
        auxiliary = converted.with_suffix(".html")
        auxiliary.write_text("conversion diagnostic", encoding="utf-8")
        converted_paths.extend([converted, auxiliary])
        return ConversionArtifact(success=True, xlsx_path=str(converted), temp_files=[str(converted), str(auxiliary)])

    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", convert)
    leaf = {"控制计划": "nio/N03", "潜在过程失效模式及后果分析": "nio/N02", "过程流程图": "nio/N05"}[document_type]
    rules = RuleInput(
        rule_id="confirmed-rules",
        type=document_type,
        rules=leaf_rules("蔚来", leaf.split("/")[1])["rules"],
    )

    results = run_checks(AuditInput(audit_id="target", file_url=str(target)), rules, group, leaf=leaf)

    assert len(results) == rule_count
    # Not handed in is a defect; a PDF whose conversion shows no such table leaves its original unread.
    expected = {"not-provided": "NG", "missing-columns": "UNABLE"}.get(conversion_state, "ERR")
    by_clause = {row.clause_id: row for row in results}
    for clause_id in affected_rules:
        assert by_clause[clause_id].status == expected
        if expected == "ERR":
            assert "本轮冻结关联资料无法读取，不能完成本项核对。" in by_clause[clause_id].suggestions
    assert by_clause[independent_rule].status == independent_status
    assert all(str(source) not in row.suggestions and "private-converter-token" not in row.suggestions for row in results)
    assert set(seen_sources) == (set() if conversion_state == "not-provided" else {str(source)})
    assert all(not path.exists() for path in converted_paths)
    assert target.read_bytes() == original_target
    assert source.read_bytes() == original_reference
