"""生产系统产能评估表的列名与表头版式。"""

from typing import Literal

from audit.kinds import PpapDocumentType
from audit.tools.carrier_proofs import KeyTableLayout
from audit.tools.layout_extractors import ColumnBindSpec, FieldBindSpec

CAPACITY_BLANK = ("none", "nan")


def _spec(*aliases: str) -> ColumnBindSpec:
    return ColumnBindSpec(tuple(aliases), exact=True)


def field_spec(*aliases: str, directions: tuple[Literal["inline", "right", "below"], ...] = ("inline", "right"), max_offset: int = 8, stop_labels: tuple[str, ...] = ()) -> FieldBindSpec:
    return FieldBindSpec(tuple(aliases), directions=directions, max_offset=max_offset, stop_labels=stop_labels)


# ── N14 生产系统产能评估报告 ──────────────────────────────────────────────────────────────────────


_CAPACITY_SHEET_EXCLUDE = ("封面", "目录", "变更", "填写指南", "指南")
CAPACITY_ANCHOR = "线体/工序类别"
CAPACITY_COLUMNS: dict[str, ColumnBindSpec] = {
    "线体/工序类别": _spec("线体/工序类别"),
    "参与测试线体数量": _spec("参与测试线体数量"),
    "测试总时间（h）": _spec("测试总时间（h）", "测试总时间(h)", "测试总时间"),
    "净利用时间（h）": _spec("净利用时间（h）", "净利用时间(h)", "净利用时间"),
    "产出数量": _spec("产出数量"),
    "合格品数": _spec("合格品数"),
    "良率": _spec("良率"),
    "单线体/工序总产出JPH": _spec("单线体/工序总产出JPH"),
    "现有线体数": _spec("现有线体数"),
    "班次/天": _spec("班次/天"),
    "小时/班（h）": _spec("小时/班（h）", "小时/班(h)", "小时/班"),
    "每班净利用时间（h）": _spec("每班净利用时间（h）", "每班净利用时间(h)", "每班净利用时间"),
    "每月标准工作天数": _spec("每月标准工作天数"),
    "累积良率": _spec("累积良率"),
    "线体/工序预估月度产能": _spec("线体/工序预估月度产能"),
    "SOP+1量纲": _spec("SOP+1量纲"),
    "SOP+1达成风险": _spec("SOP+1达成风险"),
    "SOP+2预估产能": _spec("SOP+2预估产能"),
    "SOP+2量纲": _spec("SOP+2量纲"),
    "SOP+2达成风险": _spec("SOP+2达成风险"),
    "SOP+3预估产能": _spec("SOP+3预估产能"),
    "SOP+3量纲": _spec("SOP+3量纲"),
    "SOP+3达成风险": _spec("SOP+3达成风险"),
}
CAPACITY_ALL_COLUMNS = tuple(CAPACITY_COLUMNS)
CAPACITY_HEADER = {
    "零件名称": field_spec("零件名称：", "零件名称"),
    "零件号": field_spec("零件号：", "零件号"),
    "供应商名称": field_spec("供应商名称：", "供应商名称"),
    "供应商编码": field_spec("供应商编码：", "供应商编码"),
    "产能评估总体结论": field_spec("产能评估总体结论：", "产能评估总体结论", max_offset=12),
    "后续措施": field_spec("后续措施：", "后续措施", max_offset=20),
}
LAYOUT = KeyTableLayout(
    PpapDocumentType.PLANT_CAPACITY_EVALUATION_REPORT,
    "产能测试及评估",
    CAPACITY_ANCHOR,
    _CAPACITY_SHEET_EXCLUDE,
    tuple(CAPACITY_HEADER.items()),
    tuple(CAPACITY_COLUMNS.items()),
    written_key_only=False,
    header_cols=40,
    fallback="first",
)
