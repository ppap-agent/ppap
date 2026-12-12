"""Annual test tables. Sheet membership and the end of each section depend on the customer layout."""

from openpyxl.worksheet.worksheet import Worksheet

from audit.proofs import FilledRow, InSetExpect, NonEmptyExpect, ReadScope, RowChoice, is_blank_token
from audit.tools.audit_ir import Read
from audit.tools.carrier_proofs import CarrierWorkbook, SelectedFields, SelectedRows, violated_scope
from audit.tools.layout_extractors import ColumnBindSpec, DetailRow

WRITTEN = NonEmptyExpect(blank_tokens=("NA",))
REQUIREMENTS = ("试验项目", "试验要求", "试验标准/方法")


def frequency(customer: str) -> RowChoice:
    return RowChoice(
        customer,
        "试验项目",
        "测试频率",
        WRITTEN,
        InSetExpect(allowed=("ELV试验", "禁限用", "EMC试验")),
        (InSetExpect(allowed=("每两年",)), "对应行的“测试频率”列内容必须为“每两年”"),
        (InSetExpect(allowed=("每年", "每半年")), "对应行的“测试频率”列内容必须为“每年”或“每半年”"),
    )


def requirements(customer: str) -> FilledRow:
    return FilledRow(customer, REQUIREMENTS, WRITTEN)


def details(carrier: CarrierWorkbook, rule: str, roles: tuple[str, ...], sheets: tuple[Worksheet, ...], scope: ReadScope, *, stop_after_empty: int | None = None) -> SelectedRows:
    if not sheets:
        failure = violated_scope(carrier, point_id="annual", requirement="须有年度试验要求表格", observation="原件中未找到年度试验要求表格", rule_text=rule, scope=scope)
        return SelectedRows((), (failure,))
    columns = {role: ColumnBindSpec((role, "试验标准方法") if role == "试验标准/方法" else (role,), exact=True) for role in roles}
    rows: list[tuple[str, DetailRow]] = []
    issues = []
    scopes = []
    for sheet in sheets:
        table = carrier.required_table(
            sheet,
            columns,
            roles,
            # Multi-column checks pair every row. A single sample column counts each merged cell once.
            inherit_merged=roles if len(roles) > 1 else (),
            stop_tokens=() if stop_after_empty else ("签署栏",),
            stop_after_empty=stop_after_empty,
            header_max_row=sheet.max_row or 1,
            row_filter=lambda fields: any(not isinstance(fact, Read) or not is_blank_token(fact.raw, blank_tokens=WRITTEN.blank_tokens) for fact in fields.values()),
        )
        scopes.append(table.scope)
        if not table.rows:
            empty = "该列没有任何填写内容" if len(roles) == 1 else "没有任何试验频率数据行" if "测试频率" in roles else "没有任何试验要求数据行"
            issues.append(
                violated_scope(
                    carrier, point_id=f"{sheet.title}!columns", requirement=f"须有{'、'.join(roles)}列及数据行", observation=table.header_failure or empty, rule_text=rule, scope=table.scope
                )
            )
        rows.extend((f"{sheet.title}!R{row.row_index}", row) for row in table.rows)
    return SelectedRows(tuple(rows), tuple(issues), ReadScope.combine(*scopes))


def samples(carrier: CarrierWorkbook, rule: str, role: str, sheets: tuple[Worksheet, ...], scope: ReadScope) -> SelectedFields:
    selected = details(carrier, rule, (role,), sheets, scope)
    return SelectedFields(tuple((key, row.fields[role]) for key, row in selected.rows), selected.layout, selected.scope)
