"""测量比较报告的逐件对标与签署区。"""

from audit.checker_lib.uaes.resources import PER_PAGE, WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS
from audit.checker_lib.uaes.resources.measurement_comparison import FORMATS, SIGNERS, TITLE
from audit.clauses import clause
from audit.proofs import SignedForm
from audit.tools.signatures import FormLayout

_SIGNOFF_QUOTE = "文件必须包含测量比较报告；该报告底部必须有“供应商”“UAES 技术中心”“UAES 测量部门”“UAES 供应商质量开发工程师”四个字段，且四个对应区域均有签字。缺报告、缺字段或任一签字缺失均不通过。"
_SEAL_QUOTE = "供应商侧签署区除签字外还须加盖供应商有效印章。"
_SAMPLE_QUOTE = "使用联电 F-PU-166 V02 测量对比表式时，双方须对同一批约定的零件、同一尺寸逐件记录实测值。双方各至少测量 5 件，每件的每个约定尺寸均须填写双方实测值，已确认的少测或漏填列为缺测。"
_COMPARISON_QUOTE = (
    "列出每一对非零差异的双方实测值、绝对差、偏差率及位置，勾选接受时仍须列出。偏差率大于 20% 时，标明超限并提示双方共同查因。恰为 20% 不算超限。测量差异超限本身不判尺寸超公差，也不单凭此项判不通过。"
)
_FORMULA_QUOTE = "偏差率为同件同尺寸双方实测值之差的绝对值除以公差带宽度，以百分数表示。按未舍入的数值与限值比较。"


@clause(
    "MCMP:1",
    title="测量对标与四方签署",
    formats=FORMATS,
    obligations=SignedForm(TITLE, SIGNERS, _SIGNOFF_QUOTE, _SEAL_QUOTE, "供应商", _SAMPLE_QUOTE, _COMPARISON_QUOTE, _FORMULA_QUOTE, minimum=5, maximum_percent=20),
)
def clause_1() -> FormLayout:
    return FormLayout(PER_PAGE, WHOLE_SHEET_ROWS, WHOLE_SHEET_COLS)
