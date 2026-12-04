"""Control plan originals (U08 and its counterparts); aliases read from UAES corpus files."""

from audit.engine.rule_engine.contracts import ColumnModel, SectionModel, SheetModel

from . import PER_PAGE, STITCHED, WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS

# Control plan: 776/A40 (multi-row AIAG header), CPO-45, V040 (PDF).
DOCUMENT = (
    (SheetModel(canonical_name="控制计划", include_keywords=("cp", "控制计划", "control plan", "sheet1", "table_")),),
    (
        SectionModel(
            header_search_max_row=WHOLE_SHEET_ROWS,
            header_search_max_col=WHOLE_SHEET_COLS,
            canonical_name="控制计划区",
            sheet_name="控制计划",
            header_anchors=("工序名称", "评价测量技术"),
            header_hit=2,
            row_anchors=("评价测量技术", "CP特殊特性", "CP规格公差", "CP产品特性", "CP过程特性"),
            row_anchor_match="any",
            # One evaluation cell merged over several characteristic rows (CPO-45 270-273) anchors each of them.
            row_expand_merged_anchors=True,
            row_stop_on_first_blank=False,
            row_max_blank_streak=WHOLE_SHEET_ROWS,
        ),
    ),
    (
        ColumnModel(canonical_name="工序名称", section_name="控制计划区", aliases=("工序名称/操作描述", "过程名称操作描述", "过程名称/操作描述")),
        # 工序号 is a bare number in 776/A40 but names the operation in CPO-45 ("1.物料检验" over 金属化膜检验 ...).
        ColumnModel(canonical_name="CP工序号", section_name="控制计划区", aliases=("工序号", "产品/过程编号")),
        # 776/A40 head it "EVALUATION/ MEASUREMENT TECHNIQUE" over three rows with 量具/编号 below.
        ColumnModel(canonical_name="评价测量技术", section_name="控制计划区", aliases=("评价/测量技术", "量具/编号", "评价测量技术")),
        # 设备/工装 (776/A40), 机器、装置、夹具、工装 (CPO-45), "生产设备\ndevice\njig" (V040).
        ColumnModel(canonical_name="CP生产资源", section_name="控制计划区", aliases=("设备/工装", "机器、装置、夹具、工装", "生产设备")),
        # These describe separate headings, not synonyms for one column. Where a requirement
        # allows alternative headings it compares all candidates, not the resolver's best hit.
        ColumnModel(canonical_name="CP设备工装", section_name="控制计划区", aliases=("设备工装", "机器装置夹具工装")),
        ColumnModel(canonical_name="CP生产资源信息", section_name="控制计划区", aliases=("生产资源", "生产资源信息", "生产设备", "工装设备")),
        # 776/A40 number every characteristic of an operation (序号); CPO-45 and V040 head it 编号.
        ColumnModel(canonical_name="CP特性编号", section_name="控制计划区", aliases=("序号", "编号")),
        ColumnModel(canonical_name="CP产品特性", section_name="控制计划区", aliases=("产品特性", "产品", "产品(Production)")),
        ColumnModel(canonical_name="CP过程特性", section_name="控制计划区", aliases=("过程特性", "过程", "过程(Process)")),
        # 特殊特性 (776/A40), 特殊特性分类 (CPO-45), "特殊/特性/\n分类\n(Special\nChar.\nClass)" (V040),
        # "特殊/特性/分类 (Special Char.\nClass)" (通用表单模板).
        ColumnModel(canonical_name="CP特殊特性", section_name="控制计划区", aliases=("特殊特性", "特殊特性分类", "特殊/特性/", "特殊/特性/分类")),
        # "TOLERANCE 规格/描述" (776/A40), 产品/过程规格/公差 (CPO-45), 产品/过程规范/公差 (V040).
        ColumnModel(canonical_name="CP规格公差", section_name="控制计划区", aliases=("规格/描述", "产品/过程规格/公差", "产品/过程规范/公差")),
        ColumnModel(canonical_name="CP频率", section_name="控制计划区", aliases=("频率",)),
        # CPO-45 writes "控制\n方法".
        ColumnModel(canonical_name="CP控制方法", section_name="控制计划区", aliases=("控制方法", "控制\n方法")),
    ),
)

# A control plan is one table continued over its pages (V040 is four pages).
PDF_SPECS = (STITCHED, PER_PAGE)

# Header labels of the identity fields U08:7 names, as written in the originals.
SUPPLIER_NAME = ("供应商/工厂", "供方/工厂", "供应商名称")
SUPPLIER_CODE = ("供应商代码", "供方代号", "供应商代号")
PREPARER = ("编制人", "编制")
VERSION = ("版本号", "版本")
DATES = ("受控日期", "创建日期", "修订日期", "修改日期", "日期(编制)", "日期(修订)", "首次编制日期", "最近修订日期")
PART_NAME = ("零件名称", "产品名称", "零件名称/描述", "产品名称/描述")
PART_NUMBER = ("零件号", "件号")
# The header's part fields: one table for CP:1, CP:6 and PSW:7 (product owner, 2026-12-04), matched as whole labels
# (identity.header_label). 物料编号 is still read for CP:1/CP:6 only.
HEADER_PART_NAME = (*PART_NAME, "Part Name", "Part Name/Description")
HEADER_PART_NUMBER = (*PART_NUMBER, "零件编号", "Part No.", "Part No", "Part Number")

# U08:3 on a PDF original: each picture placed on a page, cut out and described alone.
PICTURE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["seal"], "properties": {"seal": {"type": ["boolean", "null"]}}}
PICTURE_PROMPT = (
    "这是从控制计划PDF原件页面上裁出的一张嵌入图片。请只描述图片本身，不判断是否合格。\n"
    "seal：图片中有盖上的印章印迹（受控章、公章、专用章等，或其图像）为 true；图片中只有公司标志、表头logo、手写签名、印刷文字或表格，没有任何印章为 false；看不清为 null。"
)

# A field in the control-plan title area is a role, not a fallback to history/body text.
PROJECT_LABELS = ("项目", "项目编号", "项目号", "项目编号(可选)", "项目名称", "UAES项目编号", "车型项目", "Project", "Project No.", "Project Name")


INDEPENDENT_HEADER_FIELDS = (
    ("控制计划编号", ("控制计划编号", "控制计划号", "CP编号", "CP number", "Control Plan Number")),
    ("供应商名称", (*SUPPLIER_NAME, "Supplier/Plant", "Supplier Name")),
    ("供应商代码", (*SUPPLIER_CODE, "Supplier Code")),
    # "作成"/"作成者"/"Made by" in a header or signature area are the preparer (product owner, 2026-12-04).
    ("编制人", (*PREPARER, "Prepared by", "Made by", "作成", "作成者")),
    ("版本号", (*VERSION, "Rev. No.", "Rev. No", "Version")),
    ("受控日期/创建日期/修订日期", (*DATES, "Date (Orig.)", "Date (Rev.)")),
    ("零件名称", HEADER_PART_NAME),
    ("零件号", (*HEADER_PART_NUMBER, "物料编号")),
)

# Name fields that may write the part number beside the name ("F01R20V040磁性罩"), each named by the product owner
# (2026-12-01). Read only when the plan has no part-number field of its own, and only a single whole ID atom counts.
NAME_FIELDS_WITH_PART = ("产品名称/描述",)

# Other printed labels of the control-plan form title area. They are never read as fields; they only mark a
# neighbouring cell as another label, so a field value is not taken from it (e.g. "Latest Change Level更改等级").
OTHER_HEADER_LABELS = (
    "更改等级",
    "最新更改等级",
    "工程更改等级",
    "核心小组",
    "主要联系人",
    "联系人",
    "联系人/电话",
    "电话",
    "客户工程批准",
    "客户质量批准",
    "其他批准",
    "供应商/工厂批准",
    "Latest Change Level",
    "Engineering Change Level",
    "Core Team",
    "Key Contact/Phone",
)

PLAN_TYPE_LABELS = ("控制计划类型", "计划类型", "Control Plan Type", "Type of Control Plan")

# Explicit optional roles on a PGQP1 characteristic line (not its independent key-process table).
PG_CHARACTERISTIC_COLUMNS = (
    ColumnModel(canonical_name="对应工序", section_name="重要特性区", aliases=("对应工序", "所属工序", "工序名称", "Process Step")),
    ColumnModel(canonical_name="特性等级", section_name="重要特性区", aliases=("特性等级", "特殊特性类别", "Characteristic Class")),
)
