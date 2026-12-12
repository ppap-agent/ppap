"""NIO N17 零件提交保证书: each clause reads the warrant from a spreadsheet, a Word table or PDF pages and returns a proof."""

from audit.checker_lib.nio.proof_shard_d import PSW_FORMATS, psw_clause
from audit.checker_lib.psw import delivery_attachments, delivery_rows, open_delivery, open_warrant, warrant_precision, warrant_weight
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.proofs import ClauseProof
from audit.tools.carrier_proofs import CarrierWorkbook, SelectedFields, SelectedRows
from documents.original import Original

Result = ClauseProof | PreparedProof


@clause("N17:1", formats=PSW_FORMATS, read=open_delivery, obligations=delivery_attachments("蔚来"))
def deliverables_have_attachments(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return delivery_rows(carrier, rule, columns)


@clause("N17:2", formats=PSW_FORMATS, read=open_warrant, obligations=warrant_precision("蔚来"))
def weight_has_four_decimals(carrier: CarrierWorkbook, rule: str, field: str) -> SelectedFields:
    return warrant_weight(carrier, rule, field)


@clause("N17:3", formats=PSW_FORMATS)
def company_seal_or_authorization(doc: Original, batch: GroupContextInput) -> Result:
    return psw_clause(doc, batch, "N17:3", 3)


@clause("N17:4", formats=PSW_FORMATS)
def supplier_name_slash_code(doc: Original, batch: GroupContextInput) -> Result:
    return psw_clause(doc, batch, "N17:4", 4)


@clause("N17:5", formats=PSW_FORMATS)
def signature_and_seal_present(doc: Original, batch: GroupContextInput) -> Result:
    return psw_clause(doc, batch, "N17:5", 5)


@clause("N17:6", formats=PSW_FORMATS)
def key_fields_filled(doc: Original, batch: GroupContextInput) -> Result:
    return psw_clause(doc, batch, "N17:6", 6)


@clause("N17:7", formats=PSW_FORMATS)
def submission_reason_selected(doc: Original, batch: GroupContextInput) -> Result:
    return psw_clause(doc, batch, "N17:7", 7)


@clause("N17:8", formats=PSW_FORMATS)
def disposition_and_results_marked(doc: Original, batch: GroupContextInput) -> Result:
    return psw_clause(doc, batch, "N17:8", 8)


@clause("N17:9", formats=PSW_FORMATS)
def conditional_approval_date_current(doc: Original, batch: GroupContextInput) -> Result:
    return psw_clause(doc, batch, "N17:9", 9)


@clause("N17:10", formats=PSW_FORMATS)
def conditional_approval_comments_filled(doc: Original, batch: GroupContextInput) -> Result:
    return psw_clause(doc, batch, "N17:10", 10)
