"""Li Auto L16 零部件年度试验要求: each clause is a declared check proved over the carrier workbook."""

from audit.checker_lib.li.proof_shard_d import FREQUENCY_CRITERIA, QUALITY_LEVEL, annual_rule_1, annual_rule_2, annual_rule_3, annual_rule_4, annual_rule_5, annual_rule_6
from audit.clauses import clause, clause_rule_text
from audit.contracts import GroupContextInput
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from documents.original import Original


@clause("L16:1", formats=STANDARD_TABLE_FORMATS, field_criteria={"质量等级": QUALITY_LEVEL})
def clause_1(doc: Original, batch: GroupContextInput):
    return annual_rule_1(doc, clause_rule_text(doc, batch, customer="理想"))


@clause("L16:2", formats=STANDARD_TABLE_FORMATS, field_criteria={"测试频率": FREQUENCY_CRITERIA})
def clause_2(doc: Original, batch: GroupContextInput):
    return annual_rule_2(doc, clause_rule_text(doc, batch, customer="理想"))


@clause("L16:3", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput):
    return annual_rule_3(doc, clause_rule_text(doc, batch, customer="理想"))


@clause("L16:4", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput):
    return annual_rule_4(doc, clause_rule_text(doc, batch, customer="理想"))


@clause("L16:5", formats=STANDARD_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput):
    return annual_rule_5(doc, clause_rule_text(doc, batch, customer="理想"))


@clause("L16:6", formats=STANDARD_TABLE_FORMATS)
def clause_6(doc: Original, batch: GroupContextInput):
    return annual_rule_6(doc, clause_rule_text(doc, batch, customer="理想"))
