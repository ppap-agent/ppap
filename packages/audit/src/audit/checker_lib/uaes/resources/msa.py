"""Measurement system analysis originals (U05); aliases read from UAES corpus files."""

from documents.pdf import GroupingMode, GroupingSpec, OutputMode, OutputSpec, PdfSpec, SheetNameMode, TitleSectionRule

from audit.engine.rule_engine.contracts import ColumnModel, SectionModel, SheetModel

from . import PER_PAGE, PICTURES, STITCHED, WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS

# Plan headings: the clause's own words plus the spellings read from UAES plans.
PLAN_COLUMNS = {
    # Compared whole (工序号 is no serial); the bilingual heading "序号/S/N" (574-527) is one of its spellings.
    "序号": ("序号", "no", "no.", "itemno", "item", "序号/s/n", "序号s/n", "序号/no.", "序号no.", "序号/no", "序号no"),
    "零件号": ("零件号", "零件编号", "partno", "partnumber", "适用范围", "项目名", "机种名", "机种", "产品名称", "零件名称"),
    "特性名称": ("测量项目", "测量参数", "测量特性", "特性名称", "检验项目", "inspectionitem"),
    "量具名称": ("量具名称", "测量工具名称", "测量设备名称", "工具名称", "设备名称", "gaugename", "gagename"),
    "量具编号": ("量具编号", "工具编号", "测量设备编号", "设备编号", "设备代码", "量具代码", "gaugeno", "gageno"),
    "计划分析类型": ("计划分析类型", "分析类型", "分析方法", "研究类型", "msa类型", "分析项目", "评价方法", "evaluatedmethod"),
}

# A plan column declaring each gauge 计量型 or 计数型 ("量具类型（计量型或计数型）/Gauge Type (variable or attribute)").
PLAN_GAUGE_TYPE = ("量具类型", "gaugetype")

# Unlike plan scope (which may be a model or project name), an identity match requires a part-number field.
PART_NUMBER_FIELDS = ("零件号", "件号", "零件代号", "零件编号", "零件号码", "Part No.", "Part No", "Part No/零件号", "Part Number", "Product number")
# 零件名称 is an alias of 零件号 (product owner, 2026-12-01): a report without a part-number field of its own
# names its part in the part-name field ("零件名称：F01RD0YA40"); only the ID atom written there counts, never a
# name such as "节气门". A report with both uses its part-number field.
PART_NAME_AS_NUMBER_FIELDS = ("零件名称", "Part Name")
# Plan-table columns that may write the part number (产品负责人 2026-12-01). Read only when the plan has no part-number
# column, and only a single whole ID atom written in the cell counts ("F01RD0YA40", not a product name).
PLAN_NAME_COLUMNS_WITH_PART = ("产品名称",)
# In a gauge list, the heading right after the gauge name that writes only 「编号」 or 「编号/No.」 is the gauge number:
# a spelling read from UAES lists, not a clause ruling; compared compact, without "/". A bare 编号 is not a general
# alias (产品编号, 零件编号).
GAUGE_NUMBER_BESIDE_NAME = ("编号", "编号no.", "编号no")
# Labels after which a plan's header (the text above the table) writes the part number of every row; used only when
# the table has no part-number column of its own (product owner, 2026-12-04).
PLAN_HEADER_PART_LABELS = ("零件号", "零件编号", "产品编号", "产品件号", "Part No.", "Part No", "Part Number", "Product No.", "Product No", "Product Number")
MEASUREMENT_FIELDS = {
    "parameter": ("测量参数", "Measure parameter", "Measuring parameter", "特性", "特 性", "Denote Requirement", "标注要求"),
    "limit": ("参数规格", "Parameter specification"),
    "unit": ("测量单位", "测量参数单位", "measurement unit", "unit of measurement"),
}

# Measurement system analysis: the plan, GR&R analysis reports and Kappa (attribute) studies.
DOCUMENT = (
    (
        # The 776 plans sit on a sheet named 目录 and are found by their header row instead.
        SheetModel(canonical_name="MSA计划表", include_keywords=("测量系统分析计划", "msa计划")),
        # 量具重复性和再现性分析表 (776), 双性分析 (V040); their 数据表/双性数据 sheets hold raw readings.
        SheetModel(canonical_name="GRR报告", include_keywords=("重复性和再现性分析", "重复性与再现性分析", "重复性及再现性分析报告", "双性分析"), exclude_keywords=("数据",)),
        # GP12检验人员 Kappa分析 (776); sheet1/Sheet1 attribute studies are found by their A-1/B-1 trial columns.
        SheetModel(canonical_name="Kappa报告", include_keywords=("kappa",), exclude_keywords=("scratch",)),
    ),
    (
        SectionModel(
            header_search_max_row=WHOLE_SHEET_ROWS,
            header_search_max_col=WHOLE_SHEET_COLS,
            canonical_name="MSA计划区",
            sheet_name="MSA计划表",
            header_anchors=("序号", "量具名称", "计划日期"),
            header_hit=2,
            # Found by content (the 776 plans on a sheet named 目录), a plan also carries its dates;
            # a 计数型MSA sheet has 序号 and 量具名称 too.
            sheet_identity_anchors=("计划日期",),
            row_anchors=("序号",),
            row_stop_on_first_blank=False,
            row_max_blank_streak=WHOLE_SHEET_ROWS,
            row_stop_markers=("编制/日期", "审核/日期", "编制人", "批准人"),
        ),
        SectionModel(
            canonical_name="Kappa试验区",
            sheet_name="Kappa报告",
            header_anchors=("A-1", "B-1"),
            header_hit=2,
            row_anchors=("A-1",),
            header_search_max_row=WHOLE_SHEET_ROWS,
            header_search_max_col=WHOLE_SHEET_COLS,
            row_stop_on_first_blank=False,
            row_max_blank_streak=WHOLE_SHEET_ROWS,
        ),
    ),
    (
        *(ColumnModel(canonical_name=field, section_name="MSA计划区", aliases=aliases) for field, aliases in PLAN_COLUMNS.items()),
        ColumnModel(canonical_name="计划日期", section_name="MSA计划区", aliases=("计划开始日期", "计划完成日期", "计划日期")),
        ColumnModel(canonical_name="A-1", section_name="Kappa试验区", aliases=("A-1",)),
        ColumnModel(canonical_name="B-1", section_name="Kappa试验区", aliases=("B-1",)),
    ),
)


# 574/527 MSA PDF: one titled report per page group; the list and plan pages are scans, read in their transcribed copy.
PDF_SPECS = (
    PdfSpec(
        grouping=GroupingSpec(
            mode=GroupingMode.TITLE_SECTIONS,
            section_rules=(
                TitleSectionRule(label="测量系统分析计划", all_of=("测量系统分析计划",)),
                TitleSectionRule(label="重复性及再现性分析报告", all_of=("重复性及再现性分析报告",)),
                TitleSectionRule(label="重复性及再现性分析数据", all_of=("重复性及再现性分析数据记录表",)),
                TitleSectionRule(label="重复性及再现性分析控制图", all_of=("均值极差控制图",)),
                TitleSectionRule(label="Kappa Attribute Report", all_of=("MSA—Attribute Report",)),
                # A gauge list and an MSA plan, each titled on every page: two groups, so a plan never stitches onto
                # the list before it (its extra columns would be dropped). Both spellings, as either may be unreadable.
                TitleSectionRule(label="监视和测量装置清单", any_of=("监视和测量装置清单", "Measurement Gauge List")),
                TitleSectionRule(label="MSA计划表", any_of=("MSA计划表", "MSA Planning Form")),
            ),
        ),
        output=OutputSpec(mode=OutputMode.SHEET_PER_GROUP, sheet_name_mode=SheetNameMode.GROUP_LABEL, **PICTURES),
    ),
    STITCHED,
    PER_PAGE,
)

# A Cgk record heads each of its areas in its own column: "测量设备 Measurement equipment", "特性参量Characteristic",
# "标准件standard". Some bilingual labels name a field only inside one area (product owner, 2026-12-04); compared as
# whole labels, colons aside. The standard area names its master part, never the measured part or the gauge.
REPORT_AREAS = {"equipment": ("测量设备",), "characteristic": ("特性参量",), "standard": ("标准件",)}
EQUIPMENT_GAUGE_NAME = ("名称 Object",)
EQUIPMENT_GAUGE_NUMBER = ("编号 Equipment No.",)
CGK_CHARACTERISTIC_PART_NUMBER = ("测量对象 Measur. Object",)
CHARACTERISTIC_PART_NAME = ("名称 Designation",)

# Report header labels, as written beside their values.
GAUGE_NAME = ("量具名称", "Measure name", "gauge name 量具名称", "Applicable Gage", "Gage Name")
GAUGE_NUMBER = ("量具编号", "Measure no", "量具编号 gauge No.", "Gage Number", "Gage No")
PART_NUMBER = ("零件号", "件号", "Part Number零件号", "Product number", "零件代号")
