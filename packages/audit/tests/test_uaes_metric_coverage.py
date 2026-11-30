"""Exercise the declared production clauses on renamed, versioned evidence."""

import json

import pytest
from audit.checkers.uaes.U06.checker import (
    complete_key_agreement,
    directory_and_record_coverage,
    directory_marked_records,
    explicit_minimum_value,
    minimum_count_and_value,
    row_targets_or_plan,
)
from audit.contracts import AuditInput, GroupContextInput
from openpyxl import Workbook
from openpyxl.styles import PatternFill


def source(path, sections):
    book = Workbook()
    book.remove(book.active)
    for name, rows in sections.items():
        tab = book.create_sheet(name)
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
    if ppk is None:
        assert "没有给出Ppk" in outcomes[1].suggestions


@pytest.mark.parametrize(("actual", "remark", "status"), [(1.67, None, "PASS"), (1.2, "上线前复检", "PASS"), (1.2, None, "NG")])
def test_row_targets_do_not_require_plan_for_passing_row(tmp_path, actual, remark, status):
    rows = [["Part Number", "Valve-X"], ["特性名称", "结果CPK", "结果PPK", "备注"], ["阀芯外径", 1.33, actual, remark]]
    path = source(tmp_path / "renamed.xlsx", {"索引": rows})
    result = row_targets_or_plan(path)
    assert result.status == status
    assert any(json.loads(s.locator).get("cell") == "C3" for s in result.evidence.sources)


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
    assert any(json.loads(s.locator).get("file_version_id") == plan.stem for s in of_mark.evidence.sources)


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
    assert any(json.loads(s.locator).get("file_version_id") == drawing.stem for s in result.evidence.sources)


def test_unread_submitted_plan_or_drawing_is_not_a_missing_one(tmp_path):
    path = source(tmp_path / "renamed.xlsx", {"能力认证报告": report()})
    absent = directory_marked_records(path)
    assert absent.status == "NG"
    assert absent.supply is not None and absent.supply.kind == "missing"
    known_plan = directory_marked_records(path, GroupContextInput(unavailable_files={"submitted-but-unread": "E12"}))
    assert known_plan.status == "ERR" and known_plan.supply is None
    unknown_source = complete_key_agreement(path, GroupContextInput(unavailable_files={"submitted-but-unread": "unknown"}))
    assert unknown_source.status == "UNABLE" and unknown_source.supply is None


def test_native_study_cites_measured_index_not_only_the_directory(tmp_path):
    location = source(
        tmp_path / "renamed.xlsx",
        {"目录": [["零件号", "Valve-X"], ["特性名称", "过程", "特性类型"], ["阀芯外径", "√", "定量"]], "独立页": report()},
    )
    plan = source(tmp_path / "plan.xlsx", {"PGQP1": [["零件号", "Valve-X"], ["特性名称", "过程特性", "特殊特性", "特性类型"], ["阀芯外径", "√", "√", "定量"]]})
    result = directory_and_record_coverage(location, audit_batch(E12=plan))
    assert result.status == "PASS"
    assert any(json.loads(s.locator).get("sheet") == "独立页" and s.excerpt == "1.67" for s in result.evidence.sources)


def test_drawing_full_roles_can_be_printed_on_a_renamed_sheet(tmp_path):
    path = source(tmp_path / "sample.xlsx", {"目录": [["零件号", "AB-9"], ["特性名称"], ["阀芯外径"]], "不同页签名": report()})
    drawing = source(
        tmp_path / "source.xlsx",
        {"改名页": [["图纸全部特殊特性"], ["零件号", "AB-9"], ["特性名称", "类型", "尺寸规格(mm)"], ["阀芯外径", "定量", "11+0.1/-0.1"]]},
    )
    result = complete_key_agreement(path, audit_batch(图纸=drawing))
    assert result.status == "PASS"
    cited = [(json.loads(s.locator), s.excerpt) for s in result.evidence.sources]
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
        cited = {(json.loads(item.locator).get("file_version_id"), json.loads(item.locator).get("cell"), item.excerpt) for item in result.evidence.sources}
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
    cited = {(json.loads(item.locator).get("file_version_id"), json.loads(item.locator).get("cell")) for item in result.evidence.sources}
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
    failures, pending = result.suggestions.split("待复核：")
    assert "阀芯外径" in failures and "名义值不一致" in failures and "阀芯长度" not in failures
    assert "阀芯长度" in pending and "下公差尚未核实" in pending and "阀芯外径" not in pending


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
        assert "待复核：" not in result.suggestions
    else:
        assert "待复核：" in result.suggestions
        row = 3 if reverse else 4
        address = f"A{row}" if peer_name == "#VALUE!" else f"B{row}"
        assert address in result.suggestions
        cited = {(json.loads(item.locator).get("file_version_id"), json.loads(item.locator).get("cell"), item.excerpt) for item in result.evidence.sources}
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
        assert any(json.loads(item.locator).get("sheet") == "研究二" and item.excerpt == "#VALUE!" for item in result.evidence.sources)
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
    sources = {(json.loads(src.locator).get("sheet"), src.excerpt) for src in outcome.evidence.sources}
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


def test_fill_can_mark_an_empty_cell_and_wrong_part_cannot_supply_a_study(tmp_path):
    pg = source(tmp_path / "pg.xlsx", {"PGQP1": [["零件号", "Valve-X"], ["特性名称", "过程特性", "特殊特性", "特性类型"], ["阀芯长度", "√", None, "定量"], ["阀芯外径", "√", "√", "定量"]]})
    research = report() + [["零件号", "Valve-OTHER"]]
    path = source(tmp_path / "missing.xlsx", {"目录": [["零件号", "Valve-X"], ["特性名称", "过程", "特性类型"], ["阀芯外径", "√", "定量"]], "研究": research})
    assert directory_marked_records(path, audit_batch(E12=pg)).status == "NG"
    pg = source(tmp_path / "only.xlsx", {"PGQP1": [["零件号", "Valve-X"], ["特性名称", "过程特性", "特殊特性", "特性类型"], ["阀芯外径", "√", "√", "定量"]]})
    assert directory_and_record_coverage(path, audit_batch(E12=pg)).status == "NG"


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


@pytest.mark.parametrize("clause_entry", [directory_marked_records, directory_and_record_coverage])
@pytest.mark.parametrize(("complete", "entry", "expected"), [(True, "阀芯外径", "PASS"), (False, "阀芯外径", "UNABLE"), (False, "阀芯长度", "NG")])
def test_partial_related_pgqp1_cannot_close_coverage_or_erase_a_witness(tmp_path, monkeypatch, clause_entry, complete, entry, expected):
    import fitz
    from documents.contracts import ConversionArtifact

    target = source(tmp_path / "study.xlsx", {"目录": [["零件号", "Valve-X"], ["特性名称", "过程", "特性类型"], ["阀芯外径", "√", "定量"]], "研究记录": report()})
    table = source(
        tmp_path / "prepared.xlsx",
        {"PGQP1": [["零件号", "Valve-X"], ["特性名称", "过程特性", "特殊特性", "特性类型"], [entry, "√", "√", "定量"]]},
    )
    original = tmp_path / "plan.pdf"
    with fitz.open() as pdf:
        for caption in ("PGQP1", "PGQP1 continued"):
            pdf.new_page().insert_text((25, 50), caption)
        pdf.save(original)
    diagnostics = {"pdf_v2_diagnostics": {"original_pages": [{"page": 1, "success": True}, {"page": 2, "success": complete}]}}
    monkeypatch.setattr("audit.tools.read.convert_pdf_to_excel_auto", lambda *_a, **_k: ConversionArtifact(success=True, xlsx_path=str(table), diagnostics=diagnostics))
    monkeypatch.setattr("audit.checker_lib.uaes.tables.workbook_cell_sources", lambda *_a: ({(0, r, c): (1, [10, 10, 30, 30]) for r in range(1, 6) for c in range(1, 6)}, 1.0))
    outcome = clause_entry(target, audit_batch(E12=original))
    assert outcome.status == expected, outcome.suggestions
    assert outcome.supply is None
    if not complete:
        assert any("第2页未能定位表格" in item.message for item in outcome.evidence.diagnostics)
    if expected == "NG":
        assert "阀芯长度" in outcome.suggestions and "整份未交" not in outcome.suggestions


def test_missing_pgqp1_uses_the_documented_directory_part_for_both_clauses(tmp_path):
    target = source(tmp_path / "study.xlsx", {"目录": [["零件号", "Valve-X"], ["特性名称"], ["阀芯外径"]], "研究": report()})
    for entry in (directory_marked_records, directory_and_record_coverage):
        outcome = entry(target)
        assert outcome.status == "NG" and outcome.supply.part_number == "Valve-X"


@pytest.mark.parametrize(("complete", "reaction", "expected"), [(True, None, "PASS"), (False, None, "UNABLE"), (False, "隔离复验", "PASS")])
def test_unread_customer_targets_are_not_absent_targets(tmp_path, monkeypatch, complete, reaction, expected):
    import fitz
    from documents.contracts import ConversionArtifact

    target = source(tmp_path / "summary.xlsx", {"汇总": [["零件号", "Valve-X"], ["特性名称", "结果CPK", "结果PPK", "备注"], ["阀芯外径", 1.50, 1.80, reaction]]})
    rows = [["零件号", "Valve-X"], ["特性名称", "目标CPK", "结果CPK", "目标PPK", "结果PPK"]]
    stricter = source(tmp_path / "full.xlsx", {"PGQP1": [*rows, ["阀芯外径", 1.9, 1.5, 2.0, 1.8]]})
    assert row_targets_or_plan(target, audit_batch(E12=stricter)).status == ("PASS" if reaction else "NG")
    visible = source(tmp_path / "visible.xlsx", {"PGQP1": [*rows, ["另一特性", 1.33, 1.5, 1.67, 1.8]]})
    original = tmp_path / "source.pdf"
    with fitz.open() as pdf:
        for caption in ("PGQP1", "PGQP1 continued"):
            pdf.new_page().insert_text((25, 50), caption)
        pdf.save(original)
    receipt = {"pdf_v2_diagnostics": {"original_pages": [{"page": 1, "success": True}, {"page": 2, "success": complete}]}}
    monkeypatch.setattr("audit.tools.read.convert_pdf_to_excel_auto", lambda *_a, **_k: ConversionArtifact(success=True, xlsx_path=str(visible), diagnostics=receipt))
    monkeypatch.setattr("audit.checker_lib.uaes.tables.workbook_cell_sources", lambda *_a: ({(0, r, c): (1, [10, 10, 30, 30]) for r in range(1, 6) for c in range(1, 6)}, 1.0))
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
    if target is not None:
        assert any(json.loads(item.locator).get("sheet") == ("PGQP1" if plan else "汇总") and json.loads(item.locator).get("cell") == "B3" for item in outcome.evidence.sources)
