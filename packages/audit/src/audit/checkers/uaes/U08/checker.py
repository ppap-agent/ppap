"""Control plan obligations."""

from __future__ import annotations

from audit.checker_lib.uaes.control_plan import (
    _PFD,
    _PFMEA,
    _PGQP1,
    _PLACEHOLDERS,
    _STAGES,
    COUNTERPARTS,
    FORMATS,
    PART_IDENTITY,
)
from audit.checker_lib.uaes.control_plan_rules import _RESOURCES, ANALYSIS, CAPABILITY, CARRIERS, CHARACTERISTIC_FIELDS, CP4_QUOTE, MARK_REQUIREMENT, NAMES, SPECIFICATION
from audit.checker_lib.uaes.resources import control_plan
from audit.clauses import clause
from audit.proofs import (
    AuditTests,
    CapabilityControl,
    DrawingFeatures,
    OutgoingInspection,
    PlanCounterparts,
    ProductionPlan,
    RequiredSearch,
    RevisionHistory,
    SamplingPlan,
    SearchCriterion,
    SpcDimensions,
    StageTrace,
)


@clause("CP:1", title="逐工序核对独立的生产资源列", formats=FORMATS, obligations=RequiredSearch("resources", _RESOURCES))
def clause_1() -> None:
    return None


@clause("CP:2", title="同环节逐行核对追溯与实际取用顺序", formats=FORMATS, obligations=StageTrace(stages=_STAGES, carriers=CARRIERS, specification=SPECIFICATION))
def clause_2() -> None:
    return None


@clause("CP:3", title="量产SOP类型及真实受控章", formats=FORMATS, obligations=ProductionPlan(stage="production", stamp="controlled_stamp"))
def clause_3() -> None:
    return None


@clause("CP:4", title="特性类型列实际特性标记", formats=FORMATS, obligations=RequiredSearch("marks", SearchCriterion.group("cp", CP4_QUOTE, {"mark": MARK_REQUIREMENT})))
def clause_4() -> None:
    return None


@clause("CP:5", title="跑道尺寸过程能力控制", formats=FORMATS, obligations=CapabilityControl(names=NAMES, fields=CHARACTERISTIC_FIELDS, methods=CAPABILITY))
def clause_5() -> None:
    return None


@clause(
    "CP:6",
    title="独立表头字段、图纸身份与最后变更履历日期",
    formats=FORMATS,
    obligations=RevisionHistory(header=control_plan.INDEPENDENT_HEADER_FIELDS, drawings=("图纸", "drawing"), blanks=frozenset(_PLACEHOLDERS)),
)
def clause_6() -> None:
    return None


@clause("CP:7", title="PFD PFMEA PGQP1全部工序覆盖", formats=FORMATS, obligations=PlanCounterparts(required=(_PFD, _PFMEA, _PGQP1), identity=tuple(PART_IDENTITY.values()), subject="operations"))
def clause_7() -> None:
    return None


@clause("CP:8", title="PFD PFMEA PGQP1全部特殊特性覆盖", formats=FORMATS, obligations=PlanCounterparts(required=(_PFD, _PFMEA, _PGQP1), identity=tuple(PART_IDENTITY.values()), subject="features"))
def clause_8() -> None:
    return None


@clause("CP:9", title="PGQP1尺寸类特性出货检验覆盖", formats=FORMATS, obligations=OutgoingInspection(operations=("出货检验", "outgoinginspection"), identity=PART_IDENTITY[COUNTERPARTS[_PGQP1][0]]))
def clause_9() -> None:
    return None


@clause(
    "CP:10",
    title="按PGQP1产品审核项目逐行核对实际定义的型式试验",
    formats=FORMATS,
    obligations=AuditTests(features=CHARACTERISTIC_FIELDS, controls=ANALYSIS, identity=PART_IDENTITY[COUNTERPARTS[_PGQP1][0]]),
)
def clause_10() -> None:
    return None


@clause("CP:11", title="图纸CPK特殊尺寸在控制计划频次中受SPC管控", formats=FORMATS, obligations=SpcDimensions())
def clause_11() -> None:
    return None


@clause("CP:12", title="独立图纸的特殊特性在控制计划按行覆盖", formats=FORMATS, obligations=DrawingFeatures())
def clause_12() -> None:
    return None


@clause("CP:13", title="PGQP1特性样本容量与抽样频率", formats=FORMATS, obligations=SamplingPlan(plan=_PGQP1, blanks=frozenset(_PLACEHOLDERS)))
def clause_13() -> None:
    return None
