from audit.checker_lib.li.proof_shard_a import (
    DIMENSION_FOOTER,
    IMPORTANCE_CHECKS,
)
from audit.checker_lib.report_headers import required
from audit.clauses import clause
from audit.engine.checkers.dimension_measurement_policy import (
    STRICT_OK,
)
from audit.proofs import ExplicitMethod, FormFields, InSetExpect, InspectionRows, QualitativeTools, SheetDomain, SingleMark
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS

_TITLE = InSetExpect(allowed=("全功能检验报告",))

_IMPORTANCE = "重要度区分"

_REJECTED_METHODS = {"/", "-", "—", "－", "na", "n/a", "none", "null", "／", "ok", "合格", "pass", "正确"}


@clause("L01:1", formats=STANDARD_TABLE_FORMATS, obligations=FormFields("理想", {"报告标题": _TITLE}))
def clause_1() -> SheetDomain:
    return SheetDomain.INSPECTION


@clause("L01:2", formats=STANDARD_TABLE_FORMATS, obligations=SingleMark("理想", _IMPORTANCE, IMPORTANCE_CHECKS))
def clause_2() -> None:
    return None


@clause("L01:3", formats=STANDARD_TABLE_FORMATS, obligations=InspectionRows("理想", "tolerance"))
def clause_3() -> SheetDomain:
    return SheetDomain.INSPECTION


@clause("L01:4", formats=STANDARD_TABLE_FORMATS, obligations=InspectionRows("理想", ExplicitMethod(frozenset(_REJECTED_METHODS))))
def clause_4() -> SheetDomain:
    return SheetDomain.INSPECTION


@clause("L01:5", formats=STANDARD_TABLE_FORMATS, obligations=InspectionRows("理想", "distinct"))
def clause_5() -> SheetDomain:
    return SheetDomain.INSPECTION


@clause("L01:6", formats=STANDARD_TABLE_FORMATS, obligations=InspectionRows("理想", STRICT_OK))
def clause_6() -> SheetDomain:
    return SheetDomain.INSPECTION


@clause("L01:7", formats=STANDARD_TABLE_FORMATS, obligations=InspectionRows("理想", QualitativeTools(("通止规", "菲林尺", "卡板"))))
def clause_7() -> SheetDomain:
    return SheetDomain.INSPECTION


@clause("L01:8", formats=STANDARD_TABLE_FORMATS, obligations=required("理想", DIMENSION_FOOTER))
def clause_8() -> SheetDomain:
    return SheetDomain.INSPECTION
