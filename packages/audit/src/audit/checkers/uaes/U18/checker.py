"""追溯表区域及供应商签署。"""

from types import MappingProxyType

from audit.checker_lib.uaes.resources.traceability import SIGN_FIELDS, TRACEABILITY_AREAS
from audit.clauses import clause
from audit.proofs import TraceableAreas

_TABLE_QUOTE = "文件必须包含“供应商零件追溯”表；该表内“基本信息”“分供方追溯”“生产过程追溯”“交付追溯”“追溯状态总结”五个区域必须分别存在实质内容。"
_AREA_QUOTE = "表存在且五个区域均有内容才通过；缺少表或任一区域没有内容即不通过。"
_SIGN_QUOTE = "文件代表供应商的签署栏还须同时具备手写签字与供应商有效印章，缺一即不通过。"


@clause(
    "TRACE:1",
    title="供应商零件追溯表五个区域实质内容与供应商签章",
    formats=frozenset({".pdf", ".xls", ".xlsm", ".xlsx", ".docx"}),
    obligations=TraceableAreas(areas=tuple(TRACEABILITY_AREAS.items()), marks=MappingProxyType(SIGN_FIELDS), table_quote=_TABLE_QUOTE, content_quote=_AREA_QUOTE, sign_quote=_SIGN_QUOTE),
)
def clause_1() -> None:
    return None
