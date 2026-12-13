"""Trial approval obligations."""

from audit.checker_lib.uaes.resources.trial import (
    AREAS,
    BASELINE_KINDS,
    CHOICES,
    FLOW,
    FORMATS,
    ROLES,
)
from audit.clauses import clause
from audit.proofs import (
    TrialApproval,
)


@clause(
    "TA:1",
    title="试装单区域、流程、结论勾选、UAES签字与试装零件号",
    formats=FORMATS,
    obligations=TrialApproval(areas=AREAS, routing=FLOW, choices=CHOICES, roles=ROLES, minimum=2, baselines=BASELINE_KINDS),
)
def clause_1() -> None:
    return None
