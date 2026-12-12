"""Li Auto initial process capability study."""

from collections.abc import Iterator
from decimal import Decimal
from functools import partial

from audit.checker_lib.li.proof_shard_a import (
    CAPACITY_CHARTS,
    CAPACITY_COLUMNS,
    CAPACITY_TITLE,
    Findings,
    capacity_tables,
    grids,
    short_term_cpk,
)
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.proofs import BoundsCriterion, EachCriterion, InSetExpect
from audit.tools.audit_ir import Read, Unread
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedFields, open_carrier_workbook

_DOC_TYPE = PpapDocumentType.INITIAL_PROCESS_CAPACITY_STUDY
_PROCESS = "工序流程编号"


_CHART_CPK = BoundsCriterion(unit="无量纲", lower=Decimal("1.33"), lower_inclusive=False, require_number=True)
_PHASE_CPK = _CHART_CPK.model_copy(update={"allowed_tokens": ("NA",)})
_PHASE_DECISION = InSetExpect(allowed=("达标",))


def _select(findings: Findings, role: str) -> Iterator[SelectedFields]:
    carrier = findings.carrier
    candidates, scope = capacity_tables(carrier)
    findings.add_scope(scope)
    if not candidates:
        findings.missing("CCSC主表", "未找到产品过程CCSC特性管理清单", scope.searched_sources, (CAPACITY_TITLE,))
    elif len(candidates) > 1:
        findings.defect("CCSC主表", "应有唯一的产品过程CCSC特性管理清单", "匹配到多张CCSC主表", *scope.searched_sources)
    else:
        grid, tables = candidates[0]
        if not tables:
            findings.missing("明细表头", f"未找到“{_PROCESS}、{role}”对应的表头", (grid.region(),), (*CAPACITY_COLUMNS[_PROCESS], *CAPACITY_COLUMNS[role]))
        for index, table in enumerate(tables):
            headings = []
            for name in (_PROCESS, role):
                if name not in table.columns:
                    findings.missing(name, f"本段表头缺少“{name}”列", (grid.region(table.header, table.header),), CAPACITY_COLUMNS[name])
                    continue
                heading = carrier.translate_fact(grid.cell(*table.columns[name]))
                if isinstance(heading, Read):
                    headings.append(heading.source)
                elif isinstance(heading, Unread):
                    findings.gap(name, heading.reason, *((heading.source,) if heading.source else ()))
            if len(headings) != 2:
                continue
            last_row = tables[index + 1].header - 1 if index + 1 < len(tables) else grid.sheet.max_row
            yield carrier.select_column_rows(
                grid.sheet,
                first_row=max(table.data_start(_PROCESS), table.data_start(role)),
                last_row=last_row,
                key_col=table.columns[_PROCESS][1],
                value_col=table.columns[role][1],
                field=role,
                stop_at_empty_key=False,
                skip_keys=("NA",),
                point_ids=findings.seen,
            )


def _stage(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    findings = Findings(carrier, rule)
    columns = tuple(_select(findings, role))
    if not findings.outcomes and not any(c.entries or c.layout for c in columns):
        findings.defect(_PROCESS, "CCSC数据区应有有效工序流程编号", "未识别到有效的工序流程编号数据行", *findings.searched)
    return SelectedFields(tuple(entry for c in columns for entry in c.entries), (*findings.outcomes, *(gap for c in columns for gap in c.layout)))


_TABLE = partial(open_carrier_workbook, doc_type=_DOC_TYPE)


@clause("L06:1", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachCriterion("理想", ("P阶段Cpk结果",), _PHASE_CPK))
def clause_1(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return _stage(carrier, rule, role)


@clause("L06:2", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachCriterion("理想", ("P阶段结果判定",), _PHASE_DECISION))
def clause_2(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return _stage(carrier, rule, role)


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
