"""NIO N07 零部件设计验证报告（DV报告_PV报告_试验报告）: each clause reads the original and returns a proof of its verdict."""

from audit.checker_lib.nio.proof_shard_b import DPVR_PASS_CONCLUSIONS, DPVR_SPEC, DPVR_TEST_TYPES, n07_5, report_numbers, sample_quantities, select_dpvr_sheets, selected_test_rows
from audit.checker_lib.report_headers import REPORT_NUMBER, SAMPLE_QUANTITY, TEST_REPORT
from audit.checker_lib.report_seal import report_seal
from audit.clauses import SearchInput, clause
from audit.proofs import EachCriterion, EachRow, PhasePictures, ReportSeal
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedFields, SelectedRows


@clause("N07:1", title="文件编号审核", formats=STANDARD_TABLE_FORMATS, read=TEST_REPORT, obligations=EachCriterion("蔚来", ("报告编号",), REPORT_NUMBER))
def clause_1(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return report_numbers(carrier, rule, role)


@clause("N07:2", title="试验结论审核", formats=STANDARD_TABLE_FORMATS, read=TEST_REPORT, obligations=EachRow("蔚来", "序号", ("实际试验结果",), DPVR_PASS_CONCLUSIONS))
def clause_2(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return selected_test_rows(carrier, rule, columns, DPVR_SPEC, "N07:2")


@clause("N07:3", title="试验类型审核", formats=STANDARD_TABLE_FORMATS, read=TEST_REPORT, obligations=EachRow("蔚来", "序号", ("试验类型",), DPVR_TEST_TYPES))
def clause_3(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return selected_test_rows(carrier, rule, columns, DPVR_SPEC, "N07:3")


@clause("N07:4", title="印章审核", formats=STANDARD_TABLE_FORMATS, obligations=ReportSeal("蔚来", "页面上是否有实际印章（红章、公章、专用章或签章）"))
def clause_4(query: SearchInput[ReportSeal]):
    return report_seal(query, lambda carrier: select_dpvr_sheets(carrier)[0])


@clause("N07:5", title="试验图片审核", formats=STANDARD_TABLE_FORMATS, obligations=PhasePictures("蔚来", (("前", "试验前图片"), ("中", "试验中图片"), ("后", "试验后图片"))))
def clause_5(query: SearchInput[PhasePictures]):
    return n07_5(query)


@clause("N07:6", title="样品数量审核", formats=STANDARD_TABLE_FORMATS, read=TEST_REPORT, obligations=EachCriterion("蔚来", ("样品数量",), SAMPLE_QUANTITY))
def clause_6(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return sample_quantities(carrier, rule, role)
