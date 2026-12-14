"""项目问题清单汇总表。"""

from audit.checker_lib.issue_rows import actions, closure, header, issue_layout, risk
from audit.clauses import clause
from audit.proofs import DeadlineCriterion, NonEmptyExpect, StructuralPrerequisite
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, ReportLayout

_LAYOUT = issue_layout(anchors=("项目问题清单汇总",), header_rows=40)


_ACTIONS = actions("蔚来", NonEmptyExpect(), DeadlineCriterion(precision="instant"))

_STRUCTURE = StructuralPrerequisite(sheet_clause_id="N15:1")
_RISK_STRUCTURE = StructuralPrerequisite(sheet_clause_id="N15:1", table_clause_id="N15:3", table_columns=_ACTIONS.columns)


@clause("N15:1", formats=STANDARD_TABLE_FORMATS, obligations=header("蔚来", ("none", "na", "nan")))
def header_fields_filled() -> ReportLayout:
    return _LAYOUT


@clause("N15:2", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=closure("蔚来", require_each=True))
def open_status_has_issue_description() -> ReportLayout:
    return _LAYOUT


@clause("N15:3", prerequisite=_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=_ACTIONS)
def corrective_actions_complete_and_current() -> ReportLayout:
    return _LAYOUT


@clause("N15:4", prerequisite=_RISK_STRUCTURE, formats=STANDARD_TABLE_FORMATS, obligations=risk("蔚来"))
def risk_classification_is_yes_or_no() -> ReportLayout:
    return _LAYOUT
