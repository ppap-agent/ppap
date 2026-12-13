"""Project issue reports share a row key. Each customer sets the deadline precision and required values."""

from audit.kinds import PpapDocumentType
from audit.proofs import DeadlineCriterion, InSetExpect, NonEmptyExpect, ReportHeader, RowFields, TriggeredColumn
from audit.tools.carrier_proofs import PrintedForm, ReportLayout

DESCRIPTION = "问题描述"
RISK = "整车/总成功/性能性、SOP+3产能风险、安全性、法律法规风险"
WRITTEN = NonEmptyExpect(blank_tokens=("NA",))


def actions(customer: str, required: NonEmptyExpect, deadline: DeadlineCriterion) -> RowFields:
    return RowFields(customer, DESCRIPTION, {"对应措施": required, "时间节点": deadline, "负责人": required}, WRITTEN)


def risk(customer: str) -> RowFields:
    return RowFields(customer, DESCRIPTION, {RISK: InSetExpect(allowed=("Yes", "No"), case_insensitive=True)}, WRITTEN)


STATUSES = ("过程审核问题是否完全关闭？", "检验体系审核问题是否完全关闭？", "供应商追溯体系评审问题是否完全关闭？", "其他专项问题")


def closure(customer: str, *, require_each: bool) -> TriggeredColumn:
    return TriggeredColumn(customer, STATUSES, InSetExpect(allowed=("No",), case_insensitive=True), DESCRIPTION, WRITTEN, require_each)


def header(customer: str, blanks: tuple[str, ...]) -> ReportHeader:
    return ReportHeader(customer, dict.fromkeys(("车型", "供应商名称", "零件编号", "零件名称"), NonEmptyExpect(blank_tokens=blanks)))


def issue_layout(*, anchors: tuple[str, ...], header_rows: int, risk_aliases: tuple[str, ...] = (), adjacent: bool = False, exclude: tuple[str, ...] = (), fallback_all: bool = False) -> ReportLayout:
    return ReportLayout(
        PpapDocumentType.XIR_ASSEMBLY_ISSUE_REPORT,
        "项目问题清单汇总",
        anchors,
        header_rows,
        ("理想PTC工程师", "PPAP通过条件"),
        (DESCRIPTION, "对应措施", "时间节点", "负责人", RISK),
        PrintedForm(
            ("项目问题清单", "问题描述"),
            ("措施需要包含长期和短期措施", "专项审核必须完成", "XXXX/XX/XX"),
            ("检验体系评价标准", "检验管理体系评价结果", "供应商追溯体系评审表"),
        ),
        (("零件编号", "零件号"), *((RISK, alias) for alias in (*risk_aliases, "SOP+3产能风险"))),
        exclude,
        fallback_all,
        adjacent,
    )
