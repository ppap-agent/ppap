"""项目问题清单汇总表。"""

from audit.checker_lib.issue_rows import actions, closure, header, issue_layout, risk
from audit.clauses import clause
from audit.proofs import DeadlineCriterion, NonEmptyExpect
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, ReportLayout

_LAYOUT = issue_layout(
    anchors=("APQP项目问题清单", "项目问题清单"), header_rows=260, risk_aliases=("整车/总成/性能性、SOP+3产能风险、安全性、法律法规风险",), adjacent=True, exclude=("指南",), fallback_all=True
)


@clause("L15:1", formats=STANDARD_TABLE_FORMATS, obligations=header("理想", ("NA",)))
def clause_1() -> ReportLayout:
    return _LAYOUT


@clause("L15:2", formats=STANDARD_TABLE_FORMATS, obligations=closure("理想", require_each=False))
def clause_2() -> ReportLayout:
    return _LAYOUT


@clause("L15:3", formats=STANDARD_TABLE_FORMATS, obligations=actions("理想", NonEmptyExpect(blank_tokens=("NA",)), DeadlineCriterion(precision="day", chinese_dates=True)))
def clause_3() -> ReportLayout:
    return _LAYOUT


@clause("L15:4", formats=STANDARD_TABLE_FORMATS, obligations=risk("理想"))
def clause_4() -> ReportLayout:
    return _LAYOUT
