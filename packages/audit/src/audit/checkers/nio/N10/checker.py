"""初始过程能力研究。"""

from dataclasses import replace

from audit.checker_lib.capacity import CAPACITY_CHARTS, CCSC, CHART_CPK, PHASE_CPK, PHASE_DECISION, SHORT_TERM
from audit.clauses import clause
from audit.proofs import EachCriterion, KeyedColumn
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, ColumnLayout, SectionLayout


@clause("N10:1", formats=STANDARD_TABLE_FORMATS, obligations=KeyedColumn("蔚来", "工序流程编号", "P阶段Cpk结果", PHASE_CPK, "first_blank"))
def clause_1() -> ColumnLayout:
    return replace(CCSC, header_limit=80)


@clause("N10:2", formats=STANDARD_TABLE_FORMATS, obligations=KeyedColumn("蔚来", "工序流程编号", "P阶段结果判定", PHASE_DECISION, "first_blank"))
def clause_2() -> ColumnLayout:
    return replace(CCSC, header_limit=80)


@clause("N10:3", formats=STANDARD_TABLE_FORMATS, obligations=EachCriterion("蔚来", CAPACITY_CHARTS, CHART_CPK, "Cpk"))
def clause_3() -> SectionLayout:
    return replace(SHORT_TERM, window=(80, 40), continuation=True)
