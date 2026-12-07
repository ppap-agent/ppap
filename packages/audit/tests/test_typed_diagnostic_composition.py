"""A counterexample belongs to its obligation, not every Boolean branch that happened to fail."""

from decimal import Decimal

import pytest
from audit.clauses import Clause, Verdict, unable
from audit.contracts import AuditResultItem, EvidenceSource, MismatchPoint, OutOfRangePoint, UnreadPoint
from audit.tools.rules import require_field, rule_all, rule_any
from pydantic import ValidationError


def source(cell):
    return EvidenceSource(kind="structure", locator=f'{{"file_version_id":"current","kind":"xlsx_cell","sheet":"签署","cell":"{cell}"}}')


def field(name, cell):
    return require_field(False, field=name, point_id=name, checked_at=source(cell), passed="有", failed=f"无{name}", unknown="未核实")


@pytest.mark.parametrize(("alternative", "status"), [(Verdict("PASS", "C符合", None), "PASS"), (Verdict("UNABLE", "C未核实", None), "UNABLE")])
def test_a_and_b_or_c_does_not_order_a_repair_of_b(alternative, status):
    a = field("A", "B2")
    b = field("B", "C2")
    either = rule_any(b, alternative)
    assert either.status == status and not either.diagnostic_points
    both = rule_all(a, either)
    assert both.status == "NG" and both.diagnostic_points == a.diagnostic_points


def test_all_failed_alternatives_remain_one_disjunction_not_two_mandatory_repairs():
    either = rule_any(field("A", "B2"), field("B", "C2"))
    assert either.status == "NG" and not either.diagnostic_complete and not either.diagnostic_points
    assert rule_any().status == "UNABLE"
    assert rule_any(Verdict("NA", "未适用", None)).status == "NA"


def test_independent_gap_survives_another_violation_and_legacy_rows_stay_unmigrated():
    a = field("A", "B2")
    gap = UnreadPoint(point_id="C", sources=(source("D2"),), scope="签署日期", reason="遮挡")
    both = rule_all(a, unable("尚未读出", None, diagnostic_points=(gap,), diagnostic_complete=True))
    assert both.status == "NG" and both.diagnostic_points == (*a.diagnostic_points, gap) and both.diagnostic_complete
    final = Clause("T:1", None, None, lambda *_: both).result(both, category="审核", priority="P0")
    assert AuditResultItem.model_validate_json(final.model_dump_json()).diagnostic_points == both.diagnostic_points
    historical = AuditResultItem.model_validate(final.model_dump(exclude={"diagnostic_points", "diagnostic_complete"}))
    assert not historical.diagnostic_complete and not historical.diagnostic_points


def test_invalid_counterexamples_cannot_be_interchanged_with_observations():
    args = dict(point_id="strength", field="强度", value=Decimal("1.33"), lower=Decimal("1.33"), rule_quote="强度须大于1.33", unit="无量纲", sources=(source("A1"),))
    with pytest.raises(ValidationError):
        OutOfRangePoint(**args)
    assert OutOfRangePoint(**args, lower_inclusive=False).value == Decimal("1.33")
    a, b = source("B2"), source("C2")
    values = dict(point_id="pair", field="尺寸", expected_role="图纸", actual_role="实测", expected="1 mm", actual="2 mm")
    for sources in [(a,), (a, a)]:
        with pytest.raises(ValidationError):
            MismatchPoint(**values, sources=sources)
    with pytest.raises(ValidationError):
        MismatchPoint(**{**values, "actual": "1 mm"}, sources=(a, b))


def test_optional_witness_does_not_remove_independent_checks_or_report_full_coverage():
    from audit.tools.audit_diagnostics import condition_failure, diagnosed

    original = field("A", "A3")
    missing_source = condition_failure(point_id="other", requirement="须经批准", observation="草稿", sources=())
    assert missing_source is None
    result = diagnosed(original, missing_source, complete=True)
    assert result.status == original.status and result.reason == original.reason
    assert result.diagnostic_points == original.diagnostic_points and not result.diagnostic_complete
    assert diagnosed(original).diagnostic_complete
    assert not diagnosed(original, complete=False).diagnostic_complete


def test_visual_witness_needs_the_exact_field_and_typed_observation():
    import json

    from audit.tools.audit_diagnostics import visual_witnesses

    def observed(**changes):
        loc = dict(kind="pdf_page", page=2, fact="signature", coverage="complete", observed_value=False)
        return EvidenceSource(kind="visual", locator=json.dumps({**loc, **changes}))

    exact = observed()
    evidence = (observed(fact="seal"), observed(observed_value=0), observed(coverage="incomplete"), exact)
    assert visual_witnesses(evidence, "signature", False) == (exact,)
    assert visual_witnesses(evidence, "signature", True) == ()
