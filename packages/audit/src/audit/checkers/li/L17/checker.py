"""Li Auto L17 零件提交保证书: each clause is a declared check proved over the carrier workbook, DOCX or original pages."""

from audit.checker_lib.li.proof_shard_d import (
    psw_rule_3,
    psw_rule_4,
    psw_rule_5,
    psw_rule_6,
    psw_rule_7,
    psw_rule_8,
    psw_rule_9,
    psw_rule_10,
)
from audit.checker_lib.psw import delivery_attachments, delivery_rows, open_delivery, open_warrant, warrant_precision, warrant_weight
from audit.clauses import clause, clause_rule_text
from audit.contracts import GroupContextInput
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
    return psw_rule_3(doc, batch, clause_rule_text(doc, batch, customer="理想"))


@clause("L17:4", formats=DOCX_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput):
    return psw_rule_4(doc, clause_rule_text(doc, batch, customer="理想"))


@clause("L17:5", formats=DOCX_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput):
    return psw_rule_5(doc, batch, clause_rule_text(doc, batch, customer="理想"))


@clause("L17:6", formats=DOCX_TABLE_FORMATS)
def clause_6(doc: Original, batch: GroupContextInput):
    return psw_rule_6(doc, clause_rule_text(doc, batch, customer="理想"))


@clause("L17:7", formats=DOCX_TABLE_FORMATS)
def clause_7(doc: Original, batch: GroupContextInput):
    return psw_rule_7(doc, batch, clause_rule_text(doc, batch, customer="理想"))


@clause("L17:8", formats=DOCX_TABLE_FORMATS)
def clause_8(doc: Original, batch: GroupContextInput):
    return psw_rule_8(doc, batch, clause_rule_text(doc, batch, customer="理想"))


@clause("L17:9", formats=DOCX_TABLE_FORMATS)
def clause_9(doc: Original, batch: GroupContextInput):
    return psw_rule_9(doc, batch, clause_rule_text(doc, batch, customer="理想"))


@clause("L17:10", formats=DOCX_TABLE_FORMATS)
def clause_10(doc: Original, batch: GroupContextInput):
    return psw_rule_10(doc, batch, clause_rule_text(doc, batch, customer="理想"))
