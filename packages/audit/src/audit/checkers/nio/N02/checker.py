from audit.checker_lib.nio.proof_shard_c import (
    BLANKS,
    PFMEA_HEADINGS,
)
from audit.checker_lib.report_headers import required, revision_dates
from audit.clauses import clause
from audit.proofs import NonEmptyExpect, OperationCoverage, RowDimensions, RowRating, SheetDomain
from audit.tools.carrier_proofs import (
    STANDARD_TABLE_FORMATS,
)
from audit.tools.pfmea_scores import PfmeaScoreFormula

_RATING_REQUIRED = NonEmptyExpect(blank_tokens=BLANKS)

_DIMENSIONS = RowDimensions("蔚来", "过程项功能", (("内部", "工厂内", "厂内"), ("客户工厂", "主机厂", "OEM", "顾客工厂"), ("最终用户", "终端用户", "消费者")), ("过程名称的功能", "过程步骤的功能"))


@clause("N02:1", formats=STANDARD_TABLE_FORMATS, obligations=required("蔚来", tuple(PFMEA_HEADINGS), BLANKS))
def clause_1() -> SheetDomain:
    return SheetDomain.RISKS


@clause("N02:2", formats=STANDARD_TABLE_FORMATS, obligations=revision_dates("蔚来"))
def clause_2() -> SheetDomain:
    return SheetDomain.RISKS


@clause("N02:3", formats=STANDARD_TABLE_FORMATS, obligations=_DIMENSIONS)
def clause_3() -> SheetDomain:
    return SheetDomain.RISKS


@clause("N02:4", formats=STANDARD_TABLE_FORMATS, obligations=RowRating("蔚来", PfmeaScoreFormula.MAX_SEVERITY, _RATING_REQUIRED, "either_field"))
def clause_4() -> SheetDomain:
    return SheetDomain.RISKS


@clause("N02:5", formats=STANDARD_TABLE_FORMATS, obligations=RowRating("蔚来", PfmeaScoreFormula.MIN_DETECTION, _RATING_REQUIRED, "either_field"))
def clause_5() -> SheetDomain:
    return SheetDomain.RISKS


@clause("N02:6", formats=STANDARD_TABLE_FORMATS, obligations=OperationCoverage("蔚来", "PFMEA"))
def clause_6() -> SheetDomain:
    return SheetDomain.RISKS


@clause("N02:7", formats=STANDARD_TABLE_FORMATS, obligations=OperationCoverage("蔚来", "PFMEA", marks=(frozenset({"CC", "SC"}), frozenset({"CC", "SC", "KPC", "KCC"}))))
def clause_7() -> SheetDomain:
    return SheetDomain.RISKS
