from audit.checker_lib.nio.proof_shard_c import (
    CP_REQUIRED_HEADINGS,
    CP_RIGHT_HEADINGS,
)
from audit.clauses import clause
from audit.proofs import (
    FormFields,
    InSetExpect,
    ListCoverage,
    NonEmptyExpect,
    OperationCoverage,
    PfmeaCoverage,
    RelationCriterion,
    RowPresence,
    SheetDomain,
    SingleOption,
    StageSelection,
    ValueComparison,
    WrittenValue,
)
from audit.tools.carrier_proofs import (
    STANDARD_TABLE_FORMATS,
)

_CONDITIONAL_SPECIAL = InSetExpect(allowed=("关键特殊特性", "重要特殊特性", "[G]", "[Z]", "[SC]", "[CC]", "SC", "CC"), compact_match=False)

_SCL_COMPARISON = RelationCriterion(left_role="控制计划", right_role="特殊特性清单", target_side="left", comparison=ValueComparison.NORMALIZED_CONTAINMENT)

_STAGE = "控制计划类型"

_STAGES = {"prototype": "样件", "pre_launch": "试生产", "production": "生产"}

_HEADER = FormFields(
    "蔚来", {_STAGE: SingleOption(tuple(_STAGES.values())), **{role: NonEmptyExpect() if role in CP_RIGHT_HEADINGS else WrittenValue((), ()) for role in CP_REQUIRED_HEADINGS if role != _STAGE}}
)


@clause("N03:1", formats=STANDARD_TABLE_FORMATS, obligations=StageSelection("蔚来", "production", 4))
def clause_1() -> None:
    return None


@clause("N03:2", formats=STANDARD_TABLE_FORMATS, obligations=RowPresence("蔚来", ("产品", "过程"), when=("特殊特性分类", NonEmptyExpect())))
def clause_2() -> SheetDomain:
    return SheetDomain.CHARACTERISTICS


@clause("N03:3", formats=STANDARD_TABLE_FORMATS, obligations=RowPresence("蔚来", ("控制方法",), when=("特殊特性分类", _CONDITIONAL_SPECIAL)))
def clause_3() -> SheetDomain:
    return SheetDomain.METHODS


@clause("N03:4", formats=STANDARD_TABLE_FORMATS, obligations=RowPresence("蔚来", ("频率/频次",)))
def clause_4() -> SheetDomain:
    return SheetDomain.FREQUENCY


@clause("N03:5", formats=STANDARD_TABLE_FORMATS, obligations=_HEADER)
def clause_5() -> SheetDomain:
    return SheetDomain.CONTROL


@clause("N03:6", formats=STANDARD_TABLE_FORMATS, obligations=OperationCoverage("蔚来", "控制计划"))
def clause_6() -> SheetDomain:
    return SheetDomain.CONTROL


@clause("N03:7", formats=STANDARD_TABLE_FORMATS, obligations=PfmeaCoverage("蔚来", "classification"))
def clause_7() -> None:
    return None


@clause("N03:8", formats=STANDARD_TABLE_FORMATS, obligations=ListCoverage("蔚来", "控制计划"))
def clause_8() -> None:
    return None


@clause("N03:9", formats=STANDARD_TABLE_FORMATS, obligations=PfmeaCoverage("蔚来", "measures"))
def clause_9() -> None:
    return None


@clause("N03:10", formats=STANDARD_TABLE_FORMATS, obligations=ListCoverage("蔚来", "控制计划", _SCL_COMPARISON))
def clause_10() -> None:
    return None
