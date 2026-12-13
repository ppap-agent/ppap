"""包装方案正文与供应商签署。"""

from audit.checker_lib.uaes.packaging import BLOCKS, SIGNERS
from audit.clauses import clause
from audit.proofs import PackagingContent

_CONTENT_QUOTE = (
    "文件内容标题必须包含“包装方案”；文件还必须同时包含“零件基础信息”“供应商基础信息”“包装设计的基本要求”"
    "“针对该零件包装的特殊要求”“包装方案信息”“包装材料清单”六个内容块。以上七项全部满足才通过，否则不通过。"
)
_MARKS_QUOTE = "代表供应商的编制、审核、批准签署栏还须同时具备手写签字与受控印章或公章"


@clause(
    "PKG:1",
    title="包装方案标题、六个内容块与供应商签署",
    formats=frozenset({".xlsx", ".xlsm", ".xls", ".docx", ".pdf"}),
    obligations=PackagingContent(sections=BLOCKS, signers=SIGNERS, content_quote=_CONTENT_QUOTE, sign_quote=_MARKS_QUOTE),
)
def required_content_and_marks() -> None:
    return None
