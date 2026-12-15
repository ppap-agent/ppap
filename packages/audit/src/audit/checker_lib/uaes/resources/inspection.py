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
    sheet = SheetModel(canonical_name=title, include_keywords=(title, english))
    section = SectionModel(
        canonical_name=f"{title}区",
        sheet_name=title,
        header_anchors=(f"{title}序号", f"{title}要求", f"{title}评价"),
        header_hit=2,
        require_unique_columns=True,
        header_search_max_row=WHOLE_SHEET_ROWS,
        header_search_max_col=WHOLE_SHEET_COLS,
        row_anchors=(f"{title}要求", f"{title}序号", f"{title}供应商实测值", f"{title}客户实测值"),
        row_anchor_match="any",
        row_stop_on_first_blank=False,
        row_max_blank_streak=WHOLE_SHEET_ROWS,
        row_stop_markers=SIGNATURE_MARKERS,
    )
    columns = (
        ColumnModel(canonical_name=f"{title}序号", section_name=section.canonical_name, aliases=("No.",)),
        ColumnModel(canonical_name=f"{title}要求", section_name=section.canonical_name, aliases=("Requirements/要求",)),
        ColumnModel(
            canonical_name=f"{title}供应商实测值", section_name=section.canonical_name, aliases=("Actual-Value Supplier/供应商实测值", "Actual-Value Supplier 供应商实测值"), merged_header_band=True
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
            ),
            merged_header_band=True,
        ),
        ColumnModel(canonical_name=f"{title}评价", section_name=section.canonical_name, aliases=("Evaluation",)),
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
