"""Li Auto L15 项目问题清单: each clause is a declared check proved over the carrier workbook."""

from typing import Any

from audit.checker_lib.issue_rows import actions, closure, risk, select_issues, status_fields
from audit.checker_lib.li.proof_shard_d import issue_sheet
from audit.checker_lib.report_headers import ISSUE_FIELDS, ISSUE_REPORT, issue_fields, required
from audit.clauses import clause
from audit.proofs import DeadlineCriterion, NonEmptyExpect
from audit.tools.audit_ir import MissingSlot, RawFact
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, FormColumn, SelectedRows


@clause("L15:1", formats=STANDARD_TABLE_FORMATS, read=ISSUE_REPORT, obligations=required("理想", ISSUE_FIELDS, ("NA",)))
def clause_1(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return issue_fields(carrier, roles, *issue_sheet(carrier))


@clause("L15:2", formats=STANDARD_TABLE_FORMATS, read=ISSUE_REPORT, obligations=closure("理想", require_each=False))
def clause_2(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> FormColumn | MissingSlot:
    return status_fields(carrier, roles, *issue_sheet(carrier), adjacent=True, header_rows=260)


def _issues(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return select_issues(carrier, rule, columns, *issue_sheet(carrier), header_rows=260, risk_aliases=("整车/总成/性能性、SOP+3产能风险、安全性、法律法规风险",))


@clause("L15:3", formats=STANDARD_TABLE_FORMATS, read=ISSUE_REPORT, obligations=actions("理想", NonEmptyExpect(blank_tokens=("NA",)), DeadlineCriterion(precision="day", chinese_dates=True)))
def clause_3(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _issues(carrier, rule, columns)


@clause("L15:4", formats=STANDARD_TABLE_FORMATS, read=ISSUE_REPORT, obligations=risk("理想"))
def clause_4(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    return _issues(carrier, rule, columns)
