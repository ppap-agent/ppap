"""Compose conditions over already-read facts; no document access or customer routing."""

from __future__ import annotations

from dataclasses import replace

from audit.clauses import Verdict, VerdictStatus, required_status
from audit.contracts import EvidenceSource, MissingFieldPoint, MissingRequiredField


def require(condition: bool | None, *, passed: str, failed: str, unknown: str) -> Verdict:
    """Give one three-valued condition the three reasons written by its clause."""
    if condition is True:
        return Verdict("PASS", passed, None, assertions=1)
    if condition is False:
        return Verdict("NG", failed, None, assertions=1)
    return Verdict("UNABLE", unknown, None, assertions=0)


def require_field(present: bool | None, *, field: str, checked_at: EvidenceSource, point_id: str | None = None, passed: str, failed: str, unknown: str) -> Verdict:
    """Require a field at a fully checked original location; unknown presence is not absence."""
    result = require(present, passed=passed, failed=failed, unknown=unknown)
    if present is False:
        return replace(
            result,
            field_findings=(MissingRequiredField(field=field, checked_at=checked_at),),
            diagnostic_points=(MissingFieldPoint(point_id=point_id, field=field, sources=(checked_at,)),) if point_id else (),
            diagnostic_complete=bool(point_id),
        )
    return result


def rule_all(*findings: Verdict, passed: str | None = None) -> Verdict:
    """Conjoin requirements read in one clause scope; retain all proved failures.

    Children carry local field findings. Attach clause-wide evidence, supply
    obligations and other output metadata at the clause boundary, after combining.
    An empty or unresolved set of requirements does not prove compliance.
    """
    if not findings:
        return Verdict("UNABLE", "未核实任何适用检查项，不能判为通过。", None, assertions=0)
    _conditions(findings)
    status = required_status(*findings)
    counts = [finding.assertions for finding in findings]
    assertions = None if None in counts else sum(count for count in counts if count is not None)
    if status == "PASS" and passed is not None:
        return Verdict("PASS", passed, None, assertions=assertions)
    reasons = [finding.reason.rstrip("。") for finding in findings if finding.reason and (status == "PASS" or finding.status != "PASS")]
    field_findings = tuple(point for finding in findings if finding.status == "NG" for point in finding.field_findings)
    relevant = [finding for finding in findings if finding.status not in {"PASS", "NA"}]
    points = tuple(point for finding in relevant for point in finding.diagnostic_points)
    return Verdict(
        status,
        "；".join(reasons) + ("。" if reasons else ""),
        None,
        assertions=assertions,
        field_findings=field_findings,
        diagnostic_points=points,
        diagnostic_complete=bool(relevant) and all(finding.diagnostic_complete for finding in relevant),
    )


def _conditions(findings: tuple[Verdict, ...]) -> None:
    for finding in findings:
        if replace(finding, assertions=None, field_findings=(), diagnostic_points=(), diagnostic_complete=False) != Verdict(finding.status, finding.reason, None):
            raise ValueError("rule composition expects conditions without separate output metadata")


def rule_any(*alternatives: Verdict, passed: str | None = None) -> Verdict:
    """Require one applicable alternative, never assign a failed alternative as an independent obligation."""
    if not alternatives:
        return Verdict("UNABLE", "未核实任何可选条件。", None, assertions=0)
    _conditions(alternatives)
    counts = [branch.assertions for branch in alternatives]
    assertions = None if None in counts else sum(count for count in counts if count is not None)
    applicable = [branch for branch in alternatives if branch.status != "NA"]
    if not applicable:
        return Verdict("NA", "备选条件均不适用。", None, assertions=assertions)
    if met := next((branch for branch in applicable if branch.status == "PASS"), None):
        return Verdict("PASS", passed or met.reason, None, assertions=assertions)
    unresolved = [branch for branch in applicable if branch.status in {"UNABLE", "ERR"}]
    if unresolved:
        unresolved_status: VerdictStatus = "ERR" if any(branch.status == "ERR" for branch in unresolved) else "UNABLE"
        # Alternatives are not independently required: expose uncertainty, never a supplier action.
        return Verdict(unresolved_status, "备选条件尚未核实：" + "；".join(branch.reason for branch in unresolved), None, assertions=assertions)
    if len(applicable) == 1:
        return replace(applicable[0], assertions=assertions)
    return Verdict("NG", "以下条件至少满足一项；目前均不满足：" + "；".join(branch.reason for branch in applicable), None, assertions=assertions)
