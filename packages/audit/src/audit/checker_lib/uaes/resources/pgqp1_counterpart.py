"""The PGQP1 areas U08 reads beyond the shared declaration; aliases from UAES corpus files."""

from audit.engine.rule_engine.contracts import ColumnModel, SectionModel

from . import WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS

# 2. Special Process 关键工序 (776 PGQP1 rows 26-34): "Process/工艺 | Description/描述".
DOCUMENT = (
    (),
    (
        SectionModel(
            canonical_name="U08关键工序区",
            sheet_name="PGQP1",
            header_anchors=("U08PGQP1工艺", "U08PGQP1工艺描述"),
            header_hit=2,
            header_search_max_row=WHOLE_SHEET_ROWS,
            header_search_max_col=WHOLE_SHEET_COLS,
            row_anchors=("U08PGQP1工艺",),
            row_stop_on_first_blank=False,
            row_max_blank_streak=WHOLE_SHEET_ROWS,
            row_stop_markers=("3.Special requirements", "特殊要求"),
        ),
        # A separate SC mark and measuring method are not the tolerance or the equipment columns.
        SectionModel(
            canonical_name="U08特性标识区",
            sheet_name="PGQP1",
            header_anchors=("U08特性项目", "U08特性标识", "U08测量方法"),
            header_hit=3,
            header_compact_match=True,
            header_search_max_row=WHOLE_SHEET_ROWS,
            header_search_max_col=WHOLE_SHEET_COLS,
            row_anchors=("U08特性标识", "U08特性项目"),
            row_anchor_match="any",
            row_stop_on_first_blank=False,
            row_max_blank_streak=WHOLE_SHEET_ROWS,
            row_stop_markers=("5. Product Audit", "产品审核"),
        ),
    ),
    (
        ColumnModel(canonical_name="U08PGQP1工艺", section_name="U08关键工序区", aliases=("Process/工艺",)),
        ColumnModel(canonical_name="U08PGQP1工艺描述", section_name="U08关键工序区", aliases=("Description/描述",)),
        ColumnModel(canonical_name="U08特性项目", section_name="U08特性标识区", aliases=("Items/项目",)),
        ColumnModel(canonical_name="U08特性标识", section_name="U08特性标识区", aliases=("SC",)),
        ColumnModel(canonical_name="U08测量方法", section_name="U08特性标识区", aliases=("Measuring Method\n测量方法",)),
    ),
)

# The product audit list (5. Product Audit Requirements/产品审核要求) shares its "Items/项目 |
# Content discription/内容描述" heading with 3. Special requirements, so it is found by its title.
PRODUCT_AUDIT_TITLE = ("Product Audit Requirements", "产品审核要求")
PRODUCT_AUDIT_ITEM = ("Items/项目", "项目", "Items")
PRODUCT_AUDIT_CONTENT = ("Content discription/内容描述", "内容描述", "Content description", "Content description/内容描述", "Technical requests/技术要求", "技术要求")
