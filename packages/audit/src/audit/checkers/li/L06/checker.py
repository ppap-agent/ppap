"""Li Auto initial process capability study."""

from decimal import Decimal
from typing import Any

from audit.checker_lib.li.proof_shard_a import (
    CAPACITY,
    CAPACITY_CHARTS,
    Findings,
    grids,
    open_report,
    rule_text,
    short_term_cpk,
    table_grids,
)
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.kinds import PpapDocumentType
from audit.proofs import BoundsCriterion, ClauseProof, InSetExpect
from audit.tools.audit_ir import RawFact, check_bounds
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, issue_proof
from documents.original import Original

_DOC_TYPE = PpapDocumentType.INITIAL_PROCESS_CAPACITY_STUDY
_PROCESS = "工序流程编号"


_CHART_CPK = BoundsCriterion(unit="无量纲", lower=Decimal("1.33"), lower_inclusive=False, require_number=True)
_PHASE_CPK = _CHART_CPK.model_copy(update={"allowed_tokens": ("NA",)})
_PHASE_DECISION = InSetExpect(allowed=("达标",))


def _cpk(findings: Findings, role: str, fact: RawFact[Any], subject: str, criterion: BoundsCriterion) -> None:
    findings.add_proof(check_bounds(findings.carrier.translate_fact(fact), criterion, point_id=findings.point(f"{subject} {role}"), field=role, rule_quote=findings.rule))


def _phase(doc: Original, batch: GroupContextInput, *, cpk: bool) -> ClauseProof | PreparedProof:
    role = "P阶段Cpk结果" if cpk else "P阶段结果判定"
    rule = rule_text(doc, batch, "L06:1" if cpk else "L06:2")
    with open_report(doc, doc_type=_DOC_TYPE) as carrier:
        if carrier.issue:
            return issue_proof(carrier, rule_text=rule, requirement="原件应包含可读的产品过程CCSC特性管理清单")
        findings = Findings(carrier, rule)
        candidates, scope = table_grids(carrier, CAPACITY)
        findings.add_scope(scope)
        if not candidates:
            findings.missing("CCSC主表", "未找到产品过程CCSC特性管理清单", scope.searched_sources, CAPACITY.titles)
        elif len(candidates) > 1:
            findings.defect("CCSC主表", "应有唯一的产品过程CCSC特性管理清单", "匹配到多张CCSC主表", *scope.searched_sources)
        else:
            table = findings.require_table(candidates[0], CAPACITY, (_PROCESS, role))
            if table is not None:
                proof = carrier.check_column_rows(
                    table.grid.sheet,
                    first_row=table.data_start(_PROCESS),
                    key_col=table.columns[_PROCESS][1],
                    value_col=table.columns[role][1],
                    field=role,
                    criterion=_PHASE_CPK if cpk else _PHASE_DECISION,
                    rule_quote=rule,
                    stop_at_empty_key=False,
                    inherit_key=False,
                    skip_keys=("NA", *CAPACITY.aliases[_PROCESS]),
                )
                if proof is not None:
                    findings.add_proof(proof)
                else:
                    findings.defect(_PROCESS, "CCSC数据区应有有效工序流程编号", "未识别到有效的工序流程编号数据行", table.grid.region(table.header))
        return findings.finish()


@clause("L06:1", formats=STANDARD_TABLE_FORMATS, field_criteria={"P阶段Cpk结果": _PHASE_CPK})
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _phase(doc, batch, cpk=True)


@clause("L06:2", formats=STANDARD_TABLE_FORMATS, field_criteria={"P阶段结果判定": _PHASE_DECISION})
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
