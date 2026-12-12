"""Li Auto initial process capability study."""

from collections.abc import Iterator
from decimal import Decimal
from typing import Any

from audit.checker_lib.li.proof_shard_a import (
    CAPACITY_CHARTS,
    CAPACITY_COLUMNS,
    CAPACITY_TITLE,
    Findings,
    capacity_tables,
    grids,
    open_report,
    rule_text,
    short_term_cpk,
)
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.kinds import PpapDocumentType
from audit.proofs import BoundsCriterion, ClauseProof, ColumnCriterion, InSetExpect
from audit.tools.audit_ir import RawFact, Read, Unread, check_scalar
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, SelectedColumn, issue_proof
from documents.original import Original

_DOC_TYPE = PpapDocumentType.INITIAL_PROCESS_CAPACITY_STUDY
_PROCESS = "工序流程编号"


_CHART_CPK = BoundsCriterion(unit="无量纲", lower=Decimal("1.33"), lower_inclusive=False, require_number=True)
_PHASE_CPK = _CHART_CPK.model_copy(update={"allowed_tokens": ("NA",)})
_PHASE_DECISION = InSetExpect(allowed=("达标",))


def _cpk(findings: Findings, role: str, fact: RawFact[Any], subject: str, criterion: BoundsCriterion) -> None:
    findings.add_proof(check_scalar(findings.carrier.translate_fact(fact), criterion, point_id=findings.point(f"{subject} {role}"), field=role, rule_quote=findings.rule))


def _select(findings: Findings, role: str) -> Iterator[SelectedColumn]:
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


def _sites(doc: Original, field: str, rule: str):
    with open_report(doc, doc_type=_DOC_TYPE) as carrier:
        if carrier.issue:
            return None
        findings = Findings(carrier, rule)
        columns = list(_select(findings, field))
        if findings.outcomes or any(column.gaps for column in columns):
            return None
        return tuple(site for column in columns for site in column.sites())


def _phase(doc: Original, batch: GroupContextInput, *, cpk: bool) -> ClauseProof | PreparedProof:
    role = "P阶段Cpk结果" if cpk else "P阶段结果判定"
    rule = rule_text(doc, batch, "L06:1" if cpk else "L06:2")
    with open_report(doc, doc_type=_DOC_TYPE) as carrier:
        if carrier.issue:
            return issue_proof(carrier, rule_text=rule, requirement="原件应包含可读的产品过程CCSC特性管理清单")
        findings = Findings(carrier, rule)
        for selection in _select(findings, role):
            proof = selection.evaluate(_PHASE_CPK if cpk else _PHASE_DECISION, rule)
            if proof is not None:
                findings.add_proof(proof)
        if not findings.outcomes:
            findings.defect(_PROCESS, "CCSC数据区应有有效工序流程编号", "未识别到有效的工序流程编号数据行", *findings.searched)
        return findings.finish()


@clause("L06:1", formats=STANDARD_TABLE_FORMATS, field_criteria={"P阶段Cpk结果": ColumnCriterion(_PHASE_CPK, _sites)})
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _phase(doc, batch, cpk=True)


@clause("L06:2", formats=STANDARD_TABLE_FORMATS, field_criteria={"P阶段结果判定": ColumnCriterion(_PHASE_DECISION, _sites)})
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _phase(doc, batch, cpk=False)


@clause("L06:3", formats=STANDARD_TABLE_FORMATS, field_criteria={"Cpk": _CHART_CPK})
def clause_3(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    rule = rule_text(doc, batch, "L06:3")
    with open_report(doc, doc_type=_DOC_TYPE) as carrier:
        if carrier.issue:
            return issue_proof(carrier, rule_text=rule, requirement="原件应包含可读的控制图")
        findings = Findings(carrier, rule)
        for chart in CAPACITY_CHARTS:
            candidates, scope = grids(carrier, titles=(chart,))
            findings.add_scope(scope)
            if not candidates:
                findings.missing(chart, f"未找到“{chart}”", scope.searched_sources, (chart,))
                continue
            fact = short_term_cpk(findings, candidates, chart)
            if fact is not None:
                _cpk(findings, "Cpk", fact, chart, _CHART_CPK)
        return findings.finish()
