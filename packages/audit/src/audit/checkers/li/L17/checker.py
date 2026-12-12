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
from audit.clauses import clause
from audit.contracts import GroupContextInput
from audit.tools.audit_ir import RawFact
from audit.tools.carrier_proofs import DOCX_TABLE_FORMATS, CarrierWorkbook, SelectedFields, SelectedRows
from documents.original import Original


@clause("L17:1", formats=DOCX_TABLE_FORMATS, read=open_delivery, obligations=delivery_attachments("理想"))
def clause_1(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return delivery_rows(carrier, rule, columns)


@clause("L17:2", formats=DOCX_TABLE_FORMATS, read=open_warrant, obligations=warrant_precision("理想"))
def clause_2(carrier: CarrierWorkbook, rule: str, field: str) -> SelectedFields:
    return warrant_weight(carrier, rule, field)


@clause("L17:3", formats=DOCX_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput):
    return visual_warrant(doc, batch, LI_PSW, 3)


@clause("L17:4", formats=DOCX_TABLE_FORMATS, read=open_warrant, obligations=supplier_format("理想"))
def clause_4(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return warrant_fields(carrier, roles)


@clause("L17:5", formats=DOCX_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput):
    return visual_warrant(doc, batch, LI_PSW, 5)


@clause("L17:6", formats=DOCX_TABLE_FORMATS, read=open_warrant, obligations=required_warrant("理想"))
def clause_6(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return warrant_fields(carrier, roles)


@clause("L17:7", formats=DOCX_TABLE_FORMATS)
def clause_7(doc: Original, batch: GroupContextInput):
    return visual_warrant(doc, batch, LI_PSW, 7)


@clause("L17:8", formats=DOCX_TABLE_FORMATS)
def clause_8(doc: Original, batch: GroupContextInput):
    return visual_warrant(doc, batch, LI_PSW, 8)


@clause("L17:9", formats=DOCX_TABLE_FORMATS)
def clause_9(doc: Original, batch: GroupContextInput):
    return visual_warrant(doc, batch, LI_PSW, 9)


@clause("L17:10", formats=DOCX_TABLE_FORMATS)
def clause_10(doc: Original, batch: GroupContextInput):
    return visual_warrant(doc, batch, LI_PSW, 10)
