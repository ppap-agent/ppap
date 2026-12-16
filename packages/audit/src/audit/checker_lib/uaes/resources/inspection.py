"""Inspection report tabs, row/column anchors, scope markers and comparable sources."""

from dataclasses import replace

from documents.pdf import CrossCellTextSplitSpec

from audit.checker_lib.uaes.resources import PER_PAGE, STITCHED, WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS
from audit.engine.rule_engine.contracts import ColumnModel, SectionModel, SheetModel

REPORTS = {"尺寸报告": "dimension", "材料报告": "material", "功能报告": "function", "可靠性报告": "reliability"}


SIGNATURE_MARKERS = ("Supplier responsible signature", "供应商负责人")


CUSTOMER_MARKERS = ("Customer", "客户负责人")


# IR:2: the whole-table marks that exempt the function and reliability reports.
EXEMPT_REPORTS = ("功能报告", "可靠性报告")


EXEMPT_MARKS = ("无此项要求", "不适用", "N/A", "无", "见总成级试验")


APPROVAL_KINDS = ("E11", "顾客工程批准")


APPROVAL_NAMES = ("顾客工程批准", "工程批准", "偏差", "OTS", "认可")


BUBBLE = ("气泡图", "气泡", "bubble")


def _report(title: str, english: str):
    dimension = title == "尺寸报告"
    split_form = dimension or title == "材料报告"
    sheet = SheetModel(canonical_name=title, include_keywords=(title, english, "尺寸检验报告", "尺寸检验表") if dimension else (title, english))
    limits = ("尺寸报告下限", "尺寸报告上限") if dimension else ()
    section = SectionModel(
        canonical_name=f"{title}区",
        sheet_name=title,
        header_anchors=(f"{title}序号", f"{title}要求", f"{title}评价", f"{title}供应商实测值", *limits),
        sheet_identity_anchors=(f"{title}供应商实测值",),
        header_hit=2,
        require_unique_columns=True,
        header_search_max_row=WHOLE_SHEET_ROWS,
        header_search_max_col=WHOLE_SHEET_COLS,
        row_anchors=(f"{title}要求", f"{title}序号", f"{title}供应商实测值", f"{title}客户实测值"),
        row_anchor_match="any",
        row_stop_on_first_blank=False,
        row_max_blank_streak=WHOLE_SHEET_ROWS,
        row_stop_markers=(*SIGNATURE_MARKERS, "备注（供应商）", "备注(供应商)"),
    )
    columns: tuple[ColumnModel, ...] = (
        ColumnModel(canonical_name=f"{title}序号", section_name=section.canonical_name, aliases=("No.", "序号 ID", "序号") if split_form else ("No.",)),
        ColumnModel(
            canonical_name=f"{title}要求",
            section_name=section.canonical_name,
            aliases=("Requirements/要求", "额定值 Rating Value", "项目/额定值 Item / Rating Value", "名义值", "要求") if split_form else ("Requirements/要求",),
        ),
        ColumnModel(
            canonical_name=f"{title}供应商实测值",
            section_name=section.canonical_name,
            aliases=("Actual-Value Supplier/供应商实测值", "Actual-Value Supplier 供应商实测值", "实测值(供应商) Practice value(supplier)", "供应商实测值", "实测值(供应商)"),
            merged_header_band=True,
        ),
        ColumnModel(
            canonical_name=f"{title}客户实测值",
            section_name=section.canonical_name,
            aliases=(
                "客户实测值",
                "顾客实测值",
                "Actual-Value Customer/客户实测值",
                "Actual-Value Customer 客户实测值",
                "Actual-Value Customer/顾客实测值",
                "Actual-Value Customer 顾客实测值",
                "Actual-Value Customer",
                "实测值(UAES) Practice value(UAES)",
                "实测值(UAES)",
            ),
            merged_header_band=True,
        ),
        ColumnModel(canonical_name=f"{title}评价", section_name=section.canonical_name, aliases=("Evaluation", "结果 Result", "结果", "判定") if split_form else ("Evaluation",)),
    )
    if dimension:
        columns += (
            ColumnModel(canonical_name="尺寸报告下限", section_name=section.canonical_name, aliases=("下限", "下限值", "LSL")),
            ColumnModel(canonical_name="尺寸报告上限", section_name=section.canonical_name, aliases=("上限", "上限值", "USL")),
            ColumnModel(canonical_name="尺寸报告穴号", section_name=section.canonical_name, aliases=("穴号", "模穴号", "Cavity No.")),
            ColumnModel(canonical_name="尺寸报告样件号", section_name=section.canonical_name, aliases=("样件号", "样件编号", "样品编号", "Sample No.")),
        )
    return sheet, section, columns


_PARTS = [_report(title, english) for title, english in REPORTS.items()]


INSPECTION = (tuple(part[0] for part in _PARTS), tuple(part[1] for part in _PARTS), tuple(column for part in _PARTS for column in part[2]))


# A single PDF span may contain the last reading and the adjacent result mark.
PDF_SPECS = tuple(replace(spec, extraction=replace(spec.extraction, cross_cell_text_split=CrossCellTextSplitSpec(enabled=True))) for spec in (STITCHED, PER_PAGE))
FORMATS = frozenset({".xlsx", ".xlsm", ".xls", ".pdf"})

# Printed result labels and mark characters (not approval outcomes).
OK_VALUES = {"ok"}
REJECT_VALUES = {"notok", "nok", "ng"}
CHECKMARKS = {"√", "✓", "✔", "☑", "×", "x", "■", "●"}
