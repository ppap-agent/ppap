"""Read the completion cell owned by a measurement-system-analysis task on the summary or plan sheet."""

from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.excel import merge_bounds, read_cell
from audit.models import EvidenceSource, ExcelSheet
from audit.proofs import InSetExpect, Marked, ReadScope, Undetermined, UnreadGap, is_blank_token
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import CarrierWorkbook, SelectedFields, SelectedSheets, undetermined_unread, violated_scope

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


def task_status(carrier: CarrierWorkbook, sheet: Worksheet, label: tuple[int, int], *, summary: bool, field: str) -> SelectedFields:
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
                gap = UnreadGap(point_id=f"{field}续行标签", scope_label=f"{field}续行标签", reason=owner.reason, sources=(owner.source,) if owner.source else ())
                return SelectedFields((), (Undetermined(gap=gap),))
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
    return SelectedFields(((field, fact),))


RR_SHEETS = ("量具重复性和再现性R&R分析报告", "量具重复性和再现性数据", "测量系统分析报告（r&r）", "测量系统分析报告(r&r)")
RR_GROUPS = tuple((f"评价人{name}", range(start, start + 3)) for name, start in zip("ABC", (8, 13, 18), strict=True))
RR_LABELS = ("%R&R<10%:该量具可接受。", "R&R<10%:该量具可接受。", "%R&R<10%:该量具可接受", "R&R<10%:该量具可接受")
RR_MARKS = Marked("√☑✔✓")


def rr_sheets(carrier: CarrierWorkbook, rule: str) -> SelectedSheets:
    sheets, scope = carrier.select_sheets(include=RR_SHEETS, exclude=("填表指南",))
    if sheets:
        return SelectedSheets(sheets)
    role = "量具重复性和再现性数据表"
    if carrier.source_format == "pdf":
        missing = undetermined_unread(carrier, point_id=role, scope_label=role, reason="未能从原件确认 R&R 表格范围", sources=scope.searched_sources)
        return SelectedSheets((), (missing,))
    defect = violated_scope(carrier, point_id=role, requirement=f"应提供{role}", observation="未找到R&R数据表", rule_text=rule, scope=scope)
    return SelectedSheets((), (defect,))


def rr_option(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    selection = rr_sheets(carrier, rule)
    if not selection.sheets:
        return SelectedFields((), selection.layout)
    for sheet in selection.sheets:
        for row in sheet.iter_rows():
            for cell in row:
                if not cell.value or "".join(str(cell.value).split()) not in RR_LABELS:
                    continue
                label = read_cell(carrier, sheet, cell.row, cell.column)
                if isinstance(label, Unread):
                    return SelectedFields(((role, label),))
                if cell.column == 1:
                    return SelectedFields(((role, MissingSlot(ReadScope(total=1, checked=1, searched_sources=(label.source,)))),))
                choice = read_cell(carrier, sheet, cell.row, cell.column - 1, inherit_merge=True)
                if isinstance(choice, Read):
                    choice = Read(choice.raw, choice.source, label.source)
                return SelectedFields(((role, choice),))
    sources = tuple(EvidenceSource(file_version_id=carrier.file_version_id, kind="structure", locator=ExcelSheet(sheet=sheet.title)) for sheet in selection.sheets)
    if carrier.source_format == "pdf":
        gap = undetermined_unread(carrier, point_id=role, scope_label=role, reason="未能从原件确认 R&R 可接受选项", sources=sources)
        return SelectedFields((), (gap,))
    defect = violated_scope(carrier, point_id=role, requirement=f"应提供{role}", observation="未找到“R&R<10%:该量具可接受”选项", rule_text=rule, sources=sources)
    return SelectedFields((), (defect,))
