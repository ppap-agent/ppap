"""零部件设计验证计划和报告。"""

from audit.checker_lib.dvp import DVPR_FIELD_SPECS, DVPR_HARD_TOOLING, DVPR_PLAN_ROLES, DVPR_STRUCTURAL_COLUMNS, DVPR_VALID_RESULTS, design_plan
from audit.checker_lib.report_headers import required
from audit.clauses import clause
from audit.proofs import EachRow, InSetExpect, NonEmptyExpect, RowCondition, RowDateOrder, StructuralPrerequisite
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, NumberedLayout

_LAYOUT = design_plan(exact=True)


_STRUCTURE = StructuralPrerequisite(sheet_clause_id="L02:2", table_clause_id="L02:2", table_columns=DVPR_STRUCTURAL_COLUMNS, rows_clause_id="L02:2")


@clause("L02:1", title="版本号、修订日期等头部字段", formats=STANDARD_TABLE_FORMATS, obligations=required("理想", tuple(DVPR_FIELD_SPECS), ("/", "NA", "none", "nan")))
def clause_1() -> NumberedLayout:
    return _LAYOUT


@clause("L02:2", title="试验项目等计划列不为空", formats=STANDARD_TABLE_FORMATS, obligations=EachRow("理想", "序号", DVPR_PLAN_ROLES, NonEmptyExpect(blank_tokens=())))
def clause_2() -> NumberedLayout:
    return _LAYOUT


@clause(
    "L02:3",
    prerequisite=_STRUCTURE,
    title="试验类型为PV的行状态为硬模件",
    formats=STANDARD_TABLE_FORMATS,
    obligations=EachRow("理想", "序号", ("状态",), DVPR_HARD_TOOLING, when=RowCondition(("试验类型",), InSetExpect(allowed=("PV",), case_insensitive=True))),
)
def clause_3() -> NumberedLayout:
    return _LAYOUT


@clause("L02:4", prerequisite=_STRUCTURE, title="计划开始不晚于计划结束", formats=STANDARD_TABLE_FORMATS, obligations=RowDateOrder("理想", "序号", "计划开始", "计划结束", allow_same_day=True))
def clause_4() -> NumberedLayout:
    return _LAYOUT


@clause(
    "L02:5",
    prerequisite=_STRUCTURE,
    title="实际开始不晚于实际结束",
    formats=STANDARD_TABLE_FORMATS,
    obligations=RowDateOrder("理想", "序号", "试验实际开始日期", "试验实际结束日期", allow_same_day=True),
)
def clause_5() -> NumberedLayout:
    return _LAYOUT


@clause("L02:6", prerequisite=_STRUCTURE, title="实际试验结果合格", formats=STANDARD_TABLE_FORMATS, obligations=EachRow("理想", "序号", ("实际试验结果",), DVPR_VALID_RESULTS))
def clause_6() -> NumberedLayout:
    return _LAYOUT


@clause("L02:7", prerequisite=_STRUCTURE, title="试验报告编号不为空", formats=STANDARD_TABLE_FORMATS, obligations=EachRow("理想", "序号", ("试验报告编号",), NonEmptyExpect(blank_tokens=("/", "NA"))))
def clause_7() -> NumberedLayout:
    return _LAYOUT
