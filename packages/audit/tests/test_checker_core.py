import hashlib
from dataclasses import replace

import pytest
from audit.checker_core import ExecutionSnapshot, FrozenInput, FrozenTarget, RuleBinding, ValidationRecord, rule_digest, validate_results


def target(file="file", rules=None):
    rules = rules or {"rules": [{"id": "second", "rule_to_check": "Same text"}, {"id": "first", "rule_to_check": "Same text"}, {"id": "unsupported"}]}
    return FrozenTarget(file, "revision", "cp", "a" * 64, rules, RuleBinding("cp", "b" * 64, {"first": "checker:check", "second": "checker:check"}, rule_digest(rules)), verification="verified")


def inputs():
    return (FrozenInput("file", hashlib.sha256(b"file").hexdigest(), "target", "file.xlsx"), FrozenInput("peer", "c" * 64, "reference", "peer.xlsx"))


def result(clause="first", **kwargs):
    return {"clause_id": clause, "classification": "test", "item": "same text", "priority": "P0", "status": "PASS", "suggestions": "", **kwargs}


def test_reordered_results_and_reused_entrypoint_attribute_by_clause_id():
    output = validate_results([result(), result("second", status="UNABLE", evidence_file_version_ids=["file", "peer"])], target=target(), inputs=inputs())
    assert [(row["clause_id"], row["status"]) for row in output["findings"]] == [("second", "UNABLE"), ("first", "PASS")]
    assert output["coverage"][-1] == {"file_version_id": "file", "clause_id": "unsupported", "coverage": "unsupported"}
    assert output["findings"][0]["evidence_file_version_ids"] == ["file", "peer"]


@pytest.mark.parametrize("rows", [[result("unknown")], [result(), result()], [result(file_version_id="peer")], [result(evidence_file_version_ids=["foreign"])], [result(status="UNKNOWN")]])
def test_invalid_result_cannot_become_a_pass(rows):
    with pytest.raises(ValueError):
        validate_results(rows, target=target(), inputs=inputs())


def test_missing_result_is_err_but_unbound_rule_is_unsupported():
    output = validate_results([], target=target(), inputs=inputs())
    assert [row["status"] for row in output["findings"]] == ["ERR", "ERR"]
    assert len(output["coverage"]) == 3


def test_same_clause_on_two_targets_remains_separate():
    ins = (*inputs(), FrozenInput("another", "d" * 64, "target", "another.xlsx"))
    a = validate_results([result()], target=target(), inputs=ins)
    b = validate_results([result(status="NG")], target=target("another"), inputs=ins)
    assert a["findings"][1]["file_version_id"] == "file"
    assert b["findings"][1]["file_version_id"] == "another"


def test_text_appendix_and_direct_dependency_change_invalidate_verification():
    rules = {"rules": [{"id": "same", "rule_to_check": "old"}]}
    new = {"rules": [{"id": "same", "rule_to_check": "new"}]}
    assert rule_digest(rules) != rule_digest(new) != rule_digest(new, ({"text": "confirmed"},))
    record = ValidationRecord("a" * 64, rule_digest(rules), "b" * 64, {"peer": "c" * 64}, "lib1")
    args = dict(suite_digest="a" * 64, rule_digest=rule_digest(rules), checker_digest="b" * 64, related_suite_digests={"peer": "c" * 64}, library_revision="lib2")
    assert record.status(**args) == {"state": "verified", "samples_not_rerun": True}
    assert record.status(**{**args, "related_suite_digests": {"peer": "d" * 64}})["state"] == "stale"


def test_snapshot_roundtrip_deep_freezes_rules_and_rejects_source_drift():
    rules = {"rules": [{"id": "first", "rule_to_check": "initial"}, {"id": "second"}]}
    frozen = target(rules=rules)
    snapshot = ExecutionSnapshot("tenant", "user", inputs(), (frozen,), "runtime", "library", {"model": "text"}, "round")
    digest = snapshot.input_digest
    rules["rules"][0]["rule_to_check"] = "mutated"
    assert snapshot.input_digest == digest
    assert ExecutionSnapshot.from_dict(snapshot.to_dict()).input_digest == digest
    with pytest.raises(TypeError):
        frozen.rules["rules"][0]["rule_to_check"] = "changed"
    with pytest.raises(ValueError, match="sources_mismatch"):
        snapshot.validate_sources({"file": b"file"})
    with pytest.raises(ValueError, match="digest_mismatch"):
        snapshot.validate_sources({"file": b"drift", "peer": b"peer"})
    with pytest.raises(ValueError, match="model_identity"):
        replace(snapshot, model_identity={"api_key": "not accepted"})


def test_verified_target_rejects_unchanged_id_with_changed_text():
    frozen = target()
    with pytest.raises(ValueError, match="rule_digest"):
        replace(frozen, rules={"rules": [{"id": "first", "rule_to_check": "changed"}, {"id": "second"}]})


def graded_target():
    return target(rules={"rules": [{"id": "first", "rule_to_check": "Same text", "severity": "B"}, {"id": "second", "rule_to_check": "Same text"}]})


def test_an_ng_takes_the_frozen_rule_level_and_a_pass_has_none():
    output = validate_results([result(status="NG"), result("second", status="PASS", severity="A", severity_reason="不会出现在通过项上")], target=graded_target(), inputs=inputs())
    by_clause = {row["clause_id"]: row for row in output["findings"]}
    assert (by_clause["first"]["status"], by_clause["first"]["severity"], by_clause["first"]["severity_override"]) == ("NG", "B", None)
    assert by_clause["second"]["severity"] is None and by_clause["second"]["severity_override"] is None


def test_an_override_needs_a_factual_reason_and_never_changes_the_verdict():
    reason = "孔径超差会导致总装干涉，影响安全"
    rows = [result(status="NG", severity="A", severity_reason=reason), result("second", status="NG", severity="C", severity_reason="缺少标题行格式")]
    output = validate_results(rows, target=graded_target(), inputs=inputs())
    by_clause = {row["clause_id"]: row for row in output["findings"]}
    assert by_clause["first"]["status"] == "NG" and by_clause["first"]["severity"] == "A"
    assert by_clause["first"]["severity_override"] == {"default": "B", "level": "A", "reason": reason}
    assert by_clause["second"]["severity_override"] == {"default": None, "level": "C", "reason": "缺少标题行格式"}
    # The runtime validates guest output again; the override is reproduced, not lost.
    again = validate_results(output["findings"], target=graded_target(), inputs=inputs())
    assert again["findings"] == output["findings"]


@pytest.mark.parametrize("reason", [None, "", "按经验", "综合判断。", "C"])
def test_an_override_without_a_factual_reason_is_an_execution_error(reason):
    output = validate_results([result(status="NG", severity="C", severity_reason=reason)], target=graded_target(), inputs=inputs())
    first = next(row for row in output["findings"] if row["clause_id"] == "first")
    assert first["status"] == "ERR" and first.get("severity") is None


@pytest.mark.parametrize("scenario", ["valid", "duplicate", "wrong_source", "invalid_payload", "graded_err"])
def test_frozen_diagnostics_cannot_relabel_or_erase_an_independent_checker_result(scenario):
    observed = {"file_version_id": "file", "kind": "structure", "locator": {"kind": "xlsx_cell", "sheet": "cover", "cell": "A3"}, "excerpt": ""}
    point = {"kind": "missing_required_field", "point_id": "deadline", "field": "承诺期限", "sources": [observed]}
    points = [point, point] if scenario == "duplicate" else [point]
    if scenario == "wrong_source":
        points = [{**point, "sources": [{**observed, "file_version_id": "peer", "locator": {"kind": "xlsx_cell", "sheet": "cover", "cell": "B7"}}]}]
    if scenario == "invalid_payload":
        points = [{**point, "kind": "invented"}]
    data = result(
        status="NG",
        diagnostic_points=points,
        diagnostic_complete=True,
        evidence={"used": "structure", "required": "structure", "sources": [observed], "source_format": "xlsx", "prepared_format": "xlsx"},
    )
    if scenario == "graded_err":
        data.update(severity="C", severity_reason=" ")
    frozen = validate_results([data], target=graded_target(), inputs=inputs())["findings"]
    row = next(row for row in frozen if row["clause_id"] == "first")
    assert row["status"] == ("ERR" if scenario == "graded_err" else "NG")
    assert row["evidence"]["sources"] == [observed]
    assert [p["kind"] for p in row["diagnostic_points"]] == ["missing_required_field" if scenario == "valid" else "execution_failed" if scenario == "graded_err" else "diagnostic_unavailable"]
    assert row["diagnostic_complete"] == (scenario == "valid")
    assert row["diagnostic_rejected"] == (scenario != "valid")


@pytest.mark.parametrize("rule_text, accepted", [("读数须不低于 5 次。", True), ("读数须不低于 3 次。", False)])
def test_a_bound_belongs_to_the_frozen_clause_not_the_observed_sheet(rule_text, accepted):
    observed = {"file_version_id": "file", "kind": "structure", "locator": {"kind": "xlsx_cell", "sheet": "data", "cell": "B2"}, "excerpt": "4"}
    point = {"kind": "out_of_range", "point_id": "count", "field": "读数", "value": "4", "lower": "5", "unit": "次", "rule_quote": "不低于 5 次", "sources": [observed]}
    evidence = {"used": "structure", "required": "structure", "sources": [observed], "source_format": "xlsx", "prepared_format": "xlsx"}
    frozen = target(rules={"rules": [{"id": "second", "rule_to_check": "其他"}, {"id": "first", "rule_to_check": rule_text}]})
    findings = validate_results([result(status="NG", diagnostic_points=[point], diagnostic_complete=True, evidence=evidence)], inputs=inputs(), target=frozen)["findings"]
    finding = next(row for row in findings if row["clause_id"] == "first")
    assert finding["status"] == "NG" and finding["diagnostic_complete"] is accepted
    assert finding["diagnostic_rejected"] is not accepted


def test_freeze_keeps_independent_proved_point_when_another_witness_does_not_survive():
    cited = {"file_version_id": "file", "kind": "structure", "locator": {"kind": "xlsx_cell", "sheet": "cover", "cell": "A3"}, "excerpt": "Draft"}
    uncited = {**cited, "locator": {"kind": "xlsx_cell", "sheet": "cover", "cell": "B9"}}
    good = {"kind": "condition_failed", "point_id": "approval", "merge_scope": "clause", "requirement": "须经批准", "observation": "仍为草稿", "sources": [cited]}
    evicted = {"kind": "missing_required_field", "point_id": "deadline", "field": "承诺期限", "sources": [uncited]}
    evidence = {"used": "structure", "required": "structure", "sources": [cited], "source_format": "xlsx", "prepared_format": "xlsx"}
    output = validate_results([result(status="NG", diagnostic_points=[good, evicted], diagnostic_complete=True, evidence=evidence)], target=graded_target(), inputs=inputs())
    row = next(row for row in output["findings"] if row["clause_id"] == "first")
    assert row["status"] == "NG"
    assert row["diagnostic_points"][0] == good
    assert [point["kind"] for point in row["diagnostic_points"]] == ["condition_failed", "diagnostic_unavailable"]
    assert row["diagnostic_rejected"] and not row["diagnostic_complete"]


def test_document_diagnostic_requires_frozen_submission_and_wrong_original_identity():
    witness = {"file_version_id": "peer", "kind": "structure", "locator": {"kind": "xlsx_cell", "sheet": "封面", "cell": "B3"}, "excerpt": "P-B"}
    evidence = {"used": "structure", "required": "structure", "sources": [witness], "source_format": "xlsx", "prepared_format": "xlsx"}
    missing = {"kind": "missing_document", "point_id": "draw", "document": "图纸", "part_number": "P-A", "checked_versions": ["file", "peer"], "sources": []}
    wrong = {**missing, "kind": "wrong_document", "point_id": "plan", "document": "控制计划", "found_part_number": "P-B", "sources": [witness]}

    def freeze(*points):
        data = result(status="NG", evidence=evidence, evidence_file_version_ids=["file", "peer"], diagnostic_points=points, diagnostic_complete=True)
        return validate_results([data], target=target(), inputs=inputs())["findings"][1]

    assert [p["kind"] for p in freeze(missing, wrong)["diagnostic_points"]] == ["missing_document", "wrong_document"]
    for rejected in ({**missing, "checked_versions": ["file", "foreign"]}, {**wrong, "found_part_number": "P-C"}, {**wrong, "sources": []}):
        row = freeze(rejected, {**missing, "point_id": "independent"})
        assert row["status"] == "NG"
        assert [p["kind"] for p in row["diagnostic_points"]] == ["missing_document", "diagnostic_unavailable"]
        assert row["diagnostic_complete"] is False


def test_old_prose_or_supply_payload_never_authorizes_a_new_diagnostic_action():
    row = validate_results(
        [result(status="NG", suggestions="请补交报告", supply={"kind": "missing", "document": "报告"})],
        target=target(),
        inputs=inputs(),
    )["findings"][1]
    assert row["status"] == "NG"
    assert [p["kind"] for p in row["diagnostic_points"]] == ["diagnostic_unavailable"]
    assert "supply" not in row
