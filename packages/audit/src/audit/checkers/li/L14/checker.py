"""Li Auto L14 生产系统产能评估报告: each clause is a declared check proved over the carrier workbook."""

from audit.checker_lib.li.proof_shard_d import capacity_rule_1, capacity_rule_2, capacity_rule_3, capacity_rule_4, capacity_rule_5, capacity_rule_6
from audit.clauses import clause, clause_rule_text
from audit.contracts import GroupContextInput
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from documents.original import Original


@clause("L14:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput):
    return capacity_rule_1(doc, clause_rule_text(doc, batch, customer="理想"))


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
