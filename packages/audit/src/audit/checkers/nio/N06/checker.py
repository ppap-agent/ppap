"""NIO N06 零部件设计验证计划和报告（DVP&R）: each clause reads the original and returns a proof of its verdict."""

from functools import partial
from typing import Any

from audit.checker_lib.nio.proof_shard_b import DVPR_FIELD_SPECS, DVPR_HARD_TOOLING, DVPR_PLAN_ROLES, DVPR_SPEC, DVPR_VALID_RESULTS, dvpr_fields, selected_test_rows
from audit.checker_lib.report_headers import required
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.proofs import EachRow, InSetExpect, NonEmptyExpect, RowCondition, RowDateOrder
from audit.tools.audit_ir import RawFact
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedRows, open_carrier_workbook

_TABLE = partial(open_carrier_workbook, doc_type=PpapDocumentType.DVP_R)


@clause("N06:1", title="基础信息字段完整性审核", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=required("蔚来", tuple(DVPR_FIELD_SPECS), ("/", "NA")))
def clause_1(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return dvpr_fields(carrier, roles)


@clause("N06:2", title="试验计划列完整性审核", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("蔚来", "序号", DVPR_PLAN_ROLES, NonEmptyExpect(blank_tokens=())))
def clause_2(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return selected_test_rows(carrier, rule, columns, DVPR_SPEC, "N06:2")


@clause(
    "N06:3",
    title="PV试验样本状态一致性审核",
    formats=STANDARD_TABLE_FORMATS,
    read=_TABLE,
    obligations=EachRow("蔚来", "序号", ("状态",), DVPR_HARD_TOOLING, when=RowCondition(("试验类型",), InSetExpect(allowed=("PV",), case_insensitive=True))),
)
def clause_3(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return selected_test_rows(carrier, rule, columns, DVPR_SPEC, "N06:3")


@clause("N06:4", title="计划时间逻辑审核", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=RowDateOrder("蔚来", "序号", "计划开始", "计划结束", allow_same_day=False))
def clause_4(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return selected_test_rows(carrier, rule, columns, DVPR_SPEC, "N06:4")


@clause("N06:5", title="实际试验时间逻辑审核", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=RowDateOrder("蔚来", "序号", "试验实际开始日期", "试验实际结束日期", allow_same_day=False))
def clause_5(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return selected_test_rows(carrier, rule, columns, DVPR_SPEC, "N06:5")


@clause("N06:6", title="试验结果有效性审核", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("蔚来", "序号", ("实际试验结果",), DVPR_VALID_RESULTS))
def clause_6(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return selected_test_rows(carrier, rule, columns, DVPR_SPEC, "N06:6")


@clause("N06:7", title="试验报告编号完整性审核", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("蔚来", "序号", ("试验报告编号",), NonEmptyExpect(blank_tokens=("/", "NA"))))
def clause_7(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return selected_test_rows(carrier, rule, columns, DVPR_SPEC, "N06:7")
