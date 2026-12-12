"""Li Auto L15 项目问题清单: each clause is a declared check proved over the carrier workbook."""

from audit.checker_lib.li.proof_shard_d import ISSUE_DEADLINE, ISSUE_REQUIRED, RISK_CHOICE, RISK_FIELD, issue_rule_1, issue_rule_2, issue_rule_3, issue_rule_4
from audit.clauses import clause, clause_rule_text
from audit.contracts import GroupContextInput
from audit.proofs import ConditionalCriterion
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from documents.original import Original


@clause("L15:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput):
    return issue_rule_1(doc, clause_rule_text(doc, batch, customer="理想"))


@clause("L15:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput):
    return issue_rule_2(doc, clause_rule_text(doc, batch, customer="理想"))


@clause("L15:3", formats=STANDARD_TABLE_FORMATS, field_criteria={"时间节点": ConditionalCriterion(ISSUE_DEADLINE), **dict.fromkeys(("对应措施", "负责人"), ConditionalCriterion(ISSUE_REQUIRED))})
def clause_3(doc: Original, batch: GroupContextInput):
    return issue_rule_3(doc, clause_rule_text(doc, batch, customer="理想"), ISSUE_DEADLINE.bind(batch.audit_at))


@clause("L15:4", formats=STANDARD_TABLE_FORMATS, field_criteria={RISK_FIELD: ConditionalCriterion(RISK_CHOICE)})
def clause_4(doc: Original, batch: GroupContextInput):
    return issue_rule_4(doc, clause_rule_text(doc, batch, customer="理想"))
