"""Li Auto L02 零部件设计验证计划和报告 (DVP&R): each clause reads its own columns from the original and proves its verdict."""

from audit.checker_lib.li.proof_shard_b import (
    DVP_HARD_TOOLING,
    DVP_RESULTS,
    dvp_actual_dates,
    dvp_actual_result,
    dvp_header_clause,
    dvp_plan_complete,
    dvp_planned_dates,
    dvp_pv_hard_tooling,
    dvp_report_number,
)
from audit.clauses import clause
from audit.contracts import GroupContextInput
from audit.proofs import ConditionalCriterion
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from documents.original import Original


@clause("L02:1", title="版本号、修订日期等头部字段", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput):
    return dvp_header_clause(doc, batch, "L02:1")


@clause("L02:2", title="试验项目等计划列不为空", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput):
    return dvp_plan_complete(doc, batch)


@clause("L02:3", title="试验类型为PV的行状态为硬模件", formats=STANDARD_TABLE_FORMATS, field_criteria={"状态": ConditionalCriterion(DVP_HARD_TOOLING)})
def clause_3(doc: Original, batch: GroupContextInput):
    return dvp_pv_hard_tooling(doc, batch)


@clause("L02:4", title="计划开始早于计划结束", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput):
    return dvp_planned_dates(doc, batch)


@clause("L02:5", title="实际开始早于实际结束", formats=STANDARD_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput):
    return dvp_actual_dates(doc, batch)


@clause("L02:6", title="实际试验结果合格", formats=STANDARD_TABLE_FORMATS, field_criteria={"实际试验结果": DVP_RESULTS})
def clause_6(doc: Original, batch: GroupContextInput):
    return dvp_actual_result(doc, batch)


@clause("L02:7", title="试验报告编号不为空", formats=STANDARD_TABLE_FORMATS)
def clause_7(doc: Original, batch: GroupContextInput):
    return dvp_report_number(doc, batch)
