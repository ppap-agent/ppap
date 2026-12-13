"""Static roles and criteria for process capability."""

from __future__ import annotations

from decimal import Decimal

from audit.proofs import (
    BoundsCriterion,
)

_MIN_READINGS = 125

_CPK, _PPK = Decimal("1.33"), Decimal("1.67")

_STATISTICS = ("Cpk", "Ppk")

SPECIAL_IN_DIRECTORY = "PGQP1 中全部标记为特殊特性的特性，必须出现在过程能力分析报告目录中"

PROCESS_IN_DIRECTORY = "PGQP1 中的全部过程特性，必须出现在过程能力分析报告目录中"

_COUNT_AND_CPK = {"读数次数": BoundsCriterion(unit="次", lower=Decimal(_MIN_READINGS), require_number=True), "Cpk": BoundsCriterion(unit="无量纲", lower=_CPK, require_number=True)}

_PPK_CHECK = {"Ppk": BoundsCriterion(unit="无量纲", lower=_PPK, require_number=True)}
