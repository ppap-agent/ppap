"""Process special characteristics and preventive actions."""

from functools import partial
from typing import Any

from audit.checker_lib.li.proof_shard_c import (
    DEFAULT_BLANK,
    SPECIAL,
    SPECIAL_COLUMNS_REQUIRED,
    SPECIAL_FIELDS,
    SPECIAL_PARENT,
    SPECIAL_PREVENTION,
    SPECIAL_RISK,
    SPECIAL_STEP,
    Proof,
    first_sheet,
    process_headers,
    raw,
    require_rows,
    special_detail,
    word,
)
from audit.checker_lib.report_headers import required
from audit.clauses import clause
from audit.proofs import EachRow, InSetExpect, NonEmptyExpect, ReadScope, RowCondition
from audit.tools.audit_ir import RawFact, Unread
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedRows, open_carrier_workbook
from audit.tools.layout_extractors import DetailRow

_TABLE = partial(open_carrier_workbook, doc_type=SPECIAL)
_WRITTEN = NonEmptyExpect(blank_tokens=DEFAULT_BLANK)
_DETAILS = tuple(name for name in SPECIAL_COLUMNS_REQUIRED if name not in (SPECIAL_STEP, SPECIAL_PARENT))
_HIGH = InSetExpect(allowed=("高风险",))


@clause("L12:1", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=required("理想", tuple(SPECIAL_FIELDS), DEFAULT_BLANK))
def clause_1(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return process_headers(carrier, roles, SPECIAL)


@clause("L12:2", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("理想", SPECIAL_STEP, _DETAILS, _WRITTEN))
def clause_2(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    proof = Proof(carrier, rule)
    sheet = first_sheet(proof, SPECIAL)
    table = special_detail(proof, sheet, (*columns, SPECIAL_PARENT)) if sheet else None
    if not table or not require_rows(proof, table, SPECIAL_STEP):
        return SelectedRows((), tuple(proof.outcomes))
    rows = tuple((f"{table.sheet.ws.title}!R{r}", DetailRow(r, {name: carrier.form_field(table.fact(r, name), _WRITTEN) for name in columns}, {})) for r in table.rows)
    return SelectedRows(rows, tuple(proof.outcomes))


@clause("L12:3", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("理想", SPECIAL_RISK, (SPECIAL_STEP, SPECIAL_PREVENTION), _WRITTEN, when=RowCondition((SPECIAL_RISK,), _HIGH)))
def clause_3(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    proof = Proof(carrier, rule)
    sheet = first_sheet(proof, SPECIAL)
    table = special_detail(proof, sheet, columns, risk=True) if sheet else None
    if not table or not sheet:
        return SelectedRows((), tuple(proof.outcomes))
    if not table.rows:
        return SelectedRows((), scope=ReadScope(total=0, checked=0, empty_basis="没有填写步骤或风险评估的行", searched_sources=(table.area,)))
    rows = []
    for r in table.rows:
        fields = {name: table.fact(r, name) for name in columns}
        risk = fields[SPECIAL_RISK]
        if not isinstance(risk, Unread) and _HIGH.is_violated_by(word(raw(risk))):
            start = sheet.right_of(r, table.column(SPECIAL_RISK))
            for col in range(start, min(start + 2, sheet.ws.max_column + 1)):
                fact = sheet.cell(r, col)
                if isinstance(fact, Unread) or word(raw(fact)):
                    fields[SPECIAL_RISK] = fact
                    break
        rows.append((f"{sheet.ws.title}!R{r}", DetailRow(r, {name: carrier.form_field(value, _HIGH if name == SPECIAL_RISK else _WRITTEN) for name, value in fields.items()}, {})))
    return SelectedRows(tuple(rows))
