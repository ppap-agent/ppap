import re

from audit.checker_lib.nio.proof_shard_c import (
    BLANKS,
    PFD_LEGENDS,
)
from audit.checker_lib.report_headers import required
from audit.clauses import clause
from audit.proofs import CellSearch, EachRow, FollowingStep, LineItems, ListCoverage, NonEmptyExpect, RowPresence, SheetDomain, StepMarks
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS

_HEADINGS = {
    "零件号字段": ("零件号", "零件号partnumber"),
    "零件名称字段": ("零件名称", "零件名称partname"),
    "项目车型字段": ("项目车型",),
    "供应商名称字段": ("供应商名称", "供应商名称suppliername"),
    "代码字段": ("代码", "代码code"),
    "编制日期字段": ("编制日期", "编制日期date"),
    "修订日期字段": ("修订日期", "修订日期date", "修订日期update", "revisiondate"),
    "版本字段": ("版本", "版本rev"),
    "团队字段": ("团队", "团队team"),
}

_WRITTEN = NonEmptyExpect(blank_tokens=BLANKS)


@clause("N05:1", formats=STANDARD_TABLE_FORMATS, obligations=required("蔚来", tuple(_HEADINGS), BLANKS))
def clause_1() -> SheetDomain:
    return SheetDomain.PROCESS


@clause("N05:2", formats=STANDARD_TABLE_FORMATS, obligations=RowPresence("蔚来", ("产品特殊特性",), when=("产品特性类别", _WRITTEN), written=_WRITTEN))
def clause_2() -> SheetDomain:
    return SheetDomain.PROCESS


@clause("N05:3", formats=STANDARD_TABLE_FORMATS, obligations=RowPresence("蔚来", ("过程特殊特性",), when=("过程特性类别", _WRITTEN), written=_WRITTEN))
def clause_3() -> SheetDomain:
    return SheetDomain.PROCESS


@clause("N05:4", formats=STANDARD_TABLE_FORMATS, obligations=EachRow("蔚来", "工序名称", ("操作描述",), LineItems("工序号", _WRITTEN, count_names=True)))
def clause_4() -> SheetDomain:
    return SheetDomain.PROCESS


@clause("N05:5", formats=STANDARD_TABLE_FORMATS, obligations=StepMarks("蔚来", "工序名称", tuple(PFD_LEGENDS)))
def clause_5() -> SheetDomain:
    return SheetDomain.PROCESS


@clause(
    "N05:6",
    formats=STANDARD_TABLE_FORMATS,
    obligations=CellSearch(
        "蔚来",
        "工序名称",
        "工序名称中包含进料检验、IQC或同义写法",
        re.compile("(?:进料|来料|进货)检验|iqc|(?:incoming|receiving)inspection|(?:原材料|原料|材料|外购件|外协采购件)[^、，,；;。]*?(?:检验|检测)", re.I),
    ),
)
def clause_6() -> SheetDomain:
    return SheetDomain.PROCESS


@clause("N05:7", formats=STANDARD_TABLE_FORMATS, obligations=CellSearch("蔚来", "工序名称", "工序名称中包含出货、FQC、OQC或同义写法", re.compile("出货|发运|发货|fqc|oqc|delivery|shipment", re.I)))
def clause_7() -> SheetDomain:
    return SheetDomain.PROCESS


@clause("N05:8", formats=STANDARD_TABLE_FORMATS, obligations=FollowingStep("蔚来", "工序名称", ("返工", "返修"), ("检验", "重检")))
def clause_8() -> None:
    return None


@clause("N05:9", formats=STANDARD_TABLE_FORMATS, obligations=ListCoverage("蔚来", "流程图"))
def clause_9() -> None:
    return None
