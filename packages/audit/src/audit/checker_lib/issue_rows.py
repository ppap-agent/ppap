"""Project issue reports share a row key. Each customer sets the deadline precision and required values."""

from openpyxl.worksheet.worksheet import Worksheet

from audit.proofs import DeadlineCriterion, InSetExpect, NonEmptyExpect, ReadScope, RowFields
from audit.tools.audit_ir import rows_with_value
from audit.tools.carrier_proofs import CarrierWorkbook, RequiredTable, SelectedRows, violated_scope
from audit.tools.layout_extractors import ColumnBindSpec

DESCRIPTION = "问题描述"
RISK = "整车/总成功/性能性、SOP+3产能风险、安全性、法律法规风险"
WRITTEN = NonEmptyExpect(blank_tokens=("NA",))


def actions(customer: str, required: NonEmptyExpect, deadline: DeadlineCriterion) -> RowFields:
    return RowFields(customer, DESCRIPTION, {"对应措施": required, "时间节点": deadline, "负责人": required})


def risk(customer: str) -> RowFields:
    return RowFields(customer, DESCRIPTION, {RISK: InSetExpect(allowed=("Yes", "No"), case_insensitive=True)})


def issue_table(carrier: CarrierWorkbook, sheet: Worksheet, roles: tuple[str, ...], *, header_rows: int, risk_aliases: tuple[str, ...] = ()) -> RequiredTable:
    columns = {role: ColumnBindSpec((role, *risk_aliases, "SOP+3产能风险") if role == RISK else (role,)) for role in roles}
    return carrier.required_table(
        sheet,
        columns,
        roles,
        anchor_columns=(DESCRIPTION,),
        stop_tokens=("理想PTC工程师", "PPAP通过条件"),
        stop_before_field=DESCRIPTION,
        row_filter=rows_with_value(DESCRIPTION, WRITTEN),
        empty_basis="没有“问题描述”不为空的行",
        header_max_row=header_rows,
    )


def select_issues(carrier: CarrierWorkbook, rule: str, roles: tuple[str, ...], sheet: Worksheet | None, scope: ReadScope, *, header_rows: int, risk_aliases: tuple[str, ...] = ()) -> SelectedRows:
    if sheet is None:
        missing = violated_scope(carrier, point_id="issue-sheet", requirement="须有项目问题清单汇总表", observation="未见项目问题清单汇总表", rule_text=rule, scope=scope)
        return SelectedRows((), (missing,))
    table = issue_table(carrier, sheet, roles, header_rows=header_rows, risk_aliases=risk_aliases)
    if not table.found:
        failure = violated_scope(
            carrier, point_id="issue-columns", requirement="问题跟踪区须含" + "、".join(roles) + "列", observation=table.header_failure or "未读到所需列", rule_text=rule, scope=table.scope
        )
        return SelectedRows((), (failure,))
    return SelectedRows(tuple((f"{sheet.title}!R{row.row_index}", row) for row in table.rows), scope=table.scope)
