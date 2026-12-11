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
    # No string prefix on the id means anything.
    assert keyed("batch:part", "CP:7") != keyed("batch:part", "CP:8")
    assert keyed("part", "CP:7", merge_scope="everywhere") == []
