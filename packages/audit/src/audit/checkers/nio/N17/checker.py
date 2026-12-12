"""NIO N17 零件提交保证书: each clause reads the warrant from a spreadsheet, a Word table or PDF pages and returns a proof."""

from typing import Any

from audit.checker_lib.psw import (
    NIO_PSW,
    delivery_attachments,
    delivery_rows,
    open_delivery,
    open_warrant,
    required_warrant,
    supplier_format,
    visual_warrant,
    warrant_fields,
    warrant_precision,
    warrant_weight,
)
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.proofs import ClauseProof
from audit.tools.audit_ir import RawFact
from audit.tools.carrier_proofs import DOCX_TABLE_FORMATS, CarrierWorkbook, SelectedFields, SelectedRows
from documents.original import Original

Result = ClauseProof | PreparedProof


@clause("N17:1", formats=DOCX_TABLE_FORMATS, read=open_delivery, obligations=delivery_attachments("蔚来"))
def deliverables_have_attachments(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return delivery_rows(carrier, rule, columns)


@clause("N17:2", formats=DOCX_TABLE_FORMATS, read=open_warrant, obligations=warrant_precision("蔚来"))
def weight_has_four_decimals(carrier: CarrierWorkbook, rule: str, field: str) -> SelectedFields:
    return warrant_weight(carrier, rule, field)


@clause("N17:3", formats=DOCX_TABLE_FORMATS)
def company_seal_or_authorization(doc: Original, batch: GroupContextInput) -> Result:
    return visual_warrant(doc, batch, NIO_PSW, 3)


@clause("N17:4", formats=DOCX_TABLE_FORMATS, read=open_warrant, obligations=supplier_format("蔚来"))
def supplier_name_slash_code(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return warrant_fields(carrier, roles)


@clause("N17:5", formats=DOCX_TABLE_FORMATS)
def signature_and_seal_present(doc: Original, batch: GroupContextInput) -> Result:
    return visual_warrant(doc, batch, NIO_PSW, 5)


@clause("N17:6", formats=DOCX_TABLE_FORMATS, read=open_warrant, obligations=required_warrant("蔚来"))
def key_fields_filled(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return warrant_fields(carrier, roles)


@clause("N17:7", formats=DOCX_TABLE_FORMATS)
def submission_reason_selected(doc: Original, batch: GroupContextInput) -> Result:
    return visual_warrant(doc, batch, NIO_PSW, 7)


@clause("N17:8", formats=DOCX_TABLE_FORMATS)
def disposition_and_results_marked(doc: Original, batch: GroupContextInput) -> Result:
    return visual_warrant(doc, batch, NIO_PSW, 8)


@clause("N17:9", formats=DOCX_TABLE_FORMATS)
def conditional_approval_date_current(doc: Original, batch: GroupContextInput) -> Result:
    return visual_warrant(doc, batch, NIO_PSW, 9)


@clause("N17:10", formats=DOCX_TABLE_FORMATS)
def conditional_approval_comments_filled(doc: Original, batch: GroupContextInput) -> Result:
    return visual_warrant(doc, batch, NIO_PSW, 10)
