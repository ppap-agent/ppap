"""订货规范的责任签署栏和印章。"""

from audit.clauses import clause
from audit.proofs import OrderSignatures

_IMPRINT_QUOTE = "订货规范（BV）文件中必须包含受控章；没有受控章即不通过。存在疑似印章图形但章内文字或受控标识无法辨认的，按不通过处理并提示人工复核。"
_SIGNOFF_QUOTE = "供需双方的责任签署栏均须有对应负责人签字，存在空白未签栏位的按签署不闭环判。"


@clause("ORD:1", title="订货规范受控章与供需双方签署闭环", formats=frozenset({".xlsx", ".xlsm", ".xls", ".docx", ".pdf"}), obligations=OrderSignatures(_IMPRINT_QUOTE, _SIGNOFF_QUOTE))
def clause_1() -> None:
    return None
