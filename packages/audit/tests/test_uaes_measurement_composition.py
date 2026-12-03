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
                    ["参数规格(mm)", "+0.2/−0.1"],
                    ["结论", "可接受"],
                    ["%GRR", 4.5],
                    ["ndc", 6],
                ],
            ),
        ],
    )
    # No control plan in the batch: its gauge coverage cannot be compared, so MSA:1 goes to a person.
    assert clause_1(target).status == "UNABLE"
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


@pytest.mark.parametrize(("cgk", "expected"), [(1.5, "PASS"), (1.2, "NG")])
def test_cgk_value_follows_a_written_equals_sign_and_a_blank_row(tmp_path, cgk, expected):
    """A40 Cgk sheets write `Cg =` | blank | blank | `=` | value, with a blank row before `Cgk=`."""
    rows = [["Cg =", None, None, "=", 1.6], [], ["Cgk=", None, None, "=", cgk]]
    result = clause_5(source(tmp_path, "study", [("统计", rows)]))
    assert result.status == expected
    assert any(json.loads(src.locator).get("cell") == "E1" for src in result.evidence.sources)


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
    assert result.status == "UNABLE"  # complete plan, no control plan in the batch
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


def notes_pdf(tmp_path):
    import fitz

    path = tmp_path / "reference.pdf"
    with fitz.open() as pdf:
        pdf.new_page().insert_text((40, 40), "This is an original note without a structured control plan table or rows of measurement equipment.")
        pdf.save(path)
    return Original("reference", path)


@pytest.mark.parametrize(("analysis", "expected"), [(None, "NG"), ("GR&R", "UNABLE")])
def test_plan_field_failure_survives_unread_control_plan(tmp_path, analysis, expected):
    target = source(
        tmp_path,
        "MSA",
        [("量具清单", [["序号", "零件号", "量具名称", "量具编号", "测量项目", "计划分析类型"], [1, "F123456789", "卡尺", "G-1", "长度", analysis]])],
    )
    result = clause_1(target, group(("测量系统分析评价", [target]), ("控制计划", [notes_pdf(tmp_path)])))
    assert result.status == expected
    assert "量具覆盖" in result.suggestions
    if expected == "NG":
        assert "计划分析类型为空" in result.suggestions
        assert result.evidence and any(e.excerpt == "卡尺" for e in result.evidence.sources)


@pytest.mark.parametrize(("readable_first", "outgoing", "expected"), [(True, True, "NG"), (False, True, "NG"), (True, False, "UNABLE")])
def test_unread_control_plan_does_not_mask_independent_outgoing_inspection(tmp_path, readable_first, outgoing, expected):
    target = source(tmp_path, "measurement", [("说明", [["研究资料"]])])
    note = notes_pdf(tmp_path)
    plan = source(
        tmp_path,
        "identified",
        [("控制计划", [["零件号", "F123456789"], ["工序名称/操作描述", "评价/测量技术"], ["出货检验" if outgoing else "铆接", "人工"]])],
    )
    companions = [plan, note] if readable_first else [note, plan]
    batch = group(("测量系统分析评价", [target]), ("控制计划", companions))
    batch.by_audit_id[note.file_version_id].file_metadata = {"original_filename": "计划附件.pdf"}
    result = clause_4(target, batch)
    assert result.status == expected
    assert "计划附件.pdf" in result.suggestions and "reference.pdf" not in result.suggestions
    if expected == "NG":
        assert "出货检验" in result.suggestions
        assert result.supply and result.supply.document == "Kappa报告"
        assert result.evidence and any(e.excerpt == "出货检验" for e in result.evidence.sources)


@pytest.mark.parametrize(("cgk", "expected"), [(None, "NG"), (1.59, "UNABLE")])
def test_cgk_missing_measurement_survives_independent_threshold_conflict(tmp_path, cgk, expected):
    target = source(
        tmp_path,
        "capability",
        [("测量一", [["Cg", 1.29], ["Cgk", 1.5], ["要求：Cg和Cgk 1.20"]]), ("测量二", [["Cg", 1.59], ["Cgk", cgk]])],
    )
    result = clause_5(target)
    assert result.status == expected
    assert "阈值" in result.suggestions and "交客户裁决" in result.suggestions
    if expected == "NG":
        assert "测量二" in result.suggestions and "缺少Cgk的实测值" in result.suggestions
        assert "1.29，低于" not in result.suggestions
        assert result.evidence and any(e.excerpt == "Cgk" for e in result.evidence.sources)


@pytest.mark.parametrize(("grr", "expected", "requests"), [(45, "NG", 0), (4.5, "ERR", 1)])
def test_no_statement_model_call_when_original_metric_already_proves_failure(tmp_path, monkeypatch, grr, expected, requests):
    from audit.checker_lib.uaes import msa
    from audit.engine.rule_engine import Decision, GuardStop

    requested = []

    def fail_read(task, **_kwargs):
        requested.append(task)
        raise GuardStop(Decision.ERR, "原文读取请求失败。")

    monkeypatch.setattr(msa, "read_facts", fail_read)
    target = source(
        tmp_path,
        "measurement",
        [
            ("计划", [["序号", "零件号", "量具名称", "量具编号", "测量项目", "计划分析类型"], [1, "R-7", "卡尺", "G-1", "步距", "GR&R"]]),
            ("统计", [["重复性与再现性"], ["零件号", "R-7"], ["量具名称", "卡尺"], ["测量参数", "步距"], ["结论", "本次综合评估结果需结合附件理解"], ["%GRR", grr], ["ndc", 6]]),
        ],
    )
    result = clause_2(target)
    assert result.status == expected
    assert len(requested) == requests
    if expected == "NG":
        assert "大于30%" in result.suggestions
        assert result.evidence and any(src.excerpt == "45" for src in result.evidence.sources)


def test_repeated_kappa_gaps_keep_every_location_beyond_the_evidence_budget(tmp_path):
    target = source(tmp_path, "measurement", [("说明", [["研究资料"]])])
    header = [["零件号", "F123456789"], ["工序名称/操作描述", "评价/测量技术"]]
    outgoing = ["出货检验", "人工"]
    plan = source(
        tmp_path,
        "version-4",
        [
            ("控制计划A", header + [outgoing] * 90),
            ("控制计划B", header + [outgoing, ["出货检验", "机器"], outgoing, ["GP12", "目视"], [None, "目测"], ["铆接", "机器"]]),
        ],
    )
    result = clause_4(target, group(("测量系统分析评价", [target]), ("控制计划", [plan])))
    assert result.status == "NG" and result.supply and result.supply.document == "Kappa报告"
    assert result.supply.part_number == "F123456789"
    assert result.suggestions.count("Kappa独立文件") == 1
    assert "“控制计划A”第3–92行（出货检验／人工）" in result.suggestions
    assert "“控制计划B”第3、5行（出货检验／人工）" in result.suggestions
    assert "“控制计划B”第6行（GP12／目视）" in result.suggestions
    assert "“控制计划B”第7行（GP12／目测）" in result.suggestions and "尚不能确定" in result.suggestions
    # The reason still names earlier rows that the evidence cap has dropped.
    assert result.evidence and len(result.evidence.sources) == 100
    places = {(json.loads(src.locator).get("sheet"), json.loads(src.locator).get("cell")) for src in result.evidence.sources}
    assert ("控制计划A", "B3") not in places and ("控制计划A", "B92") in places


@pytest.mark.parametrize(
    ("tolerance_heading", "nominal", "tol", "status"),
    [("参数规格(μm)", "6.6", "+200/-100", "PASS"), ("参数规格(μm)", "6.6", "+0.2/-0.1", "NG"), ("参数规格", "6.6", "+0.2/-0.1", "PASS"), ("参数规格(μm)", "6.6 μm", "+200/-100", "UNABLE")],
)
def test_units_bind_to_only_their_own_report_fields(tmp_path, tolerance_heading, nominal, tol, status):
    target = source(
        tmp_path,
        "mixed",
        [
            ("测量计划", [["序号", "零件号", "量具名称", "量具编号", "测量参数", "分析类型"], [1, "Ab-1", "卡尺", "V9", "6.5–6.8 mm", "GR&R"]]),
            ("记录", [["重复性与再现性"], ["零件号", "Ab-1"], ["量具名称", "卡尺"], ["测量参数(mm)", nominal], [tolerance_heading, tol], ["结论", "可接受"], ["%GRR", 4.5], ["ndc", 6]]),
        ],
    )
    outcome = clause_2(target)
    assert outcome.status == status, outcome.suggestions
    cited = {(json.loads(s.locator).get("sheet"), s.excerpt) for s in outcome.evidence.sources}
    assert ("记录", "测量参数(mm)") in cited
    if "μm" in tolerance_heading:
        assert ("记录", tolerance_heading) in cited


_SUBJECTS = [("零件号", "PN-7x", "PASS"), ("零件号", "PN-7X", "NG"), ("件号", "PN-7x", "PASS"), ("零件名称", "PN-7x", "PASS"), ("零件名称", "PN-7X", "NG"), ("零件名称", "阀体", "UNABLE")]


@pytest.mark.parametrize(("part_label", "grr_subject", "expected"), _SUBJECTS)
def test_msa_exact_subject_from_part_number_or_part_name_field_not_quoted_example(tmp_path, part_label, grr_subject, expected):
    target = source(
        tmp_path,
        "measurement",
        [
            ("计划", [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "PN-7x", "步距", "卡尺", "ID-2", "GR&R"]]),
            ("GRR", [["重复性与再现性"], [part_label, grr_subject], ["量具名称", "卡尺"], ["测量参数", "步距"], ["备注", "引用上次件号 PN-7x"], ["结论", "可接受"], ["%GRR", 4.5], ["ndc", 6]]),
        ],
    )
    assert clause_2(target).status == expected


@pytest.mark.parametrize(
    ("rows", "expected"),
    [([["Cg", None, "规定阈值", 1.33], ["Cgk", 1.5]], "NG"), ([["研究A", None, None, "研究B"], ["Cg", 1.6, None, "Cgk", 1.5]], "NG"), ([["Cg", 1.6], ["Cgk", 1.7], ["要求：Cg 和 Cgk ≥ 2"]], "UNABLE")],
)
def test_cgk_neither_borrows_threshold_nor_another_studys_index(tmp_path, rows, expected):
    assert clause_5(source(tmp_path, "record", [("研究", rows)])).status == expected


def test_manual_gauge_on_same_method_cell_as_automatic_monitor_is_not_exempt(tmp_path):
    plan = source(tmp_path, "gauge-plan", [("MSA计划", [["序号", "零件号", "量具名称", "量具编号", "测量参数", "分析类型"], [1, "Valve-A", "卡尺", "c9", "长度", "GR&R"]])])
    cp = source(tmp_path, "methods", [("控制计划", [["零件号", "Valve-A"], ["工序名称/操作描述", "评价/测量技术"], ["成型", "千分尺；自动压力传感器"]])])
    result = clause_1(plan, group(("控制计划", [cp])))
    assert result.status == "NG" and "千分尺" in result.suggestions


@pytest.mark.parametrize(("code", "feature", "status"), [("F123456789", "壁厚", "PASS"), ("F987654321", "外观", "NG"), (None, "壁厚", "UNABLE")])
def test_kappa_study_identity_and_characteristic_are_bound_fields(tmp_path, code, feature, status):
    from audit.checkers.uaes.U05.checker import clause_3

    target = source(tmp_path, "study", [("Kappa", [["Kappa"], ["零件号", code], ["量具名称", "综合检具"], ["测量参数", feature], ["备注", "旧件 F123456789 壁厚，不是本次对象"], ["结论", "可接受"]])])
    pg = source(tmp_path, "pg", [("PGQP1", [["Part No/零件号:", "F123456789"], ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"], ["壁厚", "SC", "通端/止端螺纹环规（计数型）"]])])
    cp = source(tmp_path, "control", [("控制计划", [["零件号", "F123456789"], ["工序名称/操作描述", "评价/测量技术"], ["出货检验", "目视"]])])
    data = group(("测量系统分析评价", [target]), ("E12", [pg]), ("控制计划", [cp]))
    r3, r4 = clause_3(target, data), clause_4(target, data)
    assert r3.status == status, r3.suggestions
    assert r4.status == status, r4.suggestions


@pytest.mark.parametrize(("code", "status"), [("F123456789", "PASS"), ("F987654321", "NG")])
def test_stacked_bilingual_part_fields_identify_the_kappa_study_and_the_control_plan(tmp_path, code, status):
    """A40 forms print the value under "零件号 Part Number"; the cell to its right is the next label, not the value."""
    rows = [["GP12检验人员 Kappa分析"], ["零件号 Part Number", None, None, None, "制表人"], [code, None, None, None, "某人"], ["量具名称", "综合检具"], ["结论", "可接受"]]
    target = source(tmp_path, "study", [("Kappa", rows)])
    cp = source(tmp_path, "control", [("控制计划", [["Part Number零件号", "Latest Change Level更改等级"], ["F123456789", "B"], ["工序名称/操作描述", "评价/测量技术"], ["出货检验", "目视"]])])
    result = clause_4(target, group(("测量系统分析评价", [target]), ("控制计划", [cp])))
    assert result.status == status, result.suggestions


def test_part_name_stands_in_only_without_a_part_number_field(tmp_path):
    """零件名称 is an alias of 零件号; a report with both ("零件号 F1-0042", "零件名称 节气门") is identified by its number."""
    target = source(
        tmp_path,
        "measurement",
        [
            ("计划", [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "F1-0042", "步距", "卡尺", "ID-2", "GR&R"]]),
            ("GRR", [["重复性与再现性"], ["零件号", "F1-0042"], ["零件名称", "节气门"], ["量具名称", "卡尺"], ["测量参数", "步距"], ["结论", "可接受"], ["%GRR", 4.5], ["ndc", 6]]),
        ],
    )
    assert clause_2(target).status == "PASS"


@pytest.mark.parametrize(("label", "gauge", "status"), [("零件名称", "卡尺", "PASS"), ("零件号", "卡尺", "PASS"), ("零件号", "全自动在线测量系统", "PASS")])
def test_special_characteristic_coverage_requires_scoped_study_even_for_automatic_system(tmp_path, label, gauge, status):
    from audit.checkers.uaes.U05.checker import clause_6

    target = source(tmp_path, "study", [("GRR", [["重复性与再现性"], [label, "AB-4"], ["量具名称", gauge], ["测量参数", "壁厚"], ["结论", "可接受"], ["%GRR", 4.5], ["ndc", 6]])])
    pg = source(tmp_path, "source", [("PGQP1", [["Part No/零件号:", "AB-4"], ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"], ["壁厚", "SC", gauge]])])
    outcome = clause_6(target, group(("测量系统分析评价", [target]), ("E12", [pg])))
    assert outcome.status == status, outcome.suggestions


def test_plan_may_specify_a_scope_but_cannot_lend_its_name_as_a_report_part_number(tmp_path):
    original = source(
        tmp_path,
        "mixed",
        [
            ("计划", [["序号", "机种名", "量具名称", "量具编号", "测量参数", "分析类型"], [1, "Ab-1", "卡尺", "V9", "长度", "GR&R"]]),
            ("记录", [["重复性与再现性"], ["零件号", "Ab-1"], ["量具名称", "卡尺"], ["测量参数", "长度"], ["结论", "可接受"], ["%GRR", 4.5], ["ndc", 6]]),
        ],
    )
    assert clause_1(original).status == "UNABLE"  # no control plan in the batch
    assert clause_2(original).status == "UNABLE"


def partial_related_original(tmp_path, monkeypatch, name, prepared, *, page_two):
    import fitz
    from documents.contracts import ConversionArtifact

    path = tmp_path / f"{name}.pdf"
    with fitz.open() as paper:
        for caption in ("Measurement plan", "Page two"):
            paper.new_page().insert_text((25, 50), caption)
        paper.save(path)
    diagnostics = {"pdf_v2_diagnostics": {"original_pages": [{"page": 1, "success": True}, {"page": 2, "success": page_two}]}}
    monkeypatch.setattr("audit.tools.read.convert_pdf_to_excel_auto", lambda *_a, **_k: ConversionArtifact(success=True, xlsx_path=str(prepared.path), diagnostics=diagnostics))
    monkeypatch.setattr("audit.checker_lib.uaes.tables.workbook_cell_sources", lambda *_a: ({(0, r, c): (1, [10, 10, 30, 30]) for r in range(1, 8) for c in range(1, 8)}, 1.0))
    return Original(name, path)


@pytest.mark.parametrize(("complete", "gauge", "expected"), [(True, "卡尺", "PASS"), (False, "卡尺", "UNABLE"), (False, "千分尺", "NG")])
def test_msa_1_full_control_plan_scope_and_independent_missing_gauge(tmp_path, monkeypatch, complete, gauge, expected):
    target = source(tmp_path, "msa", [("MSA计划", [["序号", "零件号", "量具名称", "量具编号", "测量参数", "分析类型"], [1, "PX-A", "卡尺", "Q9", "步距", "GR&R"]])])
    table = source(tmp_path, "prepared", [("控制计划", [["零件号", "PX-A"], ["工序名称/操作描述", "评价/测量技术"], ["成型", gauge]])])
    plan = partial_related_original(tmp_path, monkeypatch, "plan", table, page_two=complete)
    result = clause_1(target, group(("控制计划", [plan])))
    assert result.status == expected, result.suggestions
    if not complete:
        assert any("第2页未能定位表格" in d.message for d in result.evidence.diagnostics)


@pytest.mark.parametrize("complete", [True, False])
def test_msa_3_and_6_cover_every_pgqp1_entry_not_just_the_read_page(tmp_path, monkeypatch, complete):
    from audit.checkers.uaes.U05.checker import clause_3, clause_6

    target = source(
        tmp_path,
        "study",
        [("Kappa", [["Kappa"], ["零件号", "PX-A"], ["量具名称", "通止规"], ["测量参数", "步距"], ["Kappa", 0.9], ["结论", "可接受"]])],
    )
    table = source(tmp_path, "prepared", [("PGQP1", [["Part No/零件号:", "PX-A"], ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"], ["步距", "SC", "通止规"]])])
    plan = partial_related_original(tmp_path, monkeypatch, "plan", table, page_two=complete)
    for entry in (clause_3, clause_6):
        result = entry(target, group(("测量系统分析评价", [target]), ("E12", [plan])))
        assert result.status == ("PASS" if complete else "UNABLE"), result.suggestions
        assert result.supply is None
        if not complete:
            assert any("第2页未能定位表格" in d.message for d in result.evidence.diagnostics)


@pytest.mark.parametrize(
    ("header", "status"),
    [
        ([["产品名称/描述(Part name/description):", "Q12-77支架"]], "PASS"),  # the one part written beside the name
        ([["产品名称/描述(Part name/description):", "Q12-77、Q12-78支架"]], "UNABLE"),  # two parts: undetermined
        ([["产品名称/描述(Part name/description):", "支架"]], "UNABLE"),  # a name only: no part number
        ([["零件号", "Q12-78"], ["产品名称/描述(Part name/description):", "Q12-77支架"]], "NG"),  # the part-number field wins
    ],
)
def test_a_named_name_field_supplies_the_control_plan_part_only_without_a_part_number_field(tmp_path, header, status):
    rows = [["零件号 Part Number"], ["Q12-77"], ["量具名称", "综合检具"], ["结论", "可接受"]]
    target = source(tmp_path, "study", [("Kappa", rows)])
    cp = source(tmp_path, "control", [("控制计划", [*header, ["工序名称/操作描述", "评价/测量技术"], ["出货检验", "目视"]])])
    result = clause_4(target, group(("测量系统分析评价", [target]), ("控制计划", [cp])))
    assert result.status == status, result.suggestions


@pytest.mark.parametrize(("grr_part", "status"), [("AB-4", "PASS"), (None, "UNABLE")])
def test_suite_clause_takes_the_part_number_the_suite_writes_for_a_file_without_one(tmp_path, grr_part, status):
    """MSA:6 judges the suite: a Cgk sheet without a part number uses the one number the suite's reports share."""
    from audit.checkers.uaes.U05.checker import clause_6

    target = source(tmp_path, "cgk", [("Cgk", [["量具名称", "卡尺"], ["Cg", 1.6], ["Cgk", 1.5]])])
    grr = source(tmp_path, "grr", [("GRR", [["重复性与再现性"], ["零件号", grr_part], ["量具名称", "卡尺"], ["测量参数", "壁厚"], ["结论", "可接受"], ["%GRR", 4.5], ["ndc", 6]])])
    rows = [["零件号", "特殊特性名称", "特性值", "测量设备"], ["AB-4", "壁厚", "", "卡尺"], ["AB-5", "长度", "", "卡尺"]]
    listing = source(tmp_path, "list", [("特殊特性清单", rows)])
    outcome = clause_6(target, group(("测量系统分析评价", [target, grr]), ("过程特殊特性清单", [listing])))
    assert outcome.status == status, outcome.suggestions


def test_a_counting_gauge_without_any_kappa_study_naming_it_fails_even_with_an_unknown_plan_part(tmp_path):
    """No Kappa study names the plug gauge anywhere in the suite: the missing study is proven whatever the row's part."""
    plan = [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, None, "5.6-5.8mm", "塞规", "/", "Kappa"]]
    target = source(tmp_path, "suite", [("计划", plan), ("小样法", [["Part Number零件号:F1-0042"], ["gauge name 量具名称", "塞规5.6-5.8mm"]])])
    outcome = clause_2(target)
    assert outcome.status == "NG", outcome.suggestions
    assert "塞规" in outcome.suggestions


@pytest.mark.parametrize(("feature", "status"), [("2#螺栓孔", "PASS"), (None, "NG")])
def test_a_kappa_study_that_states_no_characteristic_covers_none(tmp_path, feature, status):
    """MSA:3 requires a Kappa file 「载明覆盖该量具所判特性」; a study stating no characteristic covers no PGQP1 item."""
    from audit.checkers.uaes.U05.checker import clause_3

    rows = [["Kappa"], ["零件号", "F1-0042"], ["量具名称", "塞规"], ["测量参数", feature], ["结论", "可接受"]]
    target = source(tmp_path, "study", [("Kappa", rows)])
    pg = source(tmp_path, "pg", [("PGQP1", [["Part No/零件号:", "F1-0042"], ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"], ["2#螺栓孔", "SC", "塞规"]])])
    outcome = clause_3(target, group(("测量系统分析评价", [target]), ("E12", [pg])))
    assert outcome.status == status, outcome.suggestions


@pytest.mark.parametrize(
    ("headings", "cell", "status"),
    [
        (["序号", "产品名称", "测量参数", "量具名称", "量具编号", "分析类型"], "F1-0042", "PASS"),  # the part written in the named column
        (["序号", "产品名称", "测量参数", "量具名称", "量具编号", "分析类型"], "阀体", "UNABLE"),  # a product name is no part number
        (["序号", "零件号", "测量参数", "量具名称", "量具编号", "分析类型"], "F1-0042", "PASS"),  # a part-number column as before
    ],
)
def test_plan_product_name_column_supplies_the_part_only_as_a_single_id(tmp_path, headings, cell, status):
    plan = [headings, [1, cell, "6.5–6.8 mm", "卡尺", "Gauge-X", "GR&R"]]
    study = [["重复性与再现性"], ["零件号", "F1-0042"], ["量具名称", "卡尺"], ["测量参数(mm)", "6.6"], ["参数规格(mm)", "+0.2/−0.1"], ["结论", "可接受"], ["%GRR", 4.5], ["ndc", 6]]
    outcome = clause_2(source(tmp_path, "measurement", [("计划", plan), ("统计", study)]))
    assert outcome.status == status, outcome.suggestions
