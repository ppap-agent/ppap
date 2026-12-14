"""Features observations and coverage."""

from __future__ import annotations

from audit.checker_lib.li.proof_shard_c import SPECIAL, SPECIAL_PARENT, SPECIAL_RISK, SPECIAL_STEP, raw, word
from audit.kernel.process_matrix import Proof, first_sheet, require_rows, special_detail
from audit.proofs import EachRow, NonEmptyExpect, ReadScope, StructuralPrerequisite
from audit.tools.audit_ir import Unread
from audit.tools.carrier_proofs import CarrierWorkbook, SelectedRows, block_matching_scope
from audit.tools.layout_extractors import DetailRow


def entries(carrier: CarrierWorkbook, rule: str, each: EachRow) -> SelectedRows:
    columns = each.columns
    if not isinstance(each.predicate, NonEmptyExpect):
        raise TypeError("expected_presence")
    proof = Proof(carrier, rule)
    sheet = first_sheet(proof, SPECIAL, locate_absence=True)
    table = special_detail(proof, sheet, (*columns, SPECIAL_PARENT)) if sheet else None
    if not table or not require_rows(proof, table, SPECIAL_STEP):
        return SelectedRows((), tuple(proof.outcomes))
    rows = tuple((f"{table.sheet.ws.title}!R{r}", DetailRow(r, {name: carrier.form_field(table.fact(r, name), each.predicate) for name in columns}, {})) for r in table.rows)
    return SelectedRows(rows, tuple(proof.outcomes))


def risk_rows(carrier: CarrierWorkbook, rule: str, each: EachRow, prerequisite: StructuralPrerequisite | None = None) -> SelectedRows:
    columns = each.columns
    if not isinstance(each.predicate, NonEmptyExpect):
        raise TypeError("expected_presence")
    proof = Proof(carrier, rule)
    sheet = first_sheet(proof, SPECIAL, locate_absence=True, prerequisite=prerequisite)
    if not each.when:
        raise TypeError("risk_condition_required")
    high = each.when.matches
    table = special_detail(proof, sheet, columns, risk=True) if sheet else None
    if not table or not sheet:
        if sheet and prerequisite and prerequisite.table_clause_id:
            owner = Proof(carrier, rule)
            special_detail(owner, sheet, prerequisite.table_columns)
            block_matching_scope(proof.outcomes, owner.outcomes, prerequisite.table_clause_id)
        return SelectedRows((), tuple(proof.outcomes))
    if not table.rows:
        return SelectedRows((), scope=ReadScope(total=0, checked=0, empty_basis="没有填写步骤或风险评估的行", searched_sources=(table.area,)))
    rows = []
    for r in table.rows:
        fields = {name: table.fact(r, name) for name in columns}
        risk = fields[SPECIAL_RISK]
        if not isinstance(risk, Unread) and high.is_violated_by(word(raw(risk))):
            start = sheet.right_of(r, table.column(SPECIAL_RISK))
            for col in range(start, min(start + 2, sheet.ws.max_column + 1)):
                fact = sheet.cell(r, col)
                if isinstance(fact, Unread) or word(raw(fact)):
                    fields[SPECIAL_RISK] = fact
                    break
        rows.append((f"{sheet.ws.title}!R{r}", DetailRow(r, {name: carrier.form_field(value, high if name == SPECIAL_RISK else each.predicate) for name, value in fields.items()}, {})))
    return SelectedRows(tuple(rows))
