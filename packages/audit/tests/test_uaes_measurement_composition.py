"""The measurement clauses compose signed conditions over located workbook values."""

from pathlib import Path

import pytest
from audit.checker_core import ProofChecker, proof_text_reader
from audit.checkers.uaes.U05.checker import clause_1, clause_2, clause_4, clause_5
from audit.contracts import AuditInput, GroupContextInput
from audit.customer_leaves import leaf_rules
from audit.proofs import BlockedGap, RuleGap, ScopeDefect, SupplyDefect, TargetDefect, UnreadGap
from documents.original import Original
from openpyxl import Workbook

pytestmark = pytest.mark.usefixtures("frozen_uaes_proofs")


def test_every_passage_the_checker_quotes_is_in_its_clause():
    from audit.kernel import measurement_system as checker

    text = {rule["id"]: rule["rule_to_check"] for rule in leaf_rules("UAES", "U05")["rules"]}
    quoted = {
        "MSA:1": ("PLAN_FIELDS", "PLAN_SERIAL", "PLAN_ANALYSIS", "PLAN_COVERAGE", "PLAN_ROWS"),
        "MSA:2": (
            *("SUITE_PLAN", "SUITE_REPORT", "MATCH_KEY", "FEATURE_STATED", "REPORT_COUNT", "EVERY_GAUGE"),
            *("GRR_CONCLUSION", "KAPPA_CONCLUSION", "GRR_LIMIT", "GRR_APPROVAL", "NDC_LIMIT", "KAPPA_LIMIT"),
        ),
        "MSA:3": ("PGQP1_PLAN", "KAPPA_FILE"),
        "MSA:4": ("OUTGOING_KAPPA", "_OUTGOING_SCOPE"),
        "MSA:5": ("CG_PAIR", "CG_VALUES"),
        "MSA:6": ("SC_SOURCE", "SC_REPORT", "SC_COVERAGE"),
    }
    assert all(getattr(checker, name) in text[clause_id] for clause_id, names in quoted.items() for name in names)


def found(result, *kinds):
    """The points of a result's proof, of the given kinds."""
    return [point for point in result.proof.proof_points() if not kinds or isinstance(point, kinds)]


def supplies(result):
    return [(need.document, need.part_number) for need in found(result, SupplyDefect)]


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
    values = {(getattr(src.locator, "sheet", None), getattr(src.locator, "cell", None), src.excerpt) for src in result.evidence.sources}
    assert ("统计", "B4", "6.6") in values
    assert ("统计", "B7", "4.5") in values


@pytest.mark.parametrize(("first", "second", "expected"), [(1.33, 1.33, "PASS"), (1.29, 1.5, "NG"), (1.5, None, "NG"), (1.29, None, "NG")])
def test_cgk_requires_both_metrics_in_same_assessment(tmp_path, first, second, expected):
    target = source(tmp_path, "study", [("统计", [["Cg", first], ["Cgk", second]])])
    result = clause_5(target)
    assert result.status == expected
    if second is not None:
        assert {(check.field, check.locator.cell) for check in result.proof.target_checks} == {("Cg", "B1"), ("Cgk", "B2")}
    elif first < 1.33:
        assert {point.kind for point in result.proof.proof_points()} == {"scope_defect", "target_defect"}


@pytest.mark.parametrize(("cgk", "expected"), [(1.5, "PASS"), (1.2, "NG")])
def test_cgk_value_follows_a_written_equals_sign_and_a_blank_row(tmp_path, cgk, expected):
    """A40 Cgk sheets write `Cg =` | blank | blank | `=` | value, with a blank row before `Cgk=`."""
    rows = [["Cg =", None, None, "=", 1.6], [], ["Cgk=", None, None, "=", cgk]]
    result = clause_5(source(tmp_path, "study", [("统计", rows)]))
    assert result.status == expected
    assert any(getattr(src.locator, "cell", None) == "E1" for src in result.evidence.sources)


@pytest.mark.parametrize(("last", "expected"), [("1.33", "PASS"), ("1.20", "NG"), ("〔看不清〕", "UNABLE")])
def test_cgk_requires_every_assessment_including_inline_results(tmp_path, last, expected):
    rows = [["第一组"], ["Cg", 1.6, "Cgk", 1.5], ["第二组"], ["Cg：1.40"], [f"Cgk = {last}"]]
    outcome = clause_5(source(tmp_path, "study", [("能力指数", rows)]))
    assert outcome.status == expected
    assert {check.locator.cell for check in outcome.proof.target_checks} == {"B2", "D2", "A4", "A5"}
    if expected == "NG":
        (low,) = found(outcome, TargetDefect)
        assert (low.field, low.actual, low.source.locator.cell) == ("Cgk", last, "A5")
    elif expected == "UNABLE":
        assert found(outcome, UnreadGap) and not found(outcome, ScopeDefect)


def test_cgk_side_by_side_study_headings_keep_incomplete_pairs_separate(tmp_path):
    rows = [["研究甲", None, "研究乙"], ["Cg", 1.6, "Cgk", 1.5]]
    outcome = clause_5(source(tmp_path, "study", [("能力指数", rows)]))
    assert outcome.status == "NG"
    assert len(found(outcome, ScopeDefect)) == 2


@pytest.mark.parametrize(("last", "expected"), [(1.33, "PASS"), (1.2, "NG"), ("■", "UNABLE")])
def test_cgk_column_headings_bind_every_row_in_printed_order(tmp_path, last, expected):
    rows = [["评定", "Cgk", "Cg"], ["甲", 1.8, 1.6], [], ["乙", last, 1.5]]
    outcome = clause_5(source(tmp_path, "study", [("能力指数", rows)]))
    assert outcome.status == expected
    assert {(c.field, c.locator.cell) for c in outcome.proof.target_checks} == {("Cgk", "B2"), ("Cg", "C2"), ("Cgk", "B4"), ("Cg", "C4")}


@pytest.mark.parametrize("middle", [["乙", None, None], [None, "#DIV/0!", "#DIV/0!"]])
def test_missing_cgk_pair_keeps_its_sites_and_later_assessments(tmp_path, middle):
    rows = [["评定", "Cgk", "Cg"], ["甲", 1.8, 1.6], middle, ["丙", 0, 1.7], ["审核", 0, 0]]
    result = clause_5(source(tmp_path, "study", [("能力指数", rows)]))
    (missing,) = found(result, ScopeDefect)
    (low,) = found(result, TargetDefect)
    assert {"B3", "C3"} <= {site.locator.cell for site in missing.sources}
    assert (low.field, low.actual, low.source.locator.cell) == ("Cgk", "0", "B4")


@pytest.mark.parametrize(("value", "expected"), [("1.33", "PASS"), ("1.21", "NG"), (None, "UNABLE")])
def test_native_cgk_table_requires_readable_values_on_the_original_page(tmp_path, value, expected):
    import fitz

    path = tmp_path / "study.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        for x in (10, 130, 320):
            page.draw_line((x, 10), (x, 160))
        for y in (10, 60, 110, 160):
            page.draw_line((10, y), (320, y))
        for row, fields in enumerate((("Study", "Capability Index"), ("Cg", "1.5"), ("Cgk", value or "1.52"))):
            for col, field in enumerate(fields):
                page.insert_text((22 + 120 * col, 37 + 50 * row), field)
        if value is None:
            page.draw_rect((136, 117, 200, 150), fill=(0, 0, 0))
        pdf.save(path)
    outcome = clause_5(path)
    assert outcome.status == expected
    if expected == "NG":
        (low,) = found(outcome, TargetDefect)
        assert (low.field, low.actual, low.source.locator.page) == ("Cgk", value, 1)
    elif expected == "UNABLE":
        assert not found(outcome, ScopeDefect, TargetDefect)


@pytest.mark.parametrize(
    ("cgk", "rating", "break_page", "expected"),
    [("1.33", "不合格。", False, "PASS"), ("1.32", "合格。", False, "NG"), ("1.6", "合格。", True, "UNABLE")],
)
def test_cgk_pdf_subscripts_and_merged_measurements_belong_to_one_assessment(tmp_path, cgk, rating, break_page, expected):
    import fitz

    path = tmp_path / "study.pdf"
    studies = [("g =", "1.50", ""), ("gk =", cgk, rating)]
    with fitz.open() as pdf:
        for rows in [studies[:1], studies[1:]] if break_page else [studies]:
            page = pdf.new_page()
            bottom = 60 + 80 * len(rows)
            for x in (20, 140, 320, 420):
                page.draw_line((x, 20), (x, bottom))
            page.draw_line((220, 20), (220, 60))  # The measured values span two columns.
            for y in range(20, bottom + 1, 40):
                page.draw_line((20, y), (420, y))
            page.insert_text((32, 45), "Capability Index")
            for i, (subscript, value, printed) in enumerate(rows):
                y = 125 + 80 * i
                page.insert_text((32, y - 40), "C")
                page.insert_text((32, y), subscript)
                page.insert_text((160, y), value)
                if printed:
                    page.insert_text((330, y), printed, fontname="china-s")
        pdf.save(path)
    result = clause_5(path)
    assert result.status == expected
    comparisons = [item for item in result.proof.outcomes if item.kind == "met" and (item.point_id or "").endswith("/rating")]
    if break_page:
        assert not comparisons and found(result, UnreadGap)
        return
    (comparison,) = comparisons
    assert [s.excerpt for s in comparison.witnesses] == [rating]
    assert any("登记冲突" in note for note in result.proof.notes)
    sources = result.evidence.sources
    assert len({s.locator for s in sources if s.excerpt == "C"}) == 2
    assert {"g=", "gk=", "1.50", cgk} <= {"".join(s.excerpt.split()) for s in sources}
    assert {t.field for t in result.proof.target_checks} == {"Cg", "Cgk"}


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([["甲", "C"], [None, "g =", 1.5], ["乙", "C"], [None, "gk =", 1.6]], "NG"),
        ([[None, "C"], ["甲", "g =", 1.5], [None, "C"], ["乙", "gk =", 1.6]], "NG"),
        ([["C"], ["g =", 1.5], ["C"], ["gk =", None, "合格"]], "NG"),
        ([["C"], ["g =", 1.5], ["C"], ["gk =", 1.6, "合格"], ["要求：Cg、Cgk ≥ 1.67"]], "UNABLE"),
        ([["C"], ["g =", 1.5], ["C"], ["gk =", "〔看不清〕", "合格"]], "UNABLE"),
        ([["C"], ["g =", 1.5], ["C"], ["gk =", 1.6], ["其他研究"], ["判定", "NG"]], "PASS"),
        ([["Cg", 1.5], ["Cgk", 1.6], ["判定标准", "NG"]], "PASS"),
    ],
)
def test_cgk_does_not_confirm_a_rating_without_comparable_operands_in_its_group(tmp_path, rows, expected):
    result = clause_5(source(tmp_path, "study", [("能力指数", rows)]))
    assert result.status == expected
    assert not any(item.kind == "met" and (item.point_id or "").endswith("/rating") for item in result.proof.outcomes)
    assert not any("登记冲突" in note for note in result.proof.notes)
    if expected == "UNABLE":
        assert result.proof.scope.checked < result.proof.scope.total


def test_each_plan_has_to_pass_once_when_another_has_no_outgoing_inspection(tmp_path):
    target = source(tmp_path, "measurement", [("说明", [["研究资料"]])])
    inactive = source(tmp_path, "plan-one", [("控制计划", [["零件号", "F123456789"], ["工序名称/操作描述", "评价/测量技术"], ["铆接", "人工"]])])
    active = source(tmp_path, "plan-two", [("控制计划", [["零件号", "F123456789"], ["工序名称/操作描述", "评价/测量技术"], ["出货检验", "人工"]])])
    result = clause_4(target, group(("测量系统分析评价", [target]), ("控制计划", [inactive, active])))
    assert result.status == "NG"
    assert "plan-two.xlsx" in result.suggestions and "plan-one.xlsx" not in result.suggestions
    assert [document for document, _part in supplies(result)] == ["Kappa报告"]


@pytest.mark.parametrize("note", [None, "valid", "corrupt"])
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
        values = {(src.file_version_id, getattr(src.locator, "kind", None)) for src in result.evidence.sources}
        assert {("report", "pdf_page"), ("plan", "xlsx_cell")} <= values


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
    cells = {(getattr(src.locator, "cell", None), src.excerpt) for src in result.evidence.sources}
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


@pytest.mark.parametrize(("waiver", "expected"), [(False, "NG"), (True, "PASS")])
def test_ndc_uses_all_readings_and_attributes_the_waiver_to_its_own_study(tmp_path, monkeypatch, waiver, expected):
    rows = [["重复性与再现性"], ["零件号", "AB-4"], ["量具名称", "卡尺"], ["测量参数", "壁厚"], ["结论", "合格"], ["%GRR", 20], ["ndc", 3], ["ndc", 6], ["客户批准", "批准单:CN-7"]]
    waiver_text = "本次壁厚研究已获公差带豁免 WS-13"
    if waiver:
        rows.append(["公差带豁免说明", waiver_text])
    monkeypatch.setattr("audit.tools.text.read_facts", lambda _task, *, sources, result, **kwargs: result.model_validate({key: {"state": "documented"} for key in sources}))
    study = source(tmp_path, "study", [("研究", rows), ("计划", [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "AB-4", "壁厚", "卡尺", "S1", "GR&R"]])])
    report = clause_2(study)
    assert report.status == expected, report.suggestions
    assert {check.field for check in report.proof.target_checks} == {"%GRR"}
    if waiver:
        assert "批准单:CN-7" in report.suggestions and waiver_text in report.suggestions
        assert {src.locator.cell for src in report.proof.cited_sources() if getattr(src.locator, "sheet", None) == "研究"} >= {"B6", "B7", "B9", "B10"}
    else:
        assert any(isinstance(point, ScopeDefect) and "公差带豁免说明" in point.requirement for point in report.proof.proof_points())


def test_a_failed_metric_does_not_close_another_studys_approval_requirement(tmp_path, monkeypatch):
    observed = []
    statement = "已申请批准，等待客户回复"

    import json
    from types import SimpleNamespace

    def read_support(_task, *, prompt, **kwargs):
        sources = json.loads(prompt)
        observed.extend(sources.values())
        return SimpleNamespace(output={key: {"state": "absent"} for key in sources})

    monkeypatch.setattr("audit.tools.text.get_runtime", lambda: SimpleNamespace(allow_model_tools=True))
    monkeypatch.setattr("documents.ai.run_json", read_support)
    plan = [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"]]
    sheets = [("计划", plan)]
    for i, (feature, grr) in enumerate((("壁厚", 45), ("步距", 20)), 1):
        plan.append([i, "AB-4", feature, "卡尺", f"S{i}", "GR&R"])
        study = [["重复性与再现性"], ["零件号", "AB-4"], ["量具名称", "卡尺"], ["量具编号", f"S{i}"], ["测量参数", feature], ["结论", "合格"], ["%GRR", grr], ["ndc", 6]]
        study.append(["客户批准", statement if i == 2 else "不适用的说明"])
        sheets.append((feature, study))
    result = clause_2(source(tmp_path, "studies", sheets))
    assert observed == [statement]
    assert result.status == "NG"
    assert "大于30%" in result.suggestions and "未附客户批准或整改说明" in result.suggestions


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


@pytest.mark.parametrize(("gauge_number", "expected"), [("G-1", "UNABLE"), (None, "NG")])
def test_control_plan_without_measurement_header_only_blocks_coverage(tmp_path, gauge_number, expected):
    from audit.models import ExcelRange
    from audit.proofs import UnreadGap, Violated

    target = source(tmp_path, "msa", [("计划", [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "PART-A1", "长度", "卡尺", gauge_number, "GR&R"]])])
    plan = source(tmp_path, "control", [("控制计划", [["工序名称/操作描述", "其他"], ["机加", "备注"]])])

    result = clause_1(target, group(("控制计划", [plan])))

    assert result.status == expected
    (gap,) = (point for point in result.proof.proof_points() if isinstance(point, UnreadGap))
    assert gap.point_id == "control-plan-coverage"
    assert [(site.file_version_id, site.locator) for site in gap.sources] == [("control", ExcelRange(sheet="控制计划", start="A1", end="B2"))]
    defects = [outcome.defect for outcome in result.proof.outcomes if isinstance(outcome, Violated)]
    assert len(defects) == (0 if gauge_number else 1)
    if defects:
        assert "量具编号" in defects[0].point_id
        assert defects[0].source.file_version_id == "msa"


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
        assert [document for document, _part in supplies(result)] == ["Kappa报告"]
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


@pytest.mark.parametrize(("grr", "expected"), [(45, "NG"), (4.5, "UNABLE")])
def test_statement_timeout_is_not_a_supplier_defect_or_a_reason_to_drop_other_findings(tmp_path, monkeypatch, grr, expected):
    from types import SimpleNamespace

    import documents.ai as ai
    from audit.proofs import ReadFailure

    def fail_read(task, **_kwargs):
        raise ai.AIError("timeout", "timed out")

    monkeypatch.setattr(ai, "run_json", fail_read)
    target = source(
        tmp_path,
        "measurement",
        [
            ("计划", [["序号", "零件号", "量具名称", "量具编号", "测量项目", "计划分析类型"], [1, "R-7", "卡尺", "G-1", "步距", "GR&R"]]),
            ("统计", [["重复性与再现性"], ["零件号", "R-7"], ["量具名称", "卡尺"], ["测量参数", "步距"], ["结论", "本次综合评估结果需结合附件理解"], ["%GRR", grr], ["ndc", 6]]),
        ],
    )
    monkeypatch.setattr("audit.tools.text.get_runtime", lambda: SimpleNamespace(allow_model_tools=True))
    result = clause_2(target)
    assert result.status == expected
    (receipt,) = result.proof.text_readings
    assert receipt.failure is ReadFailure.TIMEOUT
    assert [s.locator.cell for gap in found(result, UnreadGap) if gap.failure is ReadFailure.TIMEOUT for s in gap.sources] == ["B5"]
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
    assert result.status == "NG"
    assert supplies(result) == [("Kappa报告", "F123456789")]
    assert result.suggestions.count("Kappa独立文件") == 1
    assert "“控制计划A”第3–92行（出货检验／人工）" in result.suggestions
    assert "“控制计划B”第3、5行（出货检验／人工）" in result.suggestions
    assert "“控制计划B”第6行（GP12／目视）" in result.suggestions
    assert "“控制计划B”第7行（GP12／目测）" in result.suggestions and "尚不能确定" in result.suggestions
    # Every row the defect names is cited: the proof keeps all its witnesses, not the first hundred read.
    assert result.evidence and len(result.evidence.sources) >= 95
    places = {(getattr(src.locator, "sheet", None), getattr(src.locator, "cell", None)) for src in result.evidence.sources}
    assert ("控制计划A", "B3") in places and ("控制计划A", "B92") in places


@pytest.mark.parametrize(("feature", "expected"), [("运输", "PASS"), ("发货前测量", "UNABLE"), ("运输及出货检验", "UNABLE")])
def test_kappa_distinguishes_a_shipping_check_from_the_inspection_operation(tmp_path, feature, expected):
    study = source(tmp_path, "study", [("GP12检验人员 Kappa分析", [["零件号", "AB-1"], ["Kappa", 0.3]])])
    rows = [
        ["零件号", "AB-1"],
        ["工序号", "工序名称/操作描述", "产品特性", "特殊特性", "规格/描述", "评价/测量技术", "频率"],
        [150, "出货检验", "外观", "外观GP12", None, "目视", "每批"],
        [160, "Delivery 发货", feature, None, "发货前按检查基准书检测尺寸", "目测、CMM", "每批"],
    ]
    plan = source(tmp_path, "plan", [("控制计划", rows)])
    result = clause_4(study, group(("测量系统分析评价", [study]), ("控制计划", [plan])))
    assert result.status == expected, result.suggestions
    if expected == "PASS":
        cited = {(s.file_version_id, s.locator.cell) for s in result.proof.outcomes[0].witnesses}
        assert {("plan", cell) for cell in ("B1", "A3", "B3", "D3", "F3", "A4", "B4", "C4", "E4", "F4")} <= cited
        assert ("study", "B1") in cited and "GP12" in result.suggestions
    else:
        assert found(result, RuleGap) and not supplies(result)


def test_kappa_shipping_scope_question_cannot_erase_a_missing_study(tmp_path):
    study = source(tmp_path, "study", [("GP12检验人员 Kappa分析", [["零件号", "AB-1"], ["Kappa", 0.9]])])
    rows = [
        ["零件号", "AB-1"],
        ["工序名称/操作描述", "规格/描述", "评价/测量技术", "特殊特性"],
        ["出货检验", "标签", "目视"],
        ["发货", "发货前检验尺寸", "目测"],
        ["铆接", "连接", "机器", "GP12"],
    ]
    plan = source(tmp_path, "plan", [("控制计划", rows)])
    result = clause_4(study, group(("测量系统分析评价", [study]), ("控制计划", [plan])))
    assert result.status == "NG" and found(result, RuleGap)
    assert supplies(result) == [("Kappa报告", "AB-1")]


@pytest.mark.parametrize(("field", "value", "expected"), [("备注", "终检人员", "NG"), ("分析对象", "终检人员", "PASS"), ("量具名称", "综合检具", "PASS")])
def test_kappa_personnel_cover_only_the_corresponding_inspection(tmp_path, field, value, expected):
    gp12 = source(tmp_path, "first", [("GP12检验人员 Kappa分析", [["零件号", "AB-1"], ["Kappa", 0.8]])])
    other = source(tmp_path, "second", [("Kappa", [["零件号", "AB-1"], [field, value], ["结论", "不合格"]])])
    rows = [["零件号", "AB-1"], ["工序名称/操作描述", "评价/测量技术"], ["GP12", "目视"], ["最终检验", "感官检验"]]
    plan = source(tmp_path, "plan", [("控制计划", rows)])
    result = clause_4(gp12, group(("测量系统分析评价", [gp12, other]), ("控制计划", [plan])))
    assert result.status == expected, result.suggestions
    if expected == "NG":
        assert "最终检验" in result.suggestions and "第3行" not in result.suggestions
    else:
        assert any(s.file_version_id == "second" and s.excerpt == value for s in result.proof.outcomes[0].witnesses)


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
    cited = {(getattr(s.locator, "sheet", None), s.excerpt) for s in outcome.evidence.sources}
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
    """零件名称 is an alias of 零件号; a report with both ("零件号 F1-0042", "零件名称 支架") is identified by its number."""
    target = source(
        tmp_path,
        "measurement",
        [
            ("计划", [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "F1-0042", "步距", "卡尺", "ID-2", "GR&R"]]),
            ("GRR", [["重复性与再现性"], ["零件号", "F1-0042"], ["零件名称", "支架"], ["量具名称", "卡尺"], ["测量参数", "步距"], ["结论", "可接受"], ["%GRR", 4.5], ["ndc", 6]]),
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


def converted_plan(monkeypatch, prepared, name, *, title="MSA", header=None, page_two=None, page_breaks=()):
    """The converted cells must point to the same text on the original page."""
    import fitz
    from documents.contracts import ConversionArtifact
    from openpyxl import load_workbook

    path = prepared.path.with_name(f"{name}.pdf")
    cells = {}
    book = load_workbook(prepared.path)
    with fitz.open() as pdf:
        for index, sheet in enumerate(book):
            page = pdf.new_page(width=2600, height=842)
            page.insert_text((40, 40), title, fontname="china-s")
            if header and not index:
                page.insert_text((40, 70), header, fontname="china-s")
            for row in sheet.iter_rows():
                if (index, row[0].row) in page_breaks:
                    page = pdf.new_page(width=2600, height=842)
                for cell in row:
                    x, y = 40 + 420 * (cell.column - 1), 360 + 45 * cell.row
                    cells[index, cell.row, cell.column] = (page.number + 1, [x, y, x + 410, y + 40])
                    if cell.value is not None:
                        page.insert_text((x + 4, y + 15), str(cell.value), fontsize=8, fontname="china-s")
        if page_two is not None:
            pdf.new_page().insert_text((25, 50), "Page two")
        pdf.save(path)
    book.close()
    diagnostics = {} if page_two is None else {"pdf_v2_diagnostics": {"original_pages": [{"page": 1, "success": True}, {"page": 2, "success": page_two}]}}
    monkeypatch.setattr("audit.tools.read.convert_pdf_to_excel_auto", lambda *_a, **_k: ConversionArtifact(success=True, xlsx_path=str(prepared.path), diagnostics=diagnostics))
    monkeypatch.setattr("audit.checker_lib.uaes.tables.workbook_cell_sources", lambda *_a: (cells, 1.0))
    return Original(name, path)


@pytest.mark.parametrize(("complete", "gauge", "expected"), [(True, "卡尺", "PASS"), (False, "卡尺", "UNABLE"), (False, "千分尺", "NG")])
def test_msa_1_full_control_plan_scope_and_independent_missing_gauge(tmp_path, monkeypatch, complete, gauge, expected):
    target = source(tmp_path, "msa", [("MSA计划", [["序号", "零件号", "量具名称", "量具编号", "测量参数", "分析类型"], [1, "PX-A", "卡尺", "Q9", "步距", "GR&R"]])])
    table = source(tmp_path, "prepared", [("控制计划", [["零件号", "PX-A"], ["工序名称/操作描述", "评价/测量技术"], ["成型", gauge]])])
    plan = converted_plan(monkeypatch, table, "plan", title="Measurement plan", page_two=complete)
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
    plan = converted_plan(monkeypatch, table, "plan", title="Measurement plan", page_two=complete)
    for entry in (clause_3, clause_6):
        result = entry(target, group(("测量系统分析评价", [target]), ("E12", [plan])))
        assert result.status == ("PASS" if complete else "UNABLE"), result.suggestions
        assert not found(result, SupplyDefect)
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
    if status == "PASS":
        witnesses = {(site.file_version_id, getattr(site.locator, "cell", None)) for point in outcome.proof.outcomes if point.kind == "met" for site in point.witnesses}
        assert {("list", "A2"), ("list", "B2"), ("list", "D2"), ("grr", "B2"), ("grr", "B4"), ("grr", "B5"), ("grr", "B6"), ("grr", "B7")} <= witnesses
        assert ("list", "D3") not in witnesses


@pytest.mark.parametrize("same_sheet", [True, False])
def test_feature_studies_use_each_lists_own_heading_and_part_column(tmp_path, same_sheet):
    from audit.checkers.uaes.U05.checker import clause_6

    study = [["重复性与再现性"], ["零件号", "AB-4"], ["量具名称", "卡尺"], ["测量参数", "壁厚"], ["结论", "可接受"], ["%GRR", 4.5], ["ndc", 6]]
    target = source(tmp_path, "study", [("GRR", study)])
    first = [["零件号", "特殊特性名称", "测量设备"], ["AB-4", "壁厚", "卡尺"], ["备注", "符号说明", "其他"]]
    second = [["特性名称", "测量设备", "产品名称/零件号\nName / Code"], ["长度", None, "组件 AB-4"], ["审核", None, "AB-4"]]
    sheets = [("主表", first + second)] if same_sheet else [("主表", first), ("附表", [[]] * 12 + second)]
    listing = source(tmp_path, "list", sheets)
    result = clause_6(target, group(("测量系统分析评价", [target]), ("过程特殊特性清单", [listing])))
    (missing,) = found(result, ScopeDefect)
    expected = ("主表", "B5") if same_sheet else ("附表", "B14")
    assert expected in {(s.locator.sheet, s.locator.cell) for s in missing.sources}


def test_equipment_column_absent_only_in_one_section_keeps_another_sections_defect(tmp_path):
    from audit.checkers.uaes.U05.checker import clause_6

    target = source(tmp_path, "study", [("Cgk", [["零件号", "AB-4"], ["Cg", 1.7], ["Cgk", 1.8]])])
    rows = [["零件号", "特性名称", "测量设备"], ["AB-4", "壁厚", None], ["零件号", "特性名称"], ["AB-4", "长度"]]
    listing = source(tmp_path, "list", [("清单", rows)])
    result = clause_6(target, group(("测量系统分析评价", [target]), ("过程特殊特性清单", [listing])))
    (missing,) = found(result, ScopeDefect)
    (pending,) = found(result, UnreadGap)
    assert "C2" in {s.locator.cell for s in missing.sources}
    assert "控制计划" in pending.reason and "B4" in {s.locator.cell for s in pending.sources}


def test_a_counting_gauge_without_any_kappa_study_naming_it_fails_even_with_an_unknown_plan_part(tmp_path):
    """No Kappa study names the plug gauge anywhere in the suite: the missing study is proven whatever the row's part."""
    plan = [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, None, "5.6-5.8mm", "塞规", "/", "Kappa"]]
    target = source(tmp_path, "suite", [("计划", plan), ("小样法", [["Part Number零件号:F1-0042"], ["gauge name 量具名称", "塞规5.6-5.8mm"]])])
    outcome = clause_2(target)
    assert outcome.status == "NG", outcome.suggestions
    assert "塞规" in outcome.suggestions


@pytest.mark.parametrize(("gauge", "feature", "status"), [("塞规", "2#螺栓孔", "PASS"), ("塞规", None, "NG"), ("Plug Gauge", "2#螺栓孔", "PASS"), ("Plug Gauge", None, "NG")])
def test_a_kappa_study_that_states_no_characteristic_covers_none(tmp_path, gauge, feature, status):
    """MSA:3 requires a Kappa file 「载明覆盖该量具所判特性」; a study stating no characteristic covers no PGQP1 item."""
    from audit.checkers.uaes.U05.checker import clause_3

    rows = [["Kappa"], ["零件号", "F1-0042"], ["量具名称", "塞规"], ["测量参数", feature], ["结论", "可接受"]]
    target = source(tmp_path, "study", [("Kappa", rows)])
    pg = source(tmp_path, "pg", [("PGQP1", [["Part No/零件号:", "F1-0042"], ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"], ["2#螺栓孔", "SC", gauge]])])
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


def located(result):
    return {(getattr(src.locator, "sheet", None), getattr(src.locator, "cell", None), src.excerpt) for src in result.evidence.sources}


@pytest.mark.parametrize(
    ("numbers", "extra", "status", "said"),
    [
        (("G-1", "P-2"), False, "UNABLE", "两张量具表的序号和量具编号逐行一致，合起来按一张计划表读"),
        (("G-1", "P-3"), False, "NG", "序号2的量具编号两表不同（“P-2”与“P-3”）"),
        (("G-1", "P-2"), True, "NG", "序号3只在一张表里有"),
    ],
)
def test_a_gauge_list_and_an_msa_plan_agreeing_row_by_row_are_one_plan(tmp_path, numbers, extra, status, said):
    """Product owner, 2026-12-04: the list has the characteristics, the plan the analysis types; merged only when every row agrees."""
    listing = [["产品编号", "F1-0042"], ["序号", "量具名称", "编号", "检验项目"], [1, "卡尺", "G-1", "长度"], [2, "塞规", "P-2", "孔径"]]
    plan = [["序号", "量具名称", "编号/No.", "评价方法"], [1, "卡尺", numbers[0], "GR&R"], [2, "塞规", numbers[1], "Kappa"]] + ([[3, "千分尺", "M-3", "GR&R"]] if extra else [])
    result = clause_1(source(tmp_path, "suite", [("量具清单", listing), ("MSA计划", plan)]))
    assert result.status == status, result.suggestions  # merged and complete: only the absent control plan stays open
    assert said in result.suggestions
    if status == "UNABLE":
        # Each field cites the cell that writes it; the header part number serves every row.
        assert {("MSA计划", "D2", "GR&R"), ("量具清单", "D3", "长度"), ("量具清单", "B1", "F1-0042")} <= located(result)
    else:
        assert "计划表“量具清单”没有计划分析类型列" in result.suggestions  # read alone, as before


@pytest.mark.parametrize(
    ("headings", "status"),
    [
        (["序号", "零件号", "测量特性", "量具名称", "编号", "分析类型"], "UNABLE"),
        (["序号", "零件号", "测量特性", "量具名称", "编号/No.", "分析类型"], "UNABLE"),
        (["序号", "零件号", "测量特性", "量具名称", "产品编号", "分析类型"], "NG"),  # 产品编号 never numbers a gauge
        (["序号", "零件号", "编号", "测量特性", "量具名称", "分析类型"], "NG"),  # 编号 not right after the gauge name
    ],
)
def test_a_bare_number_heading_numbers_the_gauge_only_right_after_its_name(tmp_path, headings, status):
    row = {"序号": 1, "零件号": "F1-0042", "测量特性": "长度", "量具名称": "卡尺", "分析类型": "GR&R"}
    result = clause_1(source(tmp_path, "plan", [("计划", [headings, [row.get(heading, "G-1") for heading in headings]])]))
    assert result.status == status, result.suggestions
    if status == "NG":
        assert "没有量具编号列" in result.suggestions


@pytest.mark.parametrize(
    ("header", "heading", "column", "code", "status"),
    [
        ("F1-0042", None, None, "F1-0042", "PASS"),  # one header number is every row's part
        ("F1-0042 F1-0043", None, None, "F1-0042", "UNABLE"),  # two numbers: the plan's part is undetermined
        ("F1-0042 F1-0043", None, None, "F9-0001", "NG"),  # a report differing from every one is another part's
        ("F1-0043", "零件号", "F1-0042", "F1-0042", "PASS"),  # the table's own part column wins over its header
        ("F1-0042", "产品名称", "支架壳体", "F1-0042", "PASS"),  # a product-name column is no part-number column
        ("F1-0042", "产品名称", "F1-0042", "F1-0042", "PASS"),
        ("F1-0042", "产品名称", "F1-0043", "F1-0042", "UNABLE"),  # it and the header write different parts
    ],
)
def test_a_plan_header_part_number_serves_a_table_without_a_part_column(tmp_path, header, heading, column, code, status):
    """Product owner, 2026-12-04: without a part-number column in the table, the number above it is every row's part."""
    headings = ["序号", *([heading] if heading else []), "测量特性", "量具名称", "量具编号", "分析类型"]
    plan = [["零件号：", header], headings, [1, *([column] if column else []), "6.5–6.8 mm", "卡尺", "Gauge-X", "GR&R"]]
    study = [["重复性与再现性"], ["零件号", code], ["量具名称", "卡尺"], ["测量参数(mm)", "6.6"], ["参数规格(mm)", "+0.2/−0.1"], ["结论", "可接受"], ["%GRR", 4.5], ["ndc", 6]]
    target = source(tmp_path, "measurement", [("计划", plan), ("统计", study)])
    outcome = clause_2(target)
    assert outcome.status == status, outcome.suggestions
    if status == "UNABLE":
        assert "计划的零件号定不下来" in outcome.suggestions
        gaps = found(outcome, UnreadGap)
        assert gaps and all({("计划", header), ("统计", code), ("计划", "卡尺"), ("统计", "卡尺")} <= {(s.locator.sheet, s.excerpt) for s in gap.sources} for gap in gaps)
    if status == "NG":
        assert "报告零件号与每一个都不同" in outcome.suggestions
        point = next(p for p in found(outcome, ScopeDefect) if p.point_id.endswith("/part"))
        assert {(s.locator.sheet, s.excerpt) for s in point.sources} >= {("计划", header), ("统计", code), ("计划", "卡尺"), ("统计", "卡尺")}
    assert clause_1(target).status == "UNABLE"  # 零件号/适用范围 is written either way; no control plan in the batch


@pytest.mark.parametrize("header", ["产品编号: Product No.：F1-0042 F1-0043", None])
def test_a_pdf_plan_reads_the_part_number_written_above_its_table(tmp_path, monkeypatch, header):
    prepared = source(tmp_path, "prepared", [("MSA计划", [["序号", "量具名称", "测量特性", "量具编号", "分析类型"], [1, "卡尺", "长度", "G-1", "GR&R"]])])
    result = clause_1(converted_plan(monkeypatch, prepared, "plan", title="MSA计划表", header=header))
    if header:
        assert result.status == "UNABLE", result.suggestions  # complete plan, no control plan in the batch
        assert "零件号/适用范围取表头所写F1-0042、F1-0043" in result.suggestions
        pages = [{**src.locator.model_dump(mode="json"), "file_version_id": src.file_version_id} for src in result.evidence.sources if src.excerpt == "F1-0042 F1-0043"]
        assert pages and pages[0]["kind"] == "pdf_page" and pages[0]["page"] == 1
    else:
        assert result.status == "NG" and "没有零件号/适用范围列" in result.suggestions


@pytest.mark.parametrize(
    ("p1_heading", "p2_heading", "p2_first", "grouped", "status"),
    [
        ("检验项目", "〔看不清〕", 3, False, "UNABLE"),
        ("〔看不清〕", "检验项目", 3, True, "UNABLE"),
        ("检验项目", "检验项目", 3, False, "UNABLE"),
        ("检验项目", "检验项目", 1, True, "NG"),
    ],
)
def test_a_pdf_list_continued_on_the_next_page_is_one_list_even_with_an_unreadable_heading(tmp_path, monkeypatch, p1_heading, p2_heading, p2_first, grouped, status):
    """The same page sequence can occupy one or two sheets. A serial restart begins a separate list."""
    heading = ["序号/S/N", "量具名称/Gauge name", "编号/No."]
    first = [[*heading, p1_heading], [1, "卡尺 Caliper", "G-1", "长度"], [2, "塞规 Pin Gauge", "P-2", "孔径"]]
    second = [[*heading, p2_heading], [p2_first, "塞尺 Feeler", "S-3", "间隙"]]
    pages = [("Unknown", first + second)] if grouped else [("Unknown", first), ("Unknown_2", second)]
    prepared = source(
        tmp_path,
        "prepared",
        [
            *pages,
            (
                "Unknown_3",
                [
                    ["序号 S/N", "量具名称 Gauge name", "编号 No.", "评价方法 Evaluated method"],
                    [1, "卡尺 Caliper", "G-1", "G R&R"],
                    [2, "塞规 Pin Gauge", "P-2", "R&R"],
                    [3, "塞尺 Feeler", "S-3", "R&R"],
                ],
            ),
        ],
    )
    breaks = [(0, len(first) + 1)] if grouped else []
    result = clause_1(converted_plan(monkeypatch, prepared, "suite", header="产品编号：F1-0042", page_breaks=breaks))
    assert result.status == status, result.suggestions
    if status == "UNABLE":
        assert "第1–2页与第3页两张量具表的序号和量具编号逐行一致" in result.suggestions


@pytest.mark.parametrize("plan_title", ["MSA计划表", "〔看不清〕 MSA Planning Form"])
def test_a_gauge_list_and_an_msa_plan_on_later_pages_are_grouped_apart(plan_title):
    """Titled pages group apart, so the wider plan never stitches onto the list before it and loses its columns."""
    from audit.checker_lib.uaes.resources.msa import PDF_SPECS
    from documents.pdf._grouping import group_pages

    texts = ["监视和测量装置清单 Measurement Gauge List", "监视和测量装置清单", f"{plan_title} 产品名称", plan_title, "重复性及再现性分析报告", "备注"]

    class Pages:
        def extract_pages_text(self, _content: bytes) -> list[str]:
            return texts

    groups = group_pages(b"", page_count=len(texts), grouping=PDF_SPECS[0].grouping, pdf_extractor=Pages())
    assert [(group.label, group.pages) for group in groups] == [("监视和测量装置清单", (0, 1)), ("MSA计划表", (2, 3)), ("重复性及再现性分析报告", (4, 5))]


@pytest.mark.parametrize(("p3_heading", "wanted"), [("〔看不清〕", "以评价者为对象的Kappa研究"), ("量具类型(计量型或计数型)/Gauge Type (variable or attribute)", "以评价者为对象的Kappa研究")])
def test_a_heading_one_page_could_not_read_is_spelled_by_the_same_column_on_another_page(tmp_path, monkeypatch, p3_heading, wanted):
    """The MSA plan runs over pages 2–3; page 3's 量具类型 heading is unreadable, yet its X光机 row declares 计数型."""
    heading = ["序号/S/N", "量具名称/Gauge name", "编号/No.", "量具类型(计量型或计数型)/Gauge Type (variable or attribute)", "评价方法/Evaluated method"]
    prepared = source(
        tmp_path,
        "prepared",
        [
            ("Unknown", [["序号/S/N", "量具名称/Gauge name", "编号/No.", "检验项目"], [1, "卡尺 Caliper", "G-1", "长度"], [2, "X光机 X-ray Machine", "X-2", "砂孔"]]),
            ("Unknown_2", [heading, [1, "卡尺 Caliper", "G-1", "计量型/Variable", "GR&R"]]),
            ("Unknown_3", [[*heading[:3], p3_heading, heading[4]], [2, "X光机 X-ray Machine", "X-2", "计数型/Attribute", "Kappa"]]),
        ],
    )
    outcome = clause_2(converted_plan(monkeypatch, prepared, "suite", header="产品编号：F1-0042"))
    said = [part for part in outcome.suggestions.split("；") if "X光机" in part]
    assert said and wanted in said[0], outcome.suggestions


@pytest.mark.parametrize(("named", "status"), [("碰数仪", "PASS"), ("Height Gauge", "PASS"), ("千分尺", "NG")])
def test_a_gauge_name_written_in_chinese_and_english_is_named_by_either(tmp_path, named, status):
    plan = [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "F1-0042", "6.5–6.8 mm", "碰数仪 Height Gauge", "H-1", "GR&R"]]
    study = [["重复性与再现性"], ["零件号", "F1-0042"], ["量具名称", named], ["测量参数(mm)", "6.6"], ["参数规格(mm)", "+0.2/−0.1"], ["结论", "可接受"], ["%GRR", 4.5], ["ndc", 6]]
    outcome = clause_2(source(tmp_path, "measurement", [("计划", plan), ("统计", study)]))
    assert outcome.status == status, outcome.suggestions


@pytest.mark.parametrize(("serial", "number", "name"), [(2, "〔看不清〕", "塞规"), (2, "〔看不清〕", "〔看不清〕"), ("〔看不清〕", "P-2", "塞规"), (2, "=1/0", "塞规")])
def test_plan_join_requires_both_keys_before_borrowing_or_denying_a_column(tmp_path, serial, number, name):
    listing = [["产品编号", "F1-0042"], ["序号", "量具名称", "编号", "检验项目"], [1, "卡尺", "G-1", "长度"], [serial, name, number, "孔径"]]
    plan = [["序号", "量具名称", "编号/No.", "评价方法"], [1, "卡尺", "G-1", "GR&R"], [2, "塞规", "P-2", "Kappa"]]
    result = clause_1(source(tmp_path, "suite", [("量具清单", listing), ("MSA计划", plan)]))
    assert result.status == "UNABLE"
    key = "A4" if isinstance(serial, str) else "C4"
    assert any(isinstance(gap, UnreadGap) and gap.scope_label == "计划表配对" and any(s.locator.cell == key for s in gap.sources) for gap in result.proof.proof_points())
    listing[2][-1] = None
    result = clause_1(source(tmp_path, "defect", [("量具清单", listing), ("MSA计划", plan)]))
    assert result.status == "NG"
    assert [p.source.locator.cell for p in result.proof.proof_points() if isinstance(p, TargetDefect)] == ["D3"]
    assert not any(isinstance(p, ScopeDefect) for p in result.proof.proof_points())


def test_two_blank_gauge_numbers_cannot_supply_a_missing_method_column(tmp_path):
    listing = [["产品编号", "F1-0042"], ["序号", "量具名称", "编号", "检验项目"], [1, "卡尺", None, "长度"]]
    plan = [["序号", "量具名称", "编号", "评价方法"], [1, "卡尺", None, "GR&R"]]
    result = clause_1(source(tmp_path, "blank", [("量具清单", listing), ("计划", plan)]))
    assert found(result, ScopeDefect)
    assert [p.source.locator.cell for p in found(result, TargetDefect)] == ["C3"]


@pytest.mark.parametrize(("number", "column"), [("G-1", "评价方法"), ("〔看不清〕", "备注")])
def test_multiple_possible_plans_do_not_authorize_first_match_or_prove_absence(tmp_path, number, column):
    listing = [["产品编号", "F1-0042"], ["序号", "量具名称", "编号", "检验项目"], [1, "卡尺", "G-1", "长度"]]
    first = [["序号", "量具名称", "编号", "评价方法"], [1, "卡尺", "G-1", "GR&R"]]
    second = [["序号", "量具名称", "编号", column], [1, "卡尺", number, "Kappa"]]
    result = clause_1(source(tmp_path, "multiple", [("量具清单", listing), ("计划一", first), ("计划二", second)]))
    assert result.status == "UNABLE"
    assert {s.locator.sheet for gap in found(result, UnreadGap) if gap.scope_label == "计划表配对" for s in gap.sources} == {"计划一", "计划二"}


@pytest.mark.parametrize(
    ("gauge", "feature", "status_1", "status_2"),
    [("量具名称", "〔看不清〕", "UNABLE", "UNABLE"), ("〔看不清〕", "检验项目", "UNABLE", "UNABLE"), ("量具名称", "备注", "NA", "NG")],
)
def test_a_gauge_list_heading_the_transcription_could_not_read_leaves_the_plan_open(tmp_path, gauge, feature, status_1, status_2):
    listing = [["序号", gauge, "编号", feature], [1, "卡尺", "G-1", "长度"]]
    plan = [["序号", "量具名称", "编号/No.", "评价方法"], [1, "卡尺", "G-1", "GR&R"]]
    study = [["重复性与再现性"], ["零件号", "F1-0042"], ["量具名称", "卡尺"], ["测量参数(mm)", "6.6"], ["参数规格(mm)", "+0.2/−0.1"], ["结论", "可接受"], ["%GRR", 4.5], ["ndc", 6]]
    target = source(tmp_path, "suite", [("量具清单", listing), ("MSA计划", plan), ("统计", study)])
    first, second = clause_1(target), clause_2(target)
    assert (first.status, second.status) == (status_1, status_2), (first.suggestions, second.suggestions)
    if status_1 == "UNABLE":
        assert "量具表的列头有看不清的格" in first.suggestions
        assert "量具表列头看不清" in second.suggestions and "没有测量系统分析计划表" not in second.suggestions


def test_a_gauge_name_the_transcription_could_not_read_is_not_audited(tmp_path):
    plan = [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "F1-0042", "6.5–6.8 mm", "卡尺", "G-1", "GR&R"], [2, "F1-0042", "孔径", "〔看不清〕", "G-2", "GR&R"]]
    study = [["重复性与再现性"], ["零件号", "F1-0042"], ["量具名称", "卡尺"], ["测量参数(mm)", "6.6"], ["参数规格(mm)", "+0.2/−0.1"], ["结论", "可接受"], ["%GRR", 4.5], ["ndc", 6]]
    outcome = clause_2(source(tmp_path, "measurement", [("计划", plan), ("统计", study)]))
    assert outcome.status == "UNABLE", outcome.suggestions  # never "〔看不清〕 has no GR&R report"
    assert "量具名称看不清" in outcome.suggestions


@pytest.mark.parametrize(("code", "status"), [("F1-0042", "PASS"), ("F9-0001", "NG")])
def test_an_attribute_report_form_reads_the_part_under_its_label_not_the_next_label(tmp_path, code, status):
    """ "MSA—Attribute Report" forms print rows of three labels with their values on the line below."""
    import fitz

    path = tmp_path / "attribute.pdf"
    with fitz.open() as paper:
        page = paper.new_page()
        for x, y, text in [
            (205, 60, "MSA-Attribute Report"),
            (396, 95, "Record No: 11"),
            *((x, 105, text) for x, text in ((36, "Customer"), (258, "Gage Name"), (396, "Appraiser A"))),
            *((x, 116, text) for x, text in ((136, "UAES"), (298, "PIN GAUGE"), (446, "Ding"))),
            *((x, 127, text) for x, text in ((36, "Part Number"), (258, "Gage Number"), (396, "Appraiser B"))),
            *((x, 138, text) for x, text in ((119, code), (295, "CMX-P244"), (453, "Feng"))),
            *((x, 151, text) for x, text in ((36, "Part Name"), (258, "Gage Type"), (396, "Appraiser C"))),
            *((x, 163, text) for x, text in ((124, "Body"), (311, "Attribute"), (461, "Sun"))),
            *((x, 174, text) for x, text in ((36, "Denote Requirement"), (258, "Trials"), (304, "Parts"), (350, "Appraisers"), (396, "Date Performed"))),
            *((x, 186, text) for x, text in ((129, "Hole"), (277, "3"), (321, "50"), (369, "3"), (458, "2025/07/29"))),
            (36, 300, "Kappa"),
            (150, 300, "0.95"),
            (36, 320, "Conclude: Acceptable"),
        ]:
            page.insert_text((x, y), text, fontsize=8)
        paper.save(path)
    report = Original("report", path)
    plan = source(tmp_path, "plan", [("MSA计划", [["序号", "零件号", "量具名称", "量具编号", "测量项目", "计划分析类型"], ["1", "F1-0042", "塞规 Pin Gauge", "CMX-P244", "Hole", "Kappa"]])])
    result = clause_2(report, group(("测量系统分析评价", [report, plan])))
    assert result.status == status, result.suggestions
    if status == "NG":
        assert "零件号F9-0001" in result.suggestions


@pytest.mark.parametrize(
    ("declared", "kind"),
    [
        (["计数型/Attribute"], "counting"),
        (["计量型 Variable", "计量型"], "variable"),
        ([""], "unknown"),
        (["计数型", "计量型"], "unknown"),
        (["计量型或计数型"], "unknown"),
        (["〔看不清〕"], "unknown"),
    ],
)
def test_an_unlisted_gauge_is_classed_by_the_type_its_plan_declares(declared, kind):
    from audit.checker_lib.uaes.msa import declared_kind, gauge_kind

    # MSA:2 lists counting gauges with 「等」: a name its lists do not cover (X光机) takes the plan's own declaration.
    assert gauge_kind("X光机 X-ray Machine") == "unknown"
    assert declared_kind(declared) == kind


@pytest.mark.parametrize(("field", "value", "root_cell"), [(None, None, "B1"), ("零件号", "", "F2"), ("项目名", "项目甲", None), ("零件号", '=IF(1,"A","B")', None)])
def test_mixed_list_requires_a_proven_plan_identity_defect_to_link(tmp_path, field, value, root_cell):
    from audit.checkers.uaes.U05.checker import clause_6

    header = ["序号", "量具名称", "量具编号", "测量参数", "分析类型"]
    row = [1, "卡尺", "G1", "壁厚", "GR&R"]
    if field:
        header.append(field)
        row.append(value)
    plan = source(tmp_path, "plan", [("计划", [header, row])])
    study = source(tmp_path, "report", [("GRR", [["量具名称", "卡尺"], ["%GRR", 6], ["ndc", 8]])])
    listing = source(tmp_path, "list", [("清单", [["零件号", "特殊特性名称", "特性值", "测量设备"], ["AB-4", "壁厚", "2", "卡尺"], ["AB-5", "高度", "3", "卡尺"]])])
    batch = group(("测量系统分析评价", [plan, study]), ("过程特殊特性清单", [listing]))
    root = clause_1(plan, batch)
    dependent = clause_6(study, batch)
    assert dependent.status == "UNABLE", dependent.suggestions
    if root_cell is None:
        assert not [p for p in found(root) if p.point_id == "plan-identity"] and not found(dependent, BlockedGap)
        if field == "零件号":
            (gap,) = found(dependent, UnreadGap)
            assert [(src.file_version_id, src.locator.cell) for src in gap.sources] == [("plan", "F2")]
        if field == "项目名":
            assert root.status == "UNABLE"  # Scope is a valid MSA:1 value; no control plan for coverage.
        return
    assert root.status == "NG"
    (primary,) = [p for p in found(root) if p.point_id == "plan-identity"]
    (blocked,) = found(dependent, BlockedGap)
    # No 零件号 column is a column to add; an empty one is a cell to fill.
    assert isinstance(primary, ScopeDefect)
    assert (blocked.dependency_clause_id, blocked.dependency_point_id, blocked.point_id) == ("MSA:1", primary.point_id, "select-listed-part")
    if field is None:
        assert (primary.requirement, primary.observation) == ("计划表设“零件号/适用范围”列，每行填写", "计划表没有“零件号/适用范围”列")
    else:
        assert (primary.requirement, primary.observation) == ("计划表每行填写“零件号/适用范围”", "计划表有行没有填写“零件号/适用范围”")
    assert blocked.sources == primary.sources
    locators = [{**src.locator.model_dump(mode="json"), "file_version_id": src.file_version_id} for src in primary.sources]
    assert all(loc["file_version_id"] == "plan" and loc["sheet"] == "计划" for loc in locators)
    assert root_cell in [loc["cell"] for loc in locators]
    assert all(src in root.evidence.sources and src in dependent.evidence.sources for src in primary.sources)
    # A second plan copy without identity leaves the repair owner ambiguous, even if the plans look identical.
    other = source(tmp_path, "other", [("计划", [header, row])])
    batch = group(("测量系统分析评价", [plan, study, other]), ("过程特殊特性清单", [listing]))
    unresolved = clause_6(study, batch)
    assert unresolved.status == "UNABLE" and not found(unresolved, BlockedGap)


@pytest.mark.parametrize("complete", [True, False])
def test_plan_identity_diagnostic_needs_complete_pdf_and_does_not_add_checks(tmp_path, monkeypatch, complete):
    from audit.checker_lib.uaes.msa import MsaFacts
    from audit.checkers.uaes.U05.checker import clause_6

    grid = source(tmp_path, "plan-grid", [("MSA计划", [["序号", "量具名称", "量具编号", "测量项目", "分析类型"], [1, "卡尺", "G2", "长度", "GR&R"]])])
    plan = converted_plan(monkeypatch, grid, "plan", title="Measurement plan", page_two=complete)
    listing = source(tmp_path, "list", [("清单", [["零件号", "特殊特性名称", "特性值", "测量设备"], ["AB-4", "壁厚", "2", "卡尺"], ["AB-5", "长度", "3", "卡尺"]])])
    batch = group(("测量系统分析评价", [plan]), ("过程特殊特性清单", [listing]))
    cases = [clause_1(plan, batch), clause_6(plan, batch)]
    monkeypatch.setattr(MsaFacts, "absent_plan_identity", lambda *_: ())
    controls = [clause_1(plan, batch), clause_6(plan, batch)]
    for case, control in zip(cases, controls, strict=True):
        # Locating the identity adds a defect, not a check: the same places are cited and counted.
        assert (case.status, case.checks_performed, set(case.evidence.sources)) == (control.status, control.checks_performed, set(control.evidence.sources))
        located = [p for p in found(case) if p.point_id == "plan-identity" or isinstance(p, BlockedGap)]
        assert bool(located) is complete
        for point in located:
            assert all(src.locator.kind == "pdf_page" for src in point.sources)


@pytest.mark.parametrize("gauge", ["卡尺", "千分尺", "投影"])
def test_plan_identity_action_does_not_suppress_a_separate_missing_gauge(tmp_path, gauge):
    plan = source(tmp_path, "msa", [("计划", [["序号", "量具名称", "量具编号", "测量参数", "分析类型"], [1, "卡尺", "G1", "长度", "GR&R"]])])
    controls = source(tmp_path, "control", [("控制计划", [["工序名称/操作描述", "评价/测量技术"], ["成型", gauge]])])
    outcome = clause_1(plan, group(("控制计划", [controls])))
    assert outcome.status == "NG" and found(outcome)
    # The missing plan row of a control-plan gauge is its own point, at the plan heading, beside the plan identity.
    gauges = [p for p in found(outcome) if p.point_id == "control-plan-gauges"]
    if gauge != "卡尺":
        (point,) = gauges
        # The control plan's words as written (「投影」), never the gauge family's name (投影仪).
        assert point.observation == f"控制计划测量技术写了“{gauge}”，计划表中没有这些量具的行"
        assert point.requirement == f"计划表为控制计划测量技术写的“{gauge}”设计划行"
        # The plan heading, where the row is added, and the control plan's cell that uses the gauge.
        sites = [{**src.locator.model_dump(mode="json"), "file_version_id": src.file_version_id} for src in point.sources]
        assert {site["sheet"] for site in sites} == {"计划", "控制计划"}
        assert [site["cell"] for site in sites if site["sheet"] == "控制计划"] == ["B2"]
    else:
        assert not gauges


def test_control_plan_techniques_left_to_a_person_are_asked_beside_the_verdict(tmp_path):
    # A technique neither known as a gauge nor planned is the SQE's question, whatever the conclusion.
    plan = source(tmp_path, "msa", [("计划", [["序号", "量具名称", "量具编号", "测量参数", "分析类型"], [1, "卡尺", "G1", "长度", "GR&R"]])])
    controls = source(tmp_path, "control", [("控制计划", [["工序名称/操作描述", "评价/测量技术"], ["成型", "千分尺"], ["焊接", "拉力试验机"]])])
    outcome = clause_1(plan, group(("控制计划", [controls])))
    assert outcome.status == "NG"
    (question,) = outcome.fact_questions
    assert question.field == "control-plan-gauges" and question.merge_scope == "batch"
    # Where the control plan writes it is said in the question, which sits in this file.
    assert question.prompt == "控制计划《control.xlsx》工作表「控制计划」的测量技术写了“拉力试验机”（B3），计划表里没有同名的行：其中哪些是量具，要在测量系统分析计划表里设行？"
    # At the plan table's read heading (its gauge columns), where such rows are added, not at one heading cell.
    assert question.locator.model_dump(mode="json") == {"kind": "xlsx_range", "sheet": "计划", "start": "B1", "end": "D1"}


def test_bilingual_gauge_names_cannot_resolve_another_cells_uncertain_technique(tmp_path):
    plan = source(tmp_path, "msa", [("计划", [["量具名称", "量具编号", "测量参数", "分析类型"], ["卡尺", "G1", "长度", "GR&R"]])])
    methods = [["工序名称/操作描述", "评价/测量技术"], ["成型", "卡尺、投影\nCaliper, projection、外部实验室"], ["焊接", "projection"]]
    control = source(tmp_path, "control", [("控制计划", methods)])
    result = clause_1(plan, group(("控制计划", [control])))
    (missing,) = [p for p in found(result) if p.point_id == "control-plan-gauges"]
    assert "投影" in missing.observation and "卡尺" not in missing.observation
    assert [s.locator.cell for s in missing.sources if s.file_version_id == "control"] == ["B2"]
    (question,) = result.fact_questions
    assert "外部实验室" in question.prompt and "projection" in question.prompt
    assert "B3" in question.prompt and question.prompt.count("B2") == 1


def test_a_plan_without_a_core_column_says_so_at_its_heading(tmp_path):
    plan = source(tmp_path, "msa", [("计划", [["序号", "零件号", "量具名称", "量具编号", "测量参数"], [1, "AB-4", "卡尺", "G1", "长度"]])])
    controls = source(tmp_path, "control", [("控制计划", [["工序名称/操作描述", "评价/测量技术"], ["成型", "卡尺"]])])
    outcome = clause_1(plan, group(("控制计划", [controls])))
    assert outcome.status == "NG"
    (point,) = [p for p in found(outcome) if p.point_id.endswith("/columns")]
    assert (point.requirement, point.observation) == ("计划表设“计划分析类型”列，每行填写", "计划表没有“计划分析类型”列")
    assert {src.locator.sheet for src in point.sources} == {"计划"}
    # The missing column is the clause's one problem here, and it has its point: nothing else is proven wrong.
    assert [p.point_id for p in found(outcome)] == [point.point_id]


def test_existing_header_with_unread_value_is_not_a_proven_missing_identity_field(tmp_path):
    from audit.checkers.uaes.U05.checker import clause_6

    plan = source(tmp_path, "plan", [("MSA计划", [["产品编号：", '=IF(1,"AB-4","AB-5")'], ["序号", "量具名称", "量具编号", "测量项目", "分析类型"], [1, "卡尺", "G1", "长度", "GR&R"]])])
    listing = source(tmp_path, "list", [("清单", [["零件号", "特殊特性名称", "特性值", "测量设备"], ["AB-4", "壁厚", "2", "卡尺"], ["AB-5", "长度", "3", "卡尺"]])])
    batch = group(("测量系统分析评价", [plan]), ("过程特殊特性清单", [listing]))
    root, dependent = clause_1(plan, batch), clause_6(plan, batch)
    assert (root.status, dependent.status) == ("UNABLE", "UNABLE")
    assert any(p.point_id.endswith("/part-header") for p in root.proof.proof_points())
    assert not [p for p in found(root) if p.point_id == "plan-identity"] and not found(dependent, BlockedGap)


def test_a_report_count_shortfall_does_not_point_at_another_characteristics_study(tmp_path):
    """The shortfall is the number of matching studies; a study of another characteristic is not its counterexample."""
    plan = [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "F1-0042", "6.5–6.8 mm", "卡尺", "A1", "GR&R"], [2, "F1-0042", "6.5–6.8 mm", "卡尺", "A2", "GR&R"]]

    def study(parameter):
        return [["重复性与再现性"], ["零件号", "F1-0042"], ["量具名称", "卡尺"], ["测量参数(mm)", parameter], ["参数规格(mm)", "+0.2/−0.1"], ["结论", "可接受"], ["%GRR", 4.5], ["ndc", 6]]

    outcome = clause_2(source(tmp_path, "measurement", [("计划", plan), ("统计1", study("6.6")), ("统计2", study("9.6"))]))
    assert outcome.status == "NG" and "同类量具报告份数不足" in outcome.suggestions
    assert not any(point.point_id.startswith("卡尺/F1-0042/") for point in found(outcome))


def _grr(part, gauge, feature):
    return [["重复性与再现性"], ["零件号", part], ["量具名称", gauge], ["测量参数(mm)", feature], ["参数规格(mm)", "+0.2/−0.1"], ["结论", "可接受"], ["%GRR", 4.5], ["ndc", 6]]


@pytest.mark.parametrize(
    ("extra", "status", "conflict"),
    [
        ([["序号", "量具名称", "量具编号", "评价方法"], [1, "卡尺", "G1", "GR&R"]], "NG", True),
        ([["零件号", "F1-0042"], ["序号", "量具名称", "量具编号", "评价方法"], [1, "卡尺", "G1", "GR&R"]], "UNABLE", False),
        ([["序号", "量具名称", "量具编号", "件号"], [1, "卡尺", "G1", "F1-0042"]], "UNABLE", False),
        ([["序号", "量具名称", "量具编号", "零件号", "〔看不清〕"], [2, "卡尺", "G2", "F1-0042", "长度"]], "UNABLE", False),
        # A second row might match the report. The first row still has no report of its own.
        ([["序号", "量具名称", "量具编号", "零件号", "测量特性"], [2, "〔看不清〕", "G2", "F1-0042", "长度"]], "NG", False),
    ],
)
def test_report_part_conflict_requires_excluding_every_possible_plan_match(tmp_path, extra, status, conflict):
    """Uncertain pairing alone cannot change the part if the other list supplies no part identity."""
    plan = [["产品编号", "F1-0043 F1-0044"], ["序号", "量具名称", "量具编号", "测量特性"], [1, "卡尺", "〔看不清〕", "6.5–6.8 mm"]]
    target = source(tmp_path, "measurement", [("计划", plan), ("补充", extra), ("统计", _grr("F1-0042", "卡尺", "6.6"))])
    result = clause_2(target)
    assert result.status == status, result.suggestions
    assert found(result, UnreadGap)
    points = [p for p in found(result, ScopeDefect) if p.point_id.endswith("/part")]
    assert bool(points) == conflict
    if conflict:
        assert {s.excerpt for s in points[0].sources} >= {"F1-0042", "F1-0043 F1-0044", "卡尺"}


@pytest.mark.parametrize(
    ("numbers", "status"),
    [
        (("G-1", "G-1", "G- 1"), "PASS"),
        (("G-1", "G-1", "G-1", "G-2", "G-2"), "NG"),
        (("G-1", "g-1"), "NG"),
        (("G-1", "〔看不清〕"), "UNABLE"),
        (("〔看不清〕", "G-1"), "UNABLE"),
        (("G-1", "G-2", "〔看不清〕"), "NG"),
    ],
)
def test_instrument_count_and_plan_occurrences_are_separate(tmp_path, numbers, status):
    head = ["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"]
    copies = []
    for index, number in enumerate(numbers):
        sheets = [("计划", [head, [1, "F1-0042", "6.5–6.8 mm", "卡尺", number, "GR&R"]])]
        if not index:
            sheets.append(("统计", [*_grr("F1-0042", "卡尺", "6.6"), ["量具编号", "R-3"]]))
        copies.append(source(tmp_path, f"copy{index}", sheets))
    result = clause_2(copies[0], group(("测量系统分析评价", copies)))
    assert result.status == status, result.suggestions
    sites = {s.file_version_id for s in result.proof.scope.searched_sources if getattr(s.locator, "cell", None) == "E2"}
    assert sites == {d.file_version_id for d in copies}
    if status == "NG":
        assert "2台" in result.suggestions and "只有1份" in result.suggestions
        assert len(found(result, ScopeDefect)) == 1
    if "〔看不清〕" in numbers:
        assert any(s.file_version_id == f"copy{numbers.index('〔看不清〕')}" for gap in found(result, UnreadGap) for s in gap.sources)


def _named_study(tmp_path, name, instrument, operator, specimen, day):
    plan = [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "F1-0042", "6.5–6.8 mm", "卡尺", instrument, "GR&R"]]
    study = [*_grr("F1-0042", "卡尺", "6.6"), ["评价人员", operator], ["样本编号", specimen], ["测量日期", day]]
    return source(tmp_path, name, [("计划", plan), ("GRR", study)])


@pytest.mark.parametrize(("last_day", "expected"), [("2025-01-03", "PASS"), ("2025-01-02", "UNABLE")])
def test_only_a_pair_of_whole_independent_studies_can_cover_two_instruments(tmp_path, last_day, expected):
    # The first report overlaps both others. Only the latter two can establish independence.
    first = _named_study(tmp_path, "first", "G1", "张", "A", "2025-01-01")
    second = _named_study(tmp_path, "second", "G1", "张", "B", "2025-01-02")
    third = _named_study(tmp_path, "third", "G2", "李", "A", last_day)
    result = clause_2(first, group(("测量系统分析评价", [first, second, third])))
    assert result.status == expected, result.suggestions


@pytest.mark.parametrize(
    ("person", "sample", "day", "expected"),
    [
        ("张", "A", "2025-01-01", "NG"),
        ("李", "B", "2025-01-02", "PASS"),
        ("张", "A", "2025-01-02", "UNABLE"),
        ("李", None, "2025-01-02", "UNABLE"),
    ],
)
def test_repeated_report_title_requires_independent_study_evidence(tmp_path, person, sample, day, expected):
    first = _named_study(tmp_path, "first", "G1", "张", "A", "2025-01-01")
    second = _named_study(tmp_path, "second", "G2", person, sample, day)
    result = clause_2(first, group(("测量系统分析评价", [first, second])))
    assert result.status == expected
    if expected == "PASS":
        positions = {(s.file_version_id, getattr(s.locator, "cell", None)) for s in result.proof.scope.searched_sources if getattr(s.locator, "sheet", None) == "GRR"}
        assert {(file, cell) for file in ("first", "second") for cell in ("B9", "B10", "B11")} <= positions


@pytest.mark.parametrize(("other_number", "expected"), [("G-1", "NG"), ("G-10", "PASS"), ("AG-1", "PASS")])
def test_blank_equipment_number_can_only_be_recovered_from_a_complete_identifier(tmp_path, other_number, expected):
    cgk = source(tmp_path, "cgk", [("能力", [["测量设备"], ["名称 Object", "卡尺"], ["编号 Equipment No."], ["Cg", 1.5], ["Cgk", 1.6], ["备注", other_number]])])
    plan = [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "F1-0042", "6.5–6.8 mm", "卡尺", "G-1", "GR&R"]]
    other = source(tmp_path, "plan", [("计划", plan), ("统计", _grr("F1-0042", "千分尺", "6.6"))])
    assert clause_2(cgk, group(("测量系统分析评价", [cgk, other]))).status == expected


def test_plan_copies_writing_different_gauge_numbers_say_which_file_writes_which_and_where(tmp_path):
    head = ["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"]
    first = source(tmp_path, "msa-1", [("计划", [head, [1, "F1-0042", "6.5–6.8 mm", "卡尺", "G-2026", "GR&R"]]), ("统计", _grr("F1-0042", "卡尺", "6.6"))])
    second = source(tmp_path, "msa-2", [("计划", [head, [1, "F1-0042", "6.5–6.8 mm", "卡尺", "G-2025", "GR&R"]])])
    batch = group(("测量系统分析评价", [first, second]))
    outcome = clause_2(first, batch)
    assert outcome.status == "NG" and "同类量具报告份数不足" in outcome.suggestions
    (point,) = [p for p in found(outcome) if p.point_id.endswith("-copies")]
    # What each copy writes, in plain words; how the checker counted stays in its reason.
    assert point.observation == "计划表第2行“卡尺”的量具编号各份写得不一样：《msa-1.xlsx》写G-2026，《msa-2.xlsx》写G-2025"
    assert point.requirement == "各份计划表第2行“卡尺”的量具编号改成一致；确有另一台的，为它补GR&R报告"
    sites = {(src.file_version_id, src.locator.sheet, getattr(src.locator, "cell", None)) for src in point.sources}
    assert {("msa-1", "计划", "E2"), ("msa-2", "计划", "E2")} <= sites and any(sheet == "统计" for _file, sheet, _cell in sites)
    assert [p.point_id for p in found(outcome)] == [point.point_id]


def test_plan_copies_differing_from_the_study_say_the_number_the_study_writes(tmp_path):
    head = ["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"]
    first = source(tmp_path, "msa-1", [("计划", [head, [1, "F1-0042", "6.5–6.8 mm", "卡尺", "G-2026", "GR&R"]]), ("统计", [*_grr("F1-0042", "卡尺", "6.6"), ["量具编号", "G-2026"]])])
    second = source(tmp_path, "msa-2", [("计划", [head, [1, "F1-0042", "6.5–6.8 mm", "卡尺", "G-2025", "GR&R"]])])
    outcome = clause_2(first, group(("测量系统分析评价", [first, second])))
    (point,) = [p for p in found(outcome) if p.point_id.endswith("-copies")]
    # The study's own number says which copy disagrees with it, at the cell it is read from.
    assert point.observation == "计划表第2行“卡尺”的量具编号各份写得不一样：《msa-1.xlsx》写G-2026，《msa-2.xlsx》写G-2025；《msa-1.xlsx》“统计”的GR&R报告写G-2026"
    assert ("msa-1", "统计", "B9") in {(src.file_version_id, src.locator.sheet, getattr(src.locator, "cell", None)) for src in point.sources}


def test_a_plan_gauge_without_its_kappa_study_names_the_batch_study_writing_no_gauge(tmp_path):
    # The batch's counting study names the gauge with its range and no separate characteristic: said as written. A
    # Kappa study of the same part writing neither gauge nor characteristic may be this row's: the fix is to write them
    # in it, or to make another.
    rows = [["Kappa分析"], ["零件号 Part Number"], ["F1-0042"], [None, None, "A*B", "B*C"], [None, "Kappa", 1, 1], ["结论", "可接受"]]
    kappa = source(tmp_path, "kappa", [("Kappa分析", rows)])
    study = [["计数型分析"], ["零件号", "F1-0042"], ["量具名称", "塞规5.6-5.8mm"], ["结论", "可接受"]]
    plan = source(tmp_path, "plan", [("计划", [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "F1-0042", "5.6-5.8mm", "塞规", "S-1", "Kappa"]]), ("计数型", study)])
    outcome = clause_2(plan, group(("测量系统分析评价", [kappa, plan])))
    assert outcome.status == "NG"
    (point,) = [p for p in found(outcome) if p.point_id.endswith("-study")]
    assert point.observation == (
        "计划表第2行“塞规”写零件号F1-0042；《plan.xlsx》“计数型”是计数型分析，没有Kappa值，零件号写F1-0042，量具名称写“塞规5.6-5.8mm”，没有单独写所判特性；"
        "《kappa.xlsx》“Kappa分析”是Kappa研究，零件号写F1-0042，没写量具名称和所判特性，对不上这一行"
    )
    assert point.requirement == "在《kappa.xlsx》写明量具“塞规”和所判特性（或者为“塞规”另做一份以评价者为对象的Kappa研究，量具名称与计划行一致，写明所判特性），零件号与计划行一致"
    assert "kappa" in {src.file_version_id for src in point.sources}


def test_a_plan_gauge_without_its_study_says_what_the_batch_has_for_it(tmp_path):
    head = ["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"]
    plan = [head, [1, "F1-0042", "6.5–6.8 mm", "卡尺", "G-1", "GR&R"], [2, "F1-0042", "9.6", "千分尺", "M-1", "GR&R"]]
    target = source(tmp_path, "msa", [("计划", plan), ("统计", _grr("F1-0042", "卡尺", "6.6"))])
    outcome = clause_2(target)
    assert outcome.status == "NG"
    (point,) = [p for p in found(outcome) if p.point_id.endswith("-study")]
    assert point.observation == "计划表第3行“千分尺”写零件号F1-0042；没有对应的GR&R报告"
    assert point.requirement == "为“千分尺”做GR&R报告，零件号、量具名称与计划行一致，写明所判特性"
    assert {src.locator.sheet for src in point.sources} == {"计划"}


def test_a_plan_row_without_its_study_names_the_part_number_in_every_copy_of_the_plan(tmp_path):
    head = ["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"]
    plan = [head, [1, "F1-0042", "6.5–6.8 mm", "卡尺", "G-1", "GR&R"], [2, "F1-0042", "9.6", "千分尺", "M-1", "GR&R"]]
    first = source(tmp_path, "msa-1", [("计划", plan), ("统计", _grr("F1-0042", "卡尺", "6.6"))])
    second = source(tmp_path, "msa-2", [("计划", plan)])
    outcome = clause_2(first, group(("测量系统分析评价", [first, second])))
    (point,) = [p for p in found(outcome) if p.point_id.endswith("-study")]
    # Each copy's part number is a place to change; every place a point names is evidence the clause publishes.
    sites = {(src.file_version_id, getattr(src.locator, "cell", None)) for src in point.sources}
    assert ("msa-2", "B3") in sites
    assert outcome.evidence is not None and all(src in outcome.evidence.sources for src in point.sources)


def test_report_and_place_sources_are_published_with_the_clause():
    from types import SimpleNamespace

    from audit.checker_lib.uaes.evidence import Place
    from audit.checker_lib.uaes.msa import MsaFacts, Report
    from audit.tools.read import evidence_source

    included = []
    fake = SimpleNamespace(facts=SimpleNamespace(reads=SimpleNamespace(include=included.extend)))
    page = evidence_source("peer", {"kind": "pdf_page", "page": 2}, "Kappa 0.9")
    region = evidence_source("peer", {"kind": "pdf_region", "page": 1, "bbox": [0, 0, 9, 9]}, "零件号 F1-0042")
    # A peer's native PDF report and a place read off a PDF page: what a point cites, the clause publishes.
    assert MsaFacts.report_sources(fake, Report(kind="Kappa", item=None, where="", pdf_evidence=[page])) == (page,)
    assert MsaFacts.place_sources(fake, [Place.at("第1页", region)]) == (region,)
    assert included == [page, region]


def test_a_kappa_report_naming_no_gauge_asks_only_whether_its_own_result_passes(tmp_path):
    # Which plan row the report is the study of is the supplier's to write (the plan row's finding says so); the SQE is
    # asked only about the report's own result, with its values by what the original heads them with (two appraisers,
    # an appraiser against the reference) and its conclusion fields as read.
    rows = [["Kappa分析"], ["零件号 Part Number"], ["F1-0042"], [None, None, "A*B", "B*C"], [None, "Kappa", 1, 1], [None, None, "A*Ref", "B*Ref"], [None, "Kappa", 1, 0.9], ["结论", "可接受"]]
    kappa = source(tmp_path, "kappa", [("Kappa分析", rows)])
    study = [["计数型分析"], ["零件号", "F1-0042"], ["量具名称", "塞规"], ["测量参数", "孔径"], ["结论", "可接受"]]
    plan = source(tmp_path, "plan", [("计划", [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "F1-0042", "孔径", "塞规", "S-1", "Kappa"]]), ("计数型", study)])
    result = clause_2(kappa, group(("测量系统分析评价", [kappa, plan])))
    assert result.status == "UNABLE"
    (question,) = result.fact_questions
    assert question.prompt == (
        "《kappa.xlsx》“Kappa分析”：报告没有总体 Kappa，评价者两两之间的 Kappa（C5、D5）都是 1；各评价者与基准的 Kappa（C7、D7）分别是 1、0.9，都不低于 0.75；"
        "读到结论栏 B8 写“可接受”。这份报告自身的结果是否合格？"
    )


def test_an_sqe_question_is_at_a_publishable_place_or_not_asked():
    from types import SimpleNamespace

    from audit.checker_lib.uaes.msa import MsaFacts
    from audit.fact_questions import PROMPT_LIMIT
    from audit.tools.read import evidence_source

    read = SimpleNamespace(doc=SimpleNamespace(file_version_id="v1"), facts=None)
    region = evidence_source("v1", {"kind": "pdf_region", "page": 2, "bbox": [1, 2, 3, 4], "coordinate_system": "pdf_points_unrotated"}, "计划表")
    # The question keeps the original page and its available region.
    assert MsaFacts.question(read, "f", "哪一行？", region).locator == region.locator  # type: ignore[arg-type]
    assert MsaFacts.question(read, "f", "哪一行？").locator.kind == "file_version"  # type: ignore[arg-type]
    # A question longer than an SQE is asked is left out; the conclusion stands without it.
    assert MsaFacts.question(read, "f", "问" * (PROMPT_LIMIT + 1), region) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("analysis", "kind", "actual"),
    [(None, TargetDefect, ""), ("TBD", TargetDefect, "TBD"), ("abc", ScopeDefect, None)],
)
def test_a_plan_field_that_is_blank_or_a_placeholder_is_a_target_defect_on_its_cell(tmp_path, analysis, kind, actual):
    plan = [["序号", "零件号", "量具名称", "量具编号", "测量项目", "计划分析类型"], [1, "F123456789", "卡尺", "G-1", "长度", analysis]]
    result = clause_1(source(tmp_path, "plan", [("量具清单", plan)]))
    assert result.status == "NG"
    (point,) = found(result, kind)
    assert point.point_id == "“量具清单”第2行/计划分析类型"
    if kind is TargetDefect:
        assert (point.field, point.actual, point.source.locator.cell) == ("计划分析类型", actual, "F2")
        assert point.expect.kind == "non_empty"


def test_a_suite_without_its_documents_is_defective_by_the_missing_document_not_by_a_read_cell(tmp_path):
    from audit.checkers.uaes.U05.checker import clause_3

    study = source(tmp_path, "study", [("Kappa", [["Kappa"], ["零件号", "K-551"], ["量具名称", "塞规"], ["测量参数", "内圆"], ["结论", "可接受"]])])
    assert supplies(clause_3(study)) == [("采购件质量计划（PGQP1）", "K-551")]
    assert supplies(clause_4(study)) == [("控制计划", None)]
    other = source(tmp_path, "other", [("无关", [["说明"]])])
    # A submitted purchasing plan without a PGQP1 table is no missing document: its table is what is absent.
    absent = clause_3(study, group(("测量系统分析评价", [study]), ("E12", [other])))
    assert absent.status == "NG" and not found(absent, SupplyDefect)
    assert [(type(point), point.point_id) for point in found(absent)] == [(ScopeDefect, "pgqp1-table")]


@pytest.mark.parametrize(("conclusion", "expected_coverage"), [("Acceptable", "PASS"), ("Fail", "NG"), ("不能确定本次研究是否合格", "UNABLE")])
def test_kappa_values_apply_to_the_study_and_only_its_conclusion_to_counting_gauge_coverage(tmp_path, conclusion, expected_coverage):
    from audit.checkers.uaes.U05.checker import clause_6

    plan = source(tmp_path, "plan", [("计划", [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "AB-4", "壁厚", "塞规", "S-1", "Kappa"]])])
    study = source(tmp_path, "study", [("Kappa", [["Kappa分析"], ["零件号", "AB-4"], ["量具名称", "塞规"], ["测量参数", "壁厚"], ["结论", conclusion], ["Kappa", 0.70, 0.70]])])
    pg = source(tmp_path, "pg", [("PGQP1", [["Part No/零件号:", "AB-4"], ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"], ["壁厚", "SC", "塞规"]])])
    batch = group(("测量系统分析评价", [plan, study]), ("E12", [pg]))
    assert clause_2(study, batch).status == "NG"
    cov = clause_6(study, batch)
    assert cov.status == expected_coverage, cov.suggestions
    assert not found(cov, TargetDefect)


@pytest.mark.parametrize(("feature", "expected"), [(None, "UNABLE"), ("〔看不清〕", "UNABLE"), ("孔距", "PASS")])
def test_counting_study_conclusion_cannot_replace_the_second_feature_match(tmp_path, feature, expected):
    from audit.checkers.uaes.U05.checker import clause_6

    def study(name, parameter):
        return source(tmp_path, name, [("Kappa", [["Kappa分析"], ["零件号", "AB-4"], ["量具名称", "塞规"], ["测量参数", parameter], ["结论", "Acceptable"], ["Kappa", 0.9]])])

    first, second = study("a", "壁厚"), study("b", feature)
    rows = [["Part No/零件号:", "AB-4"], ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"], ["壁厚", "SC", "塞规"], ["孔距", "SC", "塞规"]]
    pg = source(tmp_path, "pg", [("PGQP1", rows)])
    result = clause_6(first, group(("测量系统分析评价", [first, second]), ("E12", [pg])))
    assert result.status == expected
    if expected == "UNABLE":
        assert "孔距" in result.suggestions and not found(result, ScopeDefect, SupplyDefect)


@pytest.mark.parametrize(("parts", "expected"), [(("AB-4",), "PASS"), (("AB-5",), "UNABLE"), (("AB-4", "AB-5"), "UNABLE")])
def test_pgqp_and_study_cannot_substitute_another_planned_part(tmp_path, parts, expected):
    from audit.checkers.uaes.U05.checker import clause_6

    rows = [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], *[[i, part, "壁厚", "塞规", "S-1", "Kappa"] for i, part in enumerate(parts, 1)]]
    plan = source(tmp_path, "plan", [("计划", rows)])
    study = source(tmp_path, "study", [("Kappa", [["Kappa分析"], ["零件号", "AB-4"], ["量具名称", "塞规"], ["测量参数", "壁厚"], ["结论", "Acceptable"], ["Kappa", 0.9]])])
    pg = source(tmp_path, "pg", [("PGQP1", [["Part No/零件号:", "AB-4"], ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"], ["壁厚", "SC", "塞规"]])])
    result = clause_6(study, group(("测量系统分析评价", [plan, study]), ("E12", [pg])))
    assert result.status == expected
    if expected == "UNABLE":
        assert "AB-5" in result.suggestions and not found(result, ScopeDefect, SupplyDefect)


@pytest.mark.parametrize(("heading", "score", "overall", "expected"), [("A*Ref", 0.8, None, "PASS"), ("A*Ref", 0.7, None, "NG"), ("A*标准", 0.7, 0.8, "PASS"), (None, 0.8, None, "PASS")])
def test_kappa_reminder_depends_on_the_appraiser_role_not_the_number_of_values(tmp_path, heading, score, overall, expected):
    plan = [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "AB-4", "壁厚", "塞规", "S1", "Kappa"]]
    row = ["Kappa", score] if overall is None else ["总体 Kappa", overall, "Kappa", score]
    header = [None, heading] if overall is None else [None, None, None, heading]
    rows = [["Kappa分析"], ["零件号", "AB-4"], ["量具名称", "塞规"], ["测量参数", "壁厚"], ["结论", "可接受"], header, row]
    result = clause_2(source(tmp_path, "study", [("Kappa", rows), ("计划", plan)]))
    assert result.status == expected
    assert [point.locator.cell for point in result.proof.target_checks] == ["B7"]
    reminders = "".join(result.proof.notes)
    assert ("补充总体Kappa" in reminders) == (heading is not None and overall is None)
    if overall is not None:
        assert "分项值" in reminders and "D7" in reminders and "0.7" in reminders


@pytest.mark.parametrize(("overall", "status", "cells"), [(None, "NG", {"B6", "C6"}), (0.75, "PASS", {"B7"}), (0.74, "NG", {"B7"})])
def test_kappa_points_follow_overall_precedence_and_individual_source_positions(tmp_path, monkeypatch, overall, status, cells):
    from audit.kernel import measurement_system as checker

    rows = [["Kappa分析"], ["零件号", "AB-4"], ["量具名称", "塞规"], ["测量参数", "壁厚"], ["结论", "Acceptable"], ["Kappa", 0.7, 0.7]]
    if overall is not None:
        rows.append(["总体 Kappa", overall])
    study = source(tmp_path, "study", [("Kappa", rows), ("计划", [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "AB-4", "壁厚", "塞规", "S1", "Kappa"]])])
    result = clause_2(study)
    assert result.status == status, result.suggestions
    assert {c.locator.cell for c in result.proof.target_checks} == cells
    assert {c.expect.lower for c in result.proof.target_checks} == {0.75}
    if status == "NG":
        assert {d.source.locator.cell for d in found(result, TargetDefect)} == cells
    rule_text = next(rule["rule_to_check"] for rule in leaf_rules("UAES", "U05")["rules"] if rule["id"] == "MSA:2")
    verify = dict(target_version="study", allowed_versions={"study"}, rule_text=rule_text, text_reader=proof_text_reader({"study": study.path}), field_criteria=clause_2.field_criteria)
    assert ProofChecker.check_evidence(result.proof, **verify).ok

    first, *rest = result.proof.target_checks
    wrong_quote = first.model_copy(update={"rule_quote": checker.GRR_LIMIT})
    changed = result.proof.model_copy(update={"target_checks": (wrong_quote, *rest)})
    assert "field_criterion_mismatch" in ProofChecker.check_evidence(changed, **verify).errors

    finish = checker._with_study_checks

    def drop_last(proof, studies):
        checked = finish(proof, studies)
        return checked.model_copy(update={"target_checks": checked.target_checks[:-1]})

    monkeypatch.setattr(checker, "_with_study_checks", drop_last)
    assert clause_2(study).status == "ERR"


@pytest.mark.parametrize(("cell_format", "expected", "field", "bound"), [("0%", "NG", "%GRR（百分比单元格原值）", "0.30"), ('0"%"', "PASS", "%GRR", "30")])
def test_percent_format_distinguishes_scaling_from_literal_percent_and_binds_raw_cell(tmp_path, cell_format, expected, field, bound):
    from decimal import Decimal

    from openpyxl import load_workbook

    rows = [["重复性与再现性"], ["零件号", "AB-4"], ["量具名称", "卡尺"], ["测量参数", "壁厚"], ["结论", "合格"], ["%GRR", 0.4], ["ndc", 5]]
    study = source(tmp_path, "study", [("测量结果", rows), ("计划", [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "AB-4", "壁厚", "卡尺", "S1", "GR&R"]])])
    book = load_workbook(study.path)
    book["测量结果"]["B6"].number_format = cell_format
    book.save(study.path)
    book.close()
    report = clause_2(study)
    assert report.status == expected, report.suggestions
    check = next(check for check in report.proof.target_checks if check.field == field)
    assert (check.locator.cell, check.expect.upper) == ("B6", Decimal(bound))
    text = next(rule["rule_to_check"] for rule in leaf_rules("UAES", "U05")["rules"] if rule["id"] == "MSA:2")
    assert ProofChecker.check_evidence(
        report.proof, target_version="study", allowed_versions={"study"}, rule_text=text, field_criteria=clause_2.field_criteria, text_reader=proof_text_reader({"study": study.path})
    ).ok


@pytest.mark.parametrize(("raw", "status"), [("20%", "PASS"), ("20%%", "UNABLE")])
def test_grr_percentage_points_require_one_percent_sign(tmp_path, raw, status):
    from audit.models import EvidenceSource, ExcelCell
    from audit.proofs import ClauseProof, Met
    from audit.tools.audit_ir import Read, check_scalar

    plan = [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "R-9", "步距", "卡尺", "Y1", "GR&R"]]
    report = [["重复性与再现性"], ["零件号", "R-9"], ["量具名称", "卡尺"], ["测量参数", "步距"], ["结论", "合格"], ["%GRR", raw], ["ndc", 5], ["客户批准", "批准单:CN-7"]]
    original = source(tmp_path, "study", [("计划", plan), ("测量结果", report)])
    assert clause_2(original).status == status

    observed = EvidenceSource(file_version_id="study", kind="structure", locator=ExcelCell(sheet="测量结果", cell="B6"), excerpt=raw)
    limit = clause_2.field_criteria["%GRR"]
    baseline = check_scalar(Read(raw, observed), limit.criterion, point_id="GRR", field="%GRR", rule_quote=limit.rule_quote)
    claimed = ClauseProof(outcomes=(Met(witnesses=(observed,)),), target_checks=baseline.target_checks)
    text = next(rule["rule_to_check"] for rule in leaf_rules("UAES", "U05")["rules"] if rule["id"] == clause_2.identifier)
    checked = ProofChecker.check_evidence(
        claimed, target_version="study", allowed_versions={"study"}, rule_text=text, text_reader=proof_text_reader({"study": original.path}), field_criteria=clause_2.field_criteria, review_of=baseline
    )
    if status == "PASS":
        assert checked.ok, checked.errors
    else:
        assert "checkpoint_not_satisfied" in checked.errors


def test_passed_kappa_operand_survives_an_independent_failure(tmp_path):
    from audit.proofs import Met

    rows = [["Kappa分析"], ["零件号", "AB-4"], ["量具名称", "塞规"], ["测量参数", "壁厚"], ["结论", "Fail"], ["Kappa", 0.8, 0.7]]
    original = source(tmp_path, "study", [("Kappa", rows), ("计划", [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "AB-4", "壁厚", "塞规", "S1", "Kappa"]])])
    result = clause_2(original)
    assert result.status == "NG"
    assert {point.source.locator.cell for point in found(result, TargetDefect)} == {"C6"}
    assert any(isinstance(outcome, Met) and any(getattr(source.locator, "cell", None) == "B6" and source.excerpt == "0.8" for source in outcome.witnesses) for outcome in result.proof.outcomes)


@pytest.mark.parametrize(("state", "expected"), [("accept", "PASS"), ("reject", "NG"), ("unknown", "UNABLE"), ("not_sent", "UNABLE"), ("receipt_unknown", "UNABLE")])
def test_msa_suite_reads_the_matching_reports_original_conclusion(tmp_path, monkeypatch, state, expected):
    import json
    from types import SimpleNamespace

    from audit.checkers.uaes.U05.checker import clause_6
    from audit.proofs import ReadFailure
    from documents.ai import AIError

    text = "本次综合评估结果需结合附件理解"
    study = source(tmp_path, "study", [("GRR", [["重复性与再现性"], ["零件号", "AB-4"], ["量具名称", "卡尺"], ["测量参数", "壁厚"], ["结论", text], ["%GRR", 5], ["ndc", 6]])])
    pgqp1 = source(tmp_path, "pg", [("PGQP1", [["Part No/零件号:", "AB-4"], ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"], ["壁厚", "SC", "卡尺"]])])

    def read(task, *, prompt, **kwargs):
        fields = json.loads(prompt)
        assert list(fields.values()) == [text]
        if state in {"not_sent", "receipt_unknown"}:
            raise AIError(state)
        return SimpleNamespace(output={key: {"state": state} for key in fields})

    monkeypatch.setattr("audit.tools.text.get_runtime", lambda: SimpleNamespace(allow_model_tools=True))
    monkeypatch.setattr("documents.ai.run_json", read)
    result = clause_6(study, group(("测量系统分析评价", [study]), ("E12", [pgqp1])))
    assert result.status == expected, result.suggestions
    assert len(result.proof.text_readings) == 1
    if expected == "UNABLE":
        (gap,) = found(result, UnreadGap)
        if state == "unknown":
            assert gap.failure is None
        else:
            assert gap.failure is ReadFailure(state)
            assert [site.locator.cell for site in gap.sources] == ["B5"]


def test_msa_suite_keeps_a_failed_own_report_read_separate_from_a_peer_defect(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from audit.checkers.uaes.U05.checker import clause_6
    from audit.proofs import ReadFailure
    from documents.ai import AIError

    def report(key, gauge, text, grr):
        return source(tmp_path, key, [("GRR", [["重复性与再现性"], ["零件号", "AB-4"], ["量具名称", gauge], ["测量参数", "壁厚"], ["结论", text], ["%GRR", grr], ["ndc", 6]])])

    def fail(*args, **kwargs):
        raise AIError("receipt_unknown")

    monkeypatch.setattr("audit.tools.text.get_runtime", lambda: SimpleNamespace(allow_model_tools=True))
    monkeypatch.setattr("documents.ai.run_json", fail)
    study = report("study", "卡尺", "本次综合评估结果需结合附件理解", 5)
    other = report("other", "千分尺", "可接受", 45)
    pg = source(tmp_path, "pg", [("PGQP1", [["Part No/零件号:", "AB-4"], ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"], ["壁厚", "SC", "千分尺"]])])
    result = clause_6(study, group(("测量系统分析评价", [study, other]), ("E12", [pg])))
    assert result.status == "UNABLE", result.suggestions
    (gap,) = found(result, UnreadGap)
    assert gap.failure is ReadFailure.RECEIPT_UNKNOWN
    assert [(site.file_version_id, site.locator.cell) for site in gap.sources] == [("study", "B5")]


def test_a_special_characteristic_report_that_fails_its_data_is_a_defect_of_the_suite_clause(tmp_path):
    from audit.checkers.uaes.U05.checker import clause_6

    study = source(tmp_path, "study", [("GRR", [["重复性与再现性"], ["零件号", "AB-4"], ["量具名称", "卡尺"], ["测量参数", "壁厚"], ["结论", "可接受"], ["%GRR", 40], ["ndc", 3]])])
    pgqp1 = source(tmp_path, "pg", [("PGQP1", [["Part No/零件号:", "AB-4"], ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"], ["壁厚", "SC", "卡尺"]])])
    result = clause_6(study, group(("测量系统分析评价", [study]), ("E12", [pgqp1])))
    assert result.status == "NG"
    grr, ndc = found(result, TargetDefect, ScopeDefect)
    assert isinstance(grr, TargetDefect) and (grr.field, grr.actual, grr.expect.upper) == ("%GRR", "40", 30)
    assert isinstance(ndc, ScopeDefect) and ndc.rule_quote == "GR&R 报告的结论合格性按数据核实"
    assert "对应的报告不合格" in result.suggestions
    assert (grr.source.file_version_id, grr.source.locator.sheet, grr.source.locator.cell) == ("study", "GRR", "B6")


def test_both_gauge_indices_share_the_same_frozen_boundary():
    from dataclasses import replace
    from decimal import Decimal

    from audit.clauses import ClauseReadError, check_rule_binding

    plan = clause_5.obligations
    rule = next(row["rule_to_check"] for row in leaf_rules("UAES", "U05")["rules"] if row["id"] == "MSA:5")
    with pytest.raises(ClauseReadError):
        check_rule_binding(plan, rule.replace("1.33", "1.335", 1))
    with pytest.raises(ValueError):
        replace(plan, fields={**plan.fields, "Cgk": plan.fields["Cgk"].model_copy(update={"lower": Decimal("1.67")})})


def test_a_conflicting_cgk_requirement_line_is_a_rule_gap_for_the_customer(tmp_path):
    result = clause_5(source(tmp_path, "record", [("研究", [["Cg", 1.6], ["Cgk", 1.7], ["要求：Cg 和 Cgk ≥ 2"]])]))
    assert result.status == "UNABLE"
    (gap,) = found(result, RuleGap)
    assert gap.point_id == "requirement-threshold" and "交客户裁决" in gap.question
    assert [(src.locator.cell, src.excerpt) for src in gap.sources] == [("A3", "要求：Cg 和 Cgk ≥ 2")]
    assert result.proof.target_checks == ()
    assert gap.mode == "review" and not result.clarifications


@pytest.mark.parametrize(
    ("method", "expected"),
    [("不做 GR&R", "NG"), ("待定（Kappa）", "NG"), ("非线性", "NG"), ("重复性与再现性", "PASS"), ("不做 GR&R，改用 Kappa", "PASS")],
)
def test_plan_distinguishes_a_selected_method_from_an_example_or_exclusion(tmp_path, method, expected):
    rows = [["序号", "零件号", "量具名称", "量具编号", "测量项目", "计划分析类型"], [1, "Valve-A", "卡尺", "G-1", "长度", method]]
    target = source(tmp_path, "measurement", [("计划", rows)])
    cp = source(tmp_path, "plan", [("控制计划", [["零件号", "Valve-A"], ["工序名称/操作描述", "评价/测量技术"], ["成型", "卡尺"]])])
    result = clause_1(target, group(("控制计划", [cp])))
    assert result.status == expected
    if expected == "NG":
        (point,) = found(result, ScopeDefect)
        assert point.sources[0].locator.cell == "F2"


@pytest.mark.parametrize(("name", "expected"), [("终检及包装", "NG"), ("非终检", "PASS"), ("终检前搬运", "PASS"), ("GP120标签", "PASS")])
def test_only_the_inspection_operation_itself_requires_a_personnel_study(tmp_path, name, expected):
    target = source(tmp_path, "study", [("说明", [["研究资料"]])])
    cp = source(tmp_path, "plan", [("控制计划", [["零件号", "AB-1"], ["工序名称/操作描述", "评价/测量技术"], [name, "人工"]])])
    result = clause_4(target, group(("控制计划", [cp])))
    assert result.status == expected
    assert [doc for doc, _ in supplies(result)] == (["Kappa报告"] if expected == "NG" else [])


def test_cgk_printed_requirement_binds_the_adjacent_number_and_excludes_revision_numbers(tmp_path):
    block = [["Cg", 1.5], ["Cgk", 1.5]]
    conflict = clause_5(source(tmp_path, "split", [("统计", [*block, ["要求：Cg、Cgk ≥", 1.67]])]))
    (gap,) = found(conflict, RuleGap)
    assert conflict.status == "UNABLE" and "1.67" in gap.question
    assert [src.locator.cell for src in gap.sources] == ["A3", "B3"]
    same = clause_5(source(tmp_path, "version", [("统计", [*block, ["要求：Cg、Cgk ≥ 1.33（第 2 版）"]])]))
    assert same.status == "PASS"
    unread = clause_5(source(tmp_path, "obscured", [("统计", [*block, ["要求：Cg、Cgk ≥", "〔看不清〕"]])]))
    assert unread.status == "UNABLE" and found(unread, UnreadGap)


def test_cgk_each_declared_rating_is_compared_to_its_own_measurements(tmp_path):
    rows = [["组别", "Cg", "Cgk", "判定"], ["甲", 1.5, 1.5, "NG"], ["乙", 1.1, 1.5, "OK"], ["丙", 1.1, 1.5, "NG"]]
    target = source(tmp_path, "study", [("分组", rows), ("单项", [["Cg", 1.6], ["Cgk", 1.5], ["判定", "NG"]]), ("勾选", [["Cg", 1.4], ["Cgk", 1.5], ["是否合适", "是 Yes", "✓", "否 No"]])])
    result = clause_5(target)
    assert result.status == "NG"
    assert {point.source.locator.cell for point in found(result, TargetDefect)} == {"B3", "B4"}
    notes = [note for note in result.proof.notes if "登记冲突" in note]
    assert len(notes) == 4 and all(any(site in note for note in notes) for site in ("“分组”B2", "“分组”B3", "“单项”A1", "“勾选”A1"))
    assert {("分组", "D2"), ("分组", "D3"), ("单项", "B3"), ("勾选", "C3"), ("勾选", "D3")} <= {
        (s.locator.sheet, s.locator.cell) for s in result.proof.scope.searched_sources if s.locator.kind == "xlsx_cell"
    }


def test_cgk_assessment_is_identified_by_its_role_not_a_plan_method_or_title_row_number(tmp_path):
    plan = [["序号", "零件号", "量具名称", "量具编号", "测量项目", "计划分析类型"], [1, "Valve-A", "卡尺", "G-1", "长度", "Cgk"]]
    assert clause_5(source(tmp_path, "plan", [("计划", plan)])).status == "NA"
    report = clause_5(source(tmp_path, "study", [("统计", [[], [], [], [], [], ["能力指数"]])]))
    assert report.status == "NG" and found(report, ScopeDefect)[0].sources[0].locator.cell == "A6"


def test_msa_uncertain_feature_list_asks_once_at_the_unresolved_point(tmp_path):
    from audit.checkers.uaes.U05.checker import clause_6

    target = source(tmp_path, "msa", [("计划", [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "PART-A1", "尺寸", "卡尺", "Gauge-X", "GR&R"]])])
    listings = [source(tmp_path, str(i), [("特殊特性清单", [["零件号", "特殊特性"], ["PART-A1", "尺寸"]])]) for i in range(2)]
    result = clause_6(target, group(("测量系统分析评价", [target]), ("过程特殊特性清单", listings)))
    (question,) = result.proof.fact_questions
    (gap,) = [o.gap for o in result.proof.outcomes if o.kind == "undetermined" and o.gap.point_id == question.field]
    assert gap.sources[0].locator == question.locator


@pytest.mark.parametrize(("heading", "gauge", "expected"), [("〔看不清〕", "G-1", "UNABLE"), ("〔看不清〕", None, "NG"), ("其他", "G-1", "NG")])
def test_unread_plan_heading_cannot_prove_absence_of_a_required_column(tmp_path, heading, gauge, expected):
    from audit.proofs import ScopeDefect, TargetDefect, UnreadGap

    target = source(tmp_path, "msa", [("计划", [["序号", "零件号", "测量特性", "量具名称", "量具编号", heading], [1, "PART-A1", "长度", "卡尺", gauge, "GR&R"]])])
    plan = source(tmp_path, "control", [("控制计划", [["工序名称/操作描述", "评价测量技术"], ["机加", "卡尺"]])])
    result = clause_1(target, group(("控制计划", [plan])))
    assert result.status == expected
    points = result.proof.proof_points()
    if heading == "其他":
        defect = next(p for p in points if isinstance(p, ScopeDefect) and "计划分析类型" in p.requirement)
        assert {source.locator.cell for source in defect.sources} == {f"{column}1" for column in "ABCDEF"}
    else:
        assert not any(isinstance(p, ScopeDefect) and "计划分析类型" in p.requirement for p in points)
        assert any(isinstance(p, UnreadGap) and any(getattr(s.locator, "cell", None) == "F1" for s in p.sources) for p in points)
        if gauge is None:
            assert any(isinstance(p, TargetDefect) and p.source.locator.cell == "E2" for p in points)


@pytest.mark.parametrize(("part", "feature", "number"), [("F1-0042", "12±0.1 mm", "ID-2"), ("F1-0043", "10±0.1 mm", "ID-2"), ("F1-0042", "10±0.1 mm", "ID-3")])
def test_same_serial_and_gauge_do_not_erase_a_second_plan_obligation(tmp_path, part, feature, number):
    plan = [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "F1-0042", "10±0.1 mm", "卡尺", "ID-2", "GR&R"], [1, part, feature, "卡尺", number, "GR&R"]]
    report = [["重复性与再现性"], ["零件号", "F1-0042"], ["量具名称", "卡尺"], ["测量参数", "10±0.1 mm"], ["结论", "可接受"], ["%GRR", 4.5], ["ndc", 6]]
    target = source(tmp_path, "same-serial", [("计划", plan), ("GRR", report)])
    result = clause_2(target)
    assert result.status == "NG", result.suggestions
    if number == "ID-3":
        assert "份数不足" in result.suggestions


def test_missing_feature_study_needs_the_entire_candidate_inventory(tmp_path):
    from audit.checkers.uaes.U05.checker import clause_6

    def study(name, gauge):
        return source(tmp_path, name, [("GRR", [["重复性与再现性"], ["零件号", "AB-4"], ["量具名称", gauge], ["测量参数", "壁厚"], ["结论", "可接受"], ["%GRR", 4.5], ["ndc", 6]])])

    target, second = study("a", "卡尺"), study("b", "高度规")
    pg = source(tmp_path, "feature", [("PGQP1", [["Part No/零件号:", "AB-4"], ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"], ["壁厚", "SC", "千分尺"]])])

    def check(*reports):
        return clause_6(target, group(("测量系统分析评价", [target, *reports]), ("E12", [pg])))

    result = check(second)
    assert result.status == "NG"
    (missing,) = found(result, ScopeDefect)
    assert {s.file_version_id for s in missing.sources} == {"a", "b", "feature"}
    assert check(second, study("c", "千分尺")).status == "PASS"
    assert check(second, study("d", None)).status == "UNABLE"


def test_unresolved_study_keeps_the_requested_feature_and_the_candidate_gauge(tmp_path):
    from audit.checkers.uaes.U05.checker import clause_6

    target = source(tmp_path, "msa", [("GRR", [["重复性与再现性"], ["零件号", None], ["量具名称", "卡尺"], ["测量参数", "壁厚"], ["结论", "可接受"]])])
    plan = source(tmp_path, "plan", [("计划", [["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "AB-4", "壁厚", "卡尺", "G1", "GR&R"]])])
    pg = source(tmp_path, "feature", [("PGQP1", [["Part No/零件号:", "AB-4"], ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"], ["壁厚", "SC", "卡尺"]])])
    result = clause_6(target, group(("测量系统分析评价", [target, plan]), ("E12", [pg])))
    assert result.status == "UNABLE"
    (gap,) = found(result, UnreadGap)
    positions = {(s.file_version_id, getattr(s.locator, "cell", None)) for s in gap.sources}
    assert {("feature", "B1"), ("feature", "A3"), ("feature", "C3"), ("msa", "B3"), ("msa", "B4")} <= positions
    assert ("msa", "B5") not in positions


@pytest.mark.parametrize("gap", [None, "outside", "hidden", "uncached", "large"])
def test_only_a_fully_identified_appraiser_study_can_exclude_an_unnamed_gauge(tmp_path, gap):
    from io import BytesIO

    from audit.checkers.uaes.U05.checker import clause_6
    from audit.clauses import inspect_original
    from audit.models import ExcelRange
    from audit.presets import preset_clause_text
    from audit.proofs import ImageReading
    from audit.tools.visual import visual_frame
    from openpyxl import load_workbook
    from openpyxl.drawing.image import Image
    from PIL import Image as Raster

    target = source(tmp_path, "gauge", [("报告", [["量具名称", "塞规", "计数型分析"], ["零件号", "AB-2"], ["零件号", "AB-3"], ["结论", "可接受"]])])
    other = source(tmp_path, "people", [("Kappa", [["零件号", "AB-4"], ["评价者", "A"], ["Kappa", 0.9], ["结论", "可接受"]])])
    if gap:
        book = load_workbook(other.path)
        if gap == "outside":
            image = BytesIO()
            Raster.new("RGB", (4, 4), "black").save(image, "PNG")
            book.active.add_image(Image(image), "C9")
        elif gap == "hidden":
            book.active.row_dimensions[3].hidden = True
        elif gap == "large":
            book.active.merge_cells("B2:F2")
            book.active["B80"] = 1
        else:
            book.active["B2"] = '="A"'
        book.save(other.path)
        book.close()
    pg = source(tmp_path, "features", [("PGQP1", [["Part No/零件号:", "AB-4"], ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"], ["孔径", "SC", "塞规"]])])
    batch = group(("测量系统分析评价", [target, other]), ("E12", [pg]))
    baseline = clause_6(target, batch).proof
    assert baseline.status == "UNABLE"
    frame = visual_frame(ExcelRange(sheet="Kappa", start="A1", end="F80" if gap == "large" else "B4"), version="people")
    detail = visual_frame(ExcelRange(sheet="Kappa", start="A1", end="F3"), version="people")
    frames = (frame, detail) if gap == "large" else (frame,)

    def review(with_frames=frames, **changes):
        facts = dict(coverage="complete", part_number="AB-4", appraiser_heading="评价者", gauge_names=[], measured_features=[])
        addition = ImageReading(operation="StudyLayout", frames=with_frames, facts={**facts, **changes})
        return inspect_original(clause_6.obligations, target, batch, preset_clause_text("UAES", "MSA:6"), baseline, (addition,))

    if gap == "large":
        assert review((detail,)) is None
        assert review(part_number="AB-40") is None
    elif gap:
        assert review() is None
        return
    assert review(coverage="uncertain") is None
    assert review(measured_features=["孔径"]) is None
    assert review(appraiser_heading="不存在的评价者栏") is None
    proof = review()
    assert proof.status == "NG"
    # MSA:6 takes the suite's part numbers from its reports when it has no
    # plan. Closing AB-4's exclusion still leaves the other parts unscoped.
    (defect,) = [p for p in proof.proof_points() if isinstance(p, ScopeDefect)]
    (pending,) = [p for p in proof.proof_points() if isinstance(p, UnreadGap)]
    assert "AB-2" in pending.reason and "AB-3" in pending.reason
    assert frame in defect.sources
    assert {s.locator.cell for s in defect.sources if s.file_version_id == "gauge"} == {"B2", "B3"}


@pytest.mark.parametrize(("gauge", "extra", "expected"), [("千分尺", None, "NG"), ("塞规", None, "UNABLE"), ("千分尺", "%GRR", "UNABLE")])
def test_exclusion_requires_an_identified_incompatible_study(tmp_path, gauge, extra, expected):
    from audit.checkers.uaes.U05.checker import clause_6

    target = source(tmp_path, "a", [("GRR", [["重复性与再现性"], ["零件号", "AB-4"], ["量具名称", "卡尺"], ["测量参数", "壁厚"], ["结论", "可接受"], ["%GRR", 4.5], ["ndc", 6]])])
    other = source(tmp_path, "b", [("Kappa", [["Kappa分析"], ["零件号", "AB-4"], ["结论", "Acceptable"], ["Kappa", 0.7, 0.7], [extra, 4.5]])])
    pg = source(tmp_path, "feature", [("PGQP1", [["Part No/零件号:", "AB-4"], ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"], ["壁厚", "SC", gauge]])])
    result = clause_6(target, group(("测量系统分析评价", [target, other]), ("E12", [pg])))
    assert result.status == expected
    if expected == "NG":
        (missing,) = found(result, ScopeDefect)
        assert any(s.file_version_id == "b" and s.excerpt == "Kappa" for s in missing.sources)


@pytest.mark.parametrize(("second", "expected"), [("〔看不清〕", "UNABLE"), ("千分尺", "PASS"), ("塞规", "NG")])
def test_plan_coverage_needs_every_gauge_site_before_declaring_a_missing_row(tmp_path, second, expected):
    header = ["序号", "零件号", "量具名称", "量具编号", "测量参数", "分析类型"]
    target = source(tmp_path, "msa", [(sheet, [header, [1, "PX-A", gauge, number, "步距", "GR&R"]]) for sheet, gauge, number in [("甲", "卡尺", "G1"), ("乙", second, "G2")]])
    plan = source(tmp_path, "control", [("控制计划", [["工序名称/操作描述", "评价/测量技术"], ["成型", "千分尺"]])])
    result = clause_1(target, group(("控制计划", [plan])))
    assert result.status == expected
    missing = [point for point in found(result) if point.point_id == "control-plan-gauges"]
    if expected == "NG":
        (defect,) = missing
        assert {(s.locator.sheet, s.locator.cell) for s in defect.sources} >= {("甲", "C2"), ("乙", "C2"), ("控制计划", "B2")}
    else:
        assert not missing


def test_unresolved_second_plan_cannot_prove_a_control_plan_gauge_is_missing(tmp_path):
    head = ["序号", "零件号", "量具名称", "量具编号", "测量参数", "分析类型"]
    first = [head, [1, "PX-A", "卡尺", "G1", "步距", "GR&R"]]
    other = [[*head[:2], "〔看不清〕", *head[3:]], [2, "PX-A", "千分尺", "G2", "厚度", "GR&R"]]
    target = source(tmp_path, "msa", [("甲", first), ("乙", other)])
    control = source(tmp_path, "control", [("控制计划", [["工序名称/操作描述", "评价/测量技术"], ["成型", "千分尺"]])])
    result = clause_1(target, group(("控制计划", [control])))
    assert result.status == "UNABLE"
    assert any(p.point_id == "plan-table-headings" for p in found(result, UnreadGap))
    assert not any(p.point_id == "control-plan-gauges" for p in found(result))


def test_question_names_each_unclassified_control_plan_technique(tmp_path):
    target = source(tmp_path, "msa", [("计划", [["序号", "零件号", "量具名称", "量具编号", "测量参数", "分析类型"], [1, "PX-A", "卡尺", "Q9", "步距", "GR&R"]])])
    names = [f"应变装置{i}" for i in range(1, 10)]
    plan = source(tmp_path, "control", [("控制计划", [["工序名称/操作描述", "评价/测量技术"], *[["成型", name] for name in names]])])
    result = clause_1(target, group(("控制计划", [plan])))
    (question,) = result.fact_questions
    assert all(name in question.prompt for name in names)
