"""Risk analysis obligations."""

from __future__ import annotations

from types import MappingProxyType

from audit.checker_lib.uaes.fmea import (
    _LISTS,
    _PGQP1,
    _SCORES,
    FORMATS,
)
from audit.checker_lib.uaes.risk_analysis_rules import _HISTORY, _INITIAL_SCORE
from audit.clauses import clause
from audit.proofs import (
    FeatureLists,
    OperationSources,
    PlanFeatures,
    RequiredSearch,
    RiskScores,
)


@clause("PFMEA:1", title="经验教训引用与修改记录", formats=FORMATS, obligations=RequiredSearch("history", _HISTORY))
def require_citation_and_record() -> None:
    return None


@clause("PFMEA:2", title="S/O/D评分合理性七项", formats=FORMATS, obligations=RiskScores(roles=MappingProxyType(_SCORES), bounds=_INITIAL_SCORE))
def compare_row_values() -> None:
    return None


@clause("PFMEA:3", title="按同项目同物料范围核对特殊特性", formats=FORMATS, obligations=FeatureLists(_LISTS))
def cover_by_identity_and_keys() -> None:
    return None


@clause("PFMEA:4", title="PGQP1重要特性覆盖与一致", formats=FORMATS, obligations=PlanFeatures(_PGQP1))
def cover_by_keys() -> None:
    return None


@clause("PFMEA:5", title="PFD主工序在PFMEA中覆盖", formats=FORMATS, obligations=OperationSources(aliases=("PFD", "过程流程图（PFD）")))
def cover_by_number_and_name() -> None:
    return None
