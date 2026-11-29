"""The measurement clauses compose signed conditions over located workbook values."""

import json
from pathlib import Path

import pytest
from audit.checkers.uaes.U05.checker import clause_1, clause_2, clause_4, clause_5
from audit.contracts import AuditInput, GroupContextInput
from documents.original import Original
from openpyxl import Workbook


def source(tmp_path: Path, version, sheets):
    book = Workbook()
    book.remove(book.active)
    for title, rows in sheets:
        sheet = book.create_sheet(title)
        for row in rows:
            sheet.append(row)
    path = tmp_path / f"{version}.xlsx"
    book.save(path)
    book.close()
    return Original(version, path)


def group(*by_kind):
    docs = {kind: [AuditInput(audit_id=doc.file_version_id, file_url=str(doc.path)) for doc in originals] for kind, originals in by_kind}
    return GroupContextInput(by_doc_type=docs, by_audit_id={doc.audit_id: doc for group in docs.values() for doc in group})


@pytest.mark.parametrize(("size", "status"), [("6.5–6.8 mm", "PASS"), ("6.5–6.7 mm", "NG")])
def test_plan_and_report_compare_full_explicit_physical_interval(tmp_path, size, status):
    target = source(
        tmp_path,
        "measurement",
        [
            ("计划", [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "PART-A1", size, "卡尺", "Gauge-X", "GR&R"]]),
            (
                "统计",
                [
                    ["重复性与再现性"],
                    ["零件号", "PART-A1"],
                    ["量具名称", "卡尺"],
                    ["测量参数(mm)", "6.6"],
                    ["参数规格", "+0.2/−0.1"],
                    ["结论", "可接受"],
                    ["%GRR", 4.5],
                    ["ndc", 6],
                ],
            ),
        ],
    )
    assert clause_1(target).status == "PASS"
    result = clause_2(target)
    assert result.status == status
    assert result.evidence is not None
    values = {(json.loads(src.locator).get("sheet"), json.loads(src.locator).get("cell"), src.excerpt) for src in result.evidence.sources}
    assert ("统计", "B4", "6.6") in values
    assert ("统计", "B7", "4.5") in values


@pytest.mark.parametrize(("first", "second", "expected"), [(1.33, 1.33, "PASS"), (1.29, 1.5, "NG"), (1.5, None, "NG")])
def test_cgk_requires_both_metrics_in_same_assessment(tmp_path, first, second, expected):
    target = source(tmp_path, "study", [("统计", [["Cg", first], ["Cgk", second]])])
    assert clause_5(target).status == expected


def test_each_plan_has_to_pass_once_when_another_has_no_outgoing_inspection(tmp_path):
    target = source(tmp_path, "measurement", [("说明", [["研究资料"]])])
    inactive = source(tmp_path, "plan-one", [("控制计划", [["零件号", "F123456789"], ["工序名称/操作描述", "评价/测量技术"], ["铆接", "人工"]])])
    active = source(tmp_path, "plan-two", [("控制计划", [["零件号", "F123456789"], ["工序名称/操作描述", "评价/测量技术"], ["出货检验", "人工"]])])
    result = clause_4(target, group(("测量系统分析评价", [target]), ("控制计划", [inactive, active])))
    assert result.status == "NG"
    assert "plan-two.xlsx" in result.suggestions and "plan-one.xlsx" not in result.suggestions
    assert result.supply and result.supply.document == "Kappa报告"


@pytest.mark.parametrize("note", [None, "valid", "changed", "corrupt"])
def test_optional_pdf_plan_discovery_does_not_hide_rejected_study(tmp_path, note):
    import fitz

    target = source(
        tmp_path,
        "report",
        [("GRR", [["量具名称", "游标卡尺"], ["零件号", "TP-88"], ["结论", "可接受"], ["%GRR", 45], ["ndc", 6]])],
    )
    other = tmp_path / "notes.pdf"
    files = [target]
    if note is not None:
        if note == "corrupt":
            other.write_bytes(b"not a PDF")
        else:
            with fitz.open() as pdf:
                pdf.new_page().insert_text((70, 70), "Remarks/continued attachment - no table on this page.")
                pdf.save(other)
        files.append(Original("notes", other))
    snapshot = group(("测量系统分析评价", files))
    if note == "changed":
        snapshot.by_audit_id["notes"].file_metadata = {"source_sha256": "0" * 64}
    result = clause_2(target, snapshot)
    if note in ("valid", None):
        assert result.status == "NG"
        assert "大于30%" in result.suggestions
        assert result.evidence is not None and any(src.excerpt == "45" for src in result.evidence.sources)
    else:
        assert result.status == "ERR"


@pytest.mark.parametrize(("plan_value", "extra_page", "expected"), [("步距", None, "PASS"), ("高度", None, "UNABLE"), ("步距", "scan", "UNABLE"), ("步距", "plan", "UNABLE")])
def test_native_pdf_evidence_can_only_replace_unused_table_conversion(tmp_path, plan_value, extra_page, expected):
    import fitz

    report_path = tmp_path / "report.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        for idx, text in enumerate(("GR&R报告", "零件号:TP-88", "量具名称:游标卡尺", "特性:步距", "结论:可接受", "%GRR:6%", "ndc:6")):
            page.insert_text((30, 30 + 80 * idx), text, fontname="china-s")
        if extra_page == "scan":
            pdf.new_page()
        elif extra_page == "plan":
            pdf.new_page().insert_text((40, 40), "测量系统分析计划", fontname="china-s")
        pdf.save(report_path)
    report = Original("report", report_path)
    plan = source(tmp_path, "plan", [("MSA计划", [["序号", "零件号", "量具名称", "量具编号", "测量项目", "计划分析类型"], ["1", "TP-88", "游标卡尺", "G1", plan_value, "GR&R"]])])
    result = clause_2(report, group(("测量系统分析评价", [report, plan])))
    assert result.status == expected
    if expected == "PASS":
        assert result.evidence is not None
        values = {(json.loads(src.locator).get("file_version_id"), json.loads(src.locator).get("kind")) for src in result.evidence.sources}
        assert {("report", "pdf_region"), ("plan", "xlsx_cell")} <= values


def test_plan_fields_are_read_by_role_on_moved_header_and_cited(tmp_path):
    # No sheet title, absolute row or column identifies a plan. The neighbouring gauge number is not its name.
    target = source(
        tmp_path,
        "survey",
        [
            (
                "修订B",
                [["历史版本"]] * 14
                + [
                    ["机种名", "测量设备编号", "量具名称", "测量参数", "研究类型", "No."],
                    ["R-4", "EQ72", "游标卡尺", "高度", "GR&R", 1],
                ],
            )
        ],
    )
    result = clause_1(target)
    assert result.status == "PASS"
    assert result.evidence is not None
    cells = {(json.loads(src.locator).get("cell"), src.excerpt) for src in result.evidence.sources}
    assert {("A16", "R-4"), ("B16", "EQ72"), ("C16", "游标卡尺"), ("D16", "高度"), ("E16", "GR&R"), ("F16", "1")} <= cells


@pytest.mark.parametrize(
    ("grr", "ndc", "support", "expected"),
    [(10, 5, None, "PASS"), (10.01, 5, None, "NG"), (30, 5, "批准单:CN-7", "PASS"), (30.01, 5, "批准单:CN-7", "NG"), (10, 4, None, "NG")],
)
def test_study_thresholds_and_approval_are_distinct_requirements(tmp_path, grr, ndc, support, expected):
    rows = [["重复性与再现性"], ["零件号", "R-9"], ["量具名称", "卡尺"], ["测量参数", "步距"], ["结论", "合格"], ["%GRR", grr], ["ndc", ndc]]
    if support:
        rows.append(["客户批准", support])
    target = source(
        tmp_path,
        "combined",
        [
            ("计划", [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "R-9", "步距", "卡尺", "Y1", "GR&R"]]),
            ("测量结果", rows),
        ],
    )
    result = clause_2(target)
    assert result.status == expected, result.suggestions
    assert result.evidence and any(s.excerpt == str(grr) for s in result.evidence.sources)
