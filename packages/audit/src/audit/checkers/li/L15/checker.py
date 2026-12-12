"""Li Auto L15 项目问题清单: each clause is a declared check proved over the carrier workbook."""

from typing import Any

from audit.checker_lib.li.proof_shard_d import ISSUE_DEADLINE, ISSUE_REQUIRED, RISK_CHOICE, RISK_FIELD, issue_rule_2, issue_rule_3, issue_rule_4, issue_sheet
from audit.checker_lib.report_headers import ISSUE_FIELDS, ISSUE_REPORT, issue_fields, required
from audit.clauses import clause, clause_rule_text
from audit.contracts import GroupContextInput
from audit.proofs import ConditionalCriterion
from audit.tools.audit_ir import RawFact
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook
from documents.original import Original


@clause("L15:1", formats=STANDARD_TABLE_FORMATS, read=ISSUE_REPORT, obligations=required("理想", ISSUE_FIELDS, ("NA",)))
def clause_1(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return issue_fields(carrier, roles, *issue_sheet(carrier))


@clause("L15:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput):
    return issue_rule_2(doc, clause_rule_text(doc, batch, customer="理想"))


@clause("L15:3", formats=STANDARD_TABLE_FORMATS, field_criteria={"时间节点": ConditionalCriterion(ISSUE_DEADLINE), **dict.fromkeys(("对应措施", "负责人"), ConditionalCriterion(ISSUE_REQUIRED))})
def clause_3(doc: Original, batch: GroupContextInput):
    return issue_rule_3(doc, clause_rule_text(doc, batch, customer="理想"), ISSUE_DEADLINE.bind(batch.audit_at))


@clause("L15:4", formats=STANDARD_TABLE_FORMATS, field_criteria={RISK_FIELD: ConditionalCriterion(RISK_CHOICE)})
def clause_4(doc: Original, batch: GroupContextInput):
    return issue_rule_4(doc, clause_rule_text(doc, batch, customer="理想"))
