"""Li Auto measurement-system analysis."""

from functools import partial

from audit.checker_lib.li.proof_shard_a import (
    FORM_BLANKS,
    MSA_PLAN,
    MSA_SUMMARY,
    Findings,
    grids,
    required_label,
    table_grids,
)
from audit.checker_lib.msa import MSA_PLAN_FIELDS, MSA_TASK_FIELDS, RR_GROUPS, RR_MARKS, TASK_COMPLETE, rr_option, rr_sheets, task_status
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.proofs import DetailRows, EachCriterion, EachRow, FilledGrid, NonEmptyExpect
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, DetailBand, DetailLayout, SelectedFields, SelectedSheets, open_carrier_workbook

_DOC_TYPE = PpapDocumentType.MSA_REPORT
_TABLE = partial(open_carrier_workbook, doc_type=_DOC_TYPE)


@clause("L05:1", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachCriterion("理想", tuple(MSA_TASK_FIELDS), TASK_COMPLETE))
def clause_1(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    findings = Findings(carrier, rule)
    candidates, scope = grids(carrier, titles=MSA_SUMMARY)
    summary = bool(candidates)
    if not summary:
        candidates, scope = table_grids(carrier, MSA_PLAN)
    if not candidates:
        findings.missing(role, "未找到任务汇总表或测量系统分析计划表", scope.searched_sources, (*MSA_SUMMARY, *MSA_PLAN.titles))
    else:
        aliases = MSA_TASK_FIELDS[role]
        field = required_label(findings, candidates, role, aliases if summary else aliases[:1])
        if field is not None:
            grid, label = field
            return task_status(carrier, grid.sheet, label, summary=summary, field=role)
    return SelectedFields((), tuple(findings.outcomes))


@clause(
    "L05:2",
    formats=STANDARD_TABLE_FORMATS,
    read=_TABLE,
    obligations=DetailRows(EachRow("理想", "序号", MSA_PLAN_FIELDS, NonEmptyExpect(blank_tokens=FORM_BLANKS)), FORM_BLANKS, (), "anchor_only", nonempty="workbook"),
)
def clause_2(carrier: CarrierWorkbook, rule: str, domain: DetailRows) -> DetailLayout:
    columns = domain.row.columns
    findings = Findings(carrier, rule)
    candidates, scope = table_grids(carrier, MSA_PLAN)
    findings.add_scope(scope)
    bands = []
    if not candidates:
        findings.missing("测量系统分析计划表", "未找到测量系统分析计划表", scope.searched_sources, MSA_PLAN.titles)
    for grid in candidates:
        table = findings.require_table(grid, MSA_PLAN, columns)
        if table is None:
            continue
        bands.append(DetailBand(grid.sheet, table.header, table.columns, ("序号", "no", "no.")))
    return DetailLayout(tuple(bands), tuple(findings.outcomes))


@clause("L05:3", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=FilledGrid("理想", "R&R样本区", RR_GROUPS, range(3, 13), "all"))
def clause_3(carrier: CarrierWorkbook, rule: str) -> SelectedSheets:
    return rr_sheets(carrier, rule)


@clause("L05:4", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachCriterion("理想", ("R&R可接受结论",), RR_MARKS))
def clause_4(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return rr_option(carrier, rule, role)
