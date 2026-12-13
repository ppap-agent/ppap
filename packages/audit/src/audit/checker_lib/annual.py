"""Annual test tables. Sheet membership and the end of each section depend on the customer layout."""

from audit.kinds import PpapDocumentType
from audit.proofs import DelimitedPair, FilledRow, InSetExpect, NonEmptyExpect, RowChoice
from audit.tools.carrier_proofs import ReportLayout

WRITTEN = NonEmptyExpect(blank_tokens=("NA",))
REQUIREMENTS = ("试验项目", "试验要求", "试验标准/方法")


def frequency(customer: str) -> RowChoice:
    return RowChoice(
        customer,
        "试验项目",
        "测试频率",
        WRITTEN,
        InSetExpect(allowed=("ELV试验", "禁限用", "EMC试验")),
        (InSetExpect(allowed=("每两年",)), "对应行的“测试频率”列内容必须为“每两年”"),
        (InSetExpect(allowed=("每年", "每半年")), "对应行的“测试频率”列内容必须为“每年”或“每半年”"),
    )


def requirements(customer: str) -> FilledRow:
    return FilledRow(customer, REQUIREMENTS, WRITTEN)


QUALITY = InSetExpect(allowed=("关键件", "重要件", "一般件"))
SUPPLIER = DelimitedPair("-", "供应商代码", "供应商全称", code_prefix=True)
VEHICLE = NonEmptyExpect(blank_tokens=("NA",))
ANNUAL_ANCHORS = ("质量等级", "试验项目", "测试频率", "供应商代码-全称", "供应商名称", "样本数量", "车型")
ANNUAL_LABELS = (*ANNUAL_ANCHORS, "试验要求", "试验标准/方法", "试验要求栏", "签署栏")


def annual_layout(anchors: tuple[str, ...], *, exact_title: bool = False, empty_run: int | None = None) -> ReportLayout:
    return ReportLayout(
        doc_type=PpapDocumentType.ANNUAL_TEST_REQUIREMENTS,
        title="表格",
        anchors=anchors,
        header_rows=None,
        stops=() if empty_run else ("签署栏",),
        status_stops=ANNUAL_LABELS,
        aliases=(("供应商名称", "供应商代码-全称"), ("试验标准/方法", "试验标准方法")),
        exact_title=exact_title,
        fallback_all=not exact_title,
        empty_run=empty_run,
        below=True,
        header_stops=("试验要求栏", "签署栏"),
    )
