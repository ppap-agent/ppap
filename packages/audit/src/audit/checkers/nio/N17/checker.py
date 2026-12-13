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
from audit.clauses import PreparedProof, SearchInput, clause
from audit.proofs import ClauseProof, Warrant, WarrantCheck
from audit.tools.audit_ir import RawFact
from audit.tools.carrier_proofs import DOCX_TABLE_FORMATS, CarrierWorkbook, SelectedFields, SelectedRows

Result = ClauseProof | PreparedProof


@clause("N17:1", formats=DOCX_TABLE_FORMATS, read=open_delivery, obligations=delivery_attachments("蔚来"))
def deliverables_have_attachments(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return delivery_rows(carrier, rule, columns)


@clause("N17:2", formats=DOCX_TABLE_FORMATS, read=open_warrant, obligations=warrant_precision("蔚来"))
def weight_has_four_decimals(carrier: CarrierWorkbook, rule: str, field: str) -> SelectedFields:
    return warrant_weight(carrier, rule, field)


@clause("N17:3", formats=DOCX_TABLE_FORMATS, obligations=Warrant(NIO_PSW, WarrantCheck.COMPANY_SEAL))
def company_seal_or_authorization(query: SearchInput[Warrant]) -> Result:
    return visual_warrant(query)


@clause("N17:4", formats=DOCX_TABLE_FORMATS, read=open_warrant, obligations=supplier_format("蔚来"))
def supplier_name_slash_code(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return warrant_fields(carrier, roles)


@clause("N17:5", formats=DOCX_TABLE_FORMATS, obligations=Warrant(NIO_PSW, WarrantCheck.SIGNATURE_AND_SEAL))
def signature_and_seal_present(query: SearchInput[Warrant]) -> Result:
    return visual_warrant(query)


@clause("N17:6", formats=DOCX_TABLE_FORMATS, read=open_warrant, obligations=required_warrant("蔚来"))
def key_fields_filled(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return warrant_fields(carrier, roles)


@clause("N17:7", formats=DOCX_TABLE_FORMATS, obligations=Warrant(NIO_PSW, WarrantCheck.SUBMISSION_REASON))
def submission_reason_selected(query: SearchInput[Warrant]) -> Result:
    return visual_warrant(query)


@clause("N17:8", formats=DOCX_TABLE_FORMATS, obligations=Warrant(NIO_PSW, WarrantCheck.DISPOSITION_AND_RESULTS))
def disposition_and_results_marked(query: SearchInput[Warrant]) -> Result:
    return visual_warrant(query)


@clause("N17:9", formats=DOCX_TABLE_FORMATS, obligations=Warrant(NIO_PSW, WarrantCheck.APPROVAL_DATE))
def conditional_approval_date_current(query: SearchInput[Warrant]) -> Result:
    return visual_warrant(query)


@clause("N17:10", formats=DOCX_TABLE_FORMATS, obligations=Warrant(NIO_PSW, WarrantCheck.APPROVAL_COMMENTS))
def conditional_approval_comments_filled(query: SearchInput[Warrant]) -> Result:
    return visual_warrant(query)
