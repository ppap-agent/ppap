import hashlib
from dataclasses import replace

import pytest
from audit.checker_core import ExecutionSnapshot, FrozenInput, FrozenTarget, RuleBinding, ValidationRecord, rule_digest
from audit.checker_core import validate_results as validate_bound_results
from audit.contracts import EvidenceSource, proof_result_fields
from audit.models import ExcelCell
from audit.proofs import ClauseProof, Met, NonEmptyExpect, TargetDefect, Undetermined, UnreadGap, Violated


def target(file="file", rules=None):
    rules = rules or {"rules": [{"id": "second", "rule_to_check": "Same text"}, {"id": "first", "rule_to_check": "Same text"}, {"id": "unsupported"}]}
    return FrozenTarget(file, "revision", "cp", "a" * 64, rules, RuleBinding("cp", "b" * 64, {"first": "checker:check", "second": "checker:check"}, rule_digest(rules)), verification="verified")


def inputs():
    return (FrozenInput("file", hashlib.sha256(b"file").hexdigest(), "target", "file.xlsx"), FrozenInput("peer", "c" * 64, "reference", "peer.xlsx"))


def _source(file_version_id="file", cell="A1", excerpt="value"):
    return EvidenceSource(file_version_id=file_version_id, kind="structure", locator=ExcelCell(sheet="Sheet", cell=cell), excerpt=excerpt)


def result(clause="first", *, file="file", status="PASS", rule_quote="Same text", extra_sources=(), severity=None, severity_reason=None, **kwargs):
    if status == "PASS":
        proof = ClauseProof(outcomes=(Met(witnesses=(_source(file), *extra_sources), summary="checked"),), severity=severity, severity_reason=severity_reason)
        base = proof_result_fields(proof, source_format="xlsx", clause_id=clause)
    elif status == "NG":
        defect = TargetDefect(point_id="p1", field="字段", source=_source(file, cell="A2", excerpt=""), actual="", expect=NonEmptyExpect(), rule_quote=rule_quote)
        proof = ClauseProof(outcomes=(Violated(defect=defect),), severity=severity, severity_reason=severity_reason)
        base = proof_result_fields(proof, source_format="xlsx", clause_id=clause)
    elif status == "UNABLE":
        gap = UnreadGap(point_id="gap1", scope_label="原件范围", reason="未能读取", sources=tuple(extra_sources))
        proof = ClauseProof(outcomes=(Undetermined(gap=gap),))
        base = proof_result_fields(proof, source_format="xlsx", clause_id=clause)
    elif status == "ERR":
        base = {"status": "ERR", "suggestions": "execution error"}
    else:
        base = {"status": status, "suggestions": ""}
    return {"clause_id": clause, "classification": "test", "item": "same text", "priority": "P0", **base, **kwargs}


def validate_results(rows, *, target, inputs, text_reader=None, clause_field_criteria=None):
    """Project fixture outcomes while checking all of their source and predicate links."""
    from unittest.mock import patch

    from audit.checker_core import ProofChecker

    fields = clause_field_criteria or {}

    def read(version, locator):
        if text_reader:
            return text_reader(version, locator)
        return {"A1": "value", "A2": "", "B2": "peer-val"}.get(locator.cell)

    criteria = {key: fields.get(key) for key in target.binding.entrypoints}
    with patch.object(ProofChecker, "verify_clause_proof", ProofChecker.check_evidence):
        return validate_bound_results(rows, target=target, inputs=inputs, text_reader=read, clause_field_criteria=criteria)


@pytest.mark.parametrize("unbound", [None, {"Cpk": NonEmptyExpect()}])
def test_a_real_cell_and_field_predicate_alone_cannot_prove_a_clause(unbound):
    from audit.checker_core import ProofChecker

    proof = ClauseProof(outcomes=(Met(witnesses=(_source(excerpt="零件号 TEST-01"),)),))
    checked = ProofChecker.verify_clause_proof(
        proof, target_version="file", allowed_versions={"file"}, rule_text="四类节点各须至少有一处对应工序或标注", text_reader=lambda *_: "零件号 TEST-01", field_criteria=unbound
    )
    assert not checked.ok and checked.errors == ("clause_obligation_required",)


def test_reordered_results_and_reused_entrypoint_attribute_by_clause_id():
    peer_src = _source("peer", cell="B2", excerpt="peer-val")
    output = validate_results([result(), result("second", status="UNABLE", extra_sources=(peer_src,))], target=target(), inputs=inputs())
    assert [(row["clause_id"], row["status"]) for row in output["findings"]] == [("second", "UNABLE"), ("first", "PASS")]
    assert output["coverage"][-1] == {"file_version_id": "file", "clause_id": "unsupported", "coverage": "unsupported"}
    assert output["findings"][0]["evidence_file_version_ids"] == ["file", "peer"]


@pytest.mark.parametrize(
    "rows",
    [
        [result("unknown")],
        [result(), result()],
        [result(file_version_id="peer")],
        [{"clause_id": "first", "classification": "test", "item": "x", "priority": "P0", "status": "ERR", "suggestions": "err", "evidence_file_version_ids": ["foreign"]}],
        [{"clause_id": "first", "classification": "test", "item": "x", "priority": "P0", "status": "UNKNOWN", "suggestions": ""}],
    ],
)
def test_invalid_result_cannot_become_a_pass(rows):
    with pytest.raises(ValueError):
        validate_results(rows, target=target(), inputs=inputs())


@pytest.mark.parametrize("unproved_status", ["PASS", "NG", "UNABLE", "NA"])
def test_any_non_err_result_without_clause_proof_is_rejected_as_execution_failed(unproved_status):
    raw = {"clause_id": "first", "classification": "test", "item": "same text", "priority": "P0", "status": unproved_status, "suggestions": "legacy prose without proof"}
    output = validate_results([raw], target=target(), inputs=inputs())
    first = next(row for row in output["findings"] if row["clause_id"] == "first")
    assert first["status"] == "ERR"
    assert first.get("proof") is None
    assert first["diagnostic_points"] == [{"kind": "execution_failed", "point_id": "execution", "sources": []}]


def test_missing_result_is_err_but_unbound_rule_is_unsupported():
    output = validate_results([], target=target(), inputs=inputs())
    assert [row["status"] for row in output["findings"]] == ["ERR", "ERR"]
    assert len(output["coverage"]) == 3


def test_same_clause_on_two_targets_remains_separate():
    ins = (*inputs(), FrozenInput("another", "d" * 64, "target", "another.xlsx"))
    a = validate_results([result()], target=target(), inputs=ins)
    b = validate_results([result(file="another", status="NG")], target=target("another"), inputs=ins)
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
    again = validate_results(output["findings"], target=graded_target(), inputs=inputs())
    assert again["findings"] == output["findings"]


@pytest.mark.parametrize("reason", [None, "", "按经验", "综合判断。", "C"])
def test_an_override_without_a_factual_reason_is_an_execution_error(reason):
    output = validate_results([result(status="NG", severity="C", severity_reason=reason)], target=graded_target(), inputs=inputs())
    first = next(row for row in output["findings"] if row["clause_id"] == "first")
    assert first["status"] == "ERR" and first.get("severity") is None
    assert first.get("proof") is None
    assert first["diagnostic_points"] == [{"kind": "execution_failed", "point_id": "execution", "sources": []}]


@pytest.mark.parametrize(
    ("case", "expected"),
    [("both_registered", "PASS"), ("same_workbook", "PASS"), ("other_comparison", "ERR"), ("reversed_roles", "ERR"), ("reversed_files", "ERR")],
)
def test_result_validation_uses_each_frozen_relation_and_its_target_side(case, expected):
    from audit.checkers.nio.N03.checker import clause_10
    from audit.checkers.uaes.U01.checker import clause_4
    from audit.proofs import ValueComparison
    from audit.tools.audit_ir import Read

    (drawing,) = clause_4.field_criteria.values()
    plan = next(item for items in clause_10.field_criteria.values() for item in (items if isinstance(items, tuple) else (items,)) if item.comparison == ValueComparison.NORMALIZED_CONTAINMENT)
    # An embedded drawing and the report may occupy different locations in the same original.
    figure = _source("file" if case == "same_workbook" else "peer", cell="D7", excerpt="10.0 mm")
    report = _source("file", cell="B3", excerpt="10 mm")
    specification = drawing.checkpoint("specification:1", "1号尺寸要求", left=Read(figure.excerpt, figure), right=Read(report.excerpt, report))
    method = _source("file", cell="H11", excerpt="检具；目视")
    reference = _source("peer", cell="H3", excerpt="检具")
    comparison = plan.checkpoint("technique", "控制方法", left=Read(method.excerpt, method), right=Read(reference.excerpt, reference))
    if case == "other_comparison":
        # Both numbers occur in the originals. TEXT would accept those shortened values.
        specification = specification.model_copy(update={"comparison": ValueComparison.TEXT, "left_value": "mm", "right_value": "mm"})
    elif case == "reversed_roles":
        comparison = comparison.model_copy(update={"left_role": comparison.right_role, "right_role": comparison.left_role})
    elif case == "reversed_files":
        specification = specification.model_copy(update={"left_source": report, "right_source": figure, "left_value": report.excerpt, "right_value": figure.excerpt})
    proof = ClauseProof(outcomes=(Met(witnesses=(figure, report, method, reference)),), relation_checks=(specification, comparison))
    row = result(**proof_result_fields(proof, source_format="xlsx", clause_id="first"))
    originals = {(s.file_version_id, s.locator): s.excerpt for s in (figure, report, method, reference)}
    checked = validate_results(
        [row],
        target=target(),
        inputs=inputs(),
        text_reader=lambda version, loc: originals.get((version, loc)),
        clause_field_criteria={"first": {**clause_4.field_criteria, **clause_10.field_criteria}},
    )
    assert next(f["status"] for f in checked["findings"] if f["clause_id"] == "first") == expected


def test_directed_conflict_requires_a_bound_checkpoint_and_the_matching_static_criterion():
    from audit.checker_core import ProofChecker
    from audit.proofs import RelationCriterion, ValueComparison
    from audit.tools.audit_ir import Read

    drawing, report = _source("peer", excerpt="24"), _source("file", excerpt="25")
    criterion = RelationCriterion(left_role="图纸", right_role="报告", target_side="right", comparison=ValueComparison.TEXT, authority_side="left")
    relation = criterion.checkpoint("size", "尺寸", left=Read(drawing.excerpt, drawing), right=Read(report.excerpt, report))
    defect = relation.violation()
    proof = ClauseProof(outcomes=(Violated(defect=defect),), relation_checks=(relation,))

    def verify(candidate, fields):
        return ProofChecker.check_evidence(candidate, target_version="file", allowed_versions={"file", "peer"}, rule_text="Same text", field_criteria=fields)

    declared = {"图纸": (criterion,)}
    assert verify(proof, declared).ok
    assert verify(proof.model_copy(update={"relation_checks": ()}), None).errors == ("relation_checkpoint_mismatch",)
    for fields in ({}, {"图纸": NonEmptyExpect()}, {"图纸": replace(criterion, target_side="left")}, {"图纸": replace(criterion, authority_side=None)}):
        assert verify(proof, fields).errors == ("relation_comparison_mismatch",)
    flipped = relation.model_copy(update={"authority_side": "right"})
    forged = ClauseProof(outcomes=(Violated(defect=flipped.violation()),), relation_checks=(flipped,))
    assert verify(forged, declared).errors == ("relation_comparison_mismatch",)
