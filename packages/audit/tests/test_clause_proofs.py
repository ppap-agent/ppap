from decimal import Decimal
from fractions import Fraction

import pytest
from audit.checker_core import PairObservation, ProofChecker, ScalarObservation, review_observations, verify_fact_answer_proof
from audit.contracts import EvidenceSource, proof_result_fields
from audit.fact_questions import BooleanFactEvaluation, FactQuestion, fingerprint
from audit.models import ExcelCell, ExcelRange
from audit.proofs import (
    BlockedGap,
    BoundsCriterion,
    ClauseProof,
    ConflictDefect,
    EqualsExpect,
    InBoundsExpect,
    InSetExpect,
    Met,
    NonEmptyExpect,
    NotApplicable,
    NumericInterval,
    ReadScope,
    RelationCriterion,
    RuleGap,
    ScopeDefect,
    SupplyDefect,
    TargetDefect,
    Undetermined,
    UnreadGap,
    ValueComparison,
    Violated,
    proof_all,
    proof_any,
)
from audit.tools.audit_ir import MissingSlot, Read, Unread, check_scalar, is_blank_token
from audit.tools.quantity_ir import TextAt, format_amount, parse_spec, same_spec_text
from pydantic import ValidationError

RULE = "结果必须填写有效值。"
VERSIONS = {"target", "reference"}


@pytest.mark.parametrize(("lo", "hi", "expected"), [(9, 9, True), (10, 10, False), (9, 10, None), (6, 8, None), (6, 7, False)])
def test_measurement_must_be_wholly_in_or_wholly_out_to_decide(lo, hi, expected):
    allowed = BoundsCriterion(unit="N", lower=Decimal(8), upper=Decimal(10), upper_inclusive=False)
    assert allowed.holds(NumericInterval(unit="N", lower=Decimal(lo), upper=Decimal(hi))) is expected
    assert allowed.holds(NumericInterval(unit="kg", lower=Decimal(lo), upper=Decimal(hi))) is None


def cell(excerpt, *, version="target", address="A1", kind="structure"):
    return EvidenceSource(file_version_id=version, kind=kind, locator=ExcelCell(sheet="Sheet", cell=address), excerpt=excerpt)


def check_proof(proof, text_reader=None):
    return ProofChecker.check_evidence(proof, target_version="target", allowed_versions=VERSIONS, rule_text=RULE, text_reader=text_reader)


@pytest.mark.parametrize(("mark", "status"), [("OK", "PASS"), ("n g", "NG"), ("", "UNABLE"), ("待签", "UNABLE")])
def test_review_disposition_requires_an_explicit_mark(mark, status):
    criterion = InSetExpect(allowed=("OK",), rejected_tokens=("NG", "NOK"), case_insensitive=True)
    original = cell(mark)
    baseline = check_scalar(Unread("待核签署结果", original), criterion, point_id="result", field="结果", rule_quote=RULE)
    observation = ScalarObservation(point_id="result", excerpt=mark)
    proof = review_observations(baseline, (observation,), lambda *_: mark)
    assert proof.status == status
    assert criterion.is_violated_by(mark) == (status == "NG")
    assert baseline.target_checks[0].accepts(mark) == (status == "PASS")
    with pytest.raises(ValueError, match="excerpt_mismatch"):
        review_observations(baseline, (observation,), lambda *_: "未提交的其他值")


@pytest.mark.parametrize("pending", ["待签", ""])
def test_review_accepts_one_confirmed_result_and_keeps_the_other_unresolved(pending):
    criterion = InSetExpect(allowed=("OK",), rejected_tokens=("NG", "NOK"), case_insensitive=True)
    originals = {"F3": "OK", "F4": pending}
    sources = tuple(cell(value, address=address) for address, value in originals.items())
    checks = [check_scalar(Unread("待核签署结果", source), criterion, point_id=source.locator.cell, field="结果", rule_quote=RULE) for source in sources]
    frozen = proof_all(*checks, scope=ReadScope(total=2, checked=0, searched_sources=sources))

    def read(version, locator):
        return originals[locator.cell]

    observed = [ScalarObservation(point_id=address, excerpt=value) for address, value in originals.items()]
    reviewed = review_observations(frozen, observed, read)
    checked = ProofChecker.check_evidence(reviewed, target_version="target", allowed_versions=VERSIONS, rule_text=RULE, text_reader=read, review_of=frozen)
    assert checked.ok, checked.errors
    assert reviewed.status == "UNABLE" and reviewed.scope.checked == 1
    assert [g.point_id for g in reviewed.scope.unread] == ["F4"]
    assert any(isinstance(o, Met) and sources[0] in o.witnesses for o in reviewed.outcomes)


@pytest.mark.parametrize("mark", ["OK", "NG", "免检"])
def test_review_cannot_create_a_new_read_gap_for_an_explicit_disposition(mark):
    criterion = InSetExpect(allowed=("OK",), rejected_tokens=("NG",), exempt_tokens=("免检",))
    source = cell(mark)
    frozen = check_scalar(Unread("待核签署结果", source), criterion, point_id="result", field="结果", rule_quote=RULE)
    proposed = check_scalar(Unread("结果无法识别", source), criterion, point_id="result", field="结果", rule_quote=RULE)
    checked = ProofChecker.check_evidence(proposed, target_version="target", allowed_versions=VERSIONS, rule_text=RULE, text_reader=lambda *_: mark, review_of=frozen)
    assert not checked.ok


def test_a_formula_without_a_cached_value_locates_a_gap_but_cannot_witness_a_conclusion(tmp_path):
    from audit.checker_core import proof_text_reader
    from openpyxl import Workbook

    path = tmp_path / "request.xlsx"
    book = Workbook()
    book.active["A1"] = '=IF(B1="OK",1,0)'
    book.active["B2"] = "#DIV/0!"
    book.save(path)
    book.close()
    reader = proof_text_reader({"target": path})
    source = cell("")

    def gap(site):
        return Undetermined(gap=UnreadGap(point_id="result", scope_label="计算结果", reason="公式没有缓存结果", sources=(site,)))

    assert check_proof(ClauseProof(outcomes=(gap(source),)), reader).ok
    error = cell("#DIV/0!", address="B2")
    assert check_proof(ClauseProof(outcomes=(gap(error),)), reader).ok
    for unsupported in (
        ClauseProof(outcomes=(gap(cell("#REF!", address="B2")),)),
        ClauseProof(outcomes=(gap(error), Met(witnesses=(error,), summary="计算结果合格"))),
        ClauseProof(outcomes=(gap(cell("", address="Z99")),)),
        ClauseProof(outcomes=(gap(cell("OK")),)),
        ClauseProof(outcomes=(gap(source), Met(witnesses=(source,), summary="计算结果合格"))),
    ):
        assert not check_proof(unsupported, reader).ok


def target_defect(expect, actual, *, quote=RULE, source=None, point_id="result"):
    return TargetDefect(point_id=point_id, field="结果", source=source or cell(actual), actual=actual, expect=expect, rule_quote=quote)


def violated(defect):
    return ClauseProof(outcomes=(Violated(defect=defect),))


def test_l02_clauses_use_opposite_blank_policies_for_the_same_observation():
    observed = Read(raw="/", source=cell("/"))
    required = check_scalar(observed, NonEmptyExpect(blank_tokens=("/",)), point_id="L02:1", field="参数", rule_quote=RULE)
    allowed = check_scalar(observed, NonEmptyExpect(), point_id="L02:2", field="参数", rule_quote=RULE)
    assert required.status == "NG"
    (defect,) = required.proof_points()
    assert isinstance(defect, TargetDefect)
    assert defect.expect == NonEmptyExpect(blank_tokens=("/",))
    assert defect.source is observed.source
    assert allowed.status == "PASS"
    assert allowed.outcomes == (Met(witnesses=(observed.source,), summary="参数符合条款要求"),)
    assert check_proof(required, lambda version, locator: "/").ok
    assert check_proof(allowed, lambda version, locator: "/").ok


@pytest.mark.parametrize("value", [0, False, "NA", "待定", "/"])
def test_reading_preserves_unvalued_tokens(value):
    observed = Read(raw=value, source=cell(str(value)))
    assert observed.raw is value
    assert not is_blank_token(observed.raw)
    assert is_blank_token(observed.raw, blank_tokens=(str(value),))
    assert is_blank_token(None)
    assert is_blank_token(" \t")


def test_read_helpers_compare_policy_and_report_missing_or_unread_slots():
    source, authority = cell(" A ", address="B2"), cell("a", version="reference")
    assert check_scalar(Read(" A ", source), InSetExpect(allowed=("a",), case_insensitive=True), point_id="set", field="类别", rule_quote=RULE).status == "PASS"
    assert check_scalar(Read(" A ", source), InSetExpect(allowed=("b",), exempt_tokens=("a",), case_insensitive=True), point_id="set", field="类别", rule_quote=RULE).status == "NA"
    assert check_scalar(Read("/", cell("/")), InSetExpect(allowed=("b",), blank_tokens=("/",)), point_id="set", field="类别", rule_quote=RULE).status == "NG"
    comparison = check_scalar(
        Read(" A ", source), EqualsExpect(authority_value="a", authority_source=authority, authority_role="图纸", case_insensitive=True), point_id="equal", field="类别", rule_quote=RULE
    )
    assert comparison.status == "PASS" and comparison.cited_sources() == (source, authority)
    assert check_scalar(Read("2 N", cell("2 N")), BoundsCriterion(unit="N", lower=Decimal(3)), point_id="value", field="力", rule_quote=RULE).status == "NG"
    assert check_scalar(Read("3 N", cell("3 N")), BoundsCriterion(unit="N", lower=Decimal(3)), point_id="value", field="力", rule_quote=RULE).status == "PASS"
    assert check_scalar(Read("3 kN", cell("3 kN")), BoundsCriterion(unit="N", lower=Decimal(3)), point_id="value", field="力", rule_quote=RULE).status == "UNABLE"
    missing = check_scalar(MissingSlot(ReadScope(total=3, checked=3, searched_sources=(source,))), NonEmptyExpect(), point_id="missing", field="结果列", rule_quote=RULE)
    assert missing.status == "NG" and isinstance(missing.proof_points()[0], ScopeDefect)
    unread = check_scalar(Unread("公式未计算", source), NonEmptyExpect(), point_id="unread", field="结果列", rule_quote=RULE)
    assert unread.status == "UNABLE" and unread.proof_points()[0].kind == "unread_gap"


def test_a_and_b_or_c_and_scope_coverage():
    a = ClauseProof(outcomes=(Met(witnesses=(cell("yes", address="A1"),)),))
    b = ClauseProof(outcomes=(Met(witnesses=(cell("yes", address="B1"),)),))
    bad_a = violated(target_defect(NonEmptyExpect(), "", point_id="a", source=cell("", address="A1")))
    bad_b = violated(target_defect(NonEmptyExpect(), "", point_id="b", source=cell("", address="B1"))).model_copy(update={"scope": ReadScope(total=1, checked=1)})
    bad_c = violated(target_defect(NonEmptyExpect(), "", point_id="c", source=cell("", address="C1"))).model_copy(update={"scope": ReadScope(total=2, checked=2)})
    gap = UnreadGap(point_id="open", scope_label="备选项", reason="原件字迹模糊")
    open_branch = ClauseProof(outcomes=(Undetermined(gap=gap),))

    def either(*branches):
        return proof_any(*branches, point_id="alternatives", requirement="提交任一批准件", rule_quote=RULE)

    satisfied = proof_all(a, either(b, bad_c))
    assert satisfied.status == "PASS"
    assert satisfied.proof_points() == ()
    assert satisfied.cited_sources() == (cell("yes", address="A1"), cell("yes", address="B1"))
    pending = proof_all(a, either(bad_b, open_branch))
    assert pending.status == "UNABLE" and pending.proof_points() == (gap,)
    rejected = proof_all(a, either(bad_b, bad_c))
    (defect,) = rejected.proof_points()
    assert rejected.status == "NG" and isinstance(defect, ScopeDefect)
    assert (defect.scope.total, defect.scope.checked) == (3, 3)
    assert defect.sources == (cell("", address="B1"), cell("", address="C1"))
    assert check_proof(rejected).ok
    mixed = proof_all(bad_a, open_branch, scope=ReadScope(total=1, checked=1), notes=("需复核剩余备选项",))
    assert mixed.status == "NG" and mixed.proof_points() == (*bad_a.proof_points(), gap)
    assert mixed.scope.unread == (gap,) and not mixed.scope.is_complete
    with_exemption = proof_all(mixed, ClauseProof(outcomes=(NotApplicable(basis="无对应图纸"),)))
    assert with_exemption.status == "NG" and "无对应图纸" in with_exemption.derive_reason()
    assert with_exemption.proof_points() == mixed.proof_points()
    assert "原件字迹模糊" in mixed.derive_reason()
    assert mixed.derive_reason().endswith("需复核剩余备选项。")

    unread_c = bad_c.model_copy(update={"scope": ReadScope(total=2, checked=1, unread=(gap,))})
    # The known counterexample rules out c, even if other fields of c are unread.
    assert either(bad_b, unread_c).status == "NG"
    assert all(point.kind == "scope_defect" for point in either(bad_b, unread_c).proof_points())
    # If the search for alternatives itself is incomplete, an unexamined alternative may still pass.
    partial = proof_any(bad_b, bad_c, point_id="alternatives", requirement="提交任一批准件", rule_quote=RULE, scope=unread_c.scope)
    assert partial.status == "UNABLE" and partial.proof_points() == (gap,)
    assert proof_any(bad_b, point_id="one", requirement="提交任一批准件", rule_quote=RULE, scope=unread_c.scope).status == "UNABLE"
    for candidates in ((a,), (a, bad_c)):
        witness = proof_any(*candidates, point_id="approval", requirement="提交任一批准件", rule_quote=RULE, scope=unread_c.scope)
        assert witness.status == "PASS" and witness.cited_sources() == a.cited_sources()
    na = ClauseProof(outcomes=(NotApplicable(basis="当前工序豁免"),))
    assert either(na, na).status == "NA"
    exempt = ClauseProof(outcomes=(NotApplicable(basis="供应商获得豁免", witnesses=(cell("豁免"),)),))
    combined = either(exempt, bad_c)
    assert "供应商获得豁免" in combined.derive_reason() and cell("豁免") in combined.cited_sources()
    assert combined.status == "NG"
    assert proof_all(a, ClauseProof(outcomes=())).status == "ERR"


@pytest.mark.parametrize(("a", "b", "expected"), [("1.50", "1.20", "PASS"), ("1.20", "1.50", "PASS"), ("1.20", "1.25", "NG")])
def test_declared_disjunction_accounts_for_the_two_alternatives_and_keeps_the_decisive_predicate(tmp_path, a, b, expected):
    from audit.proofs import BoundsCriterion
    from audit.tools.audit_ir import check_scalar

    limit = BoundsCriterion(unit="无量纲", lower=Decimal("1.33"), lower_inclusive=False)
    args = dict(point_id="alternatives", requirement=RULE, rule_quote=RULE)
    left = check_scalar(Read(a, cell(a)), limit, point_id="OP10", field="Cpk", rule_quote=RULE)
    right = check_scalar(Read(b, cell(b, address="B1")), limit, point_id="OP20", field="Cpk", rule_quote=RULE)
    result = proof_all(proof_any(left, right, **args), ClauseProof(outcomes=(Met(witnesses=(cell("记录", address="C1"),)),)))
    assert result.status == expected
    proof = ClauseProof.model_validate_json(result.model_dump_json())
    assert proof.fact_evaluation is None and proof.composition is not None
    assert {c.point_id for c in proof.evaluated_checkpoints()} == {"OP10", "OP20"}
    actual = {"A1": a, "B1": b, "C1": "记录"}
    assert check_proof(proof, lambda _, loc: actual[loc.cell]).ok
    if expected == "PASS":
        winner = "OP10" if a == "1.50" else "OP20"
        assert [c.point_id for c in proof.target_checks] == [winner]
        loser_address = "B1" if winner == "OP10" else "A1"
        replacement = check_scalar(
            Read(actual[loser_address], cell(actual[loser_address], address=loser_address)), limit, point_id="OP20" if winner == "OP10" else "OP10", field="Cpk", rule_quote=RULE
        )
        revised = ProofChecker.check_evidence(replacement, target_version="target", allowed_versions=VERSIONS, rule_text=RULE, text_reader=lambda _, loc: actual[loc.cell], review_of=proof)
        assert not revised.ok
    else:
        assert [p.point_id for p in proof.proof_points()] == ["alternatives"]
    # An intact original cannot be made to support an altered result by hiding it inside an OR.
    actual["A1"] = "2.00"
    assert not check_proof(proof, lambda _, loc: actual[loc.cell]).ok


def test_discarded_disjunction_cannot_excuse_a_missing_required_process(tmp_path, monkeypatch):
    from audit.proofs import BoundsCriterion
    from audit.tools.audit_ir import check_scalar
    from documents.original import Original

    limit = BoundsCriterion(unit="无量纲", lower=Decimal("1.33"), lower_inclusive=False)

    from audit.checkers.li.L06.checker import clause_1

    def discard(*args):
        op10 = check_scalar(Read("1.50", cell("1.50")), limit, point_id="OP10", field="Cpk", rule_quote=RULE)
        op20 = check_scalar(Read("1.20", cell("1.20", address="B1")), limit, point_id="OP20", field="Cpk", rule_quote=RULE)
        proof_any(op10, op20, point_id="either", requirement=RULE, rule_quote=RULE)
        return op10

    monkeypatch.setattr("audit.clauses._derive", discard)
    assert clause_1(Original("target", tmp_path / "target.xlsx")).status == "ERR"


def test_exempt_alternatives_keep_both_frozen_predicates():
    def waive(field, address):
        return check_scalar(Read("免检", cell("免检", address=address)), InSetExpect(allowed=("批准",), exempt_tokens=("免检",)), point_id=field, field=field, rule_quote=RULE)

    proof = proof_any(waive("签字", "A1"), waive("盖章", "B2"), point_id="approval", requirement=RULE, rule_quote=RULE)
    assert proof.status == "NA" and proof.fact_evaluation is None
    assert [check.point_id for check in proof.target_checks] == ["签字", "盖章"]
    assert check_proof(proof, lambda *_: "免检").ok
    assert not check_proof(proof, lambda _, loc: "免检" if loc.cell == "A1" else "待定").ok


def test_confirmation_keeps_the_numeric_check_of_the_satisfied_branch():
    scalar = check_scalar(Read("1.50", cell("1.50")), BoundsCriterion(unit="无量纲", lower=Decimal("1.33")), point_id="OP10", field="Cpk", rule_quote=RULE)
    question = FactQuestion(file_version_id="target", field="批准", prompt="是否有客户批准？", answer_type="boolean", locator=cell("", address="B2").locator)
    waiting = ClauseProof(
        outcomes=(Undetermined(gap=UnreadGap(point_id="批准", scope_label="批准", reason="待核")),),
        fact_questions=(question,),
        fact_evaluation=BooleanFactEvaluation(file_version_id="target", facts={"批准": None}, description="客户批准"),
    )
    bad = check_scalar(Read("", cell("", address="C1")), NonEmptyExpect(), point_id="另一证据", field="另一证据", rule_quote=RULE)
    baseline = proof_any(proof_all(scalar, waiting), bad, point_id="any", requirement=RULE, rule_quote=RULE)
    assert baseline.status == "UNABLE" and baseline.fact_evaluation is not None
    verified = verify_fact_answer_proof(baseline, {"批准": True}, target_version="target", allowed_versions=VERSIONS, rule_text=RULE)
    assert verified.ok, verified.errors
    proof = verified.proof
    assert proof.status == "PASS" and not proof.fact_questions and proof.fact_evaluation is None
    assert proof.target_checks == scalar.target_checks
    assert {c.point_id for c in proof.evaluated_checkpoints()} == {"OP10", "另一证据"}


def test_positive_or_cannot_drop_witness_value_check():
    real = cell("1.20")
    claimed = check_scalar(Read("1.50", real), BoundsCriterion(unit="无量纲", lower=Decimal("1.33")), point_id="OP10", field="Cpk", rule_quote=RULE)
    still_unread = ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="approval", scope_label="批准", reason="未读")),))
    chosen = proof_any(claimed, still_unread, point_id="either", requirement=RULE, rule_quote=RULE)
    assert chosen.status == "PASS"
    assert "checkpoint_not_satisfied" in check_proof(chosen, lambda *_: "1.20").errors


def test_composition_preserves_the_only_branch_and_incomplete_child_reads():
    source = cell("OP10")
    passed = check_scalar(Read("OP10", source), NonEmptyExpect(), point_id="process", field="工序", rule_quote=RULE)
    receipt = ReadScope(total=2, checked=1, searched_sources=(source,))
    pending = passed.model_copy(update={"scope": receipt})
    args = dict(point_id="approval", requirement="提交任一批准件", rule_quote=RULE)
    assert proof_any(passed, **args) == passed
    assert proof_any(pending, **args) == pending

    failed = violated(target_defect(NonEmptyExpect(), ""))
    alternative = proof_any(failed, pending, **args)
    assert alternative.status == "UNABLE"
    assert alternative.scope == receipt and source in alternative.cited_sources()
    outer = ReadScope(total=1, checked=1, searched_sources=(cell("审批", address="B1"),))
    assert proof_all(pending, scope=outer).status == "UNABLE"
    # Counting the same located receipt twice cannot establish further coverage.
    assert proof_all(pending, pending.model_copy(deep=True)).scope == receipt


@pytest.mark.parametrize("left,right", [("0.1 mm", "0.10 mm"), ("100 μm", "0.1 mm"), ("待定", "0.1 mm")])
def test_specification_conflict_requires_comparable_unequal_inscriptions(left, right):
    values = dict(
        point_id="dimension",
        field="尺寸",
        left_role="图纸",
        right_role="报告",
        left_source=cell(left),
        right_source=cell(right, address="B1"),
        left_value=left,
        right_value=right,
    )
    with pytest.raises(ValidationError, match="conflict_requires_distinct_roles_and_values"):
        ConflictDefect(comparison="specification", **values)
    # String identifiers keep their original representation.
    assert ConflictDefect(**values).comparison == "text"


def test_independent_reads_preserve_both_empty_scope_reasons_and_the_unread_location():
    first, second, pending = cell("无量检具"), cell("无委外工序", address="A2"), cell("", address="B1")
    gap = UnreadGap(point_id="process", scope_label="工序", reason="公式没有缓存值", sources=(pending,))
    combined = ReadScope.combine(
        ReadScope(total=0, checked=0, empty_basis=first.excerpt, searched_sources=(first,)),
        ReadScope(total=0, checked=0, empty_basis=second.excerpt, searched_sources=(second,)),
        ReadScope(total=1, checked=0, unread=(gap,), searched_sources=(pending,)),
    )
    assert combined == ReadScope(total=1, checked=0, unread=(gap,), empty_basis="无量检具；无委外工序", searched_sources=(first, second, pending))


def test_empty_scope_requires_basis_for_pass_and_unread_cannot_prove_absence():
    source = cell("适用范围为空")
    with_basis = ReadScope(total=0, checked=0, empty_basis="本工序没有适用记录", searched_sources=(source,))
    assert ClauseProof(outcomes=(NotApplicable(basis=str(with_basis.empty_basis)),), scope=with_basis).status == "NA"
    passed = ClauseProof(outcomes=(Met(witnesses=(source,)),), scope=with_basis)
    assert passed.status == "PASS" and passed.cited_sources() == (source,)
    assert passed.model_copy(update={"scope": ReadScope(total=0, checked=0)}).status == "ERR"
    with pytest.raises(ValidationError, match="empty_scope_basis_required"):
        ReadScope(total=0, checked=0, empty_basis="  ")
    with pytest.raises(ValidationError, match="read_scope_checked_exceeds_total"):
        ReadScope(total=1, checked=2)
    with pytest.raises(ValidationError):
        ReadScope(total=True, checked=0)
    with pytest.raises(ValidationError, match="scope_defect_requires_complete_read_scope"):
        ScopeDefect(
            point_id="missing",
            requirement="该工序有作业文件",
            observation="未找到",
            rule_quote=RULE,
            scope=ReadScope(total=1, checked=1, unread=(UnreadGap(point_id="page", scope_label="工序", reason="有一页未读"),)),
            sources=(source,),
        )


@pytest.mark.parametrize(
    ("expect", "bad", "good"),
    [
        (NonEmptyExpect(blank_tokens=("/",)), "/", "X"),
        (InSetExpect(allowed=("A B",), case_insensitive=True), "X", "ab"),
        (InBoundsExpect(value=Decimal("5"), unit="N", lower=Decimal("5"), lower_inclusive=False), "5 N", "6 N"),
        (EqualsExpect(authority_value="A B", authority_source=cell("A B", version="reference"), authority_role="设计图纸"), "C", "AB"),
    ],
)
def test_target_predicates_prove_only_actual_violations(expect, bad, good):
    proof = violated(target_defect(expect, bad))
    assert check_proof(proof).ok
    assert ClauseProof.model_validate_json(proof.model_dump_json()) == proof
    with pytest.raises(ValidationError, match="target_expect_not_violated"):
        target_defect(expect, good)


def test_bounds_reject_missing_empty_nonfinite_and_in_range_claims():
    with pytest.raises(ValidationError, match="target_bound_required"):
        InBoundsExpect(value=Decimal(3), unit="N")
    with pytest.raises(ValidationError, match="target_bounds_empty"):
        InBoundsExpect(value=Decimal(3), unit="N", lower=Decimal(2), upper=Decimal(2), upper_inclusive=False)
    with pytest.raises(ValidationError, match="target_expect_not_violated"):
        InBoundsExpect(value=Decimal(3), unit="N", lower=Decimal(2))
    with pytest.raises(ValidationError):
        InBoundsExpect(value=Decimal("Infinity"), unit="N", lower=Decimal(2))
    with pytest.raises(ValidationError, match="target_and_authority_require_distinct_locations"):
        target_defect(EqualsExpect(authority_value="A", authority_source=cell("A"), authority_role="图纸"), "B")


def test_host_checks_nested_sources_duplicate_points_and_blank_original():
    target, authority, header = cell("Z"), cell("A", version="reference"), cell("类别", address="B1")
    expr = EqualsExpect(authority_value="A", authority_source=authority, authority_role="图纸")
    defect = target_defect(expr, "Z", source=target).model_copy(update={"unit_sources": (header,)})
    nested = cell("已查找", address="C1")
    proof = violated(defect).model_copy(update={"scope": ReadScope(total=1, checked=1, searched_sources=(target, nested))})
    assert proof.cited_sources() == (target, authority, header, nested)
    originals = {(source.file_version_id, source.locator): source.excerpt for source in proof.cited_sources()}

    def read(version, locator):
        return originals.get((version, locator))

    assert check_proof(proof, read).ok
    for source in (authority, header, nested):
        key = source.file_version_id, source.locator
        originals[key] = "伪造的摘录"
        assert "excerpt_mismatch" in check_proof(proof, read).errors
        originals[key] = source.excerpt
    originals.pop(("reference", authority.locator))
    assert "locator_not_in_original" in check_proof(proof, read).errors
    duplicate = ClauseProof(outcomes=(Violated(defect=defect), Undetermined(gap=UnreadGap(point_id=defect.point_id, scope_label="原件", reason="未读"))))
    assert check_proof(duplicate).errors == ("duplicate_point_id",)
    blank = violated(target_defect(NonEmptyExpect(), ""))
    assert check_proof(blank, lambda version, locator: " ").ok
    assert check_proof(blank, lambda version, locator: "真实值").errors == ("excerpt_mismatch",)
    numeric = ClauseProof(outcomes=(Met(witnesses=(cell("1.0"),)),))
    assert check_proof(numeric, lambda version, locator: "1").errors == ("excerpt_mismatch",)
    assert check_proof(numeric, lambda version, locator: "10").errors == ("excerpt_mismatch",)
    invalid_outcome = Violated(defect=defect).model_copy(update={"defect": defect.model_copy(update={"actual": "A"})})
    internally_tampered = proof.model_copy(update={"outcomes": (invalid_outcome,)})
    assert not check_proof(internally_tampered).ok


@pytest.mark.parametrize(("excerpt", "original"), [("1", "-1"), ("5", "0.5"), ("+123", "123"), ("123.0", "123")])
def test_structural_excerpt_preserves_the_original_scalar_spelling(excerpt, original):
    proof = ClauseProof(outcomes=(Met(witnesses=(cell(excerpt),)),))
    assert check_proof(proof, lambda version, locator: original).errors == ("excerpt_mismatch",)


def test_percentage_bound_cannot_reinterpret_the_original_percentage_points():
    point = target_defect(InBoundsExpect(value=Decimal("0.2"), unit="%", lower=Decimal("10")), "0.2", source=cell("20%"))
    assert check_proof(violated(point), lambda version, locator: "20%").errors == ("actual_excerpt_mismatch",)


@pytest.mark.parametrize(
    ("raw", "unit", "expected"),
    [("20 %", "%", 20), ("20%%", "%", None), ("2e1 次", "次", 20), ("2E+1分", "分", 20), ("2%次", "次", None), ("1比例", "比例", None), ("1原值", "原值", None), ("1无量纲", "无量纲", None)],
)
def test_bound_compares_only_the_declared_written_unit(raw, unit, expected):
    from audit.proofs import bound_value

    assert bound_value(raw, unit) == expected


def test_supply_and_conflict_require_frozen_evidence_and_source_identity(tmp_path):
    target = cell("P-01")
    ref = cell("图纸件号 P-02", version="reference")
    extra = cell("图纸版本 2", version="reference", address="B2")
    wrong_part = SupplyDefect(point_id="supply", mode="wrong_part", document="图纸", part_number="P-01", found_part_number="P-02", sources=(target, ref))
    assert not check_proof(violated(wrong_part)).ok
    with pytest.raises(ValidationError, match="wrong_part_requires_distinct_parts_and_source"):
        SupplyDefect(point_id="supply", mode="wrong_part", document="图纸", part_number="P-01", found_part_number=" P- 01", sources=(ref,))

    from audit.clauses import _bind_supply

    bound = _bind_supply(violated(wrong_part), tuple(sorted(VERSIONS)))
    assert bound.proof_points()[0].checked_versions == ("reference", "target")
    assert bound.cited_sources() == (target, ref)
    assert check_proof(bound).ok
    single = SupplyDefect.model_validate({**bound.proof_points()[0].model_dump(), "sources": (ref,)})
    assert "wrong_part_source_mismatch" in check_proof(violated(single)).errors
    forged = bound.proof_points()[0].model_copy(update={"part_number": "P-03"})
    assert "wrong_part_source_mismatch" in check_proof(violated(forged)).errors
    assert "wrong_part_source_mismatch" in check_proof(bound, lambda fid, _: "P-010" if fid == "target" else ref.excerpt).errors
    for original in ("图纸件号 P-020", "图纸件号 P-02-A", "图纸件号 XP-02"):
        assert "wrong_part_source_mismatch" in check_proof(bound, lambda fid, _: target.excerpt if fid == "target" else original).errors
    assert wrong_part.identifies_part("图号 DWG No.：P- 02")
    assert not wrong_part.identifies_part("参考图号 DWG No.：P- 02")
    wrong_identity = wrong_part.model_copy(update={"checked_versions": ("target", "reference"), "sources": (cell("图纸件号 P-02"), cell("P-01", version="reference"))})
    assert check_proof(violated(wrong_identity)).errors == ("wrong_part_source_mismatch",)

    disagreement = ConflictDefect(
        point_id="conflict", field="件号", left_role="当前文件", left_value="P-01", left_source=target, right_role="图纸", right_value="P-02", right_source=ref, extra_sources=(extra,)
    )
    assert check_proof(violated(disagreement)).ok
    assert violated(disagreement).cited_sources() == (target, ref, extra)
    assert check_proof(violated(disagreement.model_copy(update={"right_value": "P-03"}))).errors == ("conflict_excerpt_mismatch",)
    with pytest.raises(ValidationError, match="conflict_requires_distinct_locations"):
        ConflictDefect.model_validate({**disagreement.model_dump(), "right_source": target})


@pytest.mark.parametrize(
    ("cells", "end", "accepted"),
    [
        (("零件号/最新更改水平：", "P-01/A"), "B1", True),
        (("零件号", "P-01/A"), "B1", False),
        (("客户零件号 Customer Part Number：", "P-", "01"), "C1", True),
        (("客户零件号", "P-01", "供应商件号", "P-02"), "D1", False),
        (("客户零件号", "P-", "", "01"), "B2", False),
    ],
)
def test_replacement_uses_the_entire_declared_part_field(cells, end, accepted):
    original = "\0".join(cells)
    own = EvidenceSource(file_version_id="target", kind="structure", locator=ExcelRange(sheet="Sheet", start="A1", end=end), excerpt=" ".join(cells))
    other = cell("P-02", version="reference")
    point = SupplyDefect(point_id="part", mode="wrong_part", document="图纸", part_number="P-01", found_part_number="P-02", checked_versions=tuple(VERSIONS), sources=(own, other))
    result = check_proof(violated(point), lambda fid, _: original if fid == "target" else other.excerpt)
    assert result.ok is accepted


@pytest.mark.parametrize("has_checkpoint", [True, False])
def test_deep_review_uses_only_the_frozen_authority(has_checkpoint):
    drawing = cell("24", version="reference")
    report = cell("25")
    criterion = RelationCriterion(left_role="图纸", right_role="研究页", target_side="right", comparison=ValueComparison.TEXT, authority_side="left")
    relation = criterion.checkpoint("size", "尺寸", left=Read(drawing.excerpt, drawing), right=Read(report.excerpt, report))
    defect = relation.violation()
    assert defect.authority_side == "left" and defect.checkpoint() == relation and relation.binds(defect)
    baseline = ClauseProof(outcomes=(Violated(defect=defect),), relation_checks=(relation,) if has_checkpoint else ())
    originals = {drawing.file_version_id: drawing.excerpt, report.file_version_id: report.excerpt}

    def read(version, locator):
        return originals[version]

    def verify(proof):
        return ProofChecker.check_evidence(proof, target_version="target", allowed_versions=VERSIONS, rule_text=RULE, text_reader=read, review_of=baseline, field_criteria={"图纸": criterion})

    observation = PairObservation(point_id=relation.point_id, left_excerpt=drawing.excerpt, right_excerpt=report.excerpt)
    review = review_observations(baseline, (observation,), read)
    (confirmed,) = review.proof_points()
    assert confirmed == defect
    checked = verify(review)
    assert checked.ok, checked.errors
    assert checked.proof.relation_checks == (relation,)

    for authority in ("right", None):
        forged = defect.model_copy(update={"authority_side": authority})
        assert not relation.binds(forged)
        assert "relation_checkpoint_mismatch" in verify(review.model_copy(update={"outcomes": (Violated(defect=forged),)})).errors
        checkpoint = relation.model_copy(update={"authority_side": authority})
        assert "relation_checkpoint_mismatch" in verify(review.model_copy(update={"relation_checks": (checkpoint,)})).errors


def test_rule_and_blocked_gaps_remain_structured():
    source = cell("豁免")
    rule_gap = RuleGap(point_id="meaning", rule_quote=RULE, question="工程师是否允许该豁免？", sources=(source,))
    blocked = BlockedGap(point_id="blocked", dependency_clause_id="L02:1", dependency_point_id="sheet", sources=(source,))
    proof = ClauseProof(outcomes=(Undetermined(gap=rule_gap), Undetermined(gap=blocked)))
    assert proof.status == "UNABLE" and proof.proof_points() == (rule_gap, blocked)
    assert "L02:1" in proof.derive_reason()
    assert rule_gap.to_clarification_candidate(clause_id="L02:2") == {
        "clause_id": "L02:2",
        "point_id": "meaning",
        "rule_quote": RULE,
        "question": "工程师是否允许该豁免？",
        "sources": [source.model_dump(mode="json")],
    }
    assert check_proof(proof).ok
    assert check_proof(ClauseProof(outcomes=(Undetermined(gap=rule_gap.model_copy(update={"rule_quote": "未冻结条文"})),))).errors == ("rule_quote_not_in_clause",)


def test_only_an_undefined_criterion_becomes_a_rule_clarification():
    source = cell("OP10")
    quote = "找到过程流程图表时，由人工核对。"
    review = RuleGap(mode="review", point_id="flow", rule_quote=quote, question="请核对两表中的 OP10。", sources=(source,))
    proof = ClauseProof(outcomes=(Undetermined(gap=review),))
    assert ProofChecker.check_evidence(proof, target_version="target", allowed_versions=VERSIONS, rule_text=quote).ok
    fields = proof_result_fields(proof, source_format="xlsx", clause_id="L07:3")
    assert review.to_clarification_candidate(clause_id="L07:3") is None
    assert fields["status"] == "UNABLE" and fields["clarifications"] == []
    assert fields["suggestions"] == "本项需人工核对，请核对两表中的 OP10。"
    historical = RuleGap.model_validate({key: value for key, value in review.model_dump().items() if key != "mode"})
    assert historical.mode == "clarify"
    fields = proof_result_fields(ClauseProof(outcomes=(Undetermined(gap=historical),)), source_format="xlsx", clause_id="L07:3")
    assert fields["clarifications"] == [historical.to_clarification_candidate(clause_id="L07:3")]


def test_false_answer_activates_only_frozen_and_verified_defects():
    source = cell("", kind="visual")
    defect = target_defect(NonEmptyExpect(), "", source=source)
    question = FactQuestion(file_version_id="target", field="signature", prompt="原件已签字吗？", answer_type="boolean", locator=source.locator.model_dump(mode="json"), when_false=defect)
    evaluation = BooleanFactEvaluation(file_version_id="target", facts={"signature": None, "fixed": True}, description="签字", when_false={"signature": defect})
    proof = ClauseProof(
        outcomes=(Undetermined(gap=UnreadGap(point_id="signature", scope_label="签字", reason="需人工确认", sources=(source,))),),
        fact_questions=(question,),
        fact_evaluation=evaluation,
    )
    assert proof.status == "UNABLE"
    round_trip = ClauseProof.model_validate_json(proof.model_dump_json())
    assert round_trip.fact_questions[0].when_false == defect
    assert round_trip.fact_evaluation == evaluation
    arguments = {"target_version": "target", "allowed_versions": VERSIONS, "rule_text": RULE}
    assert verify_fact_answer_proof(proof, {}, **arguments).proof.status == "UNABLE"
    assert verify_fact_answer_proof(proof, {"signature": "false"}, **arguments).proof.status == "UNABLE"
    assert verify_fact_answer_proof(proof, {"signature": True, "fixed": False}, **arguments).proof.status == "PASS"
    failed = verify_fact_answer_proof(proof, {"signature": False}, **arguments).proof
    assert failed.status == "NG" and failed.outcomes == (Violated(defect=defect),)
    assert not verify_fact_answer_proof(proof, {"signature": False}, **{**arguments, "rule_text": "不同的条文"}).ok
    fixed = proof.model_copy(update={"fact_evaluation": evaluation.model_copy(update={"facts": {"signature": False}})})
    assert verify_fact_answer_proof(fixed, {"signature": True}, **arguments).proof.status == "UNABLE"
    structural = defect.model_copy(update={"source": cell("")})
    contradictory = proof.model_copy(update={"fact_questions": (question.model_copy(update={"when_false": structural}),)})
    assert "conflicting_fact_predicates" in verify_fact_answer_proof(contradictory, {"signature": False}, **arguments).errors
    unread = contradictory.model_copy(update={"fact_evaluation": evaluation.model_copy(update={"when_false": {}})})
    assert not verify_fact_answer_proof(unread, {"signature": False}, **arguments, text_reader=lambda version, locator: "已签字").ok
    other = question.model_copy(update={"locator": cell("", address="F2").locator})
    assert not verify_fact_answer_proof(proof.model_copy(update={"fact_questions": (other,)}), {"signature": False}, **arguments).ok
    assert "when_false" not in evaluation.model_copy(update={"when_false": {}}).model_dump()
    before = question.model_copy(update={"when_false": None}).model_dump()
    assert "when_false" not in before
    shown = {"clause_ids": ["L02:1"], "item_keys": ["item"]}
    assert fingerprint({**before, **shown}) == fingerprint({**question.model_dump(mode="json"), **shown})


def test_confirmed_facts_keep_their_own_branches_in_conjunctions_and_alternatives():
    def pending(field, address):
        source = cell("", address=address)
        missing = target_defect(NonEmptyExpect(), "", source=source).model_copy(update={"point_id": field})
        question = FactQuestion(file_version_id="target", field=field, prompt=f"{field}已签字？", answer_type="boolean", locator=source.locator, when_false=missing)
        gap = UnreadGap(point_id=f"read-{field}", scope_label=field, reason="签字待确认", sources=(source,))
        check = BooleanFactEvaluation(file_version_id="target", facts={field: None}, description=field, resolves_point=gap.point_id)
        return ClauseProof(outcomes=(Undetermined(gap=gap),), fact_questions=(question,), fact_evaluation=check)

    baseline = proof_all(pending("编制", "A2"), pending("审批", "B2"))
    baseline = ClauseProof.model_validate_json(baseline.model_dump_json())
    arguments = {"target_version": "target", "allowed_versions": VERSIONS, "rule_text": RULE}
    first = verify_fact_answer_proof(baseline, {"审批": True}, **arguments).proof
    assert first.status == "UNABLE" and [point.point_id for point in first.proof_points()] == ["read-编制"]
    assert [q.field for q in first.fact_questions] == ["编制"]
    assert ClauseProof.model_validate_json(first.model_dump_json()) == first
    assert verify_fact_answer_proof(first, {"编制": True}, **arguments).proof.status == "PASS"
    both = verify_fact_answer_proof(baseline, {"编制": True, "审批": False}, **arguments).proof
    assert both.status == "NG" and [point.point_id for point in both.proof_points()] == ["审批"]
    assert not both.fact_questions and both.fact_evaluation is None

    ambiguous = proof_all(pending("签字", "A2"), pending("签字", "B2"))
    assert "ambiguous_fact_question" in verify_fact_answer_proof(ambiguous, {"签字": True}, **arguments).errors

    either = proof_any(pending("编制", "A2"), pending("审批", "B2"), point_id="approval", requirement="编制或审批签字", rule_quote=RULE)
    either = ClauseProof.model_validate_json(either.model_dump_json())
    assert verify_fact_answer_proof(either, {"审批": True}, **arguments).proof.status == "PASS"
    incomplete = verify_fact_answer_proof(either, {"编制": False}, **arguments).proof
    assert incomplete.status == "UNABLE" and [q.field for q in incomplete.fact_questions] == ["审批"]
    assert all(isinstance(point, UnreadGap) for point in incomplete.proof_points())
    assert verify_fact_answer_proof(incomplete, {"审批": True}, **arguments).proof.status == "PASS"
    rejected = verify_fact_answer_proof(incomplete, {"审批": False}, **arguments).proof
    assert rejected.status == "NG" and len(rejected.proof_points()) == 1
    assert rejected.proof_points()[0].point_id == "approval"
    assert {source.locator.cell for source in rejected.cited_sources()} == {"A2", "B2"}

    from documents.diagnostic_actions import project_diagnostic_actions

    def actions(proof):
        semantic = {"diagnostic_schema_version": "2", "clause_id": "approval", "proof_points": [p.model_dump(mode="json") for p in proof.proof_points()]}
        check = {"finding": {"status": proof.status, "locator": {"semantic": semantic}}, "evidence": [s.model_dump(mode="json") for s in proof.cited_sources()]}
        return project_diagnostic_actions(check, visible_file_ids=VERSIONS, target_file_version_id="target")

    assert [a["action_kind"] for a in actions(incomplete)] == ["reread"]
    assert [a["kind"] for a in actions(rejected)] == ["scope_defect"]

    altered = pending("审批", "B2")
    q = altered.fact_questions[0]
    altered = altered.model_copy(update={"fact_questions": (q.model_copy(update={"when_false": q.when_false.model_copy(update={"rule_quote": "属于另一条规则"})}),)})
    forged = proof_any(pending("编制", "A2"), altered, point_id="approval", requirement="编制或审批签字", rule_quote=RULE)
    assert "rule_quote_not_in_clause" in verify_fact_answer_proof(forged, {"编制": False, "审批": False}, **arguments).errors


@pytest.mark.parametrize(("excerpt", "limit", "error"), [("1.20", "1.33", "excerpt_mismatch"), ("1.50", "1.67", "field_criterion_mismatch"), ("1.20", "1.33", None)])
def test_first_host_verifies_hidden_branches_against_original_and_frozen_criterion(tmp_path, excerpt, limit, error):
    from audit.checker_core import proof_text_reader
    from audit.proofs import BoundsCriterion
    from openpyxl import Workbook

    path = tmp_path / "original.xlsx"
    book = Workbook()
    book.active["A1"], book.active["B2"] = ("1.50" if error else "1.20"), "待确认"
    book.save(path)
    book.close()
    rule = "Cpk > 1.33 或以客户批准的记录为准"
    frozen = BoundsCriterion(unit="无量纲", lower=Decimal("1.33"), lower_inclusive=False)
    rejected = check_scalar(Read(excerpt, cell(excerpt)), BoundsCriterion(unit=frozen.unit, lower=Decimal(limit), lower_inclusive=False), point_id="OP10", field="Cpk", rule_quote=rule)
    question = FactQuestion(file_version_id="target", field="批准", prompt="此处是否有客户授权？", answer_type="boolean", locator=cell("", address="B2").locator)
    pending = ClauseProof(
        outcomes=(Undetermined(gap=UnreadGap(point_id="批准", scope_label="批准", reason="待核")),),
        fact_questions=(question,),
        fact_evaluation=BooleanFactEvaluation(file_version_id="target", facts={"批准": None}, description="客户批准"),
    )
    either = proof_any(rejected, pending, point_id="cpk-or-approval", requirement=rule, rule_quote=rule)
    baseline = proof_all(either, ClauseProof(outcomes=(Met(witnesses=(cell("待确认", address="B2"),)),)))
    assert baseline.status == "UNABLE"
    arguments = dict(target_version="target", allowed_versions={"target"}, rule_text=rule, text_reader=proof_text_reader({"target": path}), field_criteria={"Cpk": frozen})
    before = ProofChecker.check_evidence(baseline, **arguments)
    if error is not None:
        assert error in ProofChecker.check_evidence(rejected, **arguments).errors
        assert error in before.errors
    else:
        assert before.ok, before.errors
        assert verify_fact_answer_proof(before.proof, {"批准": True}, target_version="target", allowed_versions={"target"}, rule_text=rule).proof.status == "PASS"


def test_future_false_cannot_publish_a_structure_value_the_first_host_did_not_verify():
    bad = target_defect(InSetExpect(allowed=("批准",)), "拒绝", source=cell("拒绝"))
    question = FactQuestion(file_version_id="target", field="签字", prompt="是否有签字？", answer_type="boolean", locator=bad.source.locator, when_false=bad)
    waiting = ClauseProof(
        outcomes=(Undetermined(gap=UnreadGap(point_id="签字", scope_label="签字", reason="待核")),),
        fact_questions=(question,),
        fact_evaluation=BooleanFactEvaluation(file_version_id="target", facts={"签字": None}, description="客户签字"),
    )
    baseline = proof_all(waiting, ClauseProof(outcomes=(Met(witnesses=(cell("批准"),)),)))
    assert "excerpt_mismatch" in check_proof(baseline, lambda version, locator: "批准").errors


def test_pending_conjunction_cannot_swap_the_displayed_checkpoint_for_another_row():
    def reading(operation, address, value):
        return check_scalar(Read(value, cell(value, address=address)), BoundsCriterion(unit="无量纲", lower=Decimal("1.33")), point_id=operation, field="Cpk", rule_quote=RULE)

    waiting = ClauseProof(
        outcomes=(Undetermined(gap=UnreadGap(point_id="签字", scope_label="签字", reason="待核")),),
        fact_questions=(FactQuestion(file_version_id="target", field="签字", prompt="已签字？", answer_type="boolean", locator=cell("", address="B2").locator),),
        fact_evaluation=BooleanFactEvaluation(file_version_id="target", facts={"签字": None}, description="签字"),
    )
    op10, op20 = reading("OP10", "A1", "1.50"), reading("OP20", "A2", "1.20")

    def original(_version, loc):
        return {"A1": "1.50", "A2": "1.20", "B2": "待核"}[loc.cell]

    baseline = proof_all(op10, waiting)
    assert check_proof(baseline, original).ok and check_proof(op20, original).ok
    swapped = baseline.model_copy(update={"fact_evaluation": baseline.fact_evaluation.model_copy(update={"branches": (op20, waiting)})})
    assert "fact_branches_mismatch" in check_proof(swapped, original).errors


@pytest.mark.parametrize(
    ("written", "equivalent", "dimension", "amount", "canonical"),
    [
        ("1mm", "1000 μm", "length", 1, "mm"),
        ("1°", "60′", "angle", 1, "°"),
        ("1'", '60"', "angle", Fraction(1, 60), "°"),
        ("1″", '1"', "angle", Fraction(1, 3600), "°"),
        ("1kg", "1000000mg", "mass", 1000, "g"),
        ("1kN", "1000N", "force", 1000, "N"),
        ("1N·m", "1000mNm", "torque", 1, "N·m"),
        ("1N.m", "1000mN·m", "torque", 1, "N·m"),
        ("1MPa", "1000kPa", "pressure", 1_000_000, "Pa"),
        ("1bar", "100000Pa", "pressure", 100_000, "Pa"),
        ("23℃", "23°C", "temperature", 23, "°C"),
        ("1hr", "60min", "time", 3600, "s"),
        ("1s", "1000ms", "time", 1, "s"),
        ("1kV", "1000000mV", "voltage", 1000, "V"),
        ("1A", "1000mA", "current", 1, "A"),
        ("1kΩ", "1000ohm", "resistance", 1000, "Ω"),
        ("1MΩ", "1000000000mΩ", "resistance", 1_000_000, "Ω"),
        ("1MHz", "1000kHz", "frequency", 1_000_000, "Hz"),
        ("1%", "10000ppm", "ratio", 1, "%"),
    ],
)
def test_quantity_dimensions(written, equivalent, dimension, amount, canonical):
    spec = parse_spec(TextAt(written)).value
    assert spec.operands[0].key() == (dimension, Fraction(amount))
    assert same_spec_text(written, equivalent)
    assert format_amount(spec.operands[0].key()) == f"{amount} {canonical}"


@pytest.mark.parametrize(
    ("text", "form", "dimension", "op", "amount", "boundary"),
    [
        (">= 1.33", "lower_bound", "unqualified", "ge", Fraction("1.33"), "1.33"),
        ("≥ 1.67", "lower_bound", "unqualified", "ge", Fraction("1.67"), "1.67"),
        ("<= 0.5 mm", "upper_bound", "length", "le", Fraction("0.5"), "0.5 mm"),
        ("≤ 10%", "upper_bound", "ratio", "le", Fraction(10), "10%"),
        ("> 0", "lower_bound", "unqualified", "gt", Fraction(0), "0"),
        ("< 5 N", "upper_bound", "force", "lt", Fraction(5), "5 N"),
        ("Min 5 N", "lower_bound", "force", "ge", Fraction(5), "5 N"),
        ("Max 0.2 mm", "upper_bound", "length", "le", Fraction("0.2"), "0.2 mm"),
    ],
)
def test_one_sided_specifications_and_inclusivity(text, form, dimension, op, amount, boundary):
    spec = parse_spec(TextAt(text)).value
    assert spec.form == form and spec.bounds() is None
    assert spec.one_sided() == (dimension, op, amount)
    boundary_quantity = parse_spec(TextAt(boundary), bare=True).value.operands[0]
    assert spec.satisfied_by(boundary_quantity) is (op in {"ge", "le"})
    assert spec.satisfied_by(parse_spec(TextAt("10 Hz")).value.operands[0]) is None


def test_quantity_case_and_legacy_bounds_shape():
    assert parse_spec(TextAt("1mPa")).state == "unsupported_unit"
    assert parse_spec(TextAt("1MV")).state == "unsupported_unit"
    assert same_spec_text("2 mV", "2 V") is False
    assert same_spec_text("> 1", ">= 1") is False
    assert parse_spec(TextAt("1–3 mm")).value.bounds() == ("length", Fraction(1), Fraction(3))
    assert parse_spec(TextAt("2 ± 1 mm")).value.bounds() == ("length", Fraction(1), Fraction(3))


def test_freeze_published_finding_handles_schema_v2():
    from audit.checker_core import freeze_published_finding

    target_src = cell("P-02", address="B2").model_dump(mode="json") | {"filename": "target.xlsx", "role": "target"}
    auth_src = cell("P-01", version="reference", address="B2").model_dump(mode="json") | {"filename": "ref.xlsx", "role": "reference"}
    defect = TargetDefect(
        point_id="part",
        field="零件号",
        source=EvidenceSource.model_validate({k: target_src[k] for k in ("file_version_id", "kind", "locator", "excerpt")}),
        actual="P-02",
        expect=EqualsExpect(
            authority_value="P-01",
            authority_source=EvidenceSource.model_validate({k: auth_src[k] for k in ("file_version_id", "kind", "locator", "excerpt")}),
            authority_role="图纸",
        ),
        rule_quote=RULE,
    )
    proof = violated(defect)
    finding = {
        "item_key": "target:rule:L02:1",
        "status": "NG",
        "suggestions": proof.derive_reason(),
        "locator": {
            "kind": "file_version",
            "file_version_id": "target",
            "rule_item_id": "L02:1",
            "semantic": {
                "rule_version_id": "rev-1",
                "clause_id": "L02:1",
                "rule_text": RULE,
                "sources": [target_src, auth_src, cell("无关字段", address="C3").model_dump(mode="json")],
                "fact_questions": [{"field": "无关字段"}],
                "fact_evaluation": {"when_false": {}},
                "diagnostic_schema_version": "2",
                "clause_proof": proof.model_dump(mode="json"),
                "proof_points": [defect.model_dump(mode="json")],
            },
        },
    }
    frozen = freeze_published_finding(finding, references=("target", "reference"), frozen_rules={"target": ("rev-1", {"L02:1": RULE})})
    frozen_sem = frozen["locator"]["semantic"]
    assert frozen_sem["diagnostic_schema_version"] == "2"
    assert frozen_sem["sources"] == [target_src, auth_src]
    assert "fact_questions" not in frozen_sem and "fact_evaluation" not in frozen_sem
    assert "diagnostic_points" not in frozen_sem
    assert frozen_sem["proof_points"] == [defect.model_dump(mode="json")]


@pytest.mark.parametrize("forged", ["different value", "same cell", "partial value"])
def test_passing_equals_requires_a_distinct_authority_cell_with_the_actual_value(forged):
    target = cell("A")
    authority = {"different value": cell("B", version="reference"), "same cell": target, "partial value": cell("AAA", version="reference")}[forged]
    valid = check_scalar(Read("A", target), EqualsExpect(authority_value="A", authority_source=cell("A", version="reference"), authority_role="图纸"), point_id="equal", field="类别", rule_quote=RULE)
    assert check_proof(valid, lambda version, locator: "A").ok
    comparison = check_scalar(Read("A", target), EqualsExpect(authority_value="A", authority_source=authority, authority_role="图纸"), point_id="equal", field="类别", rule_quote=RULE)

    def reader(version, locator):
        return target.excerpt if version == "target" else authority.excerpt

    assert not check_proof(comparison, reader).ok


def test_required_string_criteria_cannot_be_replaced_or_omitted():
    source = cell("/")
    kwargs = dict(target_version="target", allowed_versions={"target"}, rule_text=RULE, text_reader=lambda version, locator: "/")
    for required in (NonEmptyExpect(blank_tokens=("/",)), InSetExpect(allowed=("有效",))):
        options = dict(**kwargs, field_criteria={"结果": required})
        as_present = check_scalar(Read("/", source), NonEmptyExpect(), field="结果", point_id="result", rule_quote=RULE)
        assert "field_criterion_mismatch" in ProofChecker.check_evidence(as_present, **options).errors
        assert "missing_field_checkpoint" in ProofChecker.check_evidence(ClauseProof(outcomes=as_present.outcomes), **options).errors


def test_reported_equals_defect_cannot_use_a_substring_of_an_equal_authority_cell():
    authority = cell("AAA", version="reference")
    expect = EqualsExpect(authority_value="A", authority_role="图纸", authority_source=authority)
    comparison = violated(target_defect(expect, "AAA"))
    assert not check_proof(comparison, lambda version, locator: "AAA").ok


def test_independent_criteria_on_the_same_field_compose_with_a_pending_fact():
    source = cell("Y")
    observed = Read("Y", source)
    required = check_scalar(observed, NonEmptyExpect(), point_id="filled", field="状态", rule_quote=RULE)
    allowed = check_scalar(observed, InSetExpect(allowed=("Y",)), point_id="allowed", field="状态", rule_quote=RULE)
    question = FactQuestion(file_version_id="target", field="批准", prompt="此处是否有客户授权？", answer_type="boolean", locator=cell("", address="B2").locator)
    pending = ClauseProof(
        outcomes=(Undetermined(gap=UnreadGap(point_id="批准", scope_label="批准", reason="待核")),),
        fact_questions=(question,),
        fact_evaluation=BooleanFactEvaluation(file_version_id="target", facts={"批准": None}, description="批准"),
    )
    options = dict(target_version="target", allowed_versions={"target"}, rule_text=RULE, field_criteria={"状态": (NonEmptyExpect(), InSetExpect(allowed=("Y",)))})
    checked = ProofChecker.check_evidence(proof_all(required, allowed, pending), **options)
    assert checked.ok, checked.errors
    assert "missing_field_checkpoint" in ProofChecker.check_evidence(required, **options).errors


@pytest.mark.parametrize(("other_present", "gaps", "accepted"), [(False, ("checked",), True), (True, ("checked",), False), (True, ("checked", "other"), True)])
def test_review_reopens_visual_submission_reason_only_when_all_witnesses_are_unread(other_present, gaps, accepted):
    from audit.engine.checkers.psw_visual_evidence import prove_psw_observation
    from audit.models import PdfPage

    fields = {
        name: EvidenceSource(file_version_id="target", kind="visual", locator=PdfPage(page=1, region=region), excerpt=name)
        for name, region in (("checked", (0, 100, 150, 150)), ("other", (0, 175, 150, 200)))
    }
    baseline = prove_psw_observation(7, {"submission_any_checked": Read(True, fields["checked"]), "submission_other_present": Read(other_present, fields["other"])}, rule_text=RULE)
    assert baseline.status == "PASS"
    proposed = ClauseProof(
        outcomes=tuple(Undetermined(gap=UnreadGap(point_id=name, scope_label="提交原因", reason="图像不清", sources=(fields[name].model_copy(update={"excerpt": ""}),))) for name in gaps)
    )
    checked = ProofChecker.check_evidence(proposed, review_of=baseline, target_version="target", allowed_versions=VERSIONS, rule_text=RULE, text_reader=lambda version, loc: "提交原因")
    assert checked.errors == (() if accepted else ("review_witness_still_valid",))


def test_review_can_keep_a_located_quantity_that_the_frozen_predicate_cannot_evaluate():
    raw = cell("见图")
    cp = check_scalar(Read("见图", raw), BoundsCriterion(unit="mm", lower=Decimal(1)), point_id="diameter", field="直径", rule_quote=RULE)
    assert cp.status == "UNABLE"
    checked = ProofChecker.check_evidence(cp, target_version="target", allowed_versions=VERSIONS, rule_text=RULE, text_reader=lambda version, locator: "见图", review_of=cp)
    assert checked.ok, checked.errors


@pytest.mark.parametrize("extra_witness", [False, True])
def test_a_witness_cannot_remove_a_frozen_scope_gap_at_another_location(extra_witness):
    known = cell("OP10", address="A2")
    other = cell("", address="A3")
    check = check_scalar(Read("OP10", known), NonEmptyExpect(), field="工序", point_id="process", rule_quote=RULE)
    gap = UnreadGap(point_id="process", scope_label="第二行工序", reason="未读到第二行编号", sources=(other,))
    frozen = check.model_copy(update={"scope": ReadScope(total=2, checked=1, unread=(gap,), searched_sources=(known,))})
    assert frozen.status == "UNABLE"
    candidate = proof_all(check, ClauseProof(outcomes=(Met(witnesses=(other,)),))) if extra_witness else check
    review = ProofChecker.check_evidence(
        candidate, target_version="target", allowed_versions=VERSIONS, rule_text=RULE, review_of=frozen, text_reader=lambda version, locator: {"A2": "OP10", "A3": ""}[locator.cell]
    )
    assert not review.ok


def test_two_predicates_at_one_cell_cannot_close_two_unread_sites():
    shared = cell("", address="A2")
    other = cell("", address="A3")
    first = check_scalar(Unread("待核", shared), NonEmptyExpect(), field="结果", point_id="present", rule_quote=RULE)
    second = check_scalar(Unread("待核", shared), InSetExpect(allowed=("OK",)), field="结果", point_id="allowed", rule_quote=RULE)
    gaps = (first.outcomes[0].gap, second.outcomes[0].gap)
    frozen = proof_all(first, second, scope=ReadScope(total=2, checked=0, unread=gaps, searched_sources=(shared, other)))
    proposed = ClauseProof(outcomes=(Met(witnesses=(cell("OK", address="A2"),)),))
    checked = ProofChecker.check_evidence(proposed, target_version="target", allowed_versions=VERSIONS, rule_text=RULE, text_reader=lambda version, locator: "OK", review_of=frozen)
    assert "review_scope_mismatch" in checked.errors


def test_pdf_page_proof_reads_only_the_cited_page(tmp_path, monkeypatch):
    import pymupdf
    from audit.checker_core import proof_text_reader
    from audit.models import PdfPage
    from documents.original import Original

    path = tmp_path / "report.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((30, 40), "first")
        page = pdf.new_page()
        page.insert_text((30, 40), "second")
        page.insert_text((30, 80), "invisible OCR", render_mode=3)
        pdf.save(path)

    def forbid_table_conversion(_):
        pytest.fail("a page citation must not require table reconstruction")

    monkeypatch.setattr(Original, "snapshot", property(forbid_table_conversion))
    reader = proof_text_reader({"target": path})
    assert reader.locator_exists("target", PdfPage(page=2))
    assert not reader.locator_exists("target", PdfPage(page=3))
    assert reader("target", PdfPage(page=2)).strip() == "second"
    assert reader("target", PdfPage(page=2, region=(10, 60, 240, 100))) == ""

    damaged = tmp_path / "damaged.pdf"
    damaged.write_bytes(b"damaged")
    reader = proof_text_reader({"target": damaged})
    assert not reader.locator_exists("target", PdfPage(page=1))
    assert reader("target", PdfPage(page=1)) is None


def test_pdf_citation_cannot_unmask_a_value_or_read_a_suffix_as_a_new_one(tmp_path):
    import pymupdf
    from audit.checker_core import proof_text_reader
    from audit.models import PdfPage

    path = tmp_path / "masked.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=300, height=150)
        page.insert_text((60, 50), "125")
        page.draw_rect((58, 37, 66, 55), fill=(0, 0, 0))
        page.insert_text((60, 90), "10")
        page.draw_rect((58, 77, 86, 95), fill=(0, 0, 0))
        page.insert_text((60, 90), "18", color=(1, 1, 1))
        page.insert_text((150, 50), "42")
        pdf.save(path)
    reader = proof_text_reader({"target": path})
    assert reader("target", PdfPage(page=1, region=(66, 30, 110, 62))) == ""
    assert reader("target", PdfPage(page=1, region=(45, 70, 110, 110))) == "18"
    assert sorted(reader("target", PdfPage(page=1)).split()) == ["18", "42"]


@pytest.mark.parametrize("shade", [0, 0.5, 1], ids=["black", "grey", "white"])
def test_pdf_citation_needs_contrast_at_the_value_and_not_just_elsewhere_in_the_line(tmp_path, shade):
    import pymupdf
    from audit.checker_core import proof_text_reader
    from audit.models import PdfPage
    from documents.files.printed import PrintedPage

    path = tmp_path / "contrast.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=200, height=140)
        ink = (shade,) * 3
        background = (0,) * 3 if shade else (1,) * 3
        page.draw_rect((12, 12, 151, 110), color=None, fill=background)
        page.draw_rect((19, 21, 54, 48), color=None, fill=ink)
        page.draw_rect((19, 59, 30, 93), color=None, fill=ink)
        page.insert_text((20, 40), "1.33    1.50", color=ink, fontsize=14)
        page.insert_text((20, 80), "125", color=ink, fontsize=14)
        assert page.get_pixmap(clip=pymupdf.Rect(20, 26, 53, 44)).is_unicolor
        assert not page.get_pixmap(clip=pymupdf.Rect(61, 26, 90, 44)).is_unicolor
        page.set_rotation(90)
        assert PrintedPage(page).obscured
        pdf.save(path)

    reader = proof_text_reader({"target": path})
    assert reader("target", PdfPage(page=1)).split() == ["1.50"]


def test_pdf_opaque_ink_and_transparent_margin_do_not_have_the_same_effect(tmp_path):
    from io import BytesIO

    import pymupdf
    from audit.checker_core import proof_text_reader
    from audit.models import PdfPage
    from PIL import Image, ImageDraw

    path = tmp_path / "overlays.pdf"
    layer = Image.new("RGBA", (220, 50))
    ImageDraw.Draw(layer).rectangle((4, 4, 76, 46), fill="black")
    image = BytesIO()
    layer.save(image, format="PNG")
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=200, height=160)
        for y in (40, 80, 120):
            page.insert_text((40, y), "1.50")
            page.insert_text((100, y), "5.18")
        page.insert_image((30, 25, 140, 50), stream=image.getvalue())
        page.draw_rect((30, 65, 68, 90), radius=0.2, fill=(0, 0, 0))
        page.draw_line((30, 119), (68, 113), width=18)
        page.set_rotation(90)
        pdf.save(path)

    reader = proof_text_reader({"target": path})
    assert reader("target", PdfPage(page=1)).split() == ["5.18"] * 3


@pytest.mark.parametrize("layer", ["outline", "cutout", "near_opaque", "translucent"])
def test_pdf_citation_respects_the_printed_edge_and_the_clear_interior(tmp_path, layer):
    import pymupdf
    from audit.checker_core import proof_text_reader
    from audit.models import PdfPage
    from documents.files.printed import PrintedPage

    path = tmp_path / "frame.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=200, height=140)
        page.insert_text((32, 40), "1.33")
        page.insert_text((32, 80), "1.50")
        if layer == "outline":
            page.draw_rect((16, 36, 90, 116), width=17)
        elif layer == "cutout":
            shape = page.new_shape()
            shape.draw_rect((12, 20, 110, 120))
            shape.draw_rect((25, 45, 95, 108))
            shape.finish(color=None, fill=(0, 0, 0), even_odd=True)
            shape.commit()
        else:
            page.draw_rect((17, 20, 90, 53), color=None, fill=(0, 0, 0), fill_opacity=0.999 if layer == "near_opaque" else 0.5)
        hidden = page.get_pixmap(clip=pymupdf.Rect(29, 30, 58, 43)).is_unicolor
        assert hidden == (layer != "translucent")
        assert bool(PrintedPage(page).obscured) == hidden
        pdf.save(path)

    reader = proof_text_reader({"target": path})
    expected = ["1.50"] if hidden else ["1.33", "1.50"]
    assert reader("target", PdfPage(page=1)).split() == expected


def test_pdf_print_excludes_covered_decimal_and_independent_masks_without_losing_the_gap_between_them(tmp_path):
    import pymupdf
    from audit.checker_core import proof_text_reader
    from audit.models import PdfPage

    path = tmp_path / "masked-parts.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=300, height=160)
        page.insert_text((30, 60), "1.50", fontsize=20)
        page.draw_rect((41, 56, 46.6, 62), fill=(1, 1, 1), color=None)
        page.insert_text((165, 60), "42", color=(1, 1, 1))
        for x, value in ((30, "10"), (80, "20"), (130, "30"), (180, "40")):
            page.insert_text((x, 100), value)
        group = page.new_shape()
        group.draw_rect((26, 80, 66, 110))
        group.draw_rect((126, 80, 166, 110))
        group.finish(color=None, fill=(0, 0, 0))
        group.commit()
        page.draw_line((173, 96), (216, 96), width=24)
        pdf.save(path)

    reader = proof_text_reader({"target": path})
    assert reader("target", PdfPage(page=1)).split() == ["20"]


@pytest.mark.parametrize(("region", "accepted"), [((None, None, 200.01, None), True), ((9000, 9000, 9500, 9500), False), ((0, 0, 201, 200), False), ((200, 0, 200.25, 200), False)])
def test_visual_and_structural_proofs_share_pdf_page_bounds(tmp_path, region, accepted):
    import pymupdf
    from audit.checker_core import proof_text_reader
    from audit.models import PdfPage

    path = tmp_path / "page.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page(width=200, height=200).insert_text((30, 40), "checked")
        pdf.save(path)
    reader = proof_text_reader({"target": path})
    for kind in ("structure", "visual"):
        source = EvidenceSource(file_version_id="target", kind=kind, locator=PdfPage(page=1, region=region), excerpt="checked")
        result = check_proof(ClauseProof(outcomes=(Met(witnesses=(source,)),)), reader)
        assert result.ok == accepted, result.errors
        if not accepted:
            assert "locator_not_in_original" in result.errors


def test_numeric_violation_cannot_supply_a_different_display_string():
    from audit.checker_core import _actual_matches_source

    limit = InBoundsExpect(unit="mm", lower=Decimal("3"), value=Decimal("2"))
    point = target_defect(limit, "2")
    assert _actual_matches_source(point, "2")
    changed = point.model_copy(update={"actual": "2.0000mm"})
    assert not _actual_matches_source(changed, "2")


def test_from_points_counts_only_determined_outcomes_as_checked():
    from audit.contracts import proof_result_fields

    source = cell("checked")
    blocked = BlockedGap(point_id="list-header", dependency_clause_id="SCL:2", dependency_point_id="list-columns", sources=(source,))
    unread = UnreadGap(point_id="signatures", scope_label="签署", reason="未读到印章", sources=(source,))

    with_blocked = ClauseProof.from_points((Undetermined(gap=blocked), Met(witnesses=(source,))), (source,))
    assert with_blocked.scope is not None and not with_blocked.scope.is_complete
    assert proof_result_fields(with_blocked, source_format="xlsx", clause_id="SCL:1")["scope"] == {"total": 2, "checked": 1, "unknown": 1}

    with_unread = ClauseProof.from_points((Undetermined(gap=unread), Met(witnesses=(source,))), (source,))
    assert with_unread.scope is not None and not with_unread.scope.is_complete and with_unread.scope.unread == (unread,)
    assert proof_result_fields(with_unread, source_format="xlsx", clause_id="SCL:1")["scope"] == {"total": 2, "checked": 1, "unknown": 1}


def test_unread_outcomes_and_invalidated_transcriptions_project_into_scope_checked_counts():
    from audit.contracts import proof_result_fields

    s1 = cell("A", address="A1")
    s2 = cell("B", address="A2")
    unread = UnreadGap(point_id="u2", scope_label="第二格", reason="转写不一致", sources=(s2,))

    # Direct construction with naive checked=total decrements checked for uncovered unread outcomes.
    direct = ClauseProof(outcomes=(Met(witnesses=(s1,)), Undetermined(gap=unread)), scope=ReadScope(total=2, checked=2, searched_sources=(s1, s2)))
    assert direct.scope is not None and (direct.scope.total, direct.scope.checked, direct.scope.unread) == (2, 1, (unread,))
    assert proof_result_fields(direct, source_format="xlsx")["scope"] == {"total": 2, "checked": 1, "unknown": 1}

    all_unread = ClauseProof(outcomes=(Undetermined(gap=unread),), scope=ReadScope(total=3, checked=3, searched_sources=(s1, s2)))
    assert all_unread.scope is not None and (all_unread.scope.total, all_unread.scope.checked) == (3, 0)

    # Downgrading a Met point via with_unread_points invalidates its checked coverage count too.
    initial = ClauseProof.from_points((Met(witnesses=(s1,)), Met(witnesses=(s2,))), (s1, s2))
    assert initial.scope is not None and initial.scope.is_complete
    downgraded = initial.with_unread_points((Met(witnesses=(s1,)), Undetermined(gap=unread)))
    assert downgraded.scope is not None and not downgraded.scope.is_complete
    assert proof_result_fields(downgraded, source_format="xlsx")["scope"] == {"total": 2, "checked": 1, "unknown": 1}
