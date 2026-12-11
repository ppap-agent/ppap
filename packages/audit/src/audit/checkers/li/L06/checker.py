"""Li Auto initial process capability study."""

from audit.checker_lib.li.proof_shard_a import (
    CAPACITY,
    CAPACITY_CHARTS,
    FORM_BLANKS,
    Findings,
    compact,
    grids,
    open_report,
    present,
    required_label,
    rule_text,
    table_grids,
)
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.kinds import PpapDocumentType
from audit.proofs import ClauseProof
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, issue_proof
from documents.original import Original

_DOC_TYPE = PpapDocumentType.INITIAL_PROCESS_CAPACITY_STUDY
_PROCESS = "工序流程编号"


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
                checked = False
                uncertain = False
                for row in table.rows(_PROCESS):
                    process = findings.read(_PROCESS, table.cell(row, _PROCESS))
                    uncertain |= process is None
                    if process is None or not present(process, (*FORM_BLANKS, "na")):
                        continue
                    if compact(process.raw).lower() in {compact(alias).lower() for alias in CAPACITY.aliases[_PROCESS]}:
                        continue
                    checked = True
                    fact = table.cell(row, role)
                    if cpk:
                        findings.cpk(role, fact, allow_na=True)
                    else:
                        findings.require_set(role, fact, ("达标",))
                if not checked and not uncertain:
                    findings.defect(_PROCESS, "CCSC数据区应有有效工序流程编号", "未识别到有效的工序流程编号数据行", table.grid.region(table.header))
        return findings.finish()


@clause("L06:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _phase(doc, batch, cpk=True)


@clause("L06:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    return _phase(doc, batch, cpk=False)


@clause("L06:3", formats=STANDARD_TABLE_FORMATS)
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
            ability = required_label(findings, candidates, "短期过程能力", ("短期过程能力",), rows=80, cols=40)
            if ability is None:
                continue
            cpk = required_label(findings, candidates, "Cpk", ("Cpk", "cpk"), rows=80, cols=40)
            if cpk is not None:
                grid, label = cpk
                findings.cpk("Cpk", grid.form_value(label, direction="right", width=6, stop_labels=("短期过程能力", "Cpk"), blanks=FORM_BLANKS))
        return findings.finish()
