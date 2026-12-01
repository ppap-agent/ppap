"""Workbook carriers, header regions and roles of sample-history forms."""

from audit.engine.rule_engine.contracts import ColumnModel, SectionModel, SheetModel

from . import WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS, combine

CHANGE = "工程更改一览表"
DELIVERY = "样品提交履历表"

# These aliases describe header roles, not shorter names for individual pieces of rule logic.
_CHANGE_ALIASES = {
    "项目": ("项目",),
    "零件号": ("零件号", "件号", "零件编号", "物料号", "物料编号", "partno", "partnumber"),
    "变更内容简述": ("变更内容", "更改内容", "变更说明", "更改说明", "变更描述", "更改描述", "修订记录", "修订内容"),
    "变更原因": ("变更原因", "更改原因", "修改原因", "修订原因"),
    "时间": ("时间", "日期", "变更日期", "更改日期", "变更时间", "更改时间", "修订日期", "初始版本图纸时间", "变更版本图纸时间"),
}
_DELIVERY_ALIASES = {
    "批次": ("批次", "样件批次号", "样件编号", "试制批号"),
    "数量": ("数量", "送样数量", "生产数量", "送样件数"),
    "送样日期": ("日期", "时间", "送样日", "送样日期"),
    "交付目的": ("变更内容", "设变说明", "目的", "交付目的"),
    "工程设变状态": ("设变状态", "更改状态", "工程设变状态", "更改等级"),
}
FIELDS = tuple(_CHANGE_ALIASES)
DIMENSIONS = tuple(_DELIVERY_ALIASES)
DOCUMENT = (
    (SheetModel(canonical_name=CHANGE, include_keywords=(CHANGE,)), SheetModel(canonical_name=DELIVERY, include_keywords=("样品提交履历", "送样履历"))),
    tuple(
        SectionModel(
            canonical_name=carrier,
            sheet_name=carrier,
            header_anchors=fields,
            row_anchors=fields,
            header_search_max_row=WHOLE_SHEET_ROWS,
            header_search_max_col=WHOLE_SHEET_COLS,
            row_anchor_match="any",
            row_stop_on_first_blank=False,
            row_max_blank_streak=WHOLE_SHEET_ROWS,
        )
        for carrier, fields in ((CHANGE, FIELDS), (DELIVERY, DIMENSIONS))
    ),
    tuple(
        ColumnModel(canonical_name=name, section_name=carrier, aliases=aliases) for carrier, columns in ((CHANGE, _CHANGE_ALIASES), (DELIVERY, _DELIVERY_ALIASES)) for name, aliases in columns.items()
    ),
)
RESOURCE = combine(DOCUMENT)
