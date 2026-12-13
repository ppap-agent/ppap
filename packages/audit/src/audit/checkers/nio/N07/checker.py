from audit.checker_lib.nio.proof_shard_b import DPVR_PASS_CONCLUSIONS, DPVR_TEST_TYPES
from audit.checker_lib.report_headers import REPORT_NUMBER, SAMPLE_QUANTITY
from audit.clauses import clause
from audit.proofs import EachCriterion, EachRow, PhasePictures, ReportSeal, SheetDomain
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS


@clause("N07:1", title="文件编号审核", formats=STANDARD_TABLE_FORMATS, obligations=EachCriterion("蔚来", ("报告编号",), REPORT_NUMBER))
def clause_1() -> SheetDomain:
    return SheetDomain.TESTS


@clause("N07:2", title="试验结论审核", formats=STANDARD_TABLE_FORMATS, obligations=EachRow("蔚来", "序号", ("实际试验结果",), DPVR_PASS_CONCLUSIONS))
def clause_2() -> SheetDomain:
    return SheetDomain.TEST_RESULTS


@clause("N07:3", title="试验类型审核", formats=STANDARD_TABLE_FORMATS, obligations=EachRow("蔚来", "序号", ("试验类型",), DPVR_TEST_TYPES))
def clause_3() -> SheetDomain:
    return SheetDomain.TEST_TYPES


@clause("N07:4", title="印章审核", formats=STANDARD_TABLE_FORMATS, obligations=ReportSeal("蔚来", "页面上是否有实际印章（红章、公章、专用章或签章）"))
def clause_4() -> None:
    return None


@clause("N07:5", title="试验图片审核", formats=STANDARD_TABLE_FORMATS, obligations=PhasePictures("蔚来", (("前", "试验前图片"), ("中", "试验中图片"), ("后", "试验后图片"))))
def clause_5() -> None:
    return None


@clause("N07:6", title="样品数量审核", formats=STANDARD_TABLE_FORMATS, obligations=EachCriterion("蔚来", ("样品数量",), SAMPLE_QUANTITY))
def clause_6() -> SheetDomain:
    return SheetDomain.TEST_QUANTITY
