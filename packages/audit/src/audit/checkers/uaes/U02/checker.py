"""测量比较报告的签署区。"""

from audit.checker_lib.uaes.resources import PER_PAGE, WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS
from audit.checker_lib.uaes.resources.measurement_comparison import FORMATS, SIGNERS, TITLE
from audit.clauses import clause
from audit.proofs import SignedForm
from audit.tools.signatures import FormLayout

_SIGNOFF_QUOTE = "文件必须包含测量比较报告；该报告底部必须有“供应商”“UAES 技术中心”“UAES 测量部门”“UAES 供应商质量开发工程师”四个字段，且四个对应区域均有签字。缺报告、缺字段或任一签字缺失均不通过。"
_SEAL_QUOTE = "供应商侧签署区除签字外还须加盖供应商有效印章。"


@clause("MCMP:1", title="测量比较报告四方签字与供应商印章", formats=FORMATS, obligations=SignedForm(TITLE, SIGNERS, _SIGNOFF_QUOTE, _SEAL_QUOTE, "供应商"))
def clause_1() -> FormLayout:
    return FormLayout(PER_PAGE, WHOLE_SHEET_ROWS, WHOLE_SHEET_COLS)
