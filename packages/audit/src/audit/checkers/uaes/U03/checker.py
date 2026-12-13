"""Accreditation obligations."""

from types import MappingProxyType

from audit.checker_lib.uaes.resources.lab_certificate import (
    FORMATS,
    LAB_DEADLINE,
    LAB_REPORT_NAMES,
    MARKS,
)
from audit.clauses import clause
from audit.proofs import Accreditation


@clause("LAB:1", title="实验室资质证书截止日期、认可标识与发证印章", formats=FORMATS, obligations=Accreditation(deadline=LAB_DEADLINE, reports=LAB_REPORT_NAMES, marks=MappingProxyType(MARKS)))
def clause_1() -> None:
    return None
