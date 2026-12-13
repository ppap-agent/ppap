"""Process capability obligations."""

from __future__ import annotations

from audit.checker_lib.uaes.capability import (
    _DRAWING,
    FORMATS,
)
from audit.checker_lib.uaes.process_capability_rules import _COUNT_AND_CPK, _CPK, _PPK, _PPK_CHECK, _STATISTICS, PROCESS_IN_DIRECTORY, SPECIAL_IN_DIRECTORY
from audit.clauses import clause
from audit.proofs import (
    DirectoryCoverage,
    DrawingCoverage,
    PerformanceLimit,
    ProcessLimits,
    ResultsOrPlan,
)


@clause("PCE:1", title="所有能力认证报告样本数不少于125且Cpk不低于1.33", formats=FORMATS, obligations=ProcessLimits(_COUNT_AND_CPK))
def minimum_count_and_value() -> None:
    return None


@clause("PCE:2", title="所有能力认证报告Ppk不低于1.67", formats=FORMATS, obligations=PerformanceLimit(_PPK_CHECK))
def explicit_minimum_value() -> None:
    return None


@clause("PCE:3", title="能力值汇总清单及低于目标值行的反应计划", formats=FORMATS, obligations=ResultsOrPlan(_CPK, _PPK, ("plan", "note")))
def row_targets_or_plan() -> None:
    return None


@clause("PCE:4", title="过程能力报告目录覆盖PGQP1全部特殊特性", formats=FORMATS, obligations=DirectoryCoverage("special", SPECIAL_IN_DIRECTORY))
def directory_marked_records() -> None:
    return None


@clause("PCE:5", title="过程能力报告目录覆盖PGQP1全部过程特性且研究页齐套", formats=FORMATS, obligations=DirectoryCoverage("process", PROCESS_IN_DIRECTORY))
def directory_and_record_coverage() -> None:
    return None


@clause("PCE:6", title="图纸定量特殊特性纳入能力研究且规格一致", formats=FORMATS, obligations=DrawingCoverage(_DRAWING, _STATISTICS))
def complete_key_agreement() -> None:
    return None
