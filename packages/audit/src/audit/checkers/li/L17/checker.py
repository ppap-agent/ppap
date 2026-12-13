"""Li Auto L17 零件提交保证书: each clause is a declared check proved over the carrier workbook, DOCX or original pages."""

from typing import Any

from audit.checker_lib.psw import (
    LI_PSW,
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
from audit.clauses import SearchInput, clause
from audit.proofs import Warrant, WarrantCheck
from audit.tools.audit_ir import RawFact
from audit.tools.carrier_proofs import DOCX_TABLE_FORMATS, CarrierWorkbook, SelectedFields, SelectedRows


@clause("L17:1", formats=DOCX_TABLE_FORMATS, read=open_delivery, obligations=delivery_attachments("理想"))
def clause_1(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return delivery_rows(carrier, rule, columns)


@clause("L17:2", formats=DOCX_TABLE_FORMATS, read=open_warrant, obligations=warrant_precision("理想"))
def clause_2(carrier: CarrierWorkbook, rule: str, field: str) -> SelectedFields:
    return warrant_weight(carrier, rule, field)


@clause("L17:3", formats=DOCX_TABLE_FORMATS, obligations=Warrant(LI_PSW, WarrantCheck.COMPANY_SEAL))
def clause_3(query: SearchInput[Warrant]):
    return visual_warrant(query)


@clause("L17:4", formats=DOCX_TABLE_FORMATS, read=open_warrant, obligations=supplier_format("理想"))
def clause_4(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return warrant_fields(carrier, roles)


@clause("L17:5", formats=DOCX_TABLE_FORMATS, obligations=Warrant(LI_PSW, WarrantCheck.SIGNATURE_AND_SEAL))
def clause_5(query: SearchInput[Warrant]):
    return visual_warrant(query)


@clause("L17:6", formats=DOCX_TABLE_FORMATS, read=open_warrant, obligations=required_warrant("理想"))
def clause_6(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return warrant_fields(carrier, roles)


@clause("L17:7", formats=DOCX_TABLE_FORMATS, obligations=Warrant(LI_PSW, WarrantCheck.SUBMISSION_REASON))
def clause_7(query: SearchInput[Warrant]):
    return visual_warrant(query)


@clause("L17:8", formats=DOCX_TABLE_FORMATS, obligations=Warrant(LI_PSW, WarrantCheck.DISPOSITION_AND_RESULTS))
def clause_8(query: SearchInput[Warrant]):
    return visual_warrant(query)


@clause("L17:9", formats=DOCX_TABLE_FORMATS, obligations=Warrant(LI_PSW, WarrantCheck.APPROVAL_DATE))
def clause_9(query: SearchInput[Warrant]):
    return visual_warrant(query)


@clause("L17:10", formats=DOCX_TABLE_FORMATS, obligations=Warrant(LI_PSW, WarrantCheck.APPROVAL_COMMENTS))
def clause_10(query: SearchInput[Warrant]):
    return visual_warrant(query)
