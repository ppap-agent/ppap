"""Li Auto measurement-system analysis."""

from audit.checker_lib.li.proof_shard_a import (
    FORM_BLANKS,
    MSA_ACCEPTABLE,
    MSA_PLAN,
    MSA_PLAN_FIELDS,
    MSA_RR,
    MSA_SUMMARY,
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
from audit.models import EvidenceSource
from audit.proofs import ClauseProof, InSetExpect
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, issue_proof
from documents.original import Original

_DOC_TYPE = PpapDocumentType.MSA_REPORT
_TASK_STATUS = InSetExpect(allowed=("OK",))
_TASK_LABELS = {
    "任务项一": ("任务项一测量系统分析计划", "任务项一测量系统分析计划&监控"),
    "任务项二": ("任务项二测量系统分析报告",),
}


@clause("L05:1", formats=STANDARD_TABLE_FORMATS, field_criteria=dict.fromkeys(_TASK_LABELS, _TASK_STATUS))
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    rule = rule_text(doc, batch, "L05:1")
    with open_report(doc, doc_type=_DOC_TYPE) as carrier:
        if carrier.issue:
            return issue_proof(carrier, rule_text=rule, requirement="原件应包含可读的任务完成状态")
        findings = Findings(carrier, rule)
        candidates, scope = grids(carrier, titles=MSA_SUMMARY)
        summary = bool(candidates)
        if not summary:
            candidates, scope = table_grids(carrier, MSA_PLAN)
        findings.add_scope(scope)
        if not candidates:
            findings.missing("任务状态表", "未找到任务汇总表或测量系统分析计划表", scope.searched_sources, (*MSA_SUMMARY, *MSA_PLAN.titles))
        else:
            tasks = _TASK_LABELS if summary else {role: aliases[:1] for role, aliases in _TASK_LABELS.items()}
            labels = tuple(label for aliases in tasks.values() for label in aliases)
            for role, aliases in tasks.items():
                field = required_label(findings, candidates, role, aliases, rows=40, cols=30)
                if field is not None:
                    grid, label = field
                    facts = grid.form_value(label, direction="right_band" if summary else "below_right", stop_labels=labels, reject=("是否完成",), blanks=FORM_BLANKS)
                    findings.require_set(role, facts, _TASK_STATUS)
        return findings.finish()


@clause("L05:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    rule = rule_text(doc, batch, "L05:2")
    with open_report(doc, doc_type=_DOC_TYPE) as carrier:
        if carrier.issue:
            return issue_proof(carrier, rule_text=rule, requirement="原件应包含可读的测量系统分析计划")
        findings = Findings(carrier, rule)
        candidates, scope = table_grids(carrier, MSA_PLAN)
        findings.add_scope(scope)
        if not candidates:
            findings.missing("测量系统分析计划表", "未找到测量系统分析计划表", scope.searched_sources, MSA_PLAN.titles)
        else:
            has_data = False
            for grid in candidates:
                table = findings.require_table(grid, MSA_PLAN, ("序号", *MSA_PLAN_FIELDS))
                if table is None:
                    continue
                for row in table.rows("序号"):
                    number = findings.read("序号", table.cell(row, "序号"))
                    if number is None or not present(number, FORM_BLANKS) or compact(number.raw).lower() in {"序号", "no", "no."}:
                        continue
                    has_data = True
                    for role in MSA_PLAN_FIELDS:
                        findings.nonempty(role, table.cell(row, role), FORM_BLANKS)
            if not has_data and not findings.outcomes:
                findings.defect("测量系统分析计划表", "测量系统分析计划应填写有序号的数据行", "测量系统分析计划没有任何有序号的数据行", *findings.searched)
        return findings.finish()


@clause("L05:3", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    rule = rule_text(doc, batch, "L05:3")
    with open_report(doc, doc_type=_DOC_TYPE) as carrier:
        if carrier.issue:
            return issue_proof(carrier, rule_text=rule, requirement="原件应包含可读的量具重复性和再现性数据表")
        findings = Findings(carrier, rule)
        candidates, scope = grids(carrier, titles=MSA_RR, excluded=("填表指南",))
        findings.add_scope(scope)
        if not candidates:
            findings.missing("量具重复性和再现性数据表", "未找到量具重复性和再现性数据表", scope.searched_sources, MSA_RR)
        for grid in candidates:
            subjects = (("A", 8), ("B", 13), ("C", 18))
            for evaluator, starting_row in subjects:
                role = f"评价人{evaluator}测量数据"
                seen: set[EvidenceSource | None] = set()
                empty: list[EvidenceSource] = []
                potentially_filled = 0
                for row in range(starting_row, starting_row + 3):
                    for col in range(3, 13):
                        cell = grid.cell(row, col)
                        if cell.source in seen:
                            continue
                        seen.add(cell.source)
                        read = findings.read(role, cell)
                        if read is None or present(read, FORM_BLANKS):
                            potentially_filled += 1
                        else:
                            empty.append(read.source)
                missing = 30 - potentially_filled
                if missing:
                    region = grid.region(starting_row, starting_row + 2, last_col=12)
                    findings.defect(role, f"评价人{evaluator}应填写 30 个独立读数", f"评价人{evaluator}缺少 {missing} 个独立读数", region, *empty)
        return findings.finish()


@clause("L05:4", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    rule = rule_text(doc, batch, "L05:4")
    with open_report(doc, doc_type=_DOC_TYPE) as carrier:
        if carrier.issue:
            return issue_proof(carrier, rule_text=rule, requirement="原件应包含可读的 R&R 分析结论")
        findings = Findings(carrier, rule)
        candidates, scope = grids(carrier, titles=MSA_RR, excluded=("填表指南",))
        findings.add_scope(scope)
        if not candidates:
            findings.missing("量具重复性和再现性数据表", "未找到量具重复性和再现性数据表", scope.searched_sources, MSA_RR)
        else:
            field = required_label(findings, candidates, "R&R可接受结论", MSA_ACCEPTABLE, rows=160, cols=24)
            if field is not None:
                grid, (row, col) = field
                mark = findings.read("R&R可接受结论", grid.cell(row, col - 1)) if col > 1 else None
                if col == 1 or mark is not None and not any(symbol in compact(mark.raw) for symbol in "√☑✔✓"):
                    source = mark.source if mark is not None else grid.source(row, col)
                    findings.defect("R&R可接受结论", "应勾选 R&R＜10% 且该量具可接受的选项", "R&R可接受选项左侧紧邻的位置未勾选", source)
        return findings.finish()
