"""Materials list sections, evidence columns and counterpart document types."""

from audit.checker_lib.uaes.resources import PER_PAGE, STITCHED, WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS
from audit.engine.rule_engine.contracts import ColumnModel, SectionModel, SheetModel

# The three sign-off lines below the table.
SIGNATURES = ("供应商负责工程师签字", "UAES NE工程师签字", "UAES SQD/SQE工程师签字")

# "68501项目 材料及分供方清单", "XXX项目 材料及分供方清单".
DOCUMENT = (
    (SheetModel(canonical_name="材料清单", include_keywords=("材料及分供方清单",)),),
    (
        SectionModel(
            canonical_name="材料清单区",
            sheet_name="材料清单",
            # The header runs over three rows (6-8): 序号 and 零件可视图 are merged down them.
            header_anchors=("材料序号", "零件可视图", "材料名称和牌号"),
            header_hit=2,
            header_search_max_row=WHOLE_SHEET_ROWS,
            header_search_max_col=WHOLE_SHEET_COLS,
            row_anchors=("材料序号",),
            row_stop_on_first_blank=False,
            row_max_blank_streak=WHOLE_SHEET_ROWS,
            row_stop_markers=SIGNATURES,
        ),
    ),
    (
        ColumnModel(canonical_name="材料序号", section_name="材料清单区", aliases=("序号",)),
        ColumnModel(canonical_name="零件可视图", section_name="材料清单区", aliases=("零件可视图",)),
        ColumnModel(canonical_name="材料名称和牌号", section_name="材料清单区", aliases=("材料名称和材料牌号",)),
    ),
)

PDF_SPECS = (STITCHED, PER_PAGE)

# Header fields above the table, each label written as "中文:\nEnglish:" with its value in the next cell.
PROJECT = ("UAES项目编号：\nUAES Project No.:",)
PART_NAME = ("零件名称:\nPart Name:",)
IMDS = ("IMDS 表单ID号：\nIMDS data sheet ID:",)
PART_NUMBER = ("零件号:\nPart No:",)
PRINTED_HEADERS = {"UAES项目编号": PROJECT, "IMDS表单ID号": IMDS}

# One choice spread over several columns: an assembly level 1-5, and a component status of
# 自制 / 外协(国产, 进口) / 指定件. 完成PPAP under 部件状态 is a Y/N field of its own.
CHOICE_GROUPS = ("部件装配级别", "部件状态")
OWN_FIELDS = ("完成PPAP",)
PICTURE = "零件可视图"


DRAWING = ("图纸", "drawing")


FLOW = ("过程流程图", "PFD")


# MSL:1 names these header fields and record fields; each is found by any of its spellings.
# A spelling is read from a header label; "字段缺失" is a field none of whose spellings is a label.
SUPPLIER_COMBINED = ("一级供应商名称及代码", "供应商名称及代码", "供应商名称/代码", "supplier name/code")
SUPPLIER_ROLES = ("一级供应商名称", "一级供应商代码")


# 「供应商名称」 is the 一级供应商 above the table and the 分供方 in the table's column heads (product owner, 2026-12-04):
# HEADER_REQUIRED reads only the rows above the table head, RECORD_REQUIRED only the head rows, never the other area.
HEADER_REQUIRED = {
    "总成零件号": ("总成零件号", "零件号", "PartNo"),
    "零件名称": ("零件名称", "PartName"),
    "一级供应商名称": ("一级供应商名称", "供应商名称", "供应商", "SupplierName", "Supplier"),
    "一级供应商代码": ("一级供应商代码", "供应商代码", "SupplierCode"),
    "填表日期": ("填表日期", "日期", "Date"),
}


RECORD_REQUIRED = {
    "子零件/原材料/外协工序名称": ("零件/部件名称", "部件名称", "子零件名称", "材料名称", "工序名称", "ComponentName"),
    "子件号或材料牌号": ("分部件零件号", "子件号", "ComponentNumber", "材料牌号", "GradeCode"),
    "分供方全称": ("供应商名称", "分供方", "SupplierName"),
    "生产地址或产地": ("生产地点", "生产地址", "产地", "ProductionLocation"),
    "开发状态或质量体系认证状态": ("开发状态", "质量体系认证", "QSPassed"),
    "是否定点": ("是否定点", "定点"),
}


# MSL:2 layer two: the supplier's 编制/审核/批准 and UAES's 项目采购会签, when the template sets them.
SUPPLIER_EXTRA = ("编制", "审核", "批准")


PURCHASING = ("项目采购会签", "项目采购", "采购会签")


FORMATS = frozenset({".xlsx", ".xls", ".xlsm", ".pdf"})
