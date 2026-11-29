"""Compose conditions over already-read facts; no document access or customer routing."""

from __future__ import annotations

from audit.clauses import Verdict, ng, ok, required_status, unable


def require(condition: bool | None, *, passed: str, failed: str, unknown: str) -> Verdict:
    """Give one three-valued condition the three reasons written by its clause."""
    if condition is True:
        return ok(passed, None)
    if condition is False:
        return ng(failed, None)
    return unable(unknown, None)


def rule_all(*findings: Verdict, passed: str | None = None) -> Verdict:
    """Conjoin requirements read in one clause scope; retain all proved failures.

    Children are conditions, not separate audit outputs. Attach evidence, supply
    obligations and other output metadata at the clause boundary, after combining.
    An empty or unresolved set of requirements does not prove compliance.
    """
    if not findings:
        return unable("未核实任何适用检查项，不能判为通过。", None)
    for finding in findings:
        if finding != Verdict(finding.status, finding.reason, None):
            raise ValueError("rule_all expects conditions without separate output metadata")
    status = required_status(*findings)
    if status == "PASS" and passed is not None:
        return ok(passed, None)
    reasons = [finding.reason.rstrip("。") for finding in findings if finding.reason and (status == "PASS" or finding.status != "PASS")]
    return Verdict(status, "；".join(reasons) + ("。" if reasons else ""), None)
