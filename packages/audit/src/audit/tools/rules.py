"""Three-valued condition helper over already-read facts."""

from __future__ import annotations

from audit.clauses import Verdict


def require(condition: bool | None, *, passed: str, failed: str, unknown: str) -> Verdict:
    """Give one three-valued condition the three reasons written by its clause."""
    if condition is True:
        return Verdict("PASS", passed, None)
    if condition is False:
        return Verdict("NG", failed, None)
    return Verdict("UNABLE", unknown, None)
