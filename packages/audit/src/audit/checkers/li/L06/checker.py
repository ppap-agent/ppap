"""初始过程能力研究。"""

from audit.checker_lib.capacity import CAPACITY_CHARTS, CCSC, CHART_CPK, PHASE_CPK, PHASE_DECISION, SHORT_TERM
from audit.clauses import clause
from audit.proofs import EachCriterion, KeyedColumn
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, ColumnLayout, SectionLayout


@clause("L06:1", formats=STANDARD_TABLE_FORMATS, obligations=KeyedColumn("理想", "工序流程编号", "P阶段Cpk结果", PHASE_CPK, "sheet_end", ("NA",)))
def clause_1() -> ColumnLayout:
    return CCSC


@clause("L06:2", formats=STANDARD_TABLE_FORMATS, obligations=KeyedColumn("理想", "工序流程编号", "P阶段结果判定", PHASE_DECISION, "sheet_end", ("NA",)))
def clause_2() -> ColumnLayout:
    return CCSC


@clause("L06:3", formats=STANDARD_TABLE_FORMATS, obligations=EachCriterion("理想", CAPACITY_CHARTS, CHART_CPK, "Cpk"))
def clause_3() -> SectionLayout:
    return SHORT_TERM
