"""Inspection obligations."""

from audit.checker_lib.uaes.inspection_rules import BUBBLE_SPEC_COMPARISON
from audit.checker_lib.uaes.resources.inspection import (
    APPROVAL_KINDS,
    APPROVAL_NAMES,
    BUBBLE,
    EXEMPT_MARKS,
    EXEMPT_REPORTS,
    FORMATS,
    OK_VALUES,
    REJECT_VALUES,
    REPORTS,
)
from audit.clauses import clause
from audit.proofs import (
    IndexedDrawing,
    ReportResults,
    ReportSignatures,
    SampleColumns,
)


@clause("IR:1", title="尺寸报告实测值列数与超差", formats=FORMATS, obligations=SampleColumns(report="尺寸报告", multiple=3, approvals=APPROVAL_KINDS, names=APPROVAL_NAMES))
def clause_1() -> None:
    return None


@clause(
    "IR:2",
    title="四报告要求列与实测值及OK",
    formats=FORMATS,
    obligations=ReportResults(reports=tuple(REPORTS), exemptible=EXEMPT_REPORTS, exemptions=EXEMPT_MARKS, accepted=frozenset(OK_VALUES), rejected=frozenset(REJECT_VALUES)),
)
def clause_2() -> None:
    return None


@clause("IR:3", title="有要求的报告供应商负责人签字与印章", formats=FORMATS, obligations=ReportSignatures(reports=tuple(REPORTS), exemptible=EXEMPT_REPORTS, exemptions=EXEMPT_MARKS))
def clause_3() -> None:
    return None


@clause("IR:4", title="同物料号与名称的气泡图及双向对齐", formats=FORMATS, obligations=IndexedDrawing(aliases=BUBBLE, comparison=BUBBLE_SPEC_COMPARISON, report="尺寸报告"))
def clause_4() -> None:
    return None
