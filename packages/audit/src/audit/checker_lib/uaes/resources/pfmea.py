"""PFMEA (潜在过程失效模式及后果分析) originals (U07); aliases read from UAES corpus files."""

from audit.engine.rule_engine.contracts import ColumnModel, SectionModel, SheetModel

from . import PER_PAGE, STITCHED, WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS

_AREA = "PFMEA失效区"

# A recommendation and the person who made it have different roles.
ACTION_FIELDS = {
    "建议措施": ("recommendedaction", "actionsrecommended", "recommendation", "建议措施", "推奨処置", "推奨対策"),
    "责任人": ("responsibility", "responsible", "责任人", "责任者", "责任部门", "責任者"),
    "目标日期": ("completiondate", "targetdate", "完成日期", "目标日期", "完了目標日", "目標完了日"),
}
EXCLUDED = {"目标日期": ("actual", "实际", "實際", "実績")}

# The same action captions delimit the initial scores in workbooks and scans.
HEADERS = {
    "失效模式": ("failuremode", "失效模式", "故障模式", "故障モード"),
    "失效后果": ("effectsoffailure", "effectoffailure", "potentialeffect", "失效后果", "故障影响", "失效影响", "故障影響"),
    "失效起因": ("potentialcause", "mechanism", "失效起因", "失效原因", "故障原因"),
    "预防控制": ("prevention", "预防控制", "予防管理", "工程管理予防"),
    "探测控制": ("controlsdetection", "探测控制", "検出管理", "工程管理検出"),
    "严重度": ("sev", "severity", "严重度", "严酷度", "厳重度"),
    "频度": ("occ", "occur", "occurrence", "频度", "发生度", "発生度", "発生頻度"),
    "探测度": ("det", "detec", "detect", "detection", "detectability", "探测度", "检出度", "検出度"),
    "RPN": ("rpn", "风险优先数", "riskprioritynumber"),
    "AP": ("actionpriority", "行动优先级", "措施优先级"),
    **ACTION_FIELDS,
    "采取的措施": ("actiontaken", "actionstaken", "采取的措施", "实施的措施", "実施処置", "実施対策"),
    "措施结果": ("actionresult", "actionsresults", "措施结果", "処置結果", "対策結果"),
}

# The failure analysis table. The 776/A40 workbooks name their sheet 专用PFMEA; converted PDF
# pages (Table_*) are found by their header row. AIAG forms repeat S/O/D under 措施结果
# (Actions Results) one row lower; the scores nearest the header row are the analysis ones.
DOCUMENT = (
    (SheetModel(canonical_name="PFMEA", include_keywords=("pfmea",)),),
    (
        SectionModel(
            canonical_name=_AREA,
            sheet_name="PFMEA",
            header_anchors=("失效模式", "失效起因", "严重度", "频度", "探测度"),
            header_hit=4,
            # A class mark in the first item can itself be S, O or D.
            column_band=0,
            column_stop_headers=(*HEADERS["建议措施"], *HEADERS["采取的措施"], *HEADERS["措施结果"]),
            header_search_max_row=WHOLE_SHEET_ROWS,
            header_search_max_col=WHOLE_SHEET_COLS,
            # A failure item is a row with any of its mode, cause or scores; every physical row is visited.
            row_anchors=("失效模式", "失效起因", "严重度", "频度", "探测度"),
            row_anchor_match="any",
            row_stop_on_first_blank=False,
            row_max_blank_streak=WHOLE_SHEET_ROWS,
            # 776/A40 close the table with the legend of internal process characteristic symbols.
            row_stop_markers=("内部过程特性符号",),
        ),
    ),
    (
        # "Process/Function/ Requirements 工序/功能/要求" (776/A40), "项目 / 功能\nItem/Function" (V040),
        # "Process Step /\nFunction\n过程步骤 / 功能" (脱敏版), "项目/功能\nItem/Function" (通用表单模板).
        ColumnModel(canonical_name="功能", section_name=_AREA, aliases=("工序/功能/要求", "项目 / 功能", "过程步骤 / 功能", "项目/功能")),
        ColumnModel(canonical_name="要求", section_name=_AREA, aliases=("Requirement\n要求",)),
        ColumnModel(canonical_name="失效模式", section_name=_AREA, aliases=("潜在的故障模式", "潜在失效模式", "Potential Failure Mode")),
        ColumnModel(canonical_name="失效后果", section_name=_AREA, aliases=("潜在的故障影响", "潜在失效后果", "潜在失效影响", "Potential Effects of Failure")),
        ColumnModel(canonical_name="严重度", section_name=_AREA, aliases=("SEV严重度", "严重度", "Severity 严重度", "严重度Severity", "Sev", "S")),
        ColumnModel(canonical_name="类别", section_name=_AREA, aliases=("CLASS类别", "级别", "Classification 类分")),
        ColumnModel(
            canonical_name="失效起因", section_name=_AREA, aliases=("潜在的引起故障的机理", "潜在失效起因 / 机理", "潜在失效原因", "潜在失效起因/机理", "Potential Cause(s)/Mechanism(s) of Failure")
        ),
        ColumnModel(canonical_name="频度", section_name=_AREA, aliases=("OCC频度", "频度", "Occurrence 频度", "频度Occurrence", "Occur", "O")),
        ColumnModel(
            canonical_name="预防控制",
            section_name=_AREA,
            aliases=("预防控制", "Current Process Controls Prevention目前的预防控制", "预防\nPrevent", "Current Process Controls\nPrevention\n现行过程控制\n预防"),
        ),
        ColumnModel(
            canonical_name="探测控制",
            section_name=_AREA,
            aliases=("探测控制", "目前的探测控制", "探测\nDetect", "Current Process Controls\nDetection\n现行过程控制\n探 测"),
        ),
        ColumnModel(canonical_name="探测度", section_name=_AREA, aliases=("D\nE\nT\n探测度", "探测度", "Detection 测度探", "探测度Detect", "探测度Det", "D")),
    ),
)

PDF_SPECS = (STITCHED, PER_PAGE)

# Words that open the area after the failure items: a revision history ("改版理由和内容 Revision
# reason", "Revision Explaination 修改说明"), the symbol legend, or the signature row.
FOOTER_MARKERS = ("改版理由", "revision reason", "修改说明", "内部过程特性符号", "prepared 编制", "approved 批准")


# Specific labels first: "改版理由和内容 Revision reason" is the revision description, not the version field.
REVISION_FIELDS = {
    "内容": ("修改说明", "修改内容", "变更内容", "更改内容", "改版理由", "修订说明", "revisionexplain", "revisionreason", "修改记录", "变更说明"),
    "修改人": ("修改人", "修订人", "变更人", "revisedby", "更改人", "作成", "madeby"),
    "日期": ("日期", "date"),
    "版本": ("版本号", "版本", "版次", "rev.no", "revno", "rev.", "ver"),
}
