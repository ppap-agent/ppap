"""Compose conditions over already-read facts; no document access or customer routing."""

from __future__ import annotations

from dataclasses import replace

from audit.clauses import Verdict, required_status
from audit.contracts import EvidenceSource, MissingRequiredField


def require(condition: bool | None, *, passed: str, failed: str, unknown: str) -> Verdict:
    """Give one three-valued condition the three reasons written by its clause."""
    if condition is True:
        return Verdict("PASS", passed, None, assertions=1)
    if condition is False:
        return Verdict("NG", failed, None, assertions=1)
    return Verdict("UNABLE", unknown, None, assertions=0)


def require_field(present: bool | None, *, field: str, checked_at: EvidenceSource, passed: str, failed: str, unknown: str) -> Verdict:
    """Require a field at a fully checked original location; unknown presence is not absence."""
    result = require(present, passed=passed, failed=failed, unknown=unknown)
    if present is False:
        return replace(result, field_findings=(MissingRequiredField(field=field, checked_at=checked_at),))
    return result


def rule_all(*findings: Verdict, passed: str | None = None) -> Verdict:
    """Conjoin requirements read in one clause scope; retain all proved failures.

    Children carry local field findings. Attach clause-wide evidence, supply
    obligations and other output metadata at the clause boundary, after combining.
    An empty or unresolved set of requirements does not prove compliance.
    """
    if not findings:
        return Verdict("UNABLE", "未核实任何适用检查项，不能判为通过。", None, assertions=0)
    for finding in findings:
        if replace(finding, assertions=None, field_findings=()) != Verdict(finding.status, finding.reason, None):
            raise ValueError("rule_all expects conditions without separate output metadata")
    status = required_status(*findings)
    counts = [finding.assertions for finding in findings]
    assertions = None if None in counts else sum(count for count in counts if count is not None)
    if status == "PASS" and passed is not None:
        return Verdict("PASS", passed, None, assertions=assertions)
    reasons = [finding.reason.rstrip("。") for finding in findings if finding.reason and (status == "PASS" or finding.status != "PASS")]
    field_findings = tuple(point for finding in findings if finding.status == "NG" for point in finding.field_findings)
    return Verdict(status, "；".join(reasons) + ("。" if reasons else ""), None, assertions=assertions, field_findings=field_findings)
