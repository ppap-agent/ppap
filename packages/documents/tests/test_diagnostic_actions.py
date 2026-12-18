"""Client-visible diagnostics preserve scope and authority, not the shape of internal checker text."""

from documents.diagnostic_actions import project_diagnostic_actions, resolve_diagnostic_dependencies


def evidence(version, row, excerpt):
    return {"file_version_id": version, "locator": {"kind": "xlsx_cell", "sheet": "尺寸", "cell": row}, "excerpt": excerpt}


def check(point, sources, status="NG"):
    return {"rule_item": {"id": "A"}, "finding": {"status": status, "locator": {"semantic": {"diagnostic_schema_version": "1", "diagnostic_points": [point]}}}, "evidence": sources}


def test_conflict_requires_two_visible_operands_but_does_not_choose_an_edit_side():
    a, b = evidence("a", "B2", "24"), evidence("b", "G7", "25")
    point = {"point_id": "size", "kind": "mismatch", "field": "尺寸", "expected": "24", "actual": "25", "expected_role": "图纸标注", "actual_role": "报告记录", "sources": [a, b]}
    row = check(point, [a, b])

    def project(visible):
        return project_diagnostic_actions(row, visible_file_ids=visible, target_file_version_id="b")

    assert project(["b"]) == []
    (action,) = project(["a", "b"])
    assert action["action_kind"] == "verify" and action["sources"] == [a, b]
    assert all(term in action["instruction"] for term in ("24", "25", "图纸标注", "报告记录", "尚不能确定应改哪一处"))
    # Matching a cell alone does not authorize revealing a different excerpt from the point.
    point["sources"] = [dict(a, excerpt="private"), b]
    assert project(["a", "b"]) == []


def test_blocked_needs_matching_origin_as_well_as_both_ids():
    a, b = evidence("a", "A2", ""), evidence("b", "A2", "")
    owner = check({"point_id": "part", "kind": "missing_required_field", "field": "件号", "sources": [a]}, [a])
    child = check({"point_id": "select", "kind": "blocked_by", "dependency_clause_id": "A", "dependency_point_id": "part", "sources": [b]}, [b], "UNABLE")
    for c, target in [(owner, "a"), (child, "b")]:
        c["diagnostic_actions"] = project_diagnostic_actions(c, visible_file_ids={"a", "b"}, target_file_version_id=target)
    resolve_diagnostic_dependencies([owner, child])
    (row,) = child["diagnostic_actions"]
    assert row["action_kind"] == "blocked" and not row["dependency_resolved"] and "dependency_clause_id" not in row


def test_range_states_actual_and_required_bound_without_proposing_it_as_a_replacement():
    a = evidence("a", "B2", "0")
    point = {"point_id": "quantity", "kind": "out_of_range", "field": "量值", "value": "0", "lower": "0", "lower_inclusive": False, "unit": "mm", "sources": [a]}
    (action,) = project_diagnostic_actions(check(point, [a]), visible_file_ids={"a"}, target_file_version_id="a")
    assert action["action_kind"] == "verify" and "记录为 0 mm" in action["instruction"] and "> 0 mm" in action["instruction"]


def test_unknown_and_malformed_v1_do_not_break_history_or_assign_an_edit():
    source = evidence("a", "C7", "")
    for point in [
        {"kind": "unknown"},
        None,
        {"point_id": "x", "kind": "blocked_by", "sources": [source], "dependency_clause_id": "B", "dependency_point_id": []},
        {"point_id": "bad", "kind": "mismatch", "sources": [source, source]},
    ]:
        assert project_diagnostic_actions(check(point, [source]), visible_file_ids={"a"}, target_file_version_id="a") == []


def test_gap_assigns_reader_or_rule_owner_not_supplier():
    source = evidence("a", "C7", "备注")
    for point, action_kind in [
        ({"kind": "unread", "scope": "图中手写补充", "reason": "未取得原图"}, "reread"),
        ({"kind": "rule_underspecified", "rule_quote": "相近", "question": "按哪一项公差判断？"}, "clarify"),
    ]:
        (row,) = project_diagnostic_actions(check({"point_id": "x", "sources": [source], **point}, [source], "UNABLE"), visible_file_ids={"a"}, target_file_version_id="a")
        assert row["action_kind"] == action_kind


def test_cross_file_blocker_in_pdf_uses_only_the_rounds_authorized_matching_link():
    from documents.diagnostic_actions import report_checks

    span = evidence("plan", "A2", "")
    point = {"point_id": "select", "kind": "blocked_by", "dependency_clause_id": "MSA:1", "dependency_point_id": "part", "sources": [span]}
    child = check(point, [span], "UNABLE")
    child["finding"]["locator"]["file_version_id"] = "report"
    owner = check({"point_id": "part", "kind": "missing_required_field", "field": "件号", "sources": [span]}, [span])
    owner["rule_item"]["id"] = "MSA:1"
    owner["finding"]["locator"]["file_version_id"] = "plan"
    for c in [owner, child]:
        c["diagnostic_actions"] = project_diagnostic_actions(c, visible_file_ids={"plan", "report"}, target_file_version_id=c["finding"]["locator"]["file_version_id"])
    resolve_diagnostic_dependencies([child, owner])
    (edge,) = child["diagnostic_actions"]
    assert edge["dependency_file_version_id"] == "plan"
    pdf_audit = {"checks": [child], "file_version_id": "report"}
    assert report_checks(pdf_audit, {"plan", "report"})[0]["diagnostic_actions"] == [edge]
    # The PDF must not expose an out-of-scope original or a precomputed edge on another comparison.
    assert report_checks(pdf_audit, {"report"})[0]["diagnostic_actions"] == []
    edge["dependency_point_id"] = "unrelated"
    (projected,) = report_checks(pdf_audit, {"plan", "report"})[0]["diagnostic_actions"]
    assert projected["dependency_resolved"] is False and "dependency_file_version_id" not in projected


def test_proved_compound_constraint_explains_observation_without_edit_or_hidden_evidence():
    a, b = evidence("a", "B2", "草稿"), evidence("b", "G7", "草稿")
    point = {"point_id": "approval", "kind": "condition_failed", "requirement": "两份文件至少有一份已批准", "observation": "两份均仍为草稿", "sources": [a, b]}
    assert project_diagnostic_actions(check(point, [a, b]), visible_file_ids=["a"], target_file_version_id="a") == []
    (action,) = project_diagnostic_actions(check(point, [a, b]), visible_file_ids=["a", "b"], target_file_version_id="a")
    assert action["action_kind"] == "verify" and action["sources"] == [a, b]
    assert "至少有一份" in action["instruction"] and "均仍为草稿" in action["instruction"]
    assert project_diagnostic_actions(check(point, [a, b], "UNABLE"), visible_file_ids=["a", "b"], target_file_version_id="a") == []


def test_a_batch_point_is_one_obligation_whichever_clause_states_it():
    a, b = evidence("a", "B2", "X-1"), evidence("b", "G6", "X-2")

    def keyed(point_id, clause, **scope):
        point = {"point_id": point_id, "kind": "condition_failed", "requirement": "写成一致", "observation": "不一致", "sources": [a, b], **scope}
        row = check(point, [a, b])
        row["rule_item"]["id"] = clause
        actions = project_diagnostic_actions(row, visible_file_ids=["a", "b"], target_file_version_id="a")
        return [action["obligation_key"] for action in actions]

    for scope in ("batch", "file"):
        assert keyed("part", "CP:7", merge_scope=scope) == keyed("part", "CP:8", merge_scope=scope) != []
    assert keyed("part", "CP:7", merge_scope="clause") != keyed("part", "CP:8", merge_scope="clause")
    assert keyed("part", "CP:7") != keyed("part", "CP:8")
    # Historical Schema v1 persisted findings without merge_scope keep their batch: obligation key,
    # while explicit merge_scope="clause" overrides any legacy id prefix.
    assert keyed("batch:part", "CP:7") == keyed("batch:part", "CP:8") != []
    assert keyed("batch:part", "CP:7", merge_scope="clause") != keyed("batch:part", "CP:8", merge_scope="clause")
    assert keyed("part", "CP:7", merge_scope="everywhere") == []

    # In Schema v2 proof_points, string prefixes on point_id mean nothing; only explicit merge_scope merges obligations.
    v2_src = src("a", "B2", "X-1")
    v2_point = {
        "kind": "scope_defect",
        "point_id": "batch:part",
        "requirement": "写成一致",
        "observation": "不一致",
        "rule_quote": "q",
        "scope": {"total": 1, "checked": 1, "unread": []},
        "sources": [v2_src],
    }
    assert project_v2(proof_check(v2_point, clause="CP:7", sources=(v2_src,)))[0]["obligation_key"] != project_v2(proof_check(v2_point, clause="CP:8", sources=(v2_src,)))[0]["obligation_key"]


# --- Schema 2: the proof points of a ClauseProof are projected by the same function ---------------------------------


def src(version, cell, excerpt=""):
    return {"file_version_id": version, "kind": "structure", "locator": {"kind": "xlsx_cell", "sheet": "尺寸", "cell": cell}, "excerpt": excerpt}


def proof_check(*points, status="NG", clause="CP:1", sources=()):
    semantic = {"diagnostic_schema_version": "2", "clause_id": clause, "proof_points": list(points)}
    return {"rule_item": {"id": clause}, "finding": {"status": status, "locator": {"semantic": semantic}}, "evidence": list(sources)}


def project_v2(row, visible=("a",), target="a"):
    return project_diagnostic_actions(row, visible_file_ids=list(visible), target_file_version_id=target)


def target_point(source, expect, actual="", **extra):
    return {"kind": "target_defect", "point_id": "p", "merge_scope": "clause", "field": "件号", "source": source, "actual": actual, "expect": expect, "rule_quote": "q", "unit_sources": [], **extra}


def test_v2_non_empty_target_defect_words_problem_fix_and_instruction_once():
    cell_a = src("a", "B2")
    row = proof_check(target_point(cell_a, {"kind": "non_empty"}), sources=[cell_a])
    (blank,) = project_v2(row)
    assert (blank["action_kind"], blank["problem"], blank["fix"], blank["instruction"]) == (
        "complete_field",
        "「件号」未填写",
        "请补充填写有效的「件号」。",
        "请在所示原件位置补充填写有效的「件号」。",
    )
    assert blank["sources"] == [cell_a] and blank["obligation_key"] == ["missing_required_field", "CP:1", "件号", "a", "p"]
    row = proof_check(target_point(cell_a, {"kind": "non_empty"}, actual="NA"), sources=[cell_a])
    assert project_v2(row)[0]["problem"] == "「件号」填为「NA」，属无效占位（视为未填有效值）"
    # A point of another file's cell is not this file's field to fill.
    assert project_v2(proof_check(target_point(src("b", "B2"), {"kind": "non_empty"}), sources=[src("b", "B2")]), visible=("a", "b")) == []


def test_v2_in_set_in_bounds_and_equals_target_defects():
    cell_a, rule_cell = src("a", "B2", "红"), src("a", "C3", "蓝")
    (in_set,) = project_v2(proof_check(target_point(cell_a, {"kind": "in_set", "allowed": ["蓝", "绿"]}, actual="红"), sources=[cell_a]))
    assert (
        in_set["problem"] == "「件号」为「红」，不在条款允许值（「蓝」、「绿」）内"
        and in_set["fix"] == "请依据原始记录核实「件号」（允许值：「蓝」、「绿」）：填写有误时更正该栏，实际结果不达标时请先完成整改复检。"
        and in_set["instruction"] == f"{in_set['problem']}。{in_set['fix']}"
    )
    assert in_set["action_kind"] == "complete_field" and in_set["obligation_key"] == ["diagnostic", "a", "CP:1", "p"]

    enum = {"kind": "in_set", "allowed": ["OP20"], "exempt_tokens": ["OP10"]}
    (with_exemption,) = project_v2(proof_check(target_point(cell_a, enum, actual="红", field="工序"), sources=[cell_a]))
    assert "原值为「OP10」时豁免" in with_exemption["fix"]

    bounds = {"kind": "in_bounds", "value": "0", "unit": "mm", "lower": "0", "lower_inclusive": False, "upper": None, "upper_inclusive": True}
    (ranged,) = project_v2(proof_check(target_point(cell_a, bounds, actual="0 mm"), sources=[cell_a]))
    assert ranged["action_kind"] == "verify" and "对照原始数据核实「件号」" in ranged["fix"] and "勿直接涂改实测数据" in ranged["fix"]
    assert ranged["problem"] == "「件号」为 0 mm，条款要求> 0 mm" and "原件记录为 0 mm，条款要求> 0 mm" in ranged["instruction"]
    # A ratio's unit is never read aloud in the problem, but the instruction keeps the checker's own words.
    ratio = {**bounds, "unit": "无量纲", "value": "1.2", "lower": "1.33"}
    (kappa,) = project_v2(proof_check(target_point(cell_a, ratio, actual="1.2"), sources=[cell_a]))
    assert kappa["problem"] == "「件号」为 1.2，条款要求> 1.33" and "1.2 无量纲" in kappa["instruction"]

    invalid = {**ratio, "value": None, "allowed_tokens": ["NA"], "require_number": True}
    (action,) = project_v2(proof_check(target_point(cell_a, invalid, actual="待定"), sources=[cell_a]))
    assert "「待定」" in action["problem"] and "> 1.33，或填写NA" in action["problem"]

    equals = {"kind": "equals", "authority_value": "A-1", "authority_role": "图纸", "authority_source": rule_cell}
    row = proof_check(target_point(cell_a, equals, actual="A-2"), sources=[cell_a, rule_cell])
    (same,) = project_v2(row)
    assert same["problem"] == "「件号」为「A-2」，与权威来源图纸「A-1」不一致" and same["fix"] == "请以图纸为基准核对，并将「件号」统一改为「A-1」。" and same["sources"] == [cell_a, rule_cell]


def test_deadline_action_shows_the_record_and_this_executions_cutoff():
    cell = src("a", "C2", "2030/2/30")
    expect = {"kind": "future_dates", "policy": {"precision": "day", "chinese_dates": True}, "as_of": "2030-02-01T15:30:00"}
    point = target_point(cell, expect, actual="2030/2/30", field="时间节点")
    (action,) = project_v2(proof_check(point, sources=[cell]))
    assert action["action_kind"] == "verify"
    assert "2030/2/30" in action["problem"] and "审核日 2030-02-01" in action["problem"]
    assert action["sources"] == [cell]


def test_calculation_action_requires_each_original_used_to_recompute_its_bound():
    target, upper, lower, nominal = [src("a", cell, value) for cell, value in (("J2", "2"), ("F2", "1"), ("G2", "-1"), ("E2", "0"))]
    bounds = {
        "kind": "in_bounds",
        "value": "2",
        "unit": "原值",
        "lower": "-1",
        "upper": "1",
        "lower_inclusive": True,
        "upper_inclusive": True,
        "operands": {"formula": {"kind": "tolerance_interval"}, "upper": upper, "lower": lower, "nominal": nominal, "measurements": []},
    }
    point = target_point(target, bounds, field="测量偏差值", actual="2")
    assert project_v2(proof_check(point, sources=[target, upper, lower])) == []
    (action,) = project_v2(proof_check(point, sources=[target, upper, lower, nominal]))
    assert action["sources"] == [target, upper, lower, nominal]


def test_v2_equals_never_shows_an_authority_the_viewer_cannot_see():
    cell_a, hidden = src("a", "B2", "A-2"), src("b", "C3", "A-1")
    equals = {"kind": "equals", "authority_value": "A-1", "authority_role": "图纸", "authority_source": hidden}
    row = proof_check(target_point(cell_a, equals, actual="A-2"), sources=[cell_a, hidden])
    assert project_v2(row) == []
    assert len(project_v2(row, visible=("a", "b"))) == 1


def test_v2_conflict_defect_needs_both_sides_and_every_extra_source_visible():
    left, right, extra = src("a", "B2", "24"), src("b", "G7", "25"), src("c", "A1", "26")
    point = {
        "kind": "conflict_defect",
        "point_id": "size",
        "merge_scope": "clause",
        "field": "尺寸",
        "left_role": "图纸",
        "right_role": "报告",
        "left_value": "24",
        "right_value": "25",
        "left_source": left,
        "right_source": right,
        "extra_sources": [extra],
    }
    row = proof_check(point, sources=[left, right, extra])
    assert project_v2(row, visible=("a", "b"), target="b") == []
    (action,) = project_v2(row, visible=("a", "b", "c"), target="b")
    assert action["action_kind"] == "verify" and action["sources"] == [left, right, extra]
    assert action["problem"] == "「尺寸」不一致：图纸为「24」，报告为「25」" and action["fix"] == "请核对图纸和报告中的「尺寸」，确认正确依据后改成一致。"
    assert action["instruction"].endswith("两处不一致，尚不能确定应改哪一处。")
    assert project_v2(proof_check(point, sources=[left, right]), visible=("a", "b", "c"), target="b") == []
    assert project_v2(proof_check({**point, "authority_side": None}, sources=[left, right, extra]), visible=("a", "b", "c"), target="b") == [action]

    for side, baseline, dependent in (("left", "图纸（24）", "报告"), ("right", "报告（25）", "图纸")):
        directed = proof_check({**point, "authority_side": side}, sources=[left, right, extra])
        for target in ("a", "b"):
            (verified,) = project_v2(directed, visible=("a", "b", "c"), target=target)
            assert verified["action_kind"] == "verify" and verified["sources"] == [left, right, extra]
            assert verified["fix"].startswith(f"以有效{baseline}为基准核对{dependent}：")
            assert "换交有效基准件" in verified["fix"] and "重新核实后更新，勿直接涂改实测记录" in verified["fix"]
            assert verified["instruction"] == f"核对「尺寸」：图纸为「24」，报告为「25」。{verified['fix']}"
        assert project_v2(directed, visible=("b", "c"), target="b") == []

    for invalid in ("reference", ["left"]):
        assert project_v2(proof_check({**point, "authority_side": invalid}, sources=[left, right, extra]), visible=("a", "b", "c"), target="b") == []


def test_v2_supply_defect_missing_and_wrong_part():
    missing = {"kind": "supply_defect", "point_id": "d", "merge_scope": "batch", "mode": "missing", "document": "PFMEA", "part_number": "P1", "checked_versions": ["a"], "sources": []}
    (action,) = project_v2(proof_check(missing))
    assert (action["problem"], action["fix"], action["instruction"]) == ("缺少零件号 P1 的《PFMEA》", "补交。", "补交零件号 P1 的《PFMEA》。")
    assert action["missing_document"] == "PFMEA" and action["part_number"] == "P1" and action["obligation_key"] == ["document", "missing_document", "PFMEA", "P1"]
    # A package need shared by these clauses has one action even when no part number could be read.
    bare = {**missing, "part_number": None}
    (anonymous,) = project_v2(proof_check(bare))
    assert "part_number" not in anonymous and anonymous["problem"] == "缺少《PFMEA》" and anonymous["obligation_key"] == ["document", "a", "d"]
    assert project_v2(proof_check(bare, clause="CP:8"))[0]["obligation_key"] == anonymous["obligation_key"]
    assert project_v2(proof_check({**bare, "merge_scope": "clause"}))[0]["obligation_key"] == ["document", "a", "CP:1", "d"]
    # The range checked must be one the viewer may see, and include this file.
    assert project_v2(proof_check({**missing, "checked_versions": ["a", "z"]})) == []
    assert project_v2(proof_check({**missing, "checked_versions": ["z"]})) == []

    found = src("b", "B2", "P2")
    wrong = {**missing, "mode": "wrong_part", "found_part_number": "P2", "sources": [found], "checked_versions": ["a", "b"]}
    (swapped,) = project_v2(proof_check(wrong, sources=[found]), visible=("a", "b"))
    assert swapped["problem"] == "提交的《PFMEA》零件号为 P2，不是 P1" and swapped["fix"] == "换成零件号 P1 的《PFMEA》。"
    assert swapped["instruction"] == "换交零件号 P1 的《PFMEA》；当前提交的零件号为 P2。" and swapped["obligation_key"] == ["document", "wrong_document", "PFMEA", "P1", "b"]
    assert "missing_document" not in swapped
    # A wrong part number read only from this very file is no evidence of a wrong file.
    own = src("a", "B2", "P2")
    assert project_v2(proof_check({**wrong, "sources": [own]}, sources=[own])) == []


def test_v2_scope_defect_is_proved_only_by_a_complete_read():
    cell_a = src("a", "B2")
    scope = {
        "kind": "scope_defect",
        "point_id": "s",
        "merge_scope": "clause",
        "requirement": "每页须有章。",
        "observation": "第 2 页无章；",
        "rule_quote": "q",
        "scope": {"total": 3, "checked": 3, "unread": []},
        "sources": [cell_a],
    }
    (action,) = project_v2(proof_check(scope, sources=[cell_a]))
    assert (action["problem"], action["fix"], action["action_kind"]) == ("第 2 页无章", "请确保每页有章。", "verify")
    assert action["instruction"] == "要求：每页须有章。原件：第 2 页无章。请确保每页有章。"
    assert project_v2(proof_check({**scope, "scope": {"total": 3, "checked": 2, "unread": []}}, sources=[cell_a])) == []
    assert project_v2(proof_check({**scope, "scope": {"total": 3, "checked": 3, "unread": [{"point_id": "u"}]}}, sources=[cell_a])) == []


def test_v2_gaps_ask_a_reader_or_rule_owner_and_a_defect_never_survives_unable():
    cell_a = src("a", "C7", "备注")
    unread = {"kind": "unread_gap", "point_id": "u", "merge_scope": "clause", "scope_label": "图中手写补充", "reason": "未取得原图。", "sources": []}
    clarify = {"kind": "rule_gap", "point_id": "r", "merge_scope": "clause", "rule_quote": "相近", "question": "按哪一项公差判断？", "sources": [cell_a]}
    blocked = {"kind": "blocked_gap", "point_id": "b", "merge_scope": "clause", "dependency_clause_id": "CP:0", "dependency_point_id": "part", "sources": [cell_a]}
    defect = target_point(cell_a, {"kind": "non_empty"})
    first, second, third = project_v2(proof_check(unread, clarify, blocked, defect, status="UNABLE", sources=[cell_a]))
    assert (first["action_kind"], first["problem"], first["fix"], first["sources"]) == ("reread", "待核实「图中手写补充」：未取得原图", "请对照原件核实「图中手写补充」。", [])
    assert (second["action_kind"], second["problem"], second["fix"]) == ("clarify", "条款「相近」口径待澄清", "请规则负责人澄清：按哪一项公差判断？")
    assert (third["action_kind"], third["dependency_clause_id"], third["dependency_point_id"]) == ("blocked", "CP:0", "part")
    # An empty source list is allowed only for an unread gap.
    assert project_v2(proof_check({**clarify, "sources": []}, status="UNABLE")) == []


def test_v2_ignores_v1_points_and_unknown_or_malformed_proofs():
    cell_a = src("a", "B2")
    semantic = {"diagnostic_schema_version": "2", "diagnostic_points": [{"point_id": "x", "kind": "missing_required_field", "field": "件号", "sources": [cell_a]}]}
    row = {"rule_item": {"id": "CP:1"}, "finding": {"status": "NG", "locator": {"semantic": semantic}}, "evidence": [cell_a]}
    assert project_v2(row) == []
    good = target_point(cell_a, {"kind": "non_empty"})
    for bad in ({"kind": "future"}, None, {**good, "merge_scope": "everywhere"}, {**good, "point_id": ""}, {**good, "expect": {"kind": "unknown"}}, {**good, "source": {"file_version_id": "a"}}):
        assert project_v2(proof_check(bad, sources=[cell_a])) == []
    # A repeated point id is one action.
    assert len(project_v2(proof_check(good, good, sources=[cell_a]))) == 1


def test_v2_merge_scope_decides_whether_the_clause_is_part_of_the_identity():
    cell_a = src("a", "B2")

    def keys(clause, scope, expect):
        row = proof_check(target_point(cell_a, expect, merge_scope=scope), clause=clause, sources=[cell_a])
        return [action["obligation_key"] for action in project_v2(row)]

    for scope in ("batch", "file"):
        assert keys("CP:1", scope, {"kind": "non_empty"}) == keys("CP:2", scope, {"kind": "non_empty"}) == [["missing_required_field", "件号", "a", "p"]]
        assert keys("CP:1", scope, {"kind": "in_set", "allowed": ["x"]}) == keys("CP:2", scope, {"kind": "in_set", "allowed": ["x"]}) == [["diagnostic", "a", "p"]]
    assert keys("CP:1", "clause", {"kind": "non_empty"}) != keys("CP:2", "clause", {"kind": "non_empty"})


def test_shared_reread_requires_the_same_located_fact_and_obligation():
    gap = {"kind": "unread_gap", "point_id": "read", "merge_scope": "file", "scope_label": "测量记录", "reason": "数值模糊", "sources": [src("a", "C4", "10")]}

    def key(clause, target="a", **changes):
        point = {**gap, **changes}
        row = proof_check(point, clause=clause, sources=point["sources"])
        return project_v2(row, visible=("a", "b"), target=target)[0]["obligation_key"]

    shared = key("IR:1")
    assert key("IR:2") == shared
    assert key("IR:2", target="b") != shared
    assert key("IR:2", sources=[src("a", "C5", "10")]) != shared
    assert key("IR:2", sources=[src("b", "C4", "10")]) != shared
    assert key("IR:2", sources=[src("a", "C4", "11")]) != shared
    assert key("IR:2", reason="单位不明") != shared
    assert key("IR:2", scope_label="要求") != shared
    assert key("IR:2", point_id="other") != shared
    assert key("IR:1", sources=[]) != key("IR:2", sources=[])
    assert key("IR:1", merge_scope="clause") != key("IR:2", merge_scope="clause")


def test_v2_blocked_gap_is_resolved_only_by_the_one_matching_prerequisite_and_says_so_in_its_fix_too():
    a, b = src("a", "A2"), src("b", "A2")
    owner = proof_check(target_point(a, {"kind": "non_empty"}, point_id="part"), clause="MSA:1", sources=[a])
    child = proof_check(
        {"kind": "blocked_gap", "point_id": "select", "merge_scope": "clause", "dependency_clause_id": "MSA:1", "dependency_point_id": "part", "sources": [a]},
        status="UNABLE",
        clause="MSA:6",
        sources=[a],
    )
    for check_row in (owner, child):
        check_row["diagnostic_actions"] = project_v2(check_row)
    resolve_diagnostic_dependencies([owner, child])
    (edge,) = child["diagnostic_actions"]
    assert edge["dependency_resolved"] is True and edge["fix"] == edge["instruction"] and edge["instruction"].startswith("先处理「MSA:1」标出的前提")
    # Another original at the same cell does not satisfy the origin match.
    stranger = proof_check(
        {"kind": "blocked_gap", "point_id": "select", "merge_scope": "clause", "dependency_clause_id": "MSA:1", "dependency_point_id": "part", "sources": [b]},
        status="UNABLE",
        clause="MSA:6",
        sources=[b],
    )
    stranger["diagnostic_actions"] = project_v2(stranger, visible=("a", "b"), target="b")
    resolve_diagnostic_dependencies([owner, stranger])
    (loose,) = stranger["diagnostic_actions"]
    assert loose["dependency_resolved"] is False and "dependency_clause_id" not in loose and loose["fix"] == "前提明确后重新核对本项。"


def test_v1_actions_carry_the_words_the_opinion_used_to_assemble():
    a = evidence("a", "B2", "")
    (blank,) = project_diagnostic_actions(check({"point_id": "f", "kind": "missing_required_field", "field": "“件号”", "sources": [a]}, [a]), visible_file_ids={"a"}, target_file_version_id="a")
    assert (blank["problem"], blank["fix"]) == ("“件号”没有填写", "需要：“件号”填写实际内容。")
    point = {"point_id": "m", "kind": "missing_document", "document": "PFMEA", "part_number": "P1", "checked_versions": ["a"], "sources": []}
    (missing,) = project_diagnostic_actions(check(point, []), visible_file_ids={"a"}, target_file_version_id="a")
    assert (missing["problem"], missing["fix"], missing["missing_document"], missing["part_number"]) == ("缺少零件号 P1 的《PFMEA》", "补交。", "PFMEA", "P1")
    point = {"point_id": "c", "kind": "condition_failed", "requirement": "；", "observation": "签字栏为空", "sources": [a]}
    (cond,) = project_diagnostic_actions(check(point, [a]), visible_file_ids={"a"}, target_file_version_id="a")
    assert (cond["problem"], cond["fix"]) == ("签字栏为空", "按依据条款修改后重新提交。")
    point = {"point_id": "q", "kind": "out_of_range", "field": "量值", "value": "0", "lower": "1.33", "lower_inclusive": True, "unit": "无量纲", "sources": [a]}
    (ranged,) = project_diagnostic_actions(check(point, [a]), visible_file_ids={"a"}, target_file_version_id="a")
    assert (ranged["problem"], ranged["fix"]) == ("量值为 0，条款要求≥ 1.33", "核对后改正。")


def test_schema_v2_completeness_derives_directly_from_proof_points_and_questions():
    from documents.diagnostic_actions import diagnostic_is_complete

    defect = {"kind": "target_defect", "point_id": "p1"}
    gap = {"kind": "unread_gap", "point_id": "g1"}
    shown = {"diagnostic_actions": [{"point_id": "p1"}, {"point_id": "g1"}]}
    assert diagnostic_is_complete({**shown, "finding": {"locator": {"semantic": {"diagnostic_schema_version": "2", "proof_points": [defect]}}}}) is True
    assert diagnostic_is_complete({**shown, "finding": {"locator": {"semantic": {"diagnostic_schema_version": "2", "proof_points": [defect, gap]}}}}) is False
    assert diagnostic_is_complete({**shown, "finding": {"locator": {"semantic": {"diagnostic_schema_version": "2", "proof_points": [defect], "fact_questions": [{"field": "q"}]}}}}) is False
    assert diagnostic_is_complete({**shown, "confirmation": {"status": "NG", "proof_points": [defect]}}) is True
    assert diagnostic_is_complete({**shown, "confirmation": {"status": "NG", "proof_points": [defect, gap]}}) is False
    partial = {"scope": {"total": 2, "checked": 1}, "fact_questions": []}
    assert not diagnostic_is_complete({**shown, "finding": {"locator": {"semantic": {"diagnostic_schema_version": "2", "proof_points": [defect], "clause_proof": partial}}}})
    assert not diagnostic_is_complete({**shown, "confirmation": {"status": "NG", "proof_points": [defect], **partial}})
    assert not diagnostic_is_complete({**shown, "confirmation": {"status": "NG", "proof_points": [defect], "fact_questions": [{"field": "seal"}]}})


def test_a_proven_defect_without_an_action_in_this_view_leaves_the_clause_unfinished():
    """The listed actions never stand for a clause that proved more than they say."""
    from documents.diagnostic_actions import diagnostic_is_complete

    a, b, far = evidence("a", "B2", ""), evidence("a", "D9", "10"), evidence("b", "D9", "12")
    blank = {"kind": "target_defect", "point_id": "blank", "field": "反应计划", "actual": "", "expect": {"kind": "non_empty"}, "source": a, "unit_sources": []}
    pair = {"kind": "conflict_defect", "point_id": "pair", "field": "规格", "left_role": "控制计划", "right_role": "图纸", "left_value": "10", "right_value": "12"}
    pair.update(authority_side="right", left_source=b, right_source=far, extra_sources=[])
    semantic = {"diagnostic_schema_version": "2", "proof_points": [blank, pair], "scope": {"total": 2, "checked": 2}}
    row = {"rule_item": {"id": "CP:1"}, "finding": {"status": "NG", "locator": {"semantic": semantic}}, "evidence": [a, b, far]}

    def listed(visible):
        row["diagnostic_actions"] = project_diagnostic_actions(row, visible_file_ids=visible, target_file_version_id="a")
        return [action["point_id"] for action in row["diagnostic_actions"]], diagnostic_is_complete(row)

    assert listed({"a", "b"}) == (["blank", "pair"], True)
    # The reader may not see the drawing: the comparison is not shown, and the clause says there is more.
    assert listed({"a"}) == (["blank"], False)
    # A point in a form this projection does not word is never dropped silently either.
    semantic["proof_points"] = [blank, {"kind": "later_defect", "point_id": "later", "sources": [a]}]
    assert listed({"a", "b"}) == (["blank"], False)


def test_score_bound_action_retains_the_visible_source_of_its_limit():
    score, explanation = src("a", "E10", "4"), src("a", "D10", "6")
    expect = {"kind": "in_bounds", "value": "4", "unit": "原值", "lower": "6", "upper": "6", "operands": {"formula": {"kind": "pfmea_score"}, "description": explanation, "scores": [6]}}
    point = target_point(score, expect, field="严重度", actual="4")
    assert project_v2(proof_check(point, sources=[score])) == []
    (action,) = project_v2(proof_check(point, sources=[score, explanation]))
    assert action["sources"] == [score, explanation]


def test_v2_root_cause_grouping_folds_repetitive_rows_while_keeping_distinct_causes_and_all_coordinates():
    from audit.proofs import ReadFailure
    from documents.diagnostic_actions import diagnostic_is_complete

    cells = [src("a", f"B{row}", val) for row, val in ((2, ""), (3, "/"), (4, ""), (5, "1#垂直度"), (6, "3#螺栓孔"), (7, "29#距离尺寸"), (8, "5#气道孔"))]
    blanks = [
        target_point(cells[0], {"kind": "non_empty"}, point_id="r2", field="现行预防控制", actual=""),
        target_point(cells[1], {"kind": "non_empty"}, point_id="r3", field="现行预防控制", actual="/"),
        target_point(cells[2], {"kind": "non_empty"}, point_id="r4", field="现行预防控制", actual=""),
    ]
    missing_dir = [
        {
            "kind": "scope_defect",
            "point_id": f"dir:{name}",
            "merge_scope": "clause",
            "requirement": f"过程能力分析报告目录按PGQP1写的名称列出“{name}”",
            "observation": f"目录没有列出“{name}”",
            "rule_quote": "全部特殊特性须出现在目录中",
            "scope": {"total": 4, "checked": 4, "unread": []},
            "sources": [site],
        }
        for site, name in zip(cells[3:], ("1#垂直度", "3#螺栓孔", "29#距离尺寸", "5#气道孔"), strict=True)
    ]
    other_scope = {
        "kind": "scope_defect",
        "point_id": "header-part",
        "merge_scope": "clause",
        "requirement": "封面写明零件号",
        "observation": "封面未写零件号",
        "rule_quote": "封面须有零件号",
        "scope": {"total": 1, "checked": 1, "unread": []},
        "sources": [cells[0]],
    }
    check_row = proof_check(*blanks, *missing_dir, other_scope, sources=cells)
    check_row["finding"]["locator"]["semantic"]["scope"] = {"total": 8, "checked": 8, "unread": []}
    actions = project_v2(check_row)
    check_row["diagnostic_actions"] = actions
    assert len(actions) == 3
    assert diagnostic_is_complete(check_row) is True
    assert actions[0]["point_ids"] == ["r2", "r3", "r4"] and actions[0]["occurrence_count"] == 3
    assert actions[0]["sources"] == cells[:3]
    assert "「现行预防控制」共 3 处未填有效值（空白 2 处，无效占位「/」 1 处）" == actions[0]["problem"]
    assert actions[1]["point_ids"] == ["dir:1#垂直度", "dir:3#螺栓孔", "dir:29#距离尺寸", "dir:5#气道孔"]
    assert "共 4 处：目录没有列出「1#垂直度」、「3#螺栓孔」、「29#距离尺寸」等 4 项" == actions[1]["problem"]
    assert "「1#垂直度」、「3#螺栓孔」、「29#距离尺寸」等 4 项" in actions[1]["fix"]
    assert actions[2]["point_id"] == "header-part" and "point_ids" not in actions[2]

    # Hiding one source cell drops that point from point_ids and marks the clause diagnostic incomplete.
    partial_check = proof_check(*blanks, sources=cells[:2])
    partial_check["finding"]["locator"]["semantic"]["scope"] = {"total": 3, "checked": 3, "unread": []}
    partial_check["diagnostic_actions"] = project_v2(partial_check)
    assert partial_check["diagnostic_actions"][0]["point_ids"] == ["r2", "r3"]
    assert diagnostic_is_complete(partial_check) is False

    # ReadFailure reasons expose zero internal protocol jargon.
    for failure in ReadFailure:
        assert not any(jargon in failure.reason for jargon in ("未满足约定", "模型输出", "token", "Token", "Exception", "Timeout"))

    # Trailing "字段" and double modals ("请确保...应/须...") are normalized into natural SQE Chinese.
    field_suffix = target_point(cells[0], {"kind": "non_empty"}, point_id="f-code", field="项目车型字段", actual="")
    modal_scope = {
        "kind": "scope_defect",
        "point_id": "s-modal",
        "merge_scope": "clause",
        "requirement": "原件应包含“检查数据”",
        "observation": "缺少“检查数据”列",
        "rule_quote": "须包含检查数据",
        "scope": {"total": 1, "checked": 1, "unread": []},
        "sources": [cells[0]],
    }
    act_field, act_modal = project_v2(proof_check(field_suffix, modal_scope, sources=cells[:1]))
    assert (act_field["problem"], act_field["fix"]) == ("「项目车型」未填写", "请补充填写有效的「项目车型」。")
    assert act_modal["fix"] == "请确保原件包含“检查数据”。"
