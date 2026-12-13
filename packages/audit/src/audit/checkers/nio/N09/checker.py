"""测量系统分析评价。"""

from audit.checker_lib.msa import ACCEPTABLE, MSA_PLAN_FIELDS, MSA_TASK_FIELDS, PLAN, RR_GROUPS, RR_MARKS, SAMPLES, TASK_COMPLETE, TASKS
from audit.checker_lib.nio.proof_shard_a import (
    WORKBOOK_BLANKS,
)
from audit.clauses import clause
from audit.proofs import DetailRows, EachCriterion, EachRow, FilledGrid, NonEmptyExpect
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, DetailTableLayout, GridLayout, LabelLayout


@clause("N09:1", formats=STANDARD_TABLE_FORMATS, obligations=EachCriterion("蔚来", tuple(MSA_TASK_FIELDS), TASK_COMPLETE))
def clause_1() -> LabelLayout:
    return TASKS


@clause(
    "N09:2",
    formats=STANDARD_TABLE_FORMATS,
    obligations=DetailRows(EachRow("蔚来", "序号", MSA_PLAN_FIELDS, NonEmptyExpect(blank_tokens=WORKBOOK_BLANKS)), ("", *WORKBOOK_BLANKS), (), "anchor_only", nonempty="workbook"),
)
def clause_2() -> DetailTableLayout:
    return PLAN


@clause("N09:3", formats=STANDARD_TABLE_FORMATS, obligations=FilledGrid("蔚来", "R&R样本区", RR_GROUPS, range(3, 13), "any"))
def clause_3() -> GridLayout:
    return SAMPLES


@clause("N09:4", formats=STANDARD_TABLE_FORMATS, obligations=EachCriterion("蔚来", ("R&R可接受结论",), RR_MARKS))
def clause_4() -> LabelLayout:
    return ACCEPTABLE
