"""Li Auto L02 零部件设计验证计划和报告 (DVP&R): each clause reads its own columns from the original and proves its verdict."""

from functools import partial
from typing import Any

from audit.checker_lib.li.proof_shard_b import (
    DVP_HARD_TOOLING,
    DVP_HEADER_FIELDS,
    DVP_PLAN_COLUMNS,
    DVP_PV,
    DVP_RESULTS,
    SLASH_NA,
    dvp_headers,
    dvp_selected,
)
from audit.checker_lib.report_headers import required
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.proofs import EachRow, NonEmptyExpect, RowCondition, RowDateOrder
from audit.tools.audit_ir import RawFact
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedRows, open_carrier_workbook

_TABLE = partial(open_carrier_workbook, doc_type=PpapDocumentType.DVP_R)


@clause("L02:1", title="版本号、修订日期等头部字段", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=required("理想", tuple(DVP_HEADER_FIELDS), SLASH_NA))
def clause_1(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return dvp_headers(carrier, roles)


@clause("L02:2", title="试验项目等计划列不为空", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("理想", "序号", DVP_PLAN_COLUMNS, NonEmptyExpect(blank_tokens=())))
def clause_2(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return dvp_selected(carrier, rule, columns)


@clause(
    "L02:3",
    title="试验类型为PV的行状态为硬模件",
    formats=STANDARD_TABLE_FORMATS,
    read=_TABLE,
    obligations=EachRow("理想", "序号", ("状态",), DVP_HARD_TOOLING, when=RowCondition(("试验类型",), DVP_PV)),
)
def clause_3(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return dvp_selected(carrier, rule, columns)


@clause("L02:4", title="计划开始不晚于计划结束", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=RowDateOrder("理想", "序号", "计划开始", "计划结束", allow_same_day=True))
def clause_4(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return dvp_selected(carrier, rule, columns)


@clause("L02:5", title="实际开始不晚于实际结束", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=RowDateOrder("理想", "序号", "试验实际开始日期", "试验实际结束日期", allow_same_day=True))
def clause_5(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return dvp_selected(carrier, rule, columns)


@clause("L02:6", title="实际试验结果合格", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("理想", "序号", ("实际试验结果",), DVP_RESULTS))
def clause_6(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return dvp_selected(carrier, rule, columns)


@clause("L02:7", title="试验报告编号不为空", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("理想", "序号", ("试验报告编号",), NonEmptyExpect(blank_tokens=("/", "NA"))))
def clause_7(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return dvp_selected(carrier, rule, columns)
