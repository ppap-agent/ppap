"""Process special characteristics and preventive actions."""

from audit.checker_lib.li.proof_shard_c import (
    SPECIAL,
    SPECIAL_COLUMNS_REQUIRED,
    SPECIAL_FIELDS,
    SPECIAL_PARENT,
    SPECIAL_PREVENTION,
    SPECIAL_RISK,
    SPECIAL_STEP,
    Proof,
    compact,
    first_sheet,
    frozen_text,
    open_process_workbook,
    raw,
    require_rows,
    right_fields,
    special_detail,
    word,
)
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.proofs import ClauseProof
from audit.tools.audit_ir import Unread
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from documents.original import Original


@clause("L12:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=SPECIAL) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L12:1"))
        if sheet := first_sheet(proof, SPECIAL):
            for name, fact in right_fields(sheet, SPECIAL_FIELDS, max_rows=4, max_cols=24).items():
                proof.require(name, fact)
        return proof.finish()


@clause("L12:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=SPECIAL) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L12:2"))
        if (sheet := first_sheet(proof, SPECIAL)) and (table := special_detail(proof, sheet, SPECIAL_COLUMNS_REQUIRED)) and require_rows(proof, table, SPECIAL_STEP):
            for row in table.rows:
                if not proof.observe(SPECIAL_STEP, table.fact(row, SPECIAL_STEP)):
                    continue
                for name in SPECIAL_COLUMNS_REQUIRED:
                    if name not in (SPECIAL_STEP, SPECIAL_PARENT):
                        proof.require(name, table.fact(row, name))
        return proof.finish()


@clause("L12:3", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=SPECIAL) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L12:3"))
        if (sheet := first_sheet(proof, SPECIAL)) and (table := special_detail(proof, sheet, (SPECIAL_STEP, SPECIAL_RISK, SPECIAL_PREVENTION), risk=True)):
            proof.met(table.area)
            for row in table.rows:
                risk = table.fact(row, SPECIAL_RISK)
                if not proof.observe(SPECIAL_RISK, risk):
                    continue
                if compact(raw(risk)) != "高风险":
                    start = sheet.right_of(row, table.column(SPECIAL_RISK))
                    for column in range(start, min(start + 2, sheet.ws.max_column + 1)):
                        candidate = sheet.cell(row, column)
                        if isinstance(candidate, Unread) or word(raw(candidate)):
                            risk = candidate
                            break
                if proof.observe(SPECIAL_RISK, risk) and compact(raw(risk)) == "高风险":
                    proof.require(SPECIAL_STEP, table.fact(row, SPECIAL_STEP))
                    proof.require(SPECIAL_PREVENTION, table.fact(row, SPECIAL_PREVENTION))
        return proof.finish()
