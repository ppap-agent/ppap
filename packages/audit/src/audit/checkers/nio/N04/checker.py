import re

from audit.clauses import clause
from audit.proofs import CellSearch, EachRow, NonEmptyExpect, SheetDomain
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from audit.tools.layout_extractors import ColumnBindSpec

_COLUMNS = {
    "零件编号": ColumnBindSpec(("零件编号", "零件号", "零件\n编号"), exact=True),
    "零件名称": ColumnBindSpec(("零件名称", "零件\n名称"), exact=True),
    "特性分类": ColumnBindSpec(("特性分类",), exact=True),
    "特性描述": ColumnBindSpec(("特性描述",), exact=True),
    "特性值": ColumnBindSpec(("特性值",), exact=True),
    "特性类别": ColumnBindSpec(("特殊特性类别", "特性类别"), exact=True),
    "特殊特性种类": ColumnBindSpec(("特殊特性种类",), exact=True),
    "控制方法（制造过程）": ColumnBindSpec(("控制方法（制造过程）", "控制方法(制造过程)", "控制方法"), exact=True),
    "防错方案描述": ColumnBindSpec(("防错方案描述",), exact=True),
    "频次": ColumnBindSpec(("频次", "频率"), exact=True),
    "样本数": ColumnBindSpec(("样本数", "数量"), exact=True),
}


@clause(
    "N04:1",
    formats=STANDARD_TABLE_FORMATS,
    obligations=CellSearch("蔚来", "特殊特性清单标题", "在特殊特性清单标题的同一单元格内，先填写产品编号再写标题", re.compile("(?:[A-Za-z]\\d{4,}|\\d{5,}).*特殊特性清单", re.S), unit="cell"),
)
def clause_1() -> SheetDomain:
    return SheetDomain.FEATURES


@clause("N04:2", formats=STANDARD_TABLE_FORMATS, obligations=EachRow("蔚来", "零件编号", tuple(_COLUMNS)[1:], NonEmptyExpect()))
def clause_2() -> SheetDomain:
    return SheetDomain.FEATURES
