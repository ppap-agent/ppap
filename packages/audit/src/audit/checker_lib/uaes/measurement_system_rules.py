"""Static roles and criteria for measurement system."""

from __future__ import annotations

from decimal import Decimal

from audit.proofs import (
    BoundsCriterion,
    ConditionalCriterion,
    StudyCoverage,
)

GRR_LIMIT = "%GRR > 30%"

GRR_APPROVAL = "10% < %GRR ≤ 30% 须附客户批准或整改说明方可判合格"

NDC_LIMIT = "ndc < 5 且无公差带豁免说明"

KAPPA_LIMIT = "Kappa < 0.75"

SC_REPORT = "GR&R 报告的结论合格性按数据核实"

_GRR_WITHOUT_APPROVAL = BoundsCriterion(unit="%", upper=Decimal(10))

_GRR_MAX = BoundsCriterion(unit="%", upper=Decimal(30))

_NDC_MIN = BoundsCriterion(unit="无量纲", lower=Decimal(5))

_KAPPA_MIN = BoundsCriterion(unit="无量纲", lower=Decimal("0.75"))


def _excel_percent(criterion: BoundsCriterion) -> BoundsCriterion:
    """The same percentage bound on the raw fraction stored in an Excel percentage cell."""
    return BoundsCriterion(unit="比例", upper=criterion.upper / 100 if criterion.upper is not None else None)


def _study_bounds(quote: str = "") -> dict[str, ConditionalCriterion]:
    bounds = {}
    for field, criterion, requirement in (("%GRR", _GRR_MAX, GRR_LIMIT), ("无需批准的%GRR", _GRR_WITHOUT_APPROVAL, GRR_APPROVAL), ("ndc", _NDC_MIN, NDC_LIMIT)):
        bounds[field] = ConditionalCriterion(criterion, quote or requirement)
        if criterion.unit == "%":
            bounds[field + "（百分比单元格原值）"] = ConditionalCriterion(_excel_percent(criterion), quote or requirement)
    return bounds


_REPORT_LIMITS = {
    **_study_bounds(),
    "Kappa": ConditionalCriterion(_KAPPA_MIN, KAPPA_LIMIT),
    "总体 Kappa": ConditionalCriterion(_KAPPA_MIN, KAPPA_LIMIT),
}

_STUDIES = StudyCoverage(_REPORT_LIMITS)

_CG_MINIMUM = BoundsCriterion(unit="无量纲", lower=Decimal("1.33"))
