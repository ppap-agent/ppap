"""Read the completion cell owned by a measurement-system-analysis task on the summary or plan sheet."""

from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.excel import merge_bounds, read_cell
from audit.kinds import PpapDocumentType
from audit.models import EvidenceSource
from audit.proofs import InSetExpect, Marked, ReadScope, is_blank_token
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import CarrierWorkbook, DetailTableLayout, GridLayout, LabelLayout

MSA_PLAN_FIELDS = ("零件名称", "零件号", "被测参数", "基准值", "公差", "量具名称", "量具编号", "测量周期", "测量人数", "产品数量", "测量次数/人", "计划日期", "实际测量日期")
MSA_PLAN_COLUMNS = {
    **{name: (name,) for name in MSA_PLAN_FIELDS},
    "序号": ("序号", "NO", "No", "no", "No."),
    "测量次数/人": ("测量次数/人", "测量次数每人"),
    "备注": ("备注", "Remark", "remark"),
}
MSA_TASK_FIELDS = {
    "任务项一": ("任务项一测量系统分析计划", "任务项一测量系统分析计划&监控"),
    "任务项二": ("任务项二测量系统分析报告",),
}
TASK_COMPLETE = InSetExpect(allowed=("OK",))


class UnreadOwner(Unread):
    """The label is unreadable, so there is no known value cell to check."""


def task_status(carrier: CarrierWorkbook, sheet: Worksheet, label: tuple[int, int], *, summary: bool) -> RawFact[object]:
    top, left, bottom, right = merge_bounds(sheet, *label)
    first = top if summary else bottom + 1
    state = read_cell(carrier, sheet, first, right + 1, inherit_merge=True)
    end = min(sheet.max_row, bottom + int(top == bottom and left == right)) if summary else first
    boundary: tuple[EvidenceSource, ...] = ()
    for row in range(first + 1, end + 1):
        if isinstance(state, Unread) or not is_blank_token(state.raw, blank_tokens=("none", "nan", "是否完成")):
            break
        if row > bottom:
            # Read the row label before taking a status written on a continuation line.
            owner = read_cell(carrier, sheet, row, left, inherit_merge=True)
            if isinstance(owner, Unread):
                return UnreadOwner(owner.reason, owner.source)
            if not is_blank_token(owner.raw):
                boundary = (owner.source,)
                break
        state = read_cell(carrier, sheet, row, right + 1, inherit_merge=True)
    if isinstance(state, Read) and str(state.raw).strip() == "是否完成":
        # The heading and the next task bound the searched slot. Neither is a written status.
        sources = (state.source, *boundary)
        fact: RawFact[object] = MissingSlot(ReadScope(total=len(sources), checked=len(sources), searched_sources=sources))
    else:
        fact = state
    return fact


RR_SHEETS = ("量具重复性和再现性R&R分析报告", "量具重复性和再现性数据", "测量系统分析报告（r&r）", "测量系统分析报告(r&r)")
RR_GROUPS = tuple((f"评价人{name}", range(start, start + 3)) for name, start in zip("ABC", (8, 13, 18), strict=True))
RR_LABELS = ("%R&R<10%:该量具可接受。", "R&R<10%:该量具可接受。", "%R&R<10%:该量具可接受", "R&R<10%:该量具可接受")
RR_MARKS = Marked("√☑✔✓")


_MSA = PpapDocumentType.MSA_REPORT
_PLAN_TITLES = ("测量系统分析计划", "msa")
PLAN = DetailTableLayout(_MSA, "测量系统分析计划表", _PLAN_TITLES, tuple(MSA_PLAN_COLUMNS.items()), exclude=("说明", "填写指南"), exact=True)
TASKS = LabelLayout(_MSA, _PLAN_TITLES, tuple(MSA_TASK_FIELDS.items()), summary_titles=("汇总任务页", "汇总页", "summary", "任务状态汇总"))
SAMPLES = GridLayout(_MSA, RR_SHEETS, ("填表指南",))
ACCEPTABLE = LabelLayout(_MSA, RR_SHEETS, (("R&R可接受结论", RR_LABELS),), ("填表指南",), occurrence="first")
