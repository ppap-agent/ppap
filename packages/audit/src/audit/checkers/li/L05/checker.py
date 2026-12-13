"""Li Auto measurement-system analysis."""

from audit.checker_lib.li.proof_shard_a import (
    FORM_BLANKS,
)
from audit.checker_lib.msa import ACCEPTABLE, MSA_PLAN_FIELDS, MSA_TASK_FIELDS, PLAN, RR_GROUPS, RR_MARKS, SAMPLES, TASK_COMPLETE, TASKS
from audit.clauses import clause
from audit.proofs import DetailRows, EachCriterion, EachRow, FilledGrid, NonEmptyExpect
from audit.tools.carrier_proofs import (
    STANDARD_TABLE_FORMATS,
    DetailTableLayout,
    GridLayout,
    LabelLayout,
)


@clause("L05:1", formats=STANDARD_TABLE_FORMATS, obligations=EachCriterion("理想", tuple(MSA_TASK_FIELDS), TASK_COMPLETE))
def clause_1() -> LabelLayout:
    return TASKS


@clause(
    "L05:2",
    formats=STANDARD_TABLE_FORMATS,
    obligations=DetailRows(EachRow("理想", "序号", MSA_PLAN_FIELDS, NonEmptyExpect(blank_tokens=FORM_BLANKS)), FORM_BLANKS, (), "anchor_only", nonempty="workbook"),
)
def clause_2() -> DetailTableLayout:
    return PLAN


@clause("L05:3", formats=STANDARD_TABLE_FORMATS, obligations=FilledGrid("理想", "R&R样本区", RR_GROUPS, range(3, 13), "all"))
def clause_3() -> GridLayout:
    return SAMPLES


@clause("L05:4", formats=STANDARD_TABLE_FORMATS, obligations=EachCriterion("理想", ("R&R可接受结论",), RR_MARKS))
def clause_4() -> LabelLayout:
    return ACCEPTABLE
