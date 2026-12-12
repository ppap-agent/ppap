"""NIO N15 项目问题清单: each clause reads the 项目问题清单汇总 sheet and returns a proof over located cells."""

from typing import Any

from audit.checker_lib.issue_rows import actions, risk, select_issues
from audit.checker_lib.nio.proof_shard_d import ISSUE_BLANK, issue_closure, issue_sheet
from audit.checker_lib.report_headers import ISSUE_FIELDS, ISSUE_REPORT, issue_fields, required
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.proofs import ClauseProof, DeadlineCriterion, NonEmptyExpect
from audit.tools.audit_ir import RawFact
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedRows
from documents.original import Original

Result = ClauseProof | PreparedProof


@clause("N15:1", formats=STANDARD_TABLE_FORMATS, read=ISSUE_REPORT, obligations=required("蔚来", ISSUE_FIELDS, ISSUE_BLANK))
def header_fields_filled(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return issue_fields(carrier, roles, *issue_sheet(carrier))


@clause("N15:2", formats=STANDARD_TABLE_FORMATS)
def open_status_has_issue_description(doc: Original, batch: GroupContextInput) -> Result:
    return issue_closure(doc, batch, "N15:2")


def _issues(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return select_issues(carrier, rule, columns, *issue_sheet(carrier), header_rows=40)


@clause("N15:3", formats=STANDARD_TABLE_FORMATS, read=ISSUE_REPORT, obligations=actions("蔚来", NonEmptyExpect(), DeadlineCriterion(precision="instant")))
def corrective_actions_complete_and_current(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _issues(carrier, rule, columns)


@clause("N15:4", formats=STANDARD_TABLE_FORMATS, read=ISSUE_REPORT, obligations=risk("蔚来"))
def risk_classification_is_yes_or_no(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _issues(carrier, rule, columns)
