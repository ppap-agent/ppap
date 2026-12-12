"""Li Auto L14 生产系统产能评估报告: each clause is a declared check proved over the carrier workbook."""

from typing import Any

from audit.checker_lib.li.proof_shard_d import capacity_fields, capacity_rule_2, capacity_rule_3, capacity_rule_4, capacity_rule_5, capacity_rule_6
from audit.checker_lib.report_headers import CAPACITY_FIELDS, CAPACITY_REPORT, required
from audit.clauses import clause, clause_rule_text
from audit.contracts import GroupContextInput
from audit.tools.audit_ir import RawFact
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook
from documents.original import Original


@clause("L14:1", formats=STANDARD_TABLE_FORMATS, read=CAPACITY_REPORT, obligations=required("理想", CAPACITY_FIELDS))
def clause_1(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return capacity_fields(carrier, roles)


@clause("L14:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput):
    return capacity_rule_2(doc, clause_rule_text(doc, batch, customer="理想"))


@clause("L14:3", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput):
    return capacity_rule_3(doc, clause_rule_text(doc, batch, customer="理想"))


@clause("L14:4", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput):
    return capacity_rule_4(doc, clause_rule_text(doc, batch, customer="理想"))


@clause("L14:5", formats=STANDARD_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput):
    return capacity_rule_5(doc, clause_rule_text(doc, batch, customer="理想"))


@clause("L14:6", formats=STANDARD_TABLE_FORMATS)
def clause_6(doc: Original, batch: GroupContextInput):
    return capacity_rule_6(doc, clause_rule_text(doc, batch, customer="理想"))
