from audit.checker_lib.li.proof_shard_c import (
    FLOW_REVIEW,
    PFMEA,
    PFMEA_FIELDS,
    RATING_REQUIRED,
)
from audit.checker_lib.report_headers import required, revision_dates
from audit.clauses import clause
from audit.proofs import ManualComparison, RowDimensions, RowRating, SheetDomain, StructuralPrerequisite
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from audit.tools.pfmea_scores import DIMENSIONS, PfmeaScoreFormula

_HEADER = tuple(name for name in PFMEA_FIELDS if name != "代码")


_STRUCTURE = StructuralPrerequisite(sheet_clause_id="L07:4", sheet_point_id=PFMEA.get_type_name(), table_clause_id="L07:4", table_columns=("过程项功能",), table_point_id="明细表表头")


@clause("L07:1", formats=STANDARD_TABLE_FORMATS, obligations=required("理想", _HEADER, ("none", "nan", "na")))
def clause_1() -> SheetDomain:
    return SheetDomain.RISKS


@clause("L07:2", formats=STANDARD_TABLE_FORMATS, obligations=revision_dates("理想", blanks=("NA",)))
def clause_2() -> SheetDomain:
    return SheetDomain.RISKS


@clause(
    "L07:3", formats=STANDARD_TABLE_FORMATS, obligations=ManualComparison("理想", ("过程步骤",), ("工序号", "工序名称"), "请核对过程流程图中的工序名称与 PFMEA 中的过程步骤是否一致。", FLOW_REVIEW)
)
def clause_3() -> None:
    return None


@clause("L07:4", formats=STANDARD_TABLE_FORMATS, obligations=RowDimensions("理想", "过程项功能", DIMENSIONS))
def clause_4() -> SheetDomain:
    return SheetDomain.RISKS


@clause(
    "L07:5",
    formats=STANDARD_TABLE_FORMATS,
    obligations=ManualComparison(
        "理想",
        ("过程步骤", "特殊特性"),
        ("工序号", "工序名称", "特性类别"),
        "请按工序名称找到 PFMEA 中对应的过程步骤，核对流程图特性类别为【G】或【Z】的各行与 PFMEA 的特殊特性标记是否一致。",
        FLOW_REVIEW,
    ),
)
def clause_5() -> None:
    return None


@clause("L07:6", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=RowRating("理想", PfmeaScoreFormula.MAX_NAMED_DIMENSIONS, RATING_REQUIRED, "written_description"))
def clause_6() -> SheetDomain:
    return SheetDomain.RISKS


@clause("L07:7", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=RowRating("理想", PfmeaScoreFormula.MIN_BRACKETED_MEASURES, RATING_REQUIRED, "written_description"))
def clause_7() -> SheetDomain:
    return SheetDomain.RISKS
