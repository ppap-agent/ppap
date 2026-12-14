"""Risks observations and coverage."""

from __future__ import annotations

from audit.checker_lib.li.proof_shard_c import PFMEA
from audit.kernel.process_matrix import Proof, first_sheet, pfmea_detail, require_rows
from audit.proofs import StructuralPrerequisite
from audit.tools.carrier_proofs import CarrierWorkbook, SelectedRows, block_matching_scope, rating_rows
from audit.tools.layout_extractors import DetailRow


def _ratings(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...], prerequisite: StructuralPrerequisite | None = None) -> SelectedRows:
    proof = Proof(carrier, rule)
    sheet = first_sheet(proof, PFMEA, unique=True, locate_absence=True, prerequisite=prerequisite)
    if sheet is None:
        return SelectedRows((), tuple(proof.outcomes))
    table = pfmea_detail(proof, sheet, columns)
    if table is None:
        if prerequisite and prerequisite.table_clause_id:
            owner = Proof(carrier, rule)
            pfmea_detail(owner, sheet, prerequisite.table_columns)
            block_matching_scope(proof.outcomes, owner.outcomes, prerequisite.table_clause_id)
        return SelectedRows((), tuple(proof.outcomes))
    return rating_rows(carrier, sheet.ws, columns, table.headers[columns[0]], table.headers[columns[1]], table.area)


def dimensions(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    proof = Proof(carrier, rule)
    (field,) = columns
    sheet = first_sheet(proof, PFMEA, unique=True, locate_absence=True)
    if sheet is None or (table := pfmea_detail(proof, sheet, columns, anchor=field)) is None or not require_rows(proof, table, field):
        return SelectedRows((), tuple(proof.outcomes))
    return SelectedRows(tuple((f"{field}-{row}", DetailRow(row, {field: table.fact(row, field)}, {})) for row in table.rows))
