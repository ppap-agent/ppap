"""生产系统产能评估表的列名与表头版式。"""

from audit.kinds import PpapDocumentType
from audit.tools.carrier_proofs import KeyTableLayout
from audit.tools.layout_extractors import ColumnBindSpec, FieldBindSpec

_CAP_HEADER_REACH = {"零件名称": 8, "零件号": 8, "供应商名称": 8, "供应商编码": 8, "产能评估总体结论": 12, "后续措施": 20}
CAPACITY_ROW_COLUMNS = (
    "线体/工序类别",
    "参与测试线体数量",
    "测试总时间（h）",
    "净利用时间（h）",
    "产出数量",
    "合格品数",
    "良率",
    "单线体/工序总产出JPH",
    "现有线体数",
    "班次/天",
    "小时/班（h）",
    "每班净利用时间（h）",
    "每月标准工作天数",
    "累积良率",
    "线体/工序预估月度产能",
    "SOP+1量纲",
    "SOP+1达成风险",
    "SOP+2预估产能",
    "SOP+2量纲",
    "SOP+2达成风险",
    "SOP+3预估产能",
    "SOP+3量纲",
    "SOP+3达成风险",
)
_CAP_ALIASES: dict[str, tuple[str, ...]] = {
    "测试总时间（h）": ("测试总时间（h）", "测试总时间(h)", "测试总时间"),
    "净利用时间（h）": ("净利用时间（h）", "净利用时间(h)", "净利用时间"),
    "小时/班（h）": ("小时/班（h）", "小时/班(h)", "小时/班"),
    "每班净利用时间（h）": ("每班净利用时间（h）", "每班净利用时间(h)", "每班净利用时间"),
}


CAPACITY_LINE = "线体/工序类别"
LAYOUT = KeyTableLayout(
    PpapDocumentType.PLANT_CAPACITY_EVALUATION_REPORT,
    "产能测试及评估",
    CAPACITY_LINE,
    ("封面", "目录", "变更", "填写指南", "指南"),
    tuple((role, FieldBindSpec((role,), directions=("right",), max_offset=reach)) for role, reach in _CAP_HEADER_REACH.items()),
    tuple((role, ColumnBindSpec(_CAP_ALIASES.get(role, (role,)), exact=True)) for role in CAPACITY_ROW_COLUMNS),
    written_key_only=True,
)
