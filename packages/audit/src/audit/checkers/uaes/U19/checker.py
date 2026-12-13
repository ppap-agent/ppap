"""顾客工程批准的否决项与签署顺序。"""

from audit.checker_lib.uaes.resources.engineering_approval import CATEGORIES, FORMATS, ROLES
from audit.clauses import clause
from audit.proofs import ApprovalRoute


@clause("CEA:1", title="否决前置与完全认可或偏差认可两路判定", formats=FORMATS, obligations=ApprovalRoute(CATEGORIES, ROLES))
def clause_1() -> None:
    return None
