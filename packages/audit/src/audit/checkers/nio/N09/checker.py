"""测量系统分析评价。"""

from functools import partial

from audit.checker_lib.msa import MSA_PLAN_COLUMNS, MSA_PLAN_FIELDS, MSA_TASK_FIELDS, RR_GROUPS, RR_MARKS, TASK_COMPLETE, rr_option, rr_sheets, task_status
from audit.checker_lib.nio.proof_shard_a import (
    MSA_PLAN_SHEETS,
    MSA_SUMMARY_SHEETS,
    WORKBOOK_BLANKS,
    ClauseEvidence,
    aliases_match,
    label_cells,
    read_table,
    region,
)
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.proofs import EachCriterion, EachRow, FilledGrid, NonEmptyExpect, is_blank_token
from audit.tools.audit_ir import Read
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedFields, SelectedRows, SelectedSheets, open_carrier_workbook
from audit.tools.layout_extractors import DetailRow

_TABLE = partial(open_carrier_workbook, doc_type=PpapDocumentType.MSA_REPORT)


@clause("N09:1", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachCriterion("蔚来", tuple(MSA_TASK_FIELDS), TASK_COMPLETE))
def clause_1(carrier: CarrierWorkbook, rule: str, field: str) -> SelectedFields:
    evidence = ClauseEvidence(carrier, rule)
    candidates, scope = carrier.select_sheets(include=MSA_SUMMARY_SHEETS)
    sheets = tuple(sheet for sheet in candidates if aliases_match(sheet.title, MSA_SUMMARY_SHEETS))
    summary = bool(sheets)
    if not summary:
        sheets, scope = carrier.select_sheets(include=MSA_PLAN_SHEETS)
    aliases = MSA_TASK_FIELDS[field]
    keys = aliases if summary else aliases[:1]
    for sheet in sheets:
        label = next(label_cells(sheet, lambda raw: aliases_match(raw, keys), max_rows=sheet.max_row, max_cols=sheet.max_column), None)
        if label is not None:
            return task_status(carrier, sheet, label, summary=summary, field=field)
    searched = tuple(region(carrier, sheet, 1, 1, sheet.max_row, sheet.max_column) for sheet in sheets)
    evidence.missing(field, f"未找到“{field}”字段", searched or scope.searched_sources, labels=keys)
    return SelectedFields((), tuple(evidence.outcomes))


@clause("N09:2", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("蔚来", "序号", MSA_PLAN_FIELDS, NonEmptyExpect(blank_tokens=WORKBOOK_BLANKS)))
def clause_2(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    evidence = ClauseEvidence(carrier, rule)
    sheets, scope = carrier.select_sheets(include=MSA_PLAN_SHEETS)
    tables = [read_table(carrier, sheet, MSA_PLAN_COLUMNS, columns, max_header_row=80, exact=MSA_PLAN_COLUMNS.keys()) for sheet in sheets]
    plans = [table for table in tables if table.present(columns)]
    if not plans:
        if tables:
            best = max(tables, key=lambda table: len(table.headers))
            evidence.table_ready(best, columns, MSA_PLAN_COLUMNS)
        else:
            evidence.missing("测量系统分析计划表", "未找到测量系统分析计划表", scope.searched_sources, labels=MSA_PLAN_SHEETS)
    rows = []
    for table in plans:
        evidence.table_ready(table, columns, MSA_PLAN_COLUMNS)
        for row in table.rows:
            serial = row.fields["序号"]
            if isinstance(serial, Read) and is_blank_token(serial.raw, blank_tokens=WORKBOOK_BLANKS):
                continue
            fields = {role: carrier.translate_fact(row.fields[role]) for role in columns}
            rows.append((f"{table.sheet.title}!R{row.row_index}", DetailRow(row.row_index, fields, {})))
    if not rows and not evidence.outcomes:
        evidence.missing("计划表数据行", "所有测量系统分析计划表都没有序号有内容的数据行", tuple(source for table in plans for source in table.scope.searched_sources), labels=("序号",))
    return SelectedRows(tuple(rows), tuple(evidence.outcomes))


@clause("N09:3", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=FilledGrid("蔚来", "R&R样本区", RR_GROUPS, range(3, 13), "any"))
def clause_3(carrier: CarrierWorkbook, rule: str) -> SelectedSheets:
    return rr_sheets(carrier, rule)


@clause("N09:4", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachCriterion("蔚来", ("R&R可接受结论",), RR_MARKS))
def clause_4(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return rr_option(carrier, rule, role)
