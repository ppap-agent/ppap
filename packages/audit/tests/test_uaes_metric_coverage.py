"""Exercise the declared production clauses on renamed, versioned evidence."""

import fitz
import pytest
from audit.checker_core import ProofChecker, proof_text_reader
from audit.checker_lib.uaes.capability import Report, ReportTableReads, read_report_tables
from audit.checkers.uaes.U06.checker import (
    complete_key_agreement,
    directory_and_record_coverage,
    directory_marked_records,
    explicit_minimum_value,
    minimum_count_and_value,
    row_targets_or_plan,
)
from audit.contracts import AuditInput, GroupContextInput
from audit.customer_leaves import leaf_rules
from audit.proofs import ClauseProof, ConflictDefect, ScopeDefect, SupplyDefect, TargetDefect, Undetermined, UnreadGap
from audit.tools.audit_ir import Read, check_scalar
from documents.original import Original
from openpyxl import Workbook
from openpyxl.styles import PatternFill

pytestmark = pytest.mark.usefixtures("frozen_uaes_proofs")


@pytest.mark.parametrize(("baseline", "other_label", "observed"), [(70, "", "1.50"), (88, "", None), (70, "Cp=", None)])
def test_pdf_ppk_uses_the_value_beside_its_label(tmp_path, baseline, other_label, observed):
    path = tmp_path / "capability.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 70), "CPK= 2.00")
        page.insert_text((160, 70), "PpK=")
        page.insert_text((220, baseline), "1.50")
        if other_label:
            page.insert_text((194, 70), other_label)
        pdf.save(path)
    doc = Original("report", path)
    group = GroupContextInput(by_audit_id={"report": AuditInput(audit_id="report", file_url=str(path))})
    report = Report("第1页")
    with read_report_tables(doc, group) as read, fitz.open(path) as pdf:
        read.page_metric(report, pdf[0], "Ppk")
    if observed is None:
        assert "Ppk" not in report.originals and "Ppk" in report.gaps
    else:
        witness = report.originals["Ppk"]
        assert str(report.values["Ppk"]) == observed
        assert witness.excerpt == observed
        assert proof_text_reader({"report": path})("report", witness.locator).strip() == observed


def test_every_passage_the_checker_quotes_is_in_its_clause():
    from audit.checker_lib.uaes import process_capability_rules as policy
    from audit.kernel import process_capability as checker

    text = {rule["id"]: rule["rule_to_check"] for rule in leaf_rules("UAES", "U06")["rules"]}
    quoted = {
        "PCE:2": ("PPK_MISSING",),
        "PCE:4": ("DIRECTORY_PAGE", "SPECIAL_IN_DIRECTORY"),
        "PCE:5": ("DIRECTORY_PAGE", "PROCESS_IN_DIRECTORY", "STUDY_COMPLETE"),
        "PCE:6": ("DRAWING_COVERAGE", "DRAWING_SPEC"),
    }
    for clause_id, names in quoted.items():
        for name in names:
            assert getattr(policy if name in {"SPECIAL_IN_DIRECTORY", "PROCESS_IN_DIRECTORY"} else checker, name) in text[clause_id], (clause_id, name)


def test_changed_rule_cannot_relabel_the_old_capability_comparison(tmp_path):
    from dataclasses import replace

    from audit.checker_lib.uaes.process_capability_rules import process_limits
    from audit.clauses import verify_plan
    from audit.contracts import RuleInput

    path = source(tmp_path / "capability.xlsx", {"process": report(125, 1.50, 1.67)})
    clause = minimum_count_and_value
    group = GroupContextInput()
    doc = Original("report", path)
    plan = clause.criteria_at(group.audit_at)
    rule = next(r["rule_to_check"] for r in leaf_rules("UAES", "U06")["rules"] if r["id"] == clause.identifier)
    proof = clause(doc, group).proof
    assert proof.status == "PASS"
    assert verify_plan(plan, doc, group, rule.replace("1.33", "1.335"), proof) is None
    assert verify_plan(plan, doc, group, rule + "\n\n读数恰为 125 的报告免验 Cpk。", proof) is None
    assert verify_plan(plan, doc, group, rule.replace("1.33", "1.67", 1), proof) is None

    changed = rule.replace("1.33", "1.67")
    revised = process_limits(changed)
    assert revised is not None
    later = GroupContextInput(rules_by_id={"report": RuleInput(rule_id="U06", rules=[{"id": clause.identifier, "rule_to_check": changed}])})
    rejected = replace(clause, obligations=revised)(doc, later)
    (defect,) = found(rejected, TargetDefect)
    assert rejected.status == "NG" and defect.field == "Cpk" and defect.source.locator.cell == "B6"
    assert verify_plan(revised, doc, later, changed, proof) is None
    assert verify_plan(plan, doc, group, rule, rejected.proof) is None

    # Keep the current quotation but import a different edition's threshold and decision.
    forged = ClauseProof.model_validate_json(rejected.proof.model_dump_json().replace("即 Cpk ≥ 1.67", "即 Cpk ≥ 1.33"))
    assert all(check.rule_quote in rule for check in forged.target_checks)
    assert not ProofChecker.verify_clause_proof(
        forged, target_version="report", allowed_versions={"report"}, rule_text=rule, text_reader=proof_text_reader({"report": path}, group=group), field_criteria=plan
    ).ok
    assert verify_plan(plan, doc, group, rule, proof)


@pytest.mark.parametrize(("word", "expected"), [("至少", "PASS"), ("大于", "NG")])
def test_approved_count_boundary_compiles_with_the_original_wording(tmp_path, word, expected):
    from dataclasses import replace

    from audit.checker_lib.uaes.process_capability_rules import process_limits
    from audit.clauses import verify_plan
    from audit.contracts import RuleInput
    from audit.presets import preset_clause_text

    rule = preset_clause_text("UAES", "PCE:1").replace("所有工艺能力认证报告", "每份工艺能力认证报告").replace("不少于 125", f"{word} 107")
    plan = process_limits(rule)
    assert plan is not None
    doc = Original("report", source(tmp_path / "study.xlsx", {"process": report(107)}))
    group = GroupContextInput(rules_by_id={"report": RuleInput(rule_id="U06", rules=[{"id": "PCE:1", "rule_to_check": rule}])})
    proof = replace(minimum_count_and_value, obligations=plan)(doc, group).proof
    assert proof.status == expected
    assert any(f"样本数量{word} 107" == check.rule_quote for check in proof.target_checks)
    assert verify_plan(plan, doc, group, rule, proof)
    assert process_limits(rule + "\n\n首批可免检。") is None


def test_strict_cpk_boundary_applies_to_reports_and_only_unstated_summary_targets(tmp_path):
    from dataclasses import replace

    from audit.checker_lib.uaes.process_capability_rules import PERFORMANCE, matches_limits, process_limits
    from audit.clauses import verify_plan
    from audit.contracts import RuleInput
    from audit.presets import preset_clause_text
    from audit.proofs import ResultsOrPlan

    first = preset_clause_text("UAES", "PCE:1").split("阈值统一取")[0].replace("不低于 1.33（即 Cpk ≥ 1.33）", "必须大于 1.33（即 Cpk > 1.33）")
    first += "Cpk 实测值恰为 1.33 判不达标。规则 2 的 Ppk 条件不变；规则 3 未载明目标值时与本条同口径。"
    summary = preset_clause_text("UAES", "PCE:3").replace(
        "按 Cpk ≥ 1.33、Ppk ≥ 1.67 认定，与规则 1、规则 2 同口径——恰等于阈值判达标，不判“低于目标值”。",
        "按 Cpk > 1.33、Ppk ≥ 1.67 认定。此时 Cpk 等于 1.33 也按本条的“低于目标值”处理，Ppk 等于 1.67 仍算达标。",
    )
    process = process_limits(first)
    assert process is not None
    assert process_limits(first.replace("Cpk >", "Cpk ≥")) is None
    assert process_limits(first.replace("恰为 1.33 判不达标", "恰为 1.33 判达标")) is None
    fallback = ResultsOrPlan(process.fields["Cpk"], PERFORMANCE.fields["Ppk"])
    assert not matches_limits(preset_clause_text("UAES", "PCE:3"), fallback)
    rows = [["特性名称", "结果CPK", "结果PPK", "目标CPK", "备注"], ["甲", 1.33, 1.67], ["乙", 1.33, 1.67, 1.33], ["丙", 1.33, 1.67, None, "复检"]]
    doc = Original("report", source(tmp_path / "study.xlsx", {"process": report(), "汇总": rows}))
    rules = [{"id": "PCE:1", "rule_to_check": first}, {"id": "PCE:3", "rule_to_check": summary}]
    group = GroupContextInput(rules_by_id={"report": RuleInput(rule_id="U06", rules=rules)})
    measured = replace(minimum_count_and_value, obligations=process)(doc, group)
    (defect,) = found(measured, TargetDefect)
    assert defect.source.locator.cell == "B6" and defect.rule_quote == "即 Cpk > 1.33" and not defect.expect.lower_inclusive
    assert verify_plan(process, doc, group, first, measured.proof)
    checked = replace(row_targets_or_plan, obligations=fallback)(doc, group)
    (missing,) = found(checked, ScopeDefect)
    assert ("report", "汇总", "B2") in where(missing) and "Cpk > 1.33" in missing.observation
    assert checked.status == "NG" and not found(checked, UnreadGap)
    assert verify_plan(fallback, doc, group, summary, checked.proof)
    inclusive = row_targets_or_plan(doc, GroupContextInput()).proof
    assert inclusive.status == "PASS"
    assert any({"B4", "C4"} <= {s.locator.cell for s in point.witnesses} for point in inclusive.outcomes)
    assert verify_plan(fallback, doc, group, summary, inclusive) is None


def test_ppk_keeps_every_sample_discrepancy_as_a_reminder_only(tmp_path):
    from audit.clauses import verify_plan

    path = source(tmp_path / "capability.xlsx", {f"OP{i}": [*report(124), ["规定样本数", 125]] for i in range(5)})
    group = GroupContextInput()
    doc = Original("report", path)
    proof = explicit_minimum_value(doc, group).proof
    assert proof.status == "PASS"
    assert len(proof.notes) == 5 and all(any(f"OP{i}" in note and "124" in note for note in proof.notes) for i in range(5))
    plan = explicit_minimum_value.criteria_at(group.audit_at)
    rule = next(r["rule_to_check"] for r in leaf_rules("UAES", "U06")["rules"] if r["id"] == "PCE:2")
    assert verify_plan(plan, doc, group, rule.replace("125", "120"), proof) is None
    assert verify_plan(plan, doc, group, rule + "\n\n首批不比较 Ppk。", proof) is None


def test_summary_uses_only_the_frozen_fallback_when_neither_source_sets_a_target(tmp_path):
    from audit.clauses import verify_plan

    path = source(tmp_path / "summary.xlsx", {"汇总": [["特性名称", "结果CPK", "结果PPK"], ["外径", 1.5, 1.67]]})
    group = GroupContextInput()
    doc = Original("report", path)
    proof = row_targets_or_plan(doc, group).proof
    assert proof.status == "PASS"
    plan = row_targets_or_plan.criteria_at(group.audit_at)
    rule = next(r["rule_to_check"] for r in leaf_rules("UAES", "U06")["rules"] if r["id"] == "PCE:3")
    assert verify_plan(plan, doc, group, rule.replace("1.33", "1.67"), proof) is None
    assert verify_plan(plan, doc, group, rule + "\n\n例外：每份工艺能力认证报告的读数次数均少于 125 时，不要求提供汇总清单。", proof) is None


def found(result, *kinds):
    """The points of a result's proof, of the given kinds."""
    return [point for point in result.proof.proof_points() if not kinds or isinstance(point, kinds)]


def where(point):
    """The (file, sheet, cell) places a point cites, each as the original shows it."""
    return {(src.file_version_id, getattr(src.locator, "sheet", None), getattr(src.locator, "cell", None)) for src in sources_of(point)}


def sources_of(point):
    if isinstance(point, ConflictDefect):
        return (point.left_source, point.right_source, *point.extra_sources)
    if isinstance(point, TargetDefect):
        return (point.source, *point.unit_sources)
    return point.sources


def source(path, sections, *, hidden=()):
    book = Workbook()
    book.remove(book.active)
    for name, rows in sections.items():
        tab = book.create_sheet(name)
        if name in hidden:
            tab.sheet_state = "hidden"
        for row in rows:
            tab.append(row)
        if name == "PGQP1":
            tab["C3"].fill = PatternFill(fill_type="solid", fgColor="FFFF00")
    book.save(path)
    book.close()
    return path


def audit_batch(**kwargs):
    values = [(kind, AuditInput(audit_id=path.stem, file_url=str(path))) for kind, path in kwargs.items()]
    return GroupContextInput(by_audit_id={item.audit_id: item for _, item in values}, by_doc_type={kind: [item] for kind, item in values})


def report(actual=125, cpk=1.33, ppk=1.67, *, nominal="⌀11±0.1"):
    rows = [
        ["名义值(mm)", 11],
        ["规格(mm)", nominal],
        ["特性名称", "阀芯外径"],
        ["DESCRIPTIVE STATISTICS", "VALUES"],
        ["Number of readings", actual],
    ]
    if cpk is not None:
        rows.append(["Process Capability (Cpk)", cpk])
    if ppk is not None:
        rows.append(["Performance index (Ppk)", ppk])
    return rows


@pytest.mark.parametrize(("count", "cpk", "ppk", "statuses"), [(125, 1.33, 1.67, ("PASS", "PASS")), (124, 1.33, None, ("NG", "NG")), (125, 1.32, 1.67, ("NG", "PASS"))])
def test_count_and_indices_have_inclusive_bounds_and_independent_evidence(tmp_path, count, cpk, ppk, statuses):
    path = source(tmp_path / "renamed.xlsx", {"能力认证报告 - 阀芯": report(count, cpk, ppk)})
    outcomes = (minimum_count_and_value(path), explicit_minimum_value(path))
    assert tuple(o.status for o in outcomes) == statuses
    assert all(o.evidence.sources for o in outcomes)
    points = found(outcomes[0])
    assert [pt.field for pt in points] == (["读数次数"] if count < 125 else []) + (["Cpk"] if cpk < 1.33 else [])
    for pt in points:
        assert isinstance(pt, TargetDefect) and pt.expect.value < pt.expect.lower and pt.expect.lower_inclusive and pt.expect.upper is None
        assert pt.source.locator.cell == ("B5" if pt.field == "读数次数" else "B6")
    if ppk is None:
        (absent,) = found(outcomes[1])
        assert isinstance(absent, ScopeDefect)  # No measured Ppk: do not report a numerical violation or invent a cell to edit.
        assert absent.sources[0].locator.cell == "A4"  # The statistics region actually inspected.
        assert "没有给出Ppk" in outcomes[1].suggestions


def test_statistics_checkpoints_follow_the_published_metric_and_source_cell(tmp_path):
    path = source(tmp_path / "metrics.xlsx", {"OP10": report(125, 1.33, 1.67), "OP20": report(130, 1.50, "待定")}, hidden=("OP20",))
    clauses = {r["id"]: r["rule_to_check"] for r in leaf_rules("UAES", "U06")["rules"]}
    for entry, expected, fields in ((minimum_count_and_value, "PASS", {"读数次数": "B5", "Cpk": "B6"}), (explicit_minimum_value, "NG", {"Ppk": "B7"})):
        proof = entry(path).proof
        assert proof.status == expected
        assert {(check.locator.sheet, check.field, check.locator.cell) for check in proof.target_checks} == {(sheet, field, cell) for sheet in ("OP10", "OP20") for field, cell in fields.items()}
        result = ProofChecker.check_evidence(
            proof, target_version=path.name, allowed_versions=[path.name], rule_text=clauses[entry.identifier], text_reader=proof_text_reader({path.name: path}), field_criteria=entry.field_criteria
        )
        assert result.ok, result.errors
    (invalid,) = proof.proof_points()
    assert invalid.actual == "待定" and invalid.source.locator.sheet == "OP20"


def test_a_fractional_sample_count_is_not_a_count_of_cells(tmp_path):
    result = minimum_count_and_value(source(tmp_path / "count.xlsx", {"能力认证报告": report(125.5)}))
    assert result.status == "NG"
    (defect,) = found(result)
    assert defect.field == "读数次数" and defect.source.locator.cell == "B5" and defect.actual == "125.5"


@pytest.mark.parametrize(("last", "status"), [(None, "NG"), (0, "PASS")])
def test_a_neighbouring_average_cannot_supply_a_reading_or_silence_a_reminder(tmp_path, last, status):
    rows = report() + [["规定样本数", 125, None, None, None, "均值"], ["实测结果（mm）"]] + [[1, 2, 3, 4, 5] for _ in range(24)]
    rows.append([1, 2, 3, 4, last, 2.5])
    path = banded(tmp_path / "count.xlsx", rows, ["A9:E9", "F8:F9"], title="能力认证报告")
    samples, performance = minimum_count_and_value(path), explicit_minimum_value(path)
    assert samples.status == status and performance.status == "PASS"
    if last is None:
        (shortfall,) = found(samples, ScopeDefect)
        assert any(s.locator.kind == "xlsx_range" and s.locator.end == "E34" for s in shortfall.sources)
        (reminder,) = performance.proof.notes
        assert "124" in reminder and "125" in reminder
    else:
        assert not performance.proof.notes


def test_native_readings_count_physical_cells_even_for_packed_or_merged_values(tmp_path):
    book = Workbook()
    tab = book.active
    tab.title = "能力认证报告"
    tab.append(["team", "No.1", "No.2", "No.3", "No.4", "No.5"])
    for row in range(1, 25):
        tab.append([f"sample{row}", 1, 2, 3, 4, 5])
    tab.append(["sample25", 0, "=1+1", 3, " ".join(["1"] * 125)])
    tab.merge_cells("E26:F26")
    path = tmp_path / "grid.xlsx"
    book.save(path)
    book.close()
    result = minimum_count_and_value(path)
    assert result.status == "NG"
    (shortfall,) = found(result, ScopeDefect)
    assert "124" in shortfall.observation and shortfall.sources[0].locator.kind == "xlsx_range"


def test_each_confirmed_count_retains_its_own_stated_and_measured_sources(tmp_path):
    rows = report() + [["实测结果（mm）"]] + [[0, 1, 2, 3, 4] for _ in range(25)]
    reports = {f"OP{i}": rows for i in range(35)}
    result = minimum_count_and_value(source(tmp_path / "counts.xlsx", reports))
    assert result.status == "PASS"
    witnesses = [{s.locator for s in point.witnesses} for point in result.proof.outcomes]
    for name in reports:
        assert any(
            any(loc.sheet == name and loc.kind == "xlsx_cell" and loc.cell == "B5" for loc in group) and any(loc.sheet == name and loc.kind == "xlsx_range" and loc.end == "E33" for loc in group)
            for group in witnesses
        )


@pytest.mark.parametrize(("declared", "last", "expected"), [(125, None, "NG"), (124, 0, "UNABLE"), (125, "=1+1", "UNABLE"), (125, "#DIV/0!", "NG")])
def test_stated_count_cannot_replace_the_reading_cells_in_its_report(tmp_path, declared, last, expected):
    rows = report(declared) + [["实测结果（mm）"]] + [[1] * 5 for _ in range(25)]
    rows[-1][-1] = last
    result = minimum_count_and_value(source(tmp_path / "counts.xlsx", {"一": rows, "二": report(150)}))
    assert result.status == expected
    (point,) = found(result)
    assert {(s.locator.sheet, s.locator.kind) for s in point.sources} == {("一", "xlsx_range"), ("一", "xlsx_cell")}
    if last == "#DIV/0!":
        assert any(s.excerpt == last and s.locator.cell == "E33" for s in result.proof.cited_sources())


def test_only_continuing_subgroups_belong_to_the_same_count(tmp_path):
    rows = report() + [["n", "上限"], ["Number of readings per subgroup", 5], ["n", *range(1, 21)]]
    rows.extend([[i, *([1] * 20)] for i in range(1, 6)])
    rows.extend([["Average", *([1] * 20)], ["n", *range(21, 26)]])
    rows.extend([[i, *([1] * 5)] for i in range(1, 6)])
    path = tmp_path / "counts.xlsx"
    assert minimum_count_and_value(source(path, {"一": rows})).status == "PASS"
    rows[-1][-1] = None
    short = minimum_count_and_value(source(path, {"一": rows}))
    assert short.status == "NG"
    (point,) = found(short, ScopeDefect)
    assert len([s for s in point.sources if s.locator.kind == "xlsx_range"]) == 2
    rows[-6] = ["n", *range(1, 6)]
    assert minimum_count_and_value(source(path, {"一": rows})).status == "UNABLE"


def test_separate_reading_grids_do_not_hide_an_independent_index_defect(tmp_path):
    block = [["team", "No.1", "No.2"], ["sample1", 1, 2]]
    result = minimum_count_and_value(source(tmp_path / "counts.xlsx", {"一": report(cpk=1.2) + block + block}))
    assert result.status == "NG"
    assert [pt.field for pt in found(result, TargetDefect)] == ["Cpk"]
    assert found(result, UnreadGap) and not found(result, ScopeDefect)


@pytest.mark.parametrize(("actual", "remark", "status"), [(1.67, None, "PASS"), (1.2, "上线前复检", "PASS"), (1.2, None, "NG")])
def test_row_targets_do_not_require_plan_for_passing_row(tmp_path, actual, remark, status):
    rows = [["Part Number", "Valve-X"], ["特性名称", "结果CPK", "结果PPK", "备注"], ["阀芯外径", 1.33, actual, remark]]
    path = source(tmp_path / "renamed.xlsx", {"索引": rows})
    result = row_targets_or_plan(path)
    assert result.status == status
    assert any(getattr(s.locator, "cell", None) == "C3" for s in result.evidence.sources)


@pytest.mark.parametrize("study", [True, False])
def test_pooled_directory_and_local_study_are_independent(tmp_path, study):
    rows = {
        "目录": [["零件号", "Valve-X"], ["特性名称", "过程", "特性类型"], ["阀芯外径", "√", "定量"]],
    }
    if study:
        rows["研究记录"] = report()
    path = source(tmp_path / "renamed.xlsx", rows)
    plan = source(tmp_path / "planning.xlsx", {"PGQP1": [["零件号", "Valve-X"], ["特性名称", "过程特性", "特殊特性", "特性类型"], ["阀芯外径", "√", "√", "定量"]]})
    data = audit_batch(E12=plan)
    of_mark = directory_marked_records(path, data)
    of_study = directory_and_record_coverage(path, data)
    assert of_mark.status == "PASS"
    assert of_study.status == ("PASS" if study else "NG")
    assert any(s.file_version_id == plan.stem for s in of_mark.evidence.sources)


def test_exact_spec_uses_fields_not_derived_endpoints(tmp_path):
    path = source(tmp_path / "sample.xlsx", {"目录": [["零件号", "AB-9"], ["特性名称"], ["阀芯外径"]], "能力认证报告": report()})
    drawing = source(
        tmp_path / "source.xlsx",
        {"图纸全部特殊特性": [["零件号", "AB-9"], ["特性名称", "特性类型", "名义值(mm)", "上公差(mm)", "下公差(mm)"], ["阀芯外径", "定量", 10.95, 0.15, -0.05]]},
    )
    assert complete_key_agreement(path).status == "NA"
    result = complete_key_agreement(path, audit_batch(图纸=drawing))
    assert result.status == "NG"
    assert "相同上下限" in result.suggestions
    points = found(result)
    assert {pt.point_id for pt in points} == {"阀芯外径/名义值", "阀芯外径/上公差", "阀芯外径/下公差"}
    for pt in points:
        # A value the study writes only inside its combined spec ("⌀11±0.1" for -0.1) is not shown by its cell: that is a scope defect.
        assert isinstance(pt, (ConflictDefect, ScopeDefect))
        if isinstance(pt, ScopeDefect):
            assert "图纸" in pt.observation and "研究页" in pt.observation
        else:
            assert (pt.left_role, pt.right_role) == ("图纸", "研究页")
            assert pt.authority_side == "left"
            assert pt.left_source.file_version_id == drawing.stem and pt.right_source.file_version_id == path.name
            assert pt.left_source.locator.cell in {"C3", "D3", "E3"} and pt.right_source.locator.cell in {"B1", "B2"}
    assert {pt.field for pt in points if isinstance(pt, ConflictDefect)} == {"阀芯外径：名义值", "阀芯外径：上公差"}
    assert {pt.point_id for pt in points if isinstance(pt, ScopeDefect)} == {"阀芯外径/下公差"}
    assert set(result.proof.relation_checks) == {pt.checkpoint() for pt in points if isinstance(pt, ConflictDefect)}

    assert any(s.file_version_id == drawing.stem for s in result.evidence.sources)


def test_unread_submitted_plan_or_drawing_is_not_a_missing_one(tmp_path):
    path = source(tmp_path / "renamed.xlsx", {"能力认证报告": report()})
    absent = directory_marked_records(path)
    assert absent.status == "NG"
    assert found(absent, SupplyDefect)
    known_plan = directory_marked_records(path, GroupContextInput(unavailable_files={"submitted-but-unread": "E12"}))
    assert known_plan.status == "ERR" and known_plan.proof is None
    unknown_source = complete_key_agreement(path, GroupContextInput(unavailable_files={"submitted-but-unread": "unknown"}))
    assert unknown_source.status == "UNABLE" and not found(unknown_source, SupplyDefect)


@pytest.mark.parametrize(("role", "expected"), [("Unknown", "UNABLE"), ("未知类型", "UNABLE"), ("控制计划", "NA")])
def test_readable_unclassified_peer_keeps_the_drawing_requirement_open(tmp_path, role, expected):
    path = source(tmp_path / "report.xlsx", {"能力认证报告": report()})
    peer = source(tmp_path / "peer.xlsx", {"附页": [["记录"]]})
    result = complete_key_agreement(path, audit_batch(**{role: peer}))
    assert result.status == expected
    assert not found(result, SupplyDefect)


@pytest.mark.parametrize(("lines", "expected"), [(("Parts list", "Index/PO"), "NA"), (("Drawing", "Part number: Valve-X", "Designation: Valve"), "UNABLE")])
def test_an_unclassified_pdf_is_read_for_its_own_role(tmp_path, lines, expected):
    path = source(tmp_path / "report.xlsx", {"能力认证报告": report()})
    peer = tmp_path / "ref.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        for index, line in enumerate(lines):
            page.insert_text((40, 50 + index * 28), line)
        pdf.save(peer)
    result = complete_key_agreement(path, audit_batch(未知=peer))
    assert result.status == expected
    assert any(source.file_version_id == peer.stem for source in result.proof.cited_sources())
    if expected == "UNABLE":
        assert {point.point_id for point in result.proof.proof_points()} == {"drawing-items"}


def test_native_study_cites_measured_index_not_only_the_directory(tmp_path):
    location = source(
        tmp_path / "renamed.xlsx",
        {"说明": [["封面"]], "目录": [["零件号", "Valve-X"], ["特性名称", "过程", "特性类型"], ["阀芯外径", "√", "定量"]], "独立页": report()},
        hidden=("目录", "独立页"),
    )
    plan = source(tmp_path / "plan.xlsx", {"PGQP1": [["零件号", "Valve-X"], ["特性名称", "过程特性", "特殊特性", "特性类型"], ["阀芯外径", "√", "√", "定量"]]})
    result = directory_and_record_coverage(location, audit_batch(E12=plan))
    assert result.status == "PASS"
    assert any(getattr(s.locator, "sheet", None) == "独立页" and s.excerpt == "1.67" for s in result.evidence.sources)


def test_drawing_full_roles_can_be_printed_on_a_renamed_sheet(tmp_path):
    path = source(tmp_path / "sample.xlsx", {"目录": [["零件号", "AB-9"], ["特性名称"], ["阀芯外径"]], "不同页签名": report()})
    drawing = source(
        tmp_path / "source.xlsx",
        {"改名页": [["图纸全部特殊特性"], ["零件号", "AB-9"], ["特性名称", "类型", "尺寸规格(mm)"], ["阀芯外径", "定量", "11+0.1/-0.1"]], "辅助": [["单位换算"]]},
        hidden=("辅助",),
    )
    result = complete_key_agreement(path, audit_batch(图纸=drawing))
    assert result.status == "PASS"
    cited = [({**s.locator.model_dump(mode="json"), "file_version_id": s.file_version_id}, s.excerpt) for s in result.evidence.sources]
    assert any(loc.get("sheet") == "改名页" and loc.get("cell") == "C4" and extract == "11+0.1/-0.1" for loc, extract in cited)
    assert any(loc.get("sheet") == "不同页签名" and loc.get("cell") == "B2" and extract == "⌀11±0.1" for loc, extract in cited)


@pytest.mark.parametrize("conflict", ["role", "another-study", "duplicate-drawing-feature"])
def test_study_pairing_does_not_choose_one_passing_candidate(tmp_path, conflict):
    contents = [["零件号", "AB-9"], ["特性名称"], ["阀芯外径"]]
    first = report()
    tables = {"目录": contents, "对应报告": first}
    if conflict == "role":
        # A differing real part number is never admitted by a common suffix,
        # and a separate drawing-number field cannot stand in for the part ID.
        first.extend([["零件号", "XY-9"], ["图号", "AB-9"]])
    elif conflict == "another-study":
        tables["其他同名报告"] = report(nominal="11±0.2")
    path = source(tmp_path / "report.xlsx", tables)
    features = [["零件号", "AB-9"], ["特性名称", "类型", "尺寸规格(mm)"], ["阀芯外径", "定量", "11±0.1"]]
    if conflict == "duplicate-drawing-feature":
        features.append(["阀芯外径", "定量", "11±0.2"])
    drawing = source(tmp_path / "drawing.xlsx", {"图纸全部特殊特性": features})
    result = complete_key_agreement(path, audit_batch(图纸=drawing))
    assert result.status == "UNABLE"


@pytest.mark.parametrize("incomplete_source", ["图纸", "研究页"])
@pytest.mark.parametrize("unread", [None, "#VALUE!"])
@pytest.mark.parametrize(("drawing_nominal", "status"), [(12, "NG"), (11, "UNABLE")])
def test_independent_spec_mismatch_survives_unread_lower_tolerance(tmp_path, incomplete_source, unread, drawing_nominal, status):
    study_rows = report()
    if incomplete_source == "研究页":
        study_rows[1] = ["上公差(mm)", 0.1]
        if unread is not None:
            study_rows.append(["下公差(mm)", unread])
    path = source(tmp_path / "report.xlsx", {"目录": [["零件号", "AB-9"], ["特性名称"], ["阀芯外径"]], "研究页": study_rows})
    drawing_tolerance = unread if incomplete_source == "图纸" else -0.1
    drawing = source(
        tmp_path / "drawing.xlsx",
        {"图纸全部特殊特性": [["零件号", "AB-9"], ["特性名称", "特性类型", "名义值(mm)", "上公差(mm)", "下公差(mm)"], ["阀芯外径", "定量", drawing_nominal, 0.1, drawing_tolerance]]},
    )
    result = complete_key_agreement(path, audit_batch(图纸=drawing))
    assert result.status == status
    assert "下公差" in result.suggestions
    if status == "NG":
        assert "名义值不一致" in result.suggestions
        cited = {(item.file_version_id, getattr(item.locator, "cell", None), item.excerpt) for item in result.evidence.sources}
        assert (path.name, "B1", "11") in cited
        assert (drawing.stem, "C3", "12") in cited


@pytest.mark.parametrize(("second_header", "message"), [(["特性名称", "类型", "名义值(mm)", "公称值(mm)"], "列名重复"), (["类型", "特性名称", "名义值(mm)", "上公差(mm)"], "表头列位置有冲突")])
def test_conflicting_physical_spec_headers_cannot_choose_a_passing_position(tmp_path, second_header, message):
    path = source(tmp_path / "report.xlsx", {"目录": [["零件号", "AB-9"], ["特性名称"], ["阀芯外径"]], "研究页": report()})
    drawing = source(
        tmp_path / "drawing.xlsx",
        {
            "图纸全部特殊特性": [
                ["零件号", "AB-9"],
                ["特性名称", "特性类型", "名义值(mm)", "上公差(mm)"],
                ["阀芯外径", "定量", 12, 0.1],
                second_header,
                ["阀芯外径", "定量", 11, 0.1],
            ]
        },
    )
    result = complete_key_agreement(path, audit_batch(图纸=drawing))
    assert result.status == "UNABLE"
    assert message in result.suggestions


def test_repeated_same_spec_header_does_not_create_another_layout(tmp_path):
    path = source(tmp_path / "report.xlsx", {"目录": [["零件号", "AB-9"], ["特性名称"], ["阀芯外径"]], "研究页": report()})
    heading = ["特性名称", "特性类型", "名义值(mm)", "上公差(mm)", "下公差(mm)"]
    drawing = source(tmp_path / "drawing.xlsx", {"图纸全部特殊特性": [["零件号", "AB-9"], heading, heading, ["阀芯外径", "定量", 11, 0.1, -0.1]]})
    result = complete_key_agreement(path, audit_batch(图纸=drawing))
    assert result.status == "PASS"


@pytest.mark.parametrize("ambiguous_source", ["图纸", "研究页"])
@pytest.mark.parametrize(("drawing_nominal", "status"), [(12, "NG"), (11, "UNABLE")])
def test_conflict_in_one_spec_field_does_not_hide_other_observed_fields(tmp_path, ambiguous_source, drawing_nominal, status):
    study_rows = report()
    drawing_rows = [
        ["零件号", "AB-9"],
        ["特性名称", "特性类型", "名义值(mm)", "上公差(mm)", "下公差(mm)", "尺寸规格(mm)"],
        ["阀芯外径", "定量", drawing_nominal, 0.1, -0.1],
    ]
    if ambiguous_source == "研究页":
        study_rows.append(["下公差(mm)", -0.2])
    else:
        drawing_rows[-1].append(f"{drawing_nominal}+0.1/-0.2")
    path = source(tmp_path / "report.xlsx", {"目录": [["零件号", "AB-9"], ["特性名称"], ["阀芯外径"]], "研究页": study_rows})
    drawing = source(tmp_path / "drawing.xlsx", {"图纸全部特殊特性": drawing_rows})
    result = complete_key_agreement(path, audit_batch(图纸=drawing))
    assert result.status == status
    assert "下公差" in result.suggestions
    if status == "NG":
        assert "名义值不一致" in result.suggestions


@pytest.mark.parametrize("side", ["图纸", "研究页"])
@pytest.mark.parametrize("unread_spec", ["按附注", "#VALUE!", '="12±0.1"'])
@pytest.mark.parametrize(("nominal", "status"), [(12, "NG"), (11, "UNABLE")])
def test_unread_combined_spec_does_not_erase_or_confirm_separate_fields(tmp_path, side, unread_spec, nominal, status):
    research = report(nominal=unread_spec) + [["上公差(mm)", 0.1], ["下公差(mm)", -0.1]] if side == "研究页" else report()
    path = source(tmp_path / "study.xlsx", {"目录": [["零件号", "AB-9"], ["特性名称"], ["阀芯外径"]], "研究记录": research})
    drawing = source(
        tmp_path / "drawing.xlsx",
        {
            "图纸全部特殊特性": [
                ["零件号", "AB-9"],
                ["特性名称", "特性类型", "名义值(mm)", "上公差(mm)", "下公差(mm)", "尺寸规格(mm)"],
                ["阀芯外径", "定量", nominal, 0.1, -0.1, unread_spec if side == "图纸" else None],
            ]
        },
    )
    result = complete_key_agreement(path, audit_batch(图纸=drawing))
    assert result.status == status
    assert "规格尚未核实" in result.suggestions
    cited = {(item.file_version_id, getattr(item.locator, "cell", None)) for item in result.evidence.sources}
    assert ((drawing.stem, "F3") if side == "图纸" else (path.name, "B2")) in cited
    if status == "NG":
        assert "名义值不一致" in result.suggestions
        assert {(drawing.stem, "C3"), (path.name, "B1")} <= cited


@pytest.mark.parametrize("reverse", [False, True])
def test_reported_mismatch_and_pending_field_belong_to_different_features(tmp_path, reverse):
    other_study = report()
    other_study[1] = ["上公差(mm)", 0.1]
    other_study[2] = ["特性名称", "阀芯长度"]
    path = source(tmp_path / "studies.xlsx", {"目录": [["零件号", "AB-9"], ["特性名称"], ["阀芯外径"], ["阀芯长度"]], "研究一": report(), "研究二": other_study})
    features = [["阀芯外径", "定量", 12, 0.1, -0.1], ["阀芯长度", "定量", 11, 0.1, -0.1]]
    if reverse:
        features.reverse()
    drawing = source(tmp_path / "drawing.xlsx", {"图纸全部特殊特性": [["零件号", "AB-9"], ["特性名称", "类型", "名义值(mm)", "上公差(mm)", "下公差(mm)"], *features]})
    result = complete_key_agreement(path, audit_batch(图纸=drawing))
    assert result.status == "NG"
    (defect,) = found(result, ConflictDefect, ScopeDefect)
    assert "阀芯外径" in defect.point_id and "阀芯长度" not in defect.point_id and "名义值不一致" in result.suggestions
    (pending,) = found(result, UnreadGap)
    assert "阀芯长度" in pending.reason and "下公差尚未核实" in pending.reason and "阀芯外径" not in pending.reason


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(("peer_name", "peer_nature", "status"), [("阀芯长度", "#VALUE!", "NG"), ("阀芯外径", "#VALUE!", "UNABLE"), ("#VALUE!", "定量", "UNABLE"), ("#VALUE!", "定性", "NG")])
def test_unread_drawing_row_only_blocks_spec_comparison_if_it_can_share_the_same_study(tmp_path, reverse, peer_name, peer_nature, status):
    path = source(tmp_path / "study.xlsx", {"目录": [["零件号", "AB-9"], ["特性名称"], ["阀芯外径"]], "研究记录": report()})
    features = [["阀芯外径", "定量", 12, 0.1, -0.1], [peer_name, peer_nature, 11, 0.1, -0.1]]
    if reverse:
        features.reverse()
    drawing = source(tmp_path / "drawing.xlsx", {"图纸全部特殊特性": [["零件号", "AB-9"], ["特性名称", "类型", "名义值(mm)", "上公差(mm)", "下公差(mm)"], *features]})
    result = complete_key_agreement(path, audit_batch(图纸=drawing))
    assert result.status == status
    assert ("名义值不一致" in result.suggestions) == (status == "NG")
    if peer_nature == "定性":
        assert not found(result, UnreadGap)
    else:
        assert found(result, UnreadGap)
        row = 3 if reverse else 4
        address = f"A{row}" if peer_name == "#VALUE!" else f"B{row}"
        assert address in result.suggestions
        cited = {(item.file_version_id, getattr(item.locator, "cell", None), item.excerpt) for item in result.evidence.sources}
        assert (drawing.stem, address, "#VALUE!") in cited


def test_truly_blank_combined_specs_do_not_prevent_matching_complete_explicit_fields(tmp_path):
    research = report(nominal=None) + [["上公差(mm)", 0.1], ["下公差(mm)", -0.1]]
    path = source(tmp_path / "study.xlsx", {"目录": [["零件号", "AB-9"], ["特性名称"], ["阀芯外径"]], "研究记录": research})
    drawing = source(
        tmp_path / "drawing.xlsx",
        {"图纸全部特殊特性": [["零件号", "AB-9"], ["特性名称", "类型", "名义值(mm)", "上公差(mm)", "下公差(mm)", "尺寸规格(mm)"], ["阀芯外径", "定量", 11, 0.1, -0.1, None]]},
    )
    result = complete_key_agreement(path, audit_batch(图纸=drawing))
    assert result.status == "PASS"
    assert "待复核：" not in result.suggestions


@pytest.mark.parametrize("other_name", ["#VALUE!", "阀芯外径"])
@pytest.mark.parametrize("other_sheet", [None, "unclassified", "unlabelled", "broken-name"])
def test_drawing_pairing_ambiguity_cannot_mask_absence_from_complete_study_inventory(tmp_path, other_name, other_sheet):
    contents = [["零件号", "AB-9"], ["特性名称"], ["阀芯外径"], ["阀芯长度"]]
    research = report()
    research[2][1] = "阀芯长度"
    tabs = {"目录": contents, "长度研究页": research}
    if other_sheet == "unclassified":
        tabs["待核对页"] = [["特性名称", "阀芯外径"], ["其他读数", 1.5]]
    elif other_sheet == "unlabelled":
        tabs["待核对页"] = [row for row in report() if row[0] != "特性名称"]
    elif other_sheet == "broken-name":
        uncertain = report()
        uncertain[2][1] = "#VALUE!"
        tabs["待核对页"] = uncertain
    path = source(tmp_path / "study.xlsx", tabs)
    drawing = source(
        tmp_path / "drawing.xlsx",
        {"图纸全部特殊特性": [["零件号", "AB-9"], ["特性名称", "类型", "名义值(mm)", "上公差(mm)", "下公差(mm)"], ["阀芯外径", "定量", 12, 0.1, -0.1], [other_name, "定量", 11, 0.1, -0.1]]},
    )
    result = complete_key_agreement(path, audit_batch(图纸=drawing))
    assert result.status == ("UNABLE" if other_sheet else "NG")
    if other_sheet:
        assert "待核对页" in result.suggestions and "尚未核实完整" in result.suggestions
        assert "没有对应研究页：" not in result.suggestions
    else:
        assert "没有对应研究页：A3“阀芯外径”" in result.suggestions
        assert ("A4“阀芯外径”" in result.suggestions) == (other_name != "#VALUE!")
    if other_name == "#VALUE!":
        assert "A4的特性名称未读出" in result.suggestions


@pytest.mark.parametrize("also_mentions_mismatched_feature", [False, True])
def test_ambiguous_research_page_does_not_erase_a_disjoint_mismatch(tmp_path, also_mentions_mismatched_feature):
    complete_research = report()
    ambiguous_research = report() + [["特性名称", "孔深"]]
    ambiguous_research[2][1] = "阀芯外径" if also_mentions_mismatched_feature else "阀芯长度"
    path = source(tmp_path / "study.xlsx", {"目录": [["零件号", "AB-9"], ["特性名称"], ["阀芯外径"], ["孔深"]], "已核实研究记录": complete_research, "归属不清研究记录": ambiguous_research})
    drawing = source(
        tmp_path / "drawing.xlsx",
        {"图纸全部特殊特性": [["零件号", "AB-9"], ["特性名称", "类型", "名义值(mm)", "上公差(mm)", "下公差(mm)"], ["阀芯外径", "定量", 12, 0.1, -0.1], ["孔深", "定量", 11, 0.1, -0.1]]},
    )
    result = complete_key_agreement(path, audit_batch(图纸=drawing))
    assert result.status == ("UNABLE" if also_mentions_mismatched_feature else "NG")
    assert "孔深”对应的原件研究页尚未核实完整" in result.suggestions
    assert ("阀芯外径”对应的原件研究页尚未核实完整" in result.suggestions) == also_mentions_mismatched_feature
    assert ("名义值不一致" in result.suggestions) != also_mentions_mismatched_feature


@pytest.mark.parametrize(("other_name", "drawing_nominal", "status"), [("阀芯外径", 11, "UNABLE"), ("阀芯长度", 12, "NG")])
def test_study_with_unread_identity_retains_a_known_possible_name(tmp_path, other_name, drawing_nominal, status):
    other = report(nominal="13±0.1") + [["尺寸编号", "#VALUE!"]]
    other[0][1] = 13
    other[2][1] = other_name
    path = source(tmp_path / "study.xlsx", {"目录": [["零件号", "AB-9"], ["特性名称"], ["阀芯外径"]], "研究一": report(), "研究二": other})
    drawing = source(
        tmp_path / "drawing.xlsx",
        {"图纸全部特殊特性": [["零件号", "AB-9"], ["特性名称", "类型", "名义值(mm)", "上公差(mm)", "下公差(mm)"], ["阀芯外径", "定量", drawing_nominal, 0.1, -0.1]]},
    )
    result = complete_key_agreement(path, audit_batch(图纸=drawing))
    assert result.status == status
    if status == "UNABLE":
        assert "“研究二”B8的特性名称未读出" in result.suggestions
        assert any(getattr(item.locator, "sheet", None) == "研究二" and item.excerpt == "#VALUE!" for item in result.evidence.sources)
    else:
        assert "名义值不一致" in result.suggestions


@pytest.mark.parametrize(
    ("scope_unit", "study_unit", "study_nominal", "status"),
    [
        ("mm", "μm", "11±0.1", "NG"),
        ("mm", "μm", "11000±100", "PASS"),
        ("mm", "°", "11±0.1", "NG"),
        ("mm", None, "11±0.1", "UNABLE"),
        ("mm", "Mm", "11±0.1", "UNABLE"),
        ("mm", "°", "11±0.1 mm", "UNABLE"),
    ],
)
def test_report_and_drawing_have_independent_physical_units(tmp_path, scope_unit, study_unit, study_nominal, status):
    d = [["零件号", "PART-X"], ["尺寸单位", scope_unit], ["特性名称", "类型", "尺寸规格"], ["阀芯外径", "定量", "11±0.1"]]
    drawing = source(tmp_path / "drawing.xlsx", {"图纸全部特殊特性": d})
    research = report(nominal=study_nominal)
    research.pop(0)
    research[0][0] = "规格"
    if study_unit:
        research.insert(0, ["尺寸单位", study_unit])
    target = source(tmp_path / "report.xlsx", {"目录": [["零件号", "PART-X"], ["特性名称"], ["阀芯外径"]], "新的页签": research})
    outcome = complete_key_agreement(target, audit_batch(图纸=drawing))
    assert outcome.status == status, outcome.suggestions
    if (study_unit, status) == ("°", "NG"):
        assert "名义值、上公差、下公差不一致" in outcome.suggestions and "11 mm" in outcome.suggestions and "11 °" in outcome.suggestions
    sources = {(getattr(src.locator, "sheet", None), src.excerpt) for src in outcome.evidence.sources}
    assert ("图纸全部特殊特性", "mm") in sources
    if study_unit:
        assert ("新的页签", study_unit) in sources


def test_native_inventory_is_by_study_region_not_sheet_name_or_first_value(tmp_path):
    path = source(tmp_path / "reports.xlsx", {"原报告": report(), "另一个原件": report(124, 0.1, 0.2)})
    assert minimum_count_and_value(path).status == explicit_minimum_value(path).status == "NG"
    path = source(tmp_path / "duplicate.xlsx", {"研究": [*report(), ["Process Capability (Cpk)", 0.15]]})
    assert minimum_count_and_value(path).status == "UNABLE"
    path = source(tmp_path / "other-layout.xlsx", {"原报告": report(), "另一个原件": [["过程能力研究报告"], ["Ppk=0.2"], ["Cpk=0.1"], ["读数次数", 124]]})
    assert explicit_minimum_value(path).status == "NG"


@pytest.mark.parametrize(("pending", "note", "status"), [(1.7, "#REF!", "NG"), (None, "立即隔离并复查", "PASS"), (None, None, "NG")])
def test_reaction_evidence_must_exist_not_be_an_error_and_can_settle_the_branch(tmp_path, pending, note, status):
    path = source(tmp_path / "summary.xlsx", {"汇总": [["特性名称", "结果CPK", "结果PPK", "备注"], ["直径", 0.3, pending, note]]})
    assert row_targets_or_plan(path).status == status


def _review_ppk(path, baseline, *outcomes):
    rule = next(row["rule_to_check"] for row in leaf_rules("UAES", "U06")["rules"] if row["id"] == "PCE:2")
    return ProofChecker.check_evidence(
        ClauseProof(outcomes=outcomes), target_version=path.name, allowed_versions={path.name}, rule_text=rule, text_reader=proof_text_reader({path.name: path}), review_of=baseline
    )


def test_low_ppk_does_not_claim_complete_coverage_with_an_unread_study(tmp_path):
    path = source(tmp_path / "split.xlsx", {"能力认证报告A": report(ppk=1.34), "能力认证报告B": [["标题未定位"]]}, hidden=("能力认证报告B",))
    result = explicit_minimum_value(path)
    assert result.status == "NG"
    assert [(type(p), p.field) for p in found(result, TargetDefect)] == [(TargetDefect, "Ppk")]
    # The unread study is an open reading, not a claim of complete coverage.
    assert [p.point_id for p in found(result, UnreadGap)] == ["“能力认证报告B”/Ppk/unread"]
    defect, _ = result.proof.outcomes
    assert not _review_ppk(path, result.proof, defect).ok


def test_review_can_prove_a_low_ppk_and_keep_the_other_study_unread(tmp_path, monkeypatch):
    path = source(tmp_path / "split.xlsx", {"能力认证报告A": report(ppk=1.34), "能力认证报告B": [["标题未定位"]]})
    read_reports = ReportTableReads.read_reports

    def lose_first_ppk(read, ctx):
        # Simulate a first read that kept the operand location but lost its measured value.
        reports = read_reports(read, ctx)
        for study in reports:
            if str(study.where) == "“能力认证报告A”":
                study.values.pop("Ppk")
        return reports

    monkeypatch.setattr(ReportTableReads, "read_reports", lose_first_ppk)
    baseline = explicit_minimum_value(path).proof
    assert baseline.status == "UNABLE"
    first, second = baseline.proof_points()
    assert isinstance(first, UnreadGap) and isinstance(second, UnreadGap)
    (checkpoint,) = baseline.target_checks
    assert checkpoint.point_id == first.point_id and checkpoint.locator.cell == "B7"
    (witness,) = first.sources
    assert witness.excerpt == "1.34"
    measured = check_scalar(Read(witness.excerpt, witness), checkpoint.expect, point_id=checkpoint.point_id, field=checkpoint.field, rule_quote=checkpoint.rule_quote)
    assert measured.status == "NG"
    (violation,) = measured.outcomes
    assert not _review_ppk(path, baseline, violation).ok
    complete = _review_ppk(path, baseline, violation, Undetermined(gap=second))
    assert complete.ok, complete.errors
    assert complete.proof.status == "NG"
    assert set(complete.proof.proof_points()) == {violation.defect, second}


def test_fill_can_mark_an_empty_cell_and_wrong_part_cannot_supply_a_study(tmp_path):
    pg = source(tmp_path / "pg.xlsx", {"PGQP1": [["零件号", "Valve-X"], ["特性名称", "过程特性", "特殊特性", "特性类型"], ["阀芯长度", "√", None, "定量"], ["阀芯外径", "√", "√", "定量"]]})
    research = report() + [["零件号", "Valve-OTHER"]]
    path = source(tmp_path / "missing.xlsx", {"目录": [["零件号", "Valve-X"], ["特性名称", "过程", "特性类型"], ["阀芯外径", "√", "定量"]], "研究": research})
    assert directory_marked_records(path, audit_batch(E12=pg)).status == "NG"
    pg = source(tmp_path / "only.xlsx", {"PGQP1": [["零件号", "Valve-X"], ["特性名称", "过程特性", "特殊特性", "特性类型"], ["阀芯外径", "√", "√", "定量"]]})
    outcome = directory_and_record_coverage(path, audit_batch(E12=pg))
    assert outcome.status == "NG"
    (point,) = found(outcome)
    assert isinstance(point, ConflictDefect) and (point.left_value, point.right_value) == ("Valve-X", "Valve-OTHER")
    assert {(ref.locator.sheet, ref.excerpt) for ref in (point.left_source, point.right_source)} == {("目录", "Valve-X"), ("研究", "Valve-OTHER")}


def test_known_spec_disagreement_survives_potential_additional_drawing(tmp_path):
    target = source(tmp_path / "report.xlsx", {"目录": [["零件号", "AB-9"], ["特性名称"], ["阀芯外径"]], "研究": report()})
    drawing = source(tmp_path / "drawing.xlsx", {"图纸全部特殊特性": [["零件号", "AB-9"], ["特性名称", "类型", "尺寸规格(mm)"], ["阀芯外径", "定量", "19±0.1"]]})
    batch = audit_batch(图纸=drawing)
    batch.unavailable_files["待识别"] = "未知类型"
    result = complete_key_agreement(target, batch)
    assert result.status == "NG" and "名义值不一致" in result.suggestions


def test_a_missing_local_study_is_not_hidden_by_another_volumes_open_study(tmp_path):
    directory = [["零件号", "AB-5"], ["报告组号", "SET-A"], ["特性名称", "过程", "特性类型"]]
    target = source(tmp_path / "ours.xlsx", {"目录": [*directory, ["外径", "√", "定量"]]})
    other = source(tmp_path / "other.xlsx", {"目录": [*directory, ["孔深", "√", "定量"]]})
    pg = source(tmp_path / "pg.xlsx", {"PGQP1": [["零件号", "AB-5"], ["特性名称", "过程特性", "特殊特性", "特性类型"], ["外径", "√", "√", "定量"], ["孔深", "√", "√", "定量"]]})
    outcome = directory_and_record_coverage(target, audit_batch(E12=pg, 过程能力研究=other))
    assert outcome.status == "NG" and "外径" in outcome.suggestions


@pytest.fixture
def related_plan(tmp_path, native_table_pdf, monkeypatch):
    from documents.contracts import ConversionArtifact
    from openpyxl.utils.cell import coordinate_to_tuple

    def make(rows, complete):
        original = tmp_path / "plan.pdf"
        regions = native_table_pdf(original, rows, continuation="PGQP1 continued")
        cells = {(0, *coordinate_to_tuple(address)): (page, list(bounds)) for address, (page, bounds) in regions.items()}
        diagnostics = {"pdf_v2_diagnostics": {"original_pages": [{"page": 1, "success": True}, {"page": 2, "success": complete}]}}

        def convert(*args, **kwargs):
            table = source(tmp_path / "prepared.xlsx", {"PGQP1": rows})
            return ConversionArtifact(success=True, xlsx_path=str(table), diagnostics=diagnostics)

        monkeypatch.setattr("audit.tools.read.convert_pdf_to_excel_auto", convert)
        monkeypatch.setattr("audit.checker_lib.uaes.tables.workbook_cell_sources", lambda *_: (cells, 1.0))
        return original

    return make


@pytest.mark.parametrize("clause_entry", [directory_marked_records, directory_and_record_coverage])
@pytest.mark.parametrize(("complete", "entry", "expected"), [(True, "阀芯外径", "PASS"), (False, "阀芯外径", "UNABLE"), (False, "阀芯长度", "NG")])
def test_partial_related_pgqp1_cannot_close_coverage_or_erase_a_witness(tmp_path, related_plan, clause_entry, complete, entry, expected):
    target = source(tmp_path / "study.xlsx", {"目录": [["零件号", "Valve-X"], ["特性名称", "过程", "特性类型"], ["阀芯外径", "√", "定量"]], "研究记录": report()})
    rows = [["零件号", "Valve-X"], ["特性名称", "过程特性", "特殊特性", "特性类型"], [entry, "√", "√", "定量"]]
    original = related_plan(rows, complete)
    outcome = clause_entry(target, audit_batch(E12=original))
    assert outcome.status == expected, outcome.suggestions
    assert not found(outcome, SupplyDefect)
    if not complete:
        assert any("第2页未能定位表格" in item.message for item in outcome.evidence.diagnostics)
    if expected == "NG":
        assert "阀芯长度" in outcome.suggestions and "整份未交" not in outcome.suggestions


def test_wholly_missing_pgqp1_identifies_the_directory_part_for_both_clauses(tmp_path):
    target = source(tmp_path / "study.xlsx", {"目录": [["零件号", "Valve-X"], ["特性名称"], ["阀芯外径"]], "研究": report()})
    for entry in (directory_marked_records, directory_and_record_coverage):
        outcome = entry(target)
        assert outcome.status == "NG" and [need.part_number for need in found(outcome, SupplyDefect)] == ["Valve-X"]


@pytest.mark.parametrize(("complete", "reaction", "expected"), [(True, None, "PASS"), (False, None, "UNABLE"), (False, "隔离复验", "PASS")])
def test_unread_customer_targets_are_not_absent_targets(tmp_path, related_plan, complete, reaction, expected):
    target = source(tmp_path / "summary.xlsx", {"汇总": [["零件号", "Valve-X"], ["特性名称", "结果CPK", "结果PPK", "备注"], ["阀芯外径", 1.50, 1.80, reaction]]})
    rows = [["零件号", "Valve-X"], ["特性名称", "目标CPK", "结果CPK", "目标PPK", "结果PPK"]]
    stricter = source(tmp_path / "full.xlsx", {"PGQP1": [*rows, ["阀芯外径", 1.9, 1.5, 2.0, 1.8]]})
    assert row_targets_or_plan(target, audit_batch(E12=stricter)).status == ("PASS" if reaction else "NG")
    original = related_plan([*rows, ["另一特性", 1.33, 1.5, 1.67, 1.8]], complete)
    result = row_targets_or_plan(target, audit_batch(E12=original))
    assert result.status == expected, result.suggestions
    if not complete:
        assert "目标未核全" in result.suggestions


@pytest.mark.parametrize("plan", [False, True])
@pytest.mark.parametrize(
    ("target", "reaction", "expected"),
    [
        (None, None, "PASS"),
        (1.90, None, "NG"),
        ("=1.9", None, "UNABLE"),
        ("=1.9", "隔离复验", "PASS"),
    ],
)
def test_authored_uncomputed_capability_target_is_not_blank(tmp_path, plan, target, reaction, expected):
    header = [["零件号", "Valve-X"], ["特性名称", "目标CPK", "结果CPK", "目标PPK", "结果PPK", "备注"]]
    report_path = source(tmp_path / "report.xlsx", {"汇总": [*header, ["阀芯外径", 1.40 if plan else target, 1.50, None, 1.80, reaction]]})
    if plan:
        plan_path = source(tmp_path / "plan.xlsx", {"PGQP1": [*header, ["阀芯外径", target, None, None, None, None]]})
        outcome = row_targets_or_plan(report_path, audit_batch(E12=plan_path))
    else:
        outcome = row_targets_or_plan(report_path)
    assert outcome.status == expected, outcome.suggestions
    if reaction:
        assert {s.locator.cell for s in outcome.proof.outcomes[0].witnesses} == {"A3", "F3"}
    if target is not None:
        assert any(getattr(item.locator, "sheet", None) == ("PGQP1" if plan else "汇总") and getattr(item.locator, "cell", None) == "B3" for item in outcome.evidence.sources)


def banded(path, rows, merges=(), *, title="汇总"):
    book = Workbook()
    tab = book.active
    tab.title = title
    for row in rows:
        tab.append(row)
    for cells in merges:
        tab.merge_cells(cells)
    book.save(path)
    book.close()
    return path


@pytest.mark.parametrize("second", [[None, 1.2, 1.80], [None, None, None, None, 1.67]])
def test_a_merged_name_covers_each_independent_result_or_target_but_not_unused_space(tmp_path, second):
    rows = [["特性名称", "结果CPK", "结果PPK", "备注", "目标CPK"], ["外径", 1.5, 1.80], second]
    outcome = row_targets_or_plan(banded(tmp_path / "summary.xlsx", rows, ["A2:A4"]))
    assert outcome.status == "NG"
    (defect,) = found(outcome)
    sites = {s.locator.cell for s in defect.sources}
    assert {"A2", "B3", "D3"} <= sites and "B2" not in sites
    if second[1] is None:
        assert "E3" in sites


def test_an_unlabelled_result_is_not_assigned_to_the_row_above_or_skipped(tmp_path):
    rows = [["特性名称", "结果CPK", "结果PPK"], ["外径", 1.50, 1.80], [None, 1.2, 1.80]]
    outcome = row_targets_or_plan(banded(tmp_path / "summary.xlsx", rows))
    assert outcome.status == "UNABLE"
    (gap,) = found(outcome, UnreadGap)
    assert "B3" in {s.locator.cell for s in gap.sources}


@pytest.mark.parametrize(("second", "merge", "status"), [(1.2, "D2:D3", "UNABLE"), (1.5, "D2:D3", "PASS"), (1.2, "B3:D3", "UNABLE")])
def test_a_shared_or_misplaced_remark_cannot_settle_an_independent_result(tmp_path, second, merge, status):
    rows = [["特性名称", "结果CPK", "结果PPK", "备注"], ["外径", 1.50, 1.80, "复检"], ["内径", second, 1.80]]
    outcome = row_targets_or_plan(banded(tmp_path / "summary.xlsx", rows, [merge]))
    assert outcome.status == status and not found(outcome, ScopeDefect)
    if status == "UNABLE":
        (gap,) = found(outcome, UnreadGap)
        assert {"A3", "B3"} <= {s.locator.cell for s in gap.sources}


def test_distinct_goals_under_one_merged_plan_name_do_not_select_the_first_target(tmp_path):
    rows = [["零件号", "Valve-X"], ["特性名称", "目标CPK"], ["外径", 1.33], [None, 1.67]]
    plan = banded(tmp_path / "plan.xlsx", rows, ["A3:A4"], title="PGQP1")
    summary = [["零件号", "Valve-X"], ["特性名称", "结果CPK", "结果PPK"], ["外径", 1.50, 1.80]]
    outcome = row_targets_or_plan(banded(tmp_path / "summary.xlsx", summary), audit_batch(E12=plan))
    assert outcome.status == "UNABLE"
    (gap,) = found(outcome, UnreadGap)
    assert {"B3", "B4"} <= {s.locator.cell for s in gap.sources if s.locator.sheet == "PGQP1"}


@pytest.mark.parametrize(("remark", "expected"), [(None, "NG"), ("首批全检", "PASS")])
def test_each_summary_uses_the_result_and_reaction_columns_under_its_own_header(tmp_path, remark, expected):
    rows = [
        ["特性名称", "结果CPK", "结果PPK", "备注"],
        ["外径", 1.50, 1.80],
        ["特性名称", "备注", "结果CPK", "结果PPK"],
        ["内径", remark, 1.10, 1.80],
    ]
    result = row_targets_or_plan(banded(tmp_path / "summary.xlsx", rows))
    assert result.status == expected
    if not remark:
        (low,) = found(result, ScopeDefect)
        assert {"B4", "C4"} <= {s.locator.cell for s in low.sources}


def test_ambiguous_heading_does_not_absorb_the_next_summary_or_use_its_columns(tmp_path):
    rows = [
        ["特性名称", "结果CPK", "结果CPK", "结果PPK"],
        ["外径", 1.50, 1.10, 1.80],
        [None, "客户要求能力值", "实测能力值", "备注"],
        ["尺寸编号", "Ppk", "Ppk"],
        ["内径", 1.67, 1.80],
    ]
    result = row_targets_or_plan(banded(tmp_path / "summary.xlsx", rows, ["D3:D4"]))
    assert result.status == "NG" and found(result, UnreadGap)
    (low,) = found(result, ScopeDefect)
    assert ("summary.xlsx", "汇总", "A5") in where(low)


def test_summary_goal_and_result_tiers_join_only_under_their_merged_labels(tmp_path):
    rows = [["特性名称", "目标CPK"], [None, None, "结果CPK", "结果PPK"], ["外径", 1.67, 1.50, 1.80]]
    result = row_targets_or_plan(banded(tmp_path / "summary.xlsx", rows, ["A1:A2", "B1:B2"]))
    (low,) = found(result, ScopeDefect)
    assert {"B3", "C3"} <= {s.locator.cell for s in low.sources}


def test_one_result_cell_cannot_prove_both_indices_under_stacked_headers(tmp_path):
    rows = [["特性名称", "结果CPK"], [None, "结果PPK"], ["外径", 1.80]]
    result = row_targets_or_plan(banded(tmp_path / "summary.xlsx", rows, ["A1:A2"]))
    assert result.status == "UNABLE"


def test_specification_subfield_does_not_replace_the_summary_row_identity(tmp_path):
    rows = [["工程名", "规格", None, "结果CPK", "结果PPK"], [None, "特性", "公差"], ["外径", "直径", "±0.1", 1.10, 1.80]]
    result = row_targets_or_plan(banded(tmp_path / "summary.xlsx", rows, ["A1:A2", "B1:C1", "D1:D2", "E1:E2"]))
    (low,) = found(result, ScopeDefect)
    assert ("summary.xlsx", "汇总", "A3") in where(low)


@pytest.mark.parametrize(("title", "part", "expected"), [("PGQP1", "Valve-X", "NG"), ("参考PGQP1", "Valve-X", "UNABLE"), ("PGQP1", "Valve-Y", "PASS")])
def test_customer_goal_follows_the_original_plan_and_part_across_reordered_tables(tmp_path, title, part, expected):
    rows = [[title], ["零件号", part], ["特性名称", "目标CPK"], ["外径", 1.33], ["目标CPK", "特性名称"], [1.67, "内径"]]
    plan = banded(tmp_path / "PGQP1.xlsx", rows, ["A1:B1"], title="Sheet1")
    summary = [["零件号", "Valve-X"], ["特性名称", "结果CPK", "结果PPK"], ["内径", 1.50, 1.80]]
    result = row_targets_or_plan(banded(tmp_path / "summary.xlsx", summary), audit_batch(E12=plan))
    assert result.status == expected
    if expected != "PASS":
        (point,) = found(result)
        assert ("PGQP1", "Sheet1", "A6") in where(point)


@pytest.mark.parametrize("plan", [False, True])
def test_one_merged_scalar_goal_binds_each_characteristic_under_its_header(tmp_path, plan):
    rows = [["零件号", "Valve-X"], ["特性名称", "目标CPK", "结果CPK", "结果PPK"], ["外径", 1.67, 1.67, 1.8], ["内径", 1.33, 1.5, 1.8]]
    group = None
    if plan:
        pg = banded(tmp_path / "plan.xlsx", [row[:2] for row in rows], ["B3:B4"], title="PGQP1")
        group = audit_batch(E12=pg)
    summary = banded(tmp_path / "summary.xlsx", rows, [] if plan else ["B3:B4"])
    result = row_targets_or_plan(summary, group)
    assert result.status == "NG"
    (low,) = found(result)
    assert ("summary.xlsx", "汇总", "C4") in where(low)
    assert (("plan", "PGQP1", "B3") if plan else ("summary.xlsx", "汇总", "B3")) in where(low)


def test_plan_target_shared_across_different_roles_cannot_trigger_default_limits(tmp_path):
    pg_rows = [["零件号", "Valve-X"], ["特性名称", "目标CPK", "目标PPK"], ["外径", 1.67]]
    pg = banded(tmp_path / "plan.xlsx", pg_rows, ["B3:C3"], title="PGQP1")
    summary = [["零件号", "Valve-X"], ["特性名称", "结果CPK", "结果PPK"], ["外径", 1.50, 1.80]]
    result = row_targets_or_plan(banded(tmp_path / "summary.xlsx", summary), audit_batch(E12=pg))
    assert result.status == "UNABLE"
    (gap,) = found(result, UnreadGap)
    assert ("plan", "PGQP1", "B3") in where(gap)


@pytest.mark.parametrize(("merged", "remark", "status"), [(True, None, "NG"), (True, "首批全检", "PASS"), (False, None, "UNABLE")])
def test_two_row_header_is_one_band_only_when_a_label_spans_it(tmp_path, merged, remark, status):
    # 574: 尺寸编号 heads the name column one row below 客户要求能力值/实测能力值, and the header lists no CPK column.
    rows = [["零件号", "Valve-X"], [None, "客户要求能力值", "实测能力值", "备注"], ["尺寸编号", "Ppk", "Ppk", None], ["113#", ">1.67", 1.978, remark]]
    outcome = row_targets_or_plan(banded(tmp_path / "band.xlsx", rows, ["D2:D3"] if merged else ()))
    assert outcome.status == status, outcome.suggestions
    if status == "NG":
        assert "清单未写CPK结果（汇总表没有CPK栏）" in outcome.suggestions and "“汇总”第4行" in outcome.suggestions
    if status == "PASS":
        assert "1行未写CPK结果" in outcome.suggestions and "全部达标" not in outcome.suggestions


@pytest.mark.parametrize(("actual", "status"), [(1.67, "PASS"), (1.66, "NG")])
def test_written_greater_than_target_states_its_value(tmp_path, actual, status):
    rows = [["零件号", "Valve-X"], ["特性名称", "目标CPK", "结果CPK", "目标PPK", "结果PPK", "备注"], ["阀芯外径", ">1.33", 1.50, "＞1.67", actual, None]]
    outcome = row_targets_or_plan(source(tmp_path / "target.xlsx", {"汇总": rows}))
    assert outcome.status == status, outcome.suggestions
    if status == "NG":
        assert "低于目标1.67" in outcome.suggestions


@pytest.mark.parametrize(("cpk_header", "cpk", "remark", "status"), [("结果CPK", "/", None, "NG"), ("结果CPK", "/", "不适用，按Ppk", "PASS"), ("Cpk值", 1.5, None, "UNABLE")])
def test_unwritten_cpk_result_is_not_on_target(tmp_path, cpk_header, cpk, remark, status):
    rows = [["零件号", "Valve-X"], ["特性名称", cpk_header, "结果PPK", "备注"], ["阀芯外径", cpk, 1.80, remark]]
    outcome = row_targets_or_plan(source(tmp_path / "summary.xlsx", {"汇总": rows}))
    assert outcome.status == status, outcome.suggestions
    if status == "NG":
        assert "清单未写CPK结果（该行CPK结果空白或只写“/”）" in outcome.suggestions


@pytest.mark.parametrize(("mark", "status"), [("text", "PASS"), ("seal", "NG"), ("speck", "UNABLE")])
def test_pdf_remark_is_read_under_its_printed_header_row_by_row(tmp_path, monkeypatch, mark, status):
    import fitz
    from documents.contracts import ConversionArtifact

    # The conversion keeps the name and Ppk columns but folds the 备注 header and its cells away (574).
    rows = [["零件号", "Valve-X"], ["尺寸编号", "实测能力值"], ["113#", 1.978]]
    boxes = {(0, row, column): [left, top, left + 100, top + 20] for row, top in ((1, 80), (2, 100), (3, 120)) for column, left in ((1, 50), (2, 150))}
    original = tmp_path / "summary.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        for x in (50, 150, 250, 300, 400):
            page.draw_line((x, 80), (x, 140))
        for y in (80, 100, 120, 140):
            page.draw_line((50, y), (400, y))
        for (_, row, column), (left, top, _, _) in boxes.items():
            value = str(rows[row - 1][column - 1])
            page.insert_text((left + 4, top + 14), value, fontname="helv" if value.isascii() else "china-s", fontsize=9)
        page.insert_text((335, 114), "备注", fontname="china-s", fontsize=9)
        pixel = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 8, 8), False)
        pixel.clear_with(180)
        if mark == "text":
            page.insert_text((310, 134), "首批全检", fontname="china-s", fontsize=9)
        elif mark == "seal":
            page.insert_image(fitz.Rect(310, 104, 390, 138), pixmap=pixel)  # over the header and the row: no row's remark
        else:
            page.insert_image(fitz.Rect(320, 124, 340, 136), pixmap=pixel)  # inside the row: an unread mark
        pdf.save(original)
    receipt = {"pdf_v2_diagnostics": {"original_pages": [{"page": 1, "success": True}]}}

    def convert(*args, **kwargs):
        table = source(tmp_path / "converted.xlsx", {"Table_1_p1-1": rows})
        return ConversionArtifact(success=True, xlsx_path=str(table), diagnostics=receipt)

    monkeypatch.setattr("audit.tools.read.convert_pdf_to_excel_auto", convert)
    monkeypatch.setattr("audit.checker_lib.uaes.tables.workbook_cell_sources", lambda *_a: ({key: (1, box) for key, box in boxes.items()}, 1.0))
    outcome = row_targets_or_plan(original)
    assert outcome.status == status, outcome.suggestions
    if status != "PASS":
        assert "第1页" in outcome.suggestions and "Table_1" not in outcome.suggestions
    if status == "NG":
        assert "清单未写CPK结果" in outcome.suggestions


@pytest.mark.parametrize(
    ("label_row", "status"),
    [
        (["零件号", None, "Valve-OTHER"], "NG"),  # V040: the value sits past a blank column
        (["零件号", None, "Valve-X"], "PASS"),
        (["零件号", None, "Plant", "Valve-OTHER"], "PASS"),  # a blank field is not filled from the next label's value
        (["零件号", "支架"], "PASS"),  # 776/A40 print the part name under Part number: no part number is written
    ],
)
def test_study_part_number_is_the_written_number_beside_its_label(tmp_path, label_row, status):
    pg = source(tmp_path / "pg.xlsx", {"PGQP1": [["零件号", "Valve-X"], ["特性名称", "过程特性", "特殊特性", "特性类型"], ["阀芯外径", "√", "√", "定量"]]})
    path = source(tmp_path / "study.xlsx", {"目录": [["零件号", "Valve-X"], ["特性名称", "过程", "特性类型"], ["阀芯外径", "√", "定量"]], "研究": [label_row, *report()]})
    outcome = directory_and_record_coverage(path, audit_batch(E12=pg))
    assert outcome.status == status, outcome.suggestions


@pytest.mark.parametrize(("pages", "status"), [(2, "PASS"), (3, "UNABLE")])
def test_directory_rows_of_one_name_pair_one_to_one_with_its_pages(tmp_path, pages, status):
    # 776 毛坯 lists 2#螺栓孔 on four rows with one study page each.
    pg = source(tmp_path / "pg.xlsx", {"PGQP1": [["零件号", "Valve-X"], ["特性名称", "过程特性", "特殊特性", "特性类型"], ["阀芯外径", "√", "√", "定量"]]})
    directory = [["零件号", "Valve-X"], ["特性名称", "过程", "特性类型"], ["阀芯外径", "√", "定量"], ["阀芯外径", "√", "定量"]]
    path = source(tmp_path / "study.xlsx", {"目录": directory, **{f"研究{n}": report() for n in range(pages)}})
    outcome = directory_and_record_coverage(path, audit_batch(E12=pg))
    assert outcome.status == status, outcome.suggestions
    if status == "PASS":
        assert sum(getattr(s.locator, "sheet", "").startswith("研究") for s in outcome.evidence.sources) >= pages


@pytest.mark.parametrize(("cpk", "ppk"), [("#DIV/0!", 1.7), (1.4, "#DIV/0!")])
def test_an_error_value_in_a_capability_cell_is_a_defect_at_that_cell_not_a_number(tmp_path, cpk, ppk):
    path = source(tmp_path / "errors.xlsx", {"能力": report(125, cpk, ppk)})
    failed = minimum_count_and_value(path) if cpk == "#DIV/0!" else explicit_minimum_value(path)
    assert failed.status == "NG"
    (point,) = found(failed)
    assert isinstance(point, TargetDefect) and point.expect.require_number
    assert point.actual == point.source.excerpt == "#DIV/0!"


@pytest.mark.parametrize(("extra", "status"), [([["=A2"]], "UNABLE"), ([["单位换算"]], "NG"), ([["特性名称", "结果CPK", "结果PPK"], ["外径", 1.33, 1.67]], "PASS")])
def test_summary_search_covers_hidden_sheets_by_content(tmp_path, extra, status):
    result = row_targets_or_plan(source(tmp_path / "book.xlsx", {"说明": [["无"]], "附表": extra}, hidden=("附表",)))
    assert result.status == status
    if status == "NG":
        (absent,) = found(result, ScopeDefect)
        assert {site.locator.sheet for site in absent.sources} == {"说明", "附表"}


def test_summary_distinguishes_a_displayed_error_from_a_blank_and_a_proved_shortfall(tmp_path):
    rows = [["特性名称", "结果CPK", "结果PPK"], ["宽度", "#DIV/0!", 1.67], ["孔径", None, 1.7], ["高度", 1.5, 1.20]]
    path = source(tmp_path / "summary.xlsx", {"汇总": rows})
    batch = audit_batch(report=path)
    result = row_targets_or_plan(Original("report", path), batch)
    (unread,) = found(result, UnreadGap)
    assert "#DIV/0!" in unread.reason and any(s.excerpt == "#DIV/0!" for s in unread.sources)
    assert result.status == "NG" and len(found(result, ScopeDefect)) == 2
    checked = ProofChecker.verify_clause_proof(
        result.proof,
        target_version="report",
        allowed_versions={"report"},
        rule_text=next(rule["rule_to_check"] for rule in leaf_rules("UAES", "U06")["rules"] if rule["id"] == "PCE:3"),
        text_reader=proof_text_reader({"report": path}, group=batch),
        field_criteria=row_targets_or_plan.criteria_at(batch.audit_at),
    )
    assert checked.ok, checked.errors


def test_unread_summary_does_not_hide_an_independent_row_defect(tmp_path):
    tables = {"附表": [["特性名称", "结果CPK", "结果CPK", "结果PPK"]], "清单": [["特性名称", "结果CPK", "结果PPK"], ["外径", 1.2, 1.67]]}
    result = row_targets_or_plan(source(tmp_path / "report.xlsx", tables, hidden=("附表",)))
    assert result.status == "NG" and found(result, UnreadGap)
    (low,) = found(result, ScopeDefect)
    assert ("report.xlsx", "清单", "B2") in where(low)


@pytest.mark.parametrize("case", ["unknown_layout", "first_unread", "other_table", "incomplete", "unlocated_chart", "chart_detail", "wide_label", "clipped_text", "unbound_text"])
def test_deep_missing_summary_needs_every_study_and_its_graphics(tmp_path, case):
    from audit.clauses import inspect_original, verify_plan
    from audit.models import ExcelRange
    from audit.presets import preset_clause_text
    from audit.proofs import ImageReading
    from audit.tools.visual import visual_frame
    from openpyxl import load_workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.drawing.spreadsheet_drawing import AbsoluteAnchor, AnchorMarker, TwoCellAnchor

    path = source(tmp_path / "study.xlsx", {"直径": report(), "深度": report()})
    book = load_workbook(path)
    book.active["H7"] = 10
    if case == "wide_label":
        book.active["F3"] = "Ppk"
        book.active.merge_cells("F3:G3")
    chart = BarChart()
    chart.add_data(Reference(book.active, min_col=2, min_row=5, max_row=7))
    book.active.add_chart(chart, AbsoluteAnchor() if case == "unlocated_chart" else TwoCellAnchor(_from=AnchorMarker(), to=AnchorMarker(col=3, row=4)))
    book.save(path)
    book.close()
    doc = Original("report", path)
    batch = GroupContextInput(by_audit_id={"report": AuditInput(audit_id="report", file_url=str(path))})
    baseline = row_targets_or_plan(doc, batch).proof
    assert baseline.status == "UNABLE"
    views = []
    for title, end in [("直径", "G7" if case == "wide_label" else "C7"), ("深度", "B7")]:
        frames = (visual_frame(ExcelRange(sheet=title, start="A1", end=end), version="report"),)
        rows = [{"bbox": [200, 350, 600, 400], "characteristic": "孔深", "heading": "Ppk"}] if case == "other_table" and title == "深度" else []
        unread = [{"kind": "graphic", "fragment": "标题"}] if case == "first_unread" and title == "直径" else []
        if title == "深度":
            if case == "unknown_layout":
                unread = [{"kind": "graphic", "fragment": "阀芯外径"}]
            elif case in {"clipped_text", "unbound_text"}:
                unread = [{"kind": "clipped_cell", "fragment": "阀芯外径" if case == "clipped_text" else "阀芯内径"}]
        views.append(ImageReading(operation="StudySheetLayout", frames=frames, facts={"statistics": "one_characteristic", "characteristic_rows": rows, "unread": unread}))
    rule = preset_clause_text("UAES", "PCE:3")
    observations = tuple(views[:1] if case == "incomplete" else views)
    proof = inspect_original(row_targets_or_plan.obligations, doc, batch, rule, baseline, observations)
    if case == "unlocated_chart":
        assert proof is None
        return
    assert {s.locator.sheet for point in baseline.proof_points() for s in point.sources} == {"直径", "深度"}
    assert proof is not None and verify_plan(row_targets_or_plan.obligations, doc, batch, rule, proof) is not None
    if case in {"chart_detail", "clipped_text", "wide_label"}:
        assert proof.status == "NG"
        sites = proof.proof_points()[0].sources
        assert {s.locator for s in sites if s.kind == "visual"} == {view.frames[0].locator for view in views}
        assert {(s.locator.sheet, s.locator.end) for s in sites if s.kind == "structure"} == {("直径", "H7"), ("深度", "B7")}
    else:
        # A confirmed region survives another sheet's unread portion. A partial set can never prove absence.
        assert proof.status == "UNABLE" and proof.image_readings == observations
        (gap,) = proof.proof_points()
        remaining = "直径" if case == "first_unread" else "深度"
        assert remaining in gap.reason and {s.locator.sheet for s in gap.sources} == {remaining}
        assert {s.locator.sheet for s in proof.scope.searched_sources} == {"直径", "深度"}


@pytest.mark.parametrize("surface", ["plot", "data_table", "unread", "possible_list"])
def test_only_a_native_plot_with_its_labels_can_exclude_an_additional_table(tmp_path, surface):
    from openpyxl import load_workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.chart.data_source import NumData, NumVal
    from openpyxl.chart.plotarea import DataTable
    from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, TwoCellAnchor

    rows = report()
    rows[2][0] = "试验对象"
    path = source(tmp_path / "study.xlsx", {"直径": rows})
    book = load_workbook(path)
    sheet = book.active
    sheet["H7"] = 10
    chart = BarChart()
    chart.add_data(Reference(sheet, min_row=7, max_row=7, min_col=8))
    if surface != "unread":
        chart.series[0].val.numRef.numCache = NumData(ptCount=1, pt=[NumVal(idx=0, v=10)])
    if surface == "data_table":
        chart.plot_area.dTable = DataTable()
    if surface == "possible_list":
        chart.title = "特性汇总"
    sheet.add_chart(chart, TwoCellAnchor(_from=AnchorMarker(col=4, row=2), to=AnchorMarker(col=7, row=6)))
    book.save(path)
    book.close()

    summary = row_targets_or_plan(path)
    directory = directory_marked_records(path)
    assert len(found(directory, SupplyDefect)) == 1
    if surface == "plot":
        assert [p.point_id for p in found(summary)] == ["summary-missing"]
        assert [p.point_id for p in found(directory, ScopeDefect)] == ["directory-page"]
    else:
        assert summary.status == "UNABLE" and found(summary, UnreadGap)
        assert found(directory, UnreadGap) and not found(directory, ScopeDefect)


def test_a_list_missing_from_the_report_and_a_study_missing_for_a_drawing_feature_are_scope_defects(tmp_path):
    listless = row_targets_or_plan(source(tmp_path / "none.xlsx", {"说明": [["无"]]}))
    (absent,) = found(listless)
    assert listless.status == "NG" and (absent.point_id, absent.rule_quote) == ("summary-missing", "文件必须包含能力值汇总清单")
    study = source(tmp_path / "study.xlsx", {"目录": [["零件号", "AB-9"], ["特性名称"], ["阀芯外径"], ["孔深"]], "研究": report()})
    drawing = source(
        tmp_path / "drawing.xlsx",
        {"图纸全部特殊特性": [["零件号", "AB-9"], ["特性名称", "特性类型", "名义值(mm)", "上公差(mm)", "下公差(mm)"], ["阀芯外径", "定量", 11, 0.1, -0.1], ["孔深", "定量", 5, 0.1, -0.1]]},
    )
    result = complete_key_agreement(study, audit_batch(图纸=drawing))
    (missing,) = found(result)
    assert result.status == "NG" and missing.point_id == "孔深/study" and "没有对应研究页：A4“孔深”" in result.suggestions
    assert where(missing) == {("drawing", "图纸全部特殊特性", "A4"), ("study.xlsx", "目录", None), ("study.xlsx", "研究", None)}


def test_a_report_without_a_directory_page_is_a_scope_defect_of_the_directory_clauses(tmp_path):
    plan = source(tmp_path / "plan.xlsx", {"PGQP1": [["零件号", "Valve-X"], ["特性名称", "过程特性", "特殊特性", "特性类型"], ["阀芯外径", "√", "√", "定量"]]})
    for entry in (directory_marked_records, directory_and_record_coverage):
        report_path = source(tmp_path / "report.xlsx", {"研究": report()})
        missing_both = entry(report_path)
        assert [p.point_id for p in found(missing_both, ScopeDefect)] == ["directory-page"]
        assert len(found(missing_both, SupplyDefect)) == 1
        result = entry(report_path, audit_batch(E12=plan))
        (point,) = found(result)
        assert result.status == "NG" and (point.point_id, point.rule_quote) == ("directory-page", "过程能力分析报告必须包含目录页")


@pytest.mark.parametrize("entry", [directory_marked_records, directory_and_record_coverage])
def test_unread_pdf_directory_is_not_a_missing_page_or_an_excuse_to_ignore_missing_pgqp1(tmp_path, entry):
    original = tmp_path / "study.pdf"
    with fitz.open() as pdf:
        pdf.new_page().insert_text((30, 60), "Process capability report")
        pdf.save(original)
    plan = source(tmp_path / "plan.xlsx", {"PGQP1": [["零件号", "Valve-X"]]})
    unread = entry(original, audit_batch(E12=plan))
    assert unread.status == "UNABLE"
    assert not found(unread, ScopeDefect)
    missing = entry(original)
    assert missing.status == "NG"
    assert [need.part_number for need in found(missing, SupplyDefect)] == [None]
    assert found(missing, UnreadGap)


@pytest.mark.parametrize(("fault", "expected"), [(None, "NG"), ("missing", "UNABLE"), ("extra", "UNABLE"), ("image", "UNABLE"), ("heading-image", "NG"), ("contradictory-total", "NG")])
def test_sample_shortfall_needs_a_complete_native_pdf_grid(tmp_path, monkeypatch, fault, expected):
    from documents.contracts import ConversionArtifact

    stats = report()[3:] if fault == "contradictory-total" else []
    table = source(tmp_path / "converted.xlsx", {"能力认证报告": [["team", "No.1", "No.2"], ["sample1", "1", None], *stats]})
    boxes = {(0, r, c): (1, [x, y, x + 160, y + 120]) for r, y in ((1, 60), (2, 180)) for c, x in ((1, 30), (2, 190), (3, 350))}
    if fault == "heading-image":
        from openpyxl import load_workbook

        book = load_workbook(table)
        book.active.insert_rows(2)
        for col in "ABC":
            book.active.merge_cells(f"{col}1:{col}2")
        book.save(table)
        book.close()
        for index in range(1, 4):
            boxes[0, 3, index] = boxes.pop((0, 2, index))
    if fault == "missing":
        del boxes[0, 2, 3]
    original = tmp_path / "samples.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        for x, t in ((30, "team"), (190, "No.1"), (350, "No.2")):
            page.insert_text((x + 4, 120), t)
        page.insert_text((40, 200), "sample1")
        page.insert_text((210, 200), "1")
        for r, row in enumerate(stats, 3):
            for col, value in enumerate(row, 1):
                x, y = 30 + 160 * (col - 1), 300 + 40 * (r - 3)
                boxes[0, r, col] = (1, [x, y, x + 160, y + 40])
                page.insert_text((x + 4, y + 20), str(value), fontsize=8)
        if fault == "extra":
            for y in range(190, 290, 10):
                page.insert_text((355, y), "1 " * 15, fontsize=6)
        if fault in {"image", "heading-image"}:
            pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 8, 8), False)
            pix.clear_with(120)
            y = 200 if fault == "image" else 90
            page.insert_image(fitz.Rect(360, y, 410, y + 50), pixmap=pix)
        pdf.save(original)
    receipt = {"pdf_v2_diagnostics": {"original_pages": [{"page": 1, "success": True}]}}
    monkeypatch.setattr("audit.tools.read.convert_pdf_to_excel_auto", lambda *_a, **_k: ConversionArtifact(success=True, xlsx_path=str(table), diagnostics=receipt))
    monkeypatch.setattr("audit.checker_lib.uaes.tables.workbook_cell_sources", lambda *_a: (boxes, 1.0))
    result = minimum_count_and_value(original)
    assert result.status == expected
    if expected == "NG":
        (defect,) = found(result, ScopeDefect)
        assert defect.sources[0].locator.page == 1


@pytest.mark.parametrize("change", ["additional", "other_row", "target"])
def test_summary_proof_covers_every_characteristic_and_its_own_alternative(tmp_path, change):
    rows = [["零件号", "Valve-X"], ["特性名称", "结果CPK", "结果PPK", "备注", "目标CPK"], ["阀芯外径", 1.5, 1.67, None, 1.33], ["阀座", 1.2, 1.7, "复检", 1.33]]
    path = source(tmp_path / "report.xlsx", {"汇总": rows})
    batch = audit_batch(report=path)

    def verify(proof):
        return ProofChecker.verify_clause_proof(
            proof,
            target_version="report",
            allowed_versions={"report"},
            rule_text=next(rule["rule_to_check"] for rule in leaf_rules("UAES", "U06")["rules"] if rule["id"] == "PCE:3"),
            text_reader=proof_text_reader({"report": path}, group=batch),
            field_criteria=row_targets_or_plan.criteria_at(batch.audit_at),
        )

    original = row_targets_or_plan(Original("report", path), batch).proof
    assert original.status == "PASS" and verify(original).ok
    if change == "additional":
        rows.append(["阀套", 1.2, 1.7, None, 1.33])
    elif change == "other_row":
        rows[2][3], rows[3][3] = "复检", None
    else:
        rows[2][4] = 1.67
    source(path, {"汇总": rows})
    current = row_targets_or_plan(Original("report", path), batch).proof
    assert current.status == "NG" and verify(current).ok
    assert not verify(original).ok


@pytest.mark.parametrize(
    ("picture", "cpk", "ppk", "remark", "status"),
    [
        (None, 0.7, 1.78, None, "NG"),
        ("E2", 0.7, 1.78, None, "UNABLE"),
        ("E2", 0.7, 1.78, "返工复检", "PASS"),
        ("E2", 1.5, 1.78, None, "PASS"),
        ("B2", None, 1.78, None, "UNABLE"),
        ("C2", 1.5, None, None, "UNABLE"),
        ("G2", 1.5, 1.78, None, "UNABLE"),
        ("G2", 1.5, 1.78, "返工复检", "PASS"),
        ("A3", 1.5, 1.78, None, "UNABLE"),
    ],
)
def test_summary_picture_cannot_prove_a_blank_or_cancel_a_satisfied_alternative(tmp_path, picture, cpk, ppk, remark, status):
    from io import BytesIO

    from openpyxl.drawing.image import Image

    path = tmp_path / "report.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "汇总"
    sheet.append(["特性名称", "结果CPK", "结果PPK", "反应计划", None, "备注", "目标CPK"])
    sheet.append(["外径", cpk, ppk, None, None, remark])
    sheet.merge_cells("D2:E2")
    if picture:
        pixels = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 8, 8), False)
        pixels.clear_with(80)
        sheet.add_image(Image(BytesIO(pixels.tobytes())), picture)
    book.save(path)
    book.close()
    result = row_targets_or_plan(path)
    assert result.status == status, result.suggestions
    if status == "UNABLE":
        (gap,) = found(result, UnreadGap)
        assert (path.name, "汇总", "D2" if picture == "E2" else picture) in where(gap)
    if remark:
        assert {s.locator.cell for s in result.proof.outcomes[0].witnesses} == {"A2", "F2"}
        assert "全部达标" not in result.suggestions


@pytest.mark.parametrize(("textbox", "expected"), [("B5", "UNABLE"), ("A6", "UNABLE"), ("C5", "NG"), ("C6", "NG")])
def test_missing_directory_entry_needs_a_readable_name_column_in_each_volume(tmp_path, textbox, expected):
    from xlsxwriter import Workbook as DrawingWorkbook

    directory = [["零件号", "AB-5"], ["报告组号", "SET-A"], ["特性名称", "过程", "特性类型"]]
    target = source(tmp_path / "main.xlsx", {"目录": [*directory, ["外径", None, "定性"]]})
    other = tmp_path / "other.xlsx"
    with DrawingWorkbook(other) as book:
        sheet = book.add_worksheet("目录")
        for row, values in enumerate([*directory, ["孔深", None, "定性"]]):
            sheet.write_row(row, 0, values)
        sheet.merge_range("A5:B5", "", book.add_format({"align": "center"}))
        sheet.write("C5", "定性")
        sheet.insert_textbox(textbox, "色泽", {"width": 42, "height": 16})
    pg = source(tmp_path / "pg.xlsx", {"PGQP1": [["零件号", "AB-5"], ["特性名称", "过程特性", "特殊特性", "特性类型"], ["色泽", "√", "√", "定性"]]})
    for entry in (directory_marked_records, directory_and_record_coverage):
        result = entry(target, audit_batch(E12=pg, 过程能力研究=other))
        assert result.status == expected, result.suggestions


@pytest.mark.parametrize(("part", "expected"), [("Valve-X", "UNABLE"), ("Valve-Y", "PASS")])
def test_only_a_matching_pgqp1_graphic_blocks_report_target_fallback(tmp_path, part, expected):
    from xlsxwriter import Workbook as DrawingWorkbook

    target = source(tmp_path / "report.xlsx", {"汇总": [["零件号", "Valve-X"], ["特性名称", "目标CPK", "结果CPK", "结果PPK"], ["外径", 1.33, 1.5, 1.78]]})
    plan = tmp_path / "plan.xlsx"
    with DrawingWorkbook(plan) as book:
        sheet = book.add_worksheet("PGQP1")
        sheet.write_row("A1", ["零件号", part])
        sheet.write_row("A2", ["特性名称", "目标CPK"])
        sheet.write("A3", "外径")
        sheet.merge_range("B3:C3", "", book.add_format({"align": "center"}))
        sheet.insert_textbox("C3", "1.67", {"width": 42, "height": 16})
    result = row_targets_or_plan(target, audit_batch(E12=plan))
    assert result.status == expected, result.suggestions
    if expected == "UNABLE":
        (gap,) = found(result, UnreadGap)
        assert (plan.stem, "PGQP1", "B3") in where(gap)


@pytest.mark.parametrize("with_consensus", [False, True])
def test_drawing_coverage_fails_on_foreign_part_drawing_without_cross_part_feature_diff(tmp_path, with_consensus):
    from pathlib import Path

    from audit.proofs import ConflictDefect

    path = source(tmp_path / "report.xlsx", {"目录": [["零件号", "AB-9"], ["特性名称"], ["阀芯外径"]], "研究": report()})
    drawing = source(
        tmp_path / "drawing.xlsx",
        {"图纸全部特殊特性": [["零件号", "XY-9"], ["特性名称", "特性类型", "尺寸规格(mm)"], ["孔深", "定量", "5±0.1"]]},
    )
    peers = {"图纸": drawing}
    if with_consensus:
        peers["控制计划"] = source(tmp_path / "cp.xlsx", {"控制计划": [["零件号", "AB-9"]]})
    batch = audit_batch(**peers)
    result = complete_key_agreement(path, batch)
    assert result.status == "NG", result.suggestions
    rule = next(row["rule_to_check"] for row in leaf_rules("UAES", "U06")["rules"] if row["id"] == "PCE:6")
    files = {path.name: path, **{fid: Path(item.file_url) for fid, item in batch.by_audit_id.items()}}
    checked = ProofChecker.check_evidence(
        result.proof,
        target_version=path.name,
        allowed_versions=set(files),
        rule_text=rule,
        text_reader=proof_text_reader(files),
    )
    assert checked.ok, checked.errors
    assert "孔深" not in result.suggestions
    if with_consensus:
        (point,) = found(result, SupplyDefect)
        assert (point.mode, point.part_number, point.found_part_number) == ("wrong_part", "AB-9", "XY-9")
    else:
        (point,) = found(result, ConflictDefect)
        assert (point.left_value, point.right_value) == ("AB-9", "XY-9")
