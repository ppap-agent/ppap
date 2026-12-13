"""Li Auto initial process capability study."""

from decimal import Decimal
from functools import partial

from audit.checker_lib.capacity import CCSC
from audit.checker_lib.li.proof_shard_a import (
    CAPACITY_CHARTS,
    Findings,
    grids,
    short_term_cpk,
)
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.proofs import BoundsCriterion, EachCriterion, InSetExpect, KeyedColumn
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, ColumnLayout, SelectedFields, open_carrier_workbook

_DOC_TYPE = PpapDocumentType.INITIAL_PROCESS_CAPACITY_STUDY


_CHART_CPK = BoundsCriterion(unit="无量纲", lower=Decimal("1.33"), lower_inclusive=False, require_number=True)
_PHASE_CPK = _CHART_CPK.model_copy(update={"allowed_tokens": ("NA",)})
_PHASE_DECISION = InSetExpect(allowed=("达标",))


_TABLE = partial(open_carrier_workbook, doc_type=_DOC_TYPE)


@clause("L06:1", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=KeyedColumn("理想", "工序流程编号", "P阶段Cpk结果", _PHASE_CPK, "sheet_end", ("NA",)))
def clause_1() -> ColumnLayout:
    return CCSC


@clause("L06:2", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=KeyedColumn("理想", "工序流程编号", "P阶段结果判定", _PHASE_DECISION, "sheet_end", ("NA",)))
def clause_2() -> ColumnLayout:
    return CCSC


@clause("L06:3", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachCriterion("理想", CAPACITY_CHARTS, _CHART_CPK, "Cpk"))
def clause_3(carrier: CarrierWorkbook, rule: str, chart: str) -> SelectedFields:
    findings = Findings(carrier, rule)
    candidates, scope = grids(carrier, titles=(chart,))
    if not candidates:
        findings.missing(chart, f"未找到“{chart}”", scope.searched_sources, (chart,))
        return SelectedFields((), tuple(findings.outcomes))
    fact = short_term_cpk(findings, candidates, chart)
    if fact is None:
        return SelectedFields((), tuple(findings.outcomes))
    return SelectedFields(((findings.point(f"{chart} Cpk"), carrier.translate_fact(fact)),))
