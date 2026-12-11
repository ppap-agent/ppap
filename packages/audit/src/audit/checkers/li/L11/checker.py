"""Process flow diagram checks for identity, step details and continuity."""

from audit.checker_lib.li.proof_shard_c import (
    FLOW,
    FLOW_FIELDS,
    FLOW_TYPES,
    Proof,
    first_sheet,
    flow_content,
    flow_definitions,
    flow_detail,
    frozen_text,
    open_process_workbook,
    product_special,
    right_fields,
)
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.proofs import ClauseProof
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from documents.original import Original

_DEFINITIONS = ("工序名称", *FLOW_TYPES)


@clause("L11:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=FLOW) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L11:1"))
        if sheet := first_sheet(proof, FLOW):
            fields = {name: value for name, value in FLOW_FIELDS.items() if name != "修订日期"}
            for name, fact in right_fields(sheet, fields, max_rows=80, max_cols=80).items():
                proof.require(name, fact)
        return proof.finish()


@clause("L11:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=FLOW) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L11:2"))
        if (sheet := first_sheet(proof, FLOW)) and (table := flow_detail(proof, sheet, ("工序名称", "产品特殊特性", "过程特殊特性"))):
            product_special(proof, table)
        return proof.finish()


@clause("L11:3", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=FLOW) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L11:3"))
        if (sheet := first_sheet(proof, FLOW)) and (table := flow_detail(proof, sheet, ("工序名称", "过程特殊特性"))):
            flow_content(proof, table, "过程特殊特性", category=True)
        return proof.finish()


@clause("L11:4", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=FLOW) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L11:4"))
        if (sheet := first_sheet(proof, FLOW)) and (table := flow_detail(proof, sheet, ("工序名称", "操作描述"))):
            flow_content(proof, table, "操作描述")
        return proof.finish()


@clause("L11:5", formats=STANDARD_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=FLOW) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L11:5"))
        if (sheet := first_sheet(proof, FLOW)) and (table := flow_detail(proof, sheet, _DEFINITIONS, definitions=True)):
            flow_definitions(proof, table, connections=False)
        return proof.finish()


@clause("L11:6", formats=STANDARD_TABLE_FORMATS)
def clause_6(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=FLOW) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L11:6"))
        if (sheet := first_sheet(proof, FLOW)) and (table := flow_detail(proof, sheet, _DEFINITIONS, definitions=True)):
            flow_definitions(proof, table, connections=True)
        return proof.finish()
