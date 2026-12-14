"""DVP&R 表头、计划列和数字序号明细。"""

from dataclasses import replace

from audit.kinds import PpapDocumentType
from audit.proofs import InSetExpect
from audit.tools.carrier_proofs import NumberedLayout
from audit.tools.layout_extractors import ColumnBindSpec, FieldBindSpec

DVPR_FIELD_SPECS: dict[str, FieldBindSpec] = {
    "版本号": FieldBindSpec(("版本号",), directions=("inline", "below"), max_offset=1),
    "修订日期": FieldBindSpec(("修订日期",), directions=("inline", "below"), max_offset=1),
    "修订部门/姓名": FieldBindSpec(("修订部门/姓名", "修订部门姓名"), directions=("inline", "below"), max_offset=1),
    "零件/总成名称": FieldBindSpec(("零件/总成名称",), directions=("inline", "right"), max_offset=24),
    "适用车型": FieldBindSpec(("适用车型",), directions=("inline", "right"), max_offset=24),
    "零件/总成编号": FieldBindSpec(("零件/总成编号", "零件总成编号"), directions=("inline", "right"), max_offset=24),
    "供应商名称": FieldBindSpec(("供应商名称",), directions=("inline", "right"), max_offset=24),
}
DVPR_COLUMNS: dict[str, ColumnBindSpec] = {
    "序号": ColumnBindSpec(("序号", "序列号", "no", "no.", "序号no", "序号no."), exact=True),
    "试验项目": ColumnBindSpec(("试验项目",)),
    "试验要求": ColumnBindSpec(("试验要求",)),
    "试验标准/方法": ColumnBindSpec(("试验标准/方法", "试验标准方法")),
    "试验类型": ColumnBindSpec(("试验类型",)),
    "完成节点": ColumnBindSpec(("完成节点",)),
    "试验地点": ColumnBindSpec(("试验地点",)),
    "数量": ColumnBindSpec(("数量",), exclude=("样品", "样本", "单次")),
    "状态": ColumnBindSpec(("状态",)),
    "外观属性": ColumnBindSpec(("外观属性",)),
    "计划开始": ColumnBindSpec(("计划开始",)),
    "计划结束": ColumnBindSpec(("计划结束",)),
    "试验实际开始日期": ColumnBindSpec(("试验实际开始日期",)),
    "试验实际结束日期": ColumnBindSpec(("试验实际结束日期",)),
    "实际试验结果": ColumnBindSpec(("实际试验结果", "试验结果")),
    "试验报告编号": ColumnBindSpec(("试验报告编号", "报告编号", "文件编号")),
}
DVPR_PLAN_ROLES = ("试验项目", "试验要求", "试验标准/方法", "试验类型", "完成节点", "试验地点", "数量", "状态", "外观属性", "计划开始", "计划结束")
DVPR_STRUCTURAL_COLUMNS = ("序号", *DVPR_PLAN_ROLES)
DVPR_HARD_TOOLING = InSetExpect(allowed=("硬模件",))
DVPR_VALID_RESULTS = InSetExpect(allowed=("合格", "视同", "偏差认可"))


def design_plan(*, exact: bool) -> NumberedLayout:
    header = tuple((key, replace(spec, directions=spec.directions[1:]) if exact else spec) for key, spec in DVPR_FIELD_SPECS.items())
    columns = tuple((key, replace(spec, exact=True) if exact else spec) for key, spec in DVPR_COLUMNS.items())
    return NumberedLayout(
        PpapDocumentType.DVP_R,
        ("dvp&r", "试验项目", "子计划", "工作表", "table"),
        "序号",
        ("序号", "试验项目", "试验要求", "试验类型"),
        header,
        columns,
        ("职责说明",),
        fallback_all=exact,
    )
