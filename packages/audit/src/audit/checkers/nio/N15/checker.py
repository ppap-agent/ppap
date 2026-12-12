"""NIO N15 项目问题清单: each clause reads the 项目问题清单汇总 sheet and returns a proof over located cells."""

from typing import Any

from audit.checker_lib.nio.proof_shard_d import ISSUE_BLANK, ISSUE_DEADLINE, ISSUE_REQUIRED, RISK_CHOICE, RISK_FIELD, issue_actions, issue_closure, issue_risk, issue_sheet
from audit.checker_lib.report_headers import ISSUE_FIELDS, ISSUE_REPORT, issue_fields, required
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.proofs import ClauseProof, ConditionalCriterion
from audit.tools.audit_ir import RawFact
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook
from documents.original import Original

Result = ClauseProof | PreparedProof


@clause("N15:1", formats=STANDARD_TABLE_FORMATS, read=ISSUE_REPORT, obligations=required("蔚来", ISSUE_FIELDS, ISSUE_BLANK))
def header_fields_filled(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return issue_fields(carrier, roles, *issue_sheet(carrier))


@clause("N15:2", formats=STANDARD_TABLE_FORMATS)
def open_status_has_issue_description(doc: Original, batch: GroupContextInput) -> Result:
    return issue_closure(doc, batch, "N15:2")


@clause("N15:3", formats=STANDARD_TABLE_FORMATS, field_criteria={"时间节点": ConditionalCriterion(ISSUE_DEADLINE), **dict.fromkeys(("对应措施", "负责人"), ConditionalCriterion(ISSUE_REQUIRED))})
def corrective_actions_complete_and_current(doc: Original, batch: GroupContextInput) -> Result:
    return issue_actions(doc, batch, "N15:3")


@clause("N15:4", formats=STANDARD_TABLE_FORMATS, field_criteria={RISK_FIELD: ConditionalCriterion(RISK_CHOICE)})
def risk_classification_is_yes_or_no(doc: Original, batch: GroupContextInput) -> Result:
    return issue_risk(doc, batch, "N15:4")
