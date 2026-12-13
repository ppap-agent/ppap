"""Measurement grid layout, roles and original observations."""

from __future__ import annotations

from collections.abc import Callable, Iterator

from documents.table.address import ref
from openpyxl.worksheet.worksheet import Worksheet

from audit.models import EvidenceSource, ExcelRange
from audit.tools.audit_ir import RawFact, Read, Unread
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
)

WORKBOOK_BLANKS = ("none", "nan")

MEASUREMENT_SHEETS = ("主表", "主数据页", "尺寸检验报告", "pointlist", "datum", "gap&flush", "hole&slot", "surface", "trim", "subdatum", "mothersheet", "测量报告")

MEASUREMENT_EXCLUDE = ("说明", "dashboard", "cover", "cmm", "history", "macro", "更新记录", "封面页")

COVER_SHEETS = ("coversheet", "cover sheet", "封面")

SUPPLIER_SHEETS = ("主表", "清单", "总成", "电机")

SUPPLIER_EXCLUDE = ("更新履历", "修订历史", "版本", "说明", "template", "模板", "备注")

SUPPLIER_MATERIAL_FIELDS = ("材料执行标准", "材料类型", "材料牌号", "材料规格/尺寸", "材料供应商名称", "通过何种质量管理体系认证")

SUPPLIER_STATUS_FIELDS = ("自制", "外协-国产", "外协-进口", "领用件")

MEASUREMENT_ALIASES = {
    "测点号": ("测点号", "pointno", "point no", "mp name", "mpname"),
    "类型": ("类型", "type"),
    "坐标X": ("坐标x", "x坐标", "coordx", "coordinatex", "x"),
    "坐标Y": ("坐标y", "y坐标", "coordy", "coordinatey", "y"),
    "坐标Z": ("坐标z", "z坐标", "coordz", "coordinatez", "z"),
    "名义值": ("名义值", "nominal", "nom"),
    "上公差": ("上公差", "uppertol", "upper tol", "sup"),
    "下公差": ("下公差", "lowertol", "lower tol", "inf"),
    "主要控制方向": ("主要控制方向", "direct", "direction", "control direction"),
    "测量偏差值": ("测量偏差值", "measuredata", "measure data", "deviation"),
    "IQG": ("iqg",),
    "Centering": ("centering", "中性值"),
    "Range": ("range", "极差值"),
    "测点图/截面": ("测点图/截面", "measurementpoint", "drawing/section", "section"),
}

SUPPLIER_ALIASES = {
    "序号": ("序号", "no."),
    "零件号": ("零件/分部件零件号", "零件/部件零件号", "零件/部件号", "零件号", "part/componentnumber", "partnumber"),
    "单件重量": ("单件重量",),
    "材料执行标准": ("材料执行标准", "材料标准", "材料执行标准materialspecification", "材料执行标准materialspec", "材料执行标准materialstandard", "材料标准materialspecification"),
    "材料类型": ("材料类型", "材料分类"),
    "材料牌号": ("材料牌号",),
    "材料规格/尺寸": (
        "材料规格/尺寸",
        "材料规格尺寸",
        "材料规格/尺寸materialclass",
        "材料规格/尺寸materialspecification/size",
        "材料规格尺寸materialspecification/size",
        "材料规格尺寸materialspec/size",
    ),
    "材料供应商名称": (
        "材料供应商名称",
        "材料供应商名称（包括生产地点）",
        "材料供应商名称(包括生产地点)",
        "材料供应商名称包括生产地点",
        "材料供应商名称suppliername(includingmanufacturinglocation)",
        "材料供应商名称包括生产地点suppliername",
        "材料供应商名称(包括生产地点）rawmaterialsuppliername",
        "材料供应商名称(包括生产地点）rawmaterialsuppliername(productionlocation)",
        "材料供应商",
    ),
    "通过何种质量管理体系认证": ("通过何种质量管理体系认证", "通过何种质量体系认证", "通过何种质量管理体系认证qmspassed", "通过何种质量体系认证qmspassed", "质量管理体系认证qmspassed"),
    "自制": ("自制",),
    "外协-国产": ("外协-国产", "国产local", "国产"),
    "外协-进口": ("外协-进口", "进口import", "进口"),
    "领用件": ("领用件",),
    "完成PPAP": ("完成PPAP",),
}


def region(carrier: CarrierWorkbook, sheet: Worksheet, row: int, col: int, end_row: int, end_col: int) -> EvidenceSource:
    return EvidenceSource(
        file_version_id=carrier.file_version_id,
        kind="structure",
        locator=ExcelRange(sheet=sheet.title, start=ref(row, col), end=ref(end_row, end_col)),
    )


def label_cells(sheet: Worksheet, predicate: Callable[[object], bool], *, max_rows: int, max_cols: int) -> Iterator[tuple[int, int]]:
    for row in sheet.iter_rows(max_row=min(sheet.max_row, max_rows), max_col=min(sheet.max_column, max_cols)):
        for cell in row:
            if predicate(cell.value):
                yield cell.row, cell.column


MEASUREMENT_TARGETS = ("hole&slot", "surface", "trim", "subdatum", "gap&flush")

COVER_FIELDS = {
    "零件号": ("零件号", "part no", "part number", "partno", "partnumber"),
    "零件名": ("零件名", "零件名称", "part name", "partname"),
    "项目": ("项目", "project"),
    "项目阶段": ("项目阶段", "timing", "phase"),
    "日期": ("日期", "date"),
}

Fact = RawFact[object]


def fact_sources(*facts: Fact) -> tuple[EvidenceSource, ...]:
    return tuple(dict.fromkeys(fact.source for fact in facts if isinstance(fact, (Read, Unread)) and fact.source is not None))
