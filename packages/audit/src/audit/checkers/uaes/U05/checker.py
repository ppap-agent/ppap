"""Measurement system obligations."""

from __future__ import annotations

from audit.checker_lib.uaes.measurement_system_rules import (
    _CG_MINIMUM,
    _STUDIES,
    SC_REPORT,
    _study_bounds,
)
from audit.checker_lib.uaes.msa import (
    _CORE_LABEL,
    _CP,
    _LISTS,
    _PGQP1,
    FORMATS,
)
from audit.clauses import clause
from audit.proofs import (
    FeatureStudies,
    GaugeCapability,
    OutgoingStudy,
    PlanCoverage,
    PlanStudy,
)


@clause("MSA:1", title="MSA计划表五类核心字段与控制计划量具覆盖", formats=FORMATS, obligations=PlanCoverage(_CORE_LABEL, _CP))
def clause_1() -> None:
    return None


@clause("MSA:2", title="计划量具与GRR/Kappa报告匹配及报告结论与指标", formats=FORMATS, obligations=_STUDIES)
def clause_2() -> None:
    return None


@clause("MSA:3", title="PGQP1重要特性计数型量具的Kappa独立文件", formats=FORMATS, obligations=PlanStudy(_PGQP1))
def clause_3() -> None:
    return None


@clause("MSA:4", title="控制计划出货检验/GP12人为检测的Kappa独立文件", formats=FORMATS, obligations=OutgoingStudy(_CP))
def clause_4() -> None:
    return None


@clause("MSA:5", title="Cg/Cgk评定区两个指数均不低于1.33", formats=FORMATS, obligations=GaugeCapability({"Cg": _CG_MINIMUM, "Cgk": _CG_MINIMUM}))
def clause_5() -> None:
    return None


@clause("MSA:6", title="特殊特性量具的分析报告覆盖与结论", formats=FORMATS, obligations=FeatureStudies(_study_bounds(SC_REPORT), _PGQP1, _CP, _LISTS))
def clause_6() -> None:
    return None
