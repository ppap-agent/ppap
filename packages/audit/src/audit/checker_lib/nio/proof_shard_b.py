"""Numbered reports layout, roles and original observations."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from documents.table.address import ref
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.worksheet.worksheet import Worksheet

from audit.contracts import EvidenceSource
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, ExcelRange, FileSpan
from audit.proofs import (
    InSetExpect,
    ReadScope,
)
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    FormValue,
    PictureArea,
    SignatureBox,
)
from audit.tools.compare import compact
from audit.tools.layout_extractors import ColumnBindSpec, DetailRow
from audit.tools.scan_transcription import UNREADABLE


@dataclass(frozen=True)
class Quotes:
    """Verbatim passages of the frozen clause a defect may quote; ``quote_clause`` falls back to the whole clause."""

    rule: tuple[str, ...]
    column: tuple[str, ...] = ()
    rows: tuple[str, ...] = ()
    sheet: tuple[str, ...] = ()


_SECTION_TABLE_ROWS = "没有任何可检查的行则不通过"

_DVPR_SHEET = "没有此类工作表则不通过"

_DVPR_HEADER = "任一张中找不到上述表头则不通过"

QUOTES: dict[str, Quotes] = {
    "N06:2": Quotes(
        rule=("列下内容均不为空则通过，否则不通过",),
        column=("任一列不存在则不通过", _DVPR_HEADER),
        rows=(_SECTION_TABLE_ROWS,),
        sheet=(_DVPR_SHEET,),
    ),
    "N06:3": Quotes(
        rule=("这些行的“状态”列内容为“硬模件”则通过，否则不通过",),
        column=("如果没有则不通过", _DVPR_HEADER),
        rows=(_SECTION_TABLE_ROWS,),
        sheet=(_DVPR_SHEET,),
    ),
    "N06:4": Quotes(
        rule=("当“计划开始”列的内容早于同行的“计划结束”列的内容则通过，否则不通过",),
        column=("如果没有则不通过", _DVPR_HEADER),
        rows=(_SECTION_TABLE_ROWS,),
        sheet=(_DVPR_SHEET,),
    ),
    "N06:5": Quotes(
        rule=("当“试验实际开始日期”列的内容早于同行的“试验实际结束日期”列的内容则通过，否则不通过",),
        column=("如果没有则不通过", _DVPR_HEADER),
        rows=(_SECTION_TABLE_ROWS,),
        sheet=(_DVPR_SHEET,),
    ),
    "N06:6": Quotes(
        rule=("当“实际试验结果”列的内容为“合格”或“视同”或“偏差认可”则通过，否则不通过",),
        column=("如果没有则不通过", _DVPR_HEADER),
        rows=(_SECTION_TABLE_ROWS,),
        sheet=(_DVPR_SHEET,),
    ),
    "N06:7": Quotes(
        rule=("当“试验报告编号”列的内容不为空则通过，否则不通过",),
        column=("如果没有则不通过", _DVPR_HEADER),
        rows=(_SECTION_TABLE_ROWS,),
        sheet=(_DVPR_SHEET,),
    ),
    "N07:1": Quotes(
        rule=("且内容不为空则通过，否则不通过",),
        column=("任一张中找不到上述表头则不通过",),
        rows=("没有试验项则不通过",),
        sheet=("没有此类工作表则不通过",),
    ),
    "N07:2": Quotes(
        rule=("当实验的判定或结论为“符合”或“通过”或“合格”或“P”或“pass”时则通过，否则不通过",),
        column=("找不到该列或没有试验项则不通过", "任一张中找不到上述表头则不通过"),
        rows=("找不到该列或没有试验项则不通过",),
        sheet=("没有此类工作表则不通过",),
    ),
    "N07:3": Quotes(
        rule=("该字段对应的值为“DV”或“PV”则通过，否则不通过",),
        column=("没有则不通过", "任一张中找不到上述表头则不通过"),
        rows=("没有试验项则不通过",),
        sheet=("没有此类工作表则不通过",),
    ),
    "N07:5": Quotes(
        rule=("当文件中包含“试验前”、“试验中”、“试验后”的图片则通过，否则不通过", "三个阶段的图片都须有"),
        column=("任一张中找不到上述表头则不通过",),
        rows=("工作表中没有试验项（“序号”为数字的行）则不通过",),
        sheet=("没有此类工作表则不通过",),
    ),
    "N07:6": Quotes(
        rule=("当“样品数量”或“样本数量”对应内容不为空则通过，否则不通过",),
        column=("如果不包含则不通过", "任一张中找不到上述表头则不通过"),
        rows=("工作表中没有试验项则不通过",),
        sheet=("没有此类工作表则不通过",),
    ),
    "N11:1": Quotes(
        rule=("任一字段找不到或为空，或“所附文件”区域没有任何文件，则该项判定为NG", "这些行的“零件号”、“零件名称”、“检具号”、“检具名称”、“检具数量”列内容均不为空则通过，否则不通过"),
        column=("“检具清单”须有“序号”、“零件号”、“零件名称”、“检具号”、“检具名称”、“检具数量”列，缺少则不通过",),
        rows=("没有任何“序号”有内容的行时不通过",),
        sheet=("缺任一份，则该项判定为NG",),
    ),
    "N11:3": Quotes(
        rule=("则“结论”区域内容必须不能为空",),
        rows=("“所附文件”区域找不到或没有任何文件时不通过",),
        sheet=("“所附文件”区域找不到或没有任何文件时不通过",),
    ),
    "N12:1": Quotes(
        rule=("当“零件供应商名称”、“提交日期”字段内容（字段右侧第一个有内容的单元格，“零件供应商名称”在右侧4格内、“提交日期”在右侧3格内）不为空则通过，否则不通过",),
        column=("如果不包含则不通过",),
        sheet=("没有时按含“工艺类型”等表头的工作表识别",),
    ),
    "N12:2": Quotes(
        rule=("这些行的“一级分总成零件名称”、“分总成组件或分序模具名称”、“模具制造供应商”、“模具存放地点”列以及上述各评估子项列内容均不为空则通过，否则不通过",),
        column=("如果不包含则不通过",),
        rows=("任一张没有需检查的行时不通过",),
        sheet=("每张模具验收报告工作表都检查",),
    ),
    "N12:3": Quotes(
        rule=("这些行“模具设计尺寸”列下的内容是否是按照长×宽×高的格式进行填写的，如果是则通过，否则不通过，为空也不通过",),
        column=("如果不包含则不通过",),
        rows=("没有需检查的行时不通过",),
        sheet=("识别模具验收报告中是否包含“模具设计尺寸”列",),
    ),
    "N12:6": Quotes(
        rule=("这些行“实物确认”列下的内容（去掉空格后）为“有”或“无”则通过，为空或其他内容则不通过",),
        column=("如果不包含则不通过",),
        rows=("没有需检查的行时不通过",),
        sheet=("识别模具验收报告中是否包含“实物确认”列",),
    ),
}

_BLANK_PLACEHOLDERS = ("/", "NA")

_EXCEL_FORMATS = frozenset({"xlsx", "xlsm", "xls"})


def squash(value: object) -> str:
    """Comparable label text: width-folded, case-folded, with spaces and punctuation removed."""
    return re.sub(r"[\W_]+", "", compact(value))


def text_of(value: object) -> str:
    return "" if value is None else str(value)


def row_tag(row: DetailRow) -> str:
    fact = row.fields.get("序号")
    if isinstance(fact, Read):
        return f"序号{text_of(fact.raw).strip()}"
    return f"第{row.row_index}行"


class Cell:
    """What one cell physically holds, resolved through its merged range, with its translated citation."""

    __slots__ = ("view", "row", "col", "value", "unread", "_source")

    def __init__(self, view: SheetView, row: int, col: int, value: Any, unread: str | None) -> None:
        self.view = view
        self.row = row
        self.col = col
        self.value = value
        self.unread = unread
        self._source: EvidenceSource | None = None

    @property
    def text(self) -> str:
        return text_of(self.value)

    @property
    def blank(self) -> bool:
        return not self.text.strip()

    @property
    def source(self) -> EvidenceSource:
        if self._source is None:
            raw = EvidenceSource(
                file_version_id=self.view.carrier.file_version_id,
                kind="structure",
                locator=ExcelCell(sheet=self.view.ws.title, cell=ref(self.row, self.col)),
                excerpt=self.text[:500],
            )
            self._source = self.view.carrier.translate_source(raw)
        return self._source


class SheetView:
    """Merge-aware, bounds-safe cell access for one worksheet."""

    def __init__(self, carrier: CarrierWorkbook, ws: Worksheet) -> None:
        self.carrier = carrier
        self.ws = ws
        self.max_row: int = ws.max_row or 1
        self.max_col: int = ws.max_column or 1
        self._spans: dict[tuple[int, int], tuple[int, int, int, int]] = {}
        for merged in ws.merged_cells.ranges:
            if merged.min_row == merged.max_row and merged.min_col == merged.max_col:
                continue
            span = (merged.min_row, merged.min_col, merged.max_row, merged.max_col)
            for row in range(merged.min_row, merged.max_row + 1):
                for col in range(merged.min_col, merged.max_col + 1):
                    self._spans[(row, col)] = span

    def span(self, row: int, col: int) -> tuple[int, int, int, int]:
        return self._spans.get((row, col), (row, col, row, col))

    def cell(self, row: int, col: int) -> Cell:
        anchor_row, anchor_col, _, _ = self.span(row, col)
        if anchor_row > self.max_row or anchor_col > self.max_col:
            return Cell(self, anchor_row, anchor_col, None, None)
        raw = self.ws.cell(anchor_row, anchor_col)
        value = raw.value
        unread: str | None = None
        where = ref(anchor_row, anchor_col)
        if getattr(raw, "data_type", None) == "e":
            unread = f"单元格{where}是Excel错误值“{text_of(value)}”"
        elif value is None and self.carrier.uncomputed(self.ws, anchor_row, anchor_col):
            unread = f"单元格{where}是尚无计算结果的公式"
        elif isinstance(value, str) and UNREADABLE in value:
            unread = f"单元格{where}机器转写看不清"
        elif value is not None and text_of(value).strip() and self.carrier.source_format in {"pdf", "docx"}:
            probe = EvidenceSource(
                file_version_id=self.carrier.file_version_id,
                kind="structure",
                locator=ExcelCell(sheet=self.ws.title, cell=where),
                excerpt=text_of(value)[:500],
            )
            if self.carrier.try_translate_source(probe) is None:
                unread = f"单元格{where}转换文字未能在原件定位核实"
        return Cell(self, anchor_row, anchor_col, value, unread)

    def text(self, row: int, col: int) -> str:
        return self.cell(row, col).text

    def region(self, first_row: int, first_col: int, last_row: int, last_col: int) -> EvidenceSource:
        raw = EvidenceSource(
            file_version_id=self.carrier.file_version_id,
            kind="structure",
            locator=ExcelRange(sheet=self.ws.title, start=ref(max(1, first_row), max(1, first_col)), end=ref(max(1, last_row), max(1, last_col))),
        )
        return self.carrier.translate_source(raw)

    def head(self, rows: int = 30, cols: int = 20) -> EvidenceSource:
        """A citation that this sheet was examined: its first written cell (a cell verifies even where a region cannot)."""
        first = next(self.anchors(max_rows=rows, max_cols=cols), None)
        return (first or self.cell(1, 1)).source

    def anchors(self, *, max_rows: int, max_cols: int) -> Iterator[Cell]:
        """Written cells in reading order, each merged range once at its top-left cell."""
        for row in range(1, min(self.max_row, max_rows) + 1):
            for col in range(1, min(self.max_col, max_cols) + 1):
                if self.span(row, col)[:2] != (row, col):
                    continue
                value = self.ws.cell(row, col).value
                if value is None or (isinstance(value, str) and not value.strip()):
                    continue
                yield self.cell(row, col)


def find_labels(view: SheetView, names: Collection[str], *, max_rows: int, max_cols: int, startswith: Collection[str] = ()) -> list[Cell]:
    """Cells whose whole text is one of ``names`` (or begins with one of ``startswith``), after squashing."""
    keys = {squash(name) for name in names}
    prefixes = tuple(squash(name) for name in startswith)
    found: list[Cell] = []
    for cell in view.anchors(max_rows=max_rows, max_cols=max_cols):
        key = squash(cell.text)
        if key in keys or (prefixes and key.startswith(prefixes) and len(key) <= 60):
            found.append(cell)
    return found


def first_right(view: SheetView, label: Cell, max_offset: int) -> Cell | None:
    """The first unobserved or non-blank cell within ``max_offset`` cells right of the label (its merged range's end)."""
    _, _, _, last_col = view.span(label.row, label.col)
    for offset in range(1, max_offset + 1):
        col = last_col + offset
        if col > view.max_col:
            break
        cell = view.cell(label.row, col)
        if cell.unread or not cell.blank:
            return cell
    return None


def header_row_groups(ws: Worksheet, groups: Sequence[Sequence[str]], *, max_rows: int = 60, max_cols: int = 60) -> int:
    """The most header words from distinct ``groups`` that one row of the sheet carries."""
    keys = [[squash(word) for word in group] for group in groups]
    best = 0
    for values in ws.iter_rows(min_row=1, max_row=min(ws.max_row or 1, max_rows), max_col=min(ws.max_column or 1, max_cols), values_only=True):
        texts = [squash(value) for value in values if value is not None]
        hits = sum(1 for group in keys if any(word and any(word in text for text in texts) for word in group))
        best = max(best, hits)
    return best


def select_report_sheets(
    carrier: CarrierWorkbook,
    *,
    names: Sequence[str],
    groups: Sequence[Sequence[str]],
    min_groups: int,
    exclude: Sequence[str] = (),
) -> tuple[tuple[Worksheet, ...], ReadScope]:
    """Sheets by name first; only when none is named so, sheets whose header row carries at least ``min_groups`` header words."""
    assert carrier.workbook is not None
    sheets, scope = carrier.select_sheets(include=names, exclude=exclude)
    if sheets:
        return sheets, scope
    excluded = [key for term in exclude if (key := compact(term))]
    eligible = [sheet for sheet in carrier.workbook.worksheets if not any(key in compact(sheet.title) for key in excluded)]
    return tuple(sheet for sheet in eligible if header_row_groups(sheet, groups) >= min_groups), scope


@dataclass(frozen=True)
class Picture:
    box: tuple[int, int, int, int] | None
    image: Any


def sheet_pictures(ws: Worksheet) -> tuple[Picture, ...]:
    """The sheet's pictures with the 1-based cell box each covers; a picture with no cell anchor has no box."""
    found: list[Picture] = []
    for image in getattr(ws, "_images", None) or ():
        anchor = getattr(image, "anchor", None)
        start = getattr(anchor, "_from", None)
        box: tuple[int, int, int, int] | None = None
        if start is not None:
            end = getattr(anchor, "to", None) or start
            box = (start.row + 1, start.col + 1, max(start.row, end.row) + 1, max(start.col, end.col) + 1)
        found.append(Picture(box, image))
    return tuple(found)


def pictures_in(pictures: Sequence[Picture], *, row_min: int, row_max: int, col_min: int, col_max: int) -> list[Picture]:
    return [p for p in pictures if p.box is not None and p.box[0] <= row_max and p.box[2] >= row_min and p.box[1] <= col_max and p.box[3] >= col_min]


def picture_source(carrier: CarrierWorkbook, ws: Worksheet, picture: Picture) -> EvidenceSource:
    """A visual citation of the picture. Only an Excel original has cell coordinates; a converted PDF is cited as a whole."""
    if carrier.source_format in _EXCEL_FORMATS and picture.box is not None:
        locator: Any = ExcelRange(sheet=ws.title, start=ref(picture.box[0], picture.box[1]), end=ref(picture.box[2], picture.box[3]))
    else:
        locator = FileSpan()
    return EvidenceSource(file_version_id=carrier.file_version_id, kind="visual", locator=locator, excerpt="")


def _geometry(headers: Mapping[str, EvidenceSource]) -> tuple[dict[str, int], int | None]:
    columns: dict[str, int] = {}
    rows: list[int] = []
    for role, source in headers.items():
        if isinstance(source.locator, ExcelCell):
            row, col = coordinate_to_tuple(source.locator.cell)
            columns[role] = col
            rows.append(row)
    return columns, min(rows) if rows else None


@dataclass(frozen=True)
class TableSpec:
    doc_type: PpapDocumentType
    kind: str
    select: Callable[[CarrierWorkbook], tuple[tuple[Worksheet, ...], ReadScope]]
    columns: Mapping[str, ColumnBindSpec]
    stop_tokens: tuple[str, ...]
    clause_label: str


_SERIAL_COLUMN = ColumnBindSpec(("序号", "序列号", "no", "no.", "序号no", "序号no."), exact=True)

_SAMPLE_WORDS = ("样品", "样本", "单次")

DPVR_NAME_TERMS = ("试验报告", "检测报告", "dvp", "dpvr", "test report")

DPVR_HEADER_GROUPS = (
    ("序号",),
    ("编号", "报告编号"),
    ("试验类型", "试验阶段", "测试阶段", "项目阶段"),
    ("结论", "试验结果", "结果判定", "判定结果", "判定结论", "检测结论", "判定", "conclusion"),
)

DPVR_PASS_CONCLUSIONS = InSetExpect(allowed=("符合", "通过", "合格", "P", "pass"), case_insensitive=True)

DPVR_TEST_TYPES = InSetExpect(allowed=("DV", "PV", "DV测试", "DV阶段", "PV测试", "PV阶段"), case_insensitive=True)

DPVR_COLUMNS: dict[str, ColumnBindSpec] = {
    "序号": _SERIAL_COLUMN,
    "试验报告编号": ColumnBindSpec(
        ("试验报告编号", "检测报告编号", "报告编号", "文件编号", "编号", "report no"),
        exclude=("零件", "样品", "样本", "图纸", "物料", "材料", "产品"),
    ),
    "实际试验结果": ColumnBindSpec(
        ("实际试验结果", "结果判定", "判定结果", "判定结论", "检测结论", "结论", "conclusion", "试验结果", "判定"),
        exclude=("标准", "依据", "要求", "方法"),
    ),
    "试验类型": ColumnBindSpec(("试验类型", "试验阶段", "测试阶段", "项目阶段")),
    "试验前图片": ColumnBindSpec(("试验前图片", "测试前照片", "试验前")),
    "试验中图片": ColumnBindSpec(("试验中图片", "测试中照片", "试验中", "实验中")),
    "试验后图片": ColumnBindSpec(("试验后图片", "测试后照片", "试验后")),
    "试验样本描述": ColumnBindSpec(("试验样本描述", "样品数量", "样本数量", "样品数", "样本数")),
    "数量": ColumnBindSpec(("数量",), exclude=(*_SAMPLE_WORDS, "试验样本描述")),
}

_DPVR_STOP = ("职责说明", "备注", "本页结束")


def select_dpvr_sheets(carrier: CarrierWorkbook) -> tuple[tuple[Worksheet, ...], ReadScope]:
    return select_report_sheets(carrier, names=DPVR_NAME_TERMS, groups=DPVR_HEADER_GROUPS, min_groups=2)


DPVR_SPEC = TableSpec(PpapDocumentType.DPVR, "试验报告", select_dpvr_sheets, DPVR_COLUMNS, _DPVR_STOP, "试验")

FIXTURE_REPORT_FIELDS: dict[str, tuple[str, ...]] = {
    "零件号": ("零件号",),
    "零件名": ("零件名",),
    "G.D&T图号": ("G.D&T图号",),
    "产品图纸更改级别": ("产品图纸更改级别",),
    "总成号": ("总成号",),
    "年型": ("年型",),
    "设计方": ("设计方",),
    "制造方": ("制造方",),
    "检具号": ("检具号",),
    "三坐标检测机构": ("三坐标检测机构",),
}

FIXTURE_RESPONSIBLE_LABELS = ("检具认可负责人", "检具认可负责人：Verified by TPM", "Verified by TPM")

FIXTURE_DATE_LABELS = ("日期 Date:", "日期Date", "日期")

FIXTURE_ATTACHMENT_LABELS = ("1.所附文件Attachment", "所附文件Attachment", "所附文件")

FIXTURE_CONCLUSION_LABELS = ("2.结论Conclusion", "结论Conclusion", "2.结论")

FIXTURE_STATUS_WORDS = ("状态", "结果", "结论", "status")

FIXTURE_STOP_WORDS = ("备注", "remark", "2.结论", "结论", "conclusion")

FIXTURE_LIST_ROLES = ("序号", "零件号", "零件名称", "检具号", "检具名称", "检具数量")

FIXTURE_LIST_FILLED = ("零件号", "零件名称", "检具号", "检具名称", "检具数量")

FIXTURE_LIST_COLUMNS: dict[str, ColumnBindSpec] = {
    "序号": ColumnBindSpec(("序号", "no.")),
    "零件号": ColumnBindSpec(("零件号", "part#")),
    "零件名称": ColumnBindSpec(("零件名称", "partname")),
    "检具号": ColumnBindSpec(("检具号", "tool#")),
    "检具名称": ColumnBindSpec(("检具名称",)),
    "检具数量": ColumnBindSpec(("检具数量",)),
    "备注": ColumnBindSpec(("备注", "remark")),
}

FIXTURE_RESPONSIBLE_NAME = re.compile(r"检具(?:认可)?负责人\s*[:：]?\s*([^\s_,，。;；:：]{2,40})", re.IGNORECASE)

FIXTURE_NAME_PLACEHOLDERS = frozenset({"负责人", "姓名", "签名", "name", "none", "nan"})

FIXTURE_CONCLUSION_BOILERPLATE = re.compile(r"[（）()]+|认可状态及后续是否有行动措施")


def _select_none(carrier: CarrierWorkbook) -> tuple[tuple[Worksheet, ...], ReadScope]:
    return (), carrier.select_sheets()[1]


FIXTURE_LIST_SPEC = TableSpec(PpapDocumentType.CHECKING_FIXTURE_APPROVAL_REPORT, "检具清单", _select_none, FIXTURE_LIST_COLUMNS, (), "检具清单")


@dataclass(frozen=True)
class FixtureSheets:
    lists: tuple[Worksheet, ...]
    reports: tuple[Worksheet, ...]
    scope: ReadScope


def _mentions(ws: Worksheet, word: str, *, max_rows: int, max_cols: int) -> bool:
    key = squash(word)
    return any(
        key in squash(value)
        for values in ws.iter_rows(min_row=1, max_row=min(ws.max_row or 1, max_rows), max_col=min(ws.max_column or 1, max_cols), values_only=True)
        for value in values
        if value is not None
    )


def fixture_sheets(carrier: CarrierWorkbook) -> FixtureSheets:
    """Fixture list and approval report by sheet name (a name containing “指南” never counts); only when no sheet is named so, by table header."""
    assert carrier.workbook is not None
    scope = carrier.select_sheets()[1]
    usable = [sheet for sheet in carrier.workbook.worksheets if "指南" not in squash(sheet.title)]
    lists = [sheet for sheet in usable if "检具清单" in squash(sheet.title)]
    reports = [sheet for sheet in usable if "检具认可报告" in squash(sheet.title)]
    if not lists and not reports:
        reports = [sheet for sheet in usable if _mentions(sheet, "所附文件", max_rows=80, max_cols=12)]
        lists = [sheet for sheet in usable if header_row_groups(sheet, (("序号",), ("零件号",)), max_rows=20, max_cols=30) >= 2]
    return FixtureSheets(tuple(lists), tuple(reports), scope)


@dataclass(frozen=True)
class Attachment:
    item: Cell
    status: Cell | None


def read_attachments(view: SheetView) -> tuple[Cell | None, list[Attachment]]:
    """The “所附文件” heading and each listed file with its status cell (the status column, else the cell right of the item)."""
    heads = find_labels(view, FIXTURE_ATTACHMENT_LABELS, max_rows=80, max_cols=12, startswith=("1.所附文件", "所附文件"))
    if not heads:
        return None, []
    head = heads[0]
    last_row = view.span(head.row, head.col)[2]
    words = tuple(squash(word) for word in FIXTURE_STATUS_WORDS)
    status_col: int | None = None
    for col in range(head.col + 1, min(view.max_col, 12) + 1):
        key = squash(view.text(head.row, col))
        if key and key.startswith(words):
            status_col = col
            break
    stops = tuple(squash(word) for word in FIXTURE_STOP_WORDS)
    items: list[Attachment] = []
    blank_streak = 0
    for row in range(last_row + 1, view.max_row + 1):
        texts = [squash(view.text(row, col)) for col in range(1, min(view.max_col, 12) + 1)]
        if any(text.startswith(stops) for text in texts if text):
            break
        item = view.cell(row, head.col)
        if item.blank:
            blank_streak += 1
            if blank_streak >= 6:
                break
            continue
        blank_streak = 0
        if squash(item.text) == "所附文件":
            continue
        if status_col is not None:
            status: Cell | None = view.cell(row, status_col)
        else:
            next_col = view.span(item.row, item.col)[3] + 1
            status = view.cell(row, next_col) if next_col <= view.max_col else None
        items.append(Attachment(item, status))
    return head, items


def read_conclusion(view: SheetView) -> tuple[Cell | None, list[Cell], str]:
    """The “结论” heading, the cells that can carry its text (right, below, below-right), and their text without template prompts."""
    labels = find_labels(view, FIXTURE_CONCLUSION_LABELS, max_rows=80, max_cols=12, startswith=("2.结论", "结论Conclusion"))
    if not labels:
        return None, [], ""
    label = labels[0]
    _, first_col, last_row, last_col = view.span(label.row, label.col)
    candidates: list[Cell] = []
    right = first_right(view, label, 6)
    if right is not None:
        candidates.append(right)
    if last_row + 1 <= view.max_row:
        candidates.append(view.cell(last_row + 1, first_col))
        if last_col + 1 <= view.max_col:
            candidates.append(view.cell(last_row + 1, last_col + 1))
    merged = "".join("".join(cell.text.split()) for cell in candidates if not cell.blank)
    return label, [cell for cell in candidates if not cell.blank], FIXTURE_CONCLUSION_BOILERPLATE.sub("", merged).strip()


TOOLING_NAMES = ("模具验收报告", "模具验收文件")

TOOLING_ANCHORS = ("工艺类型", "一级分总成零件名称", "模具制造供应商", "模具存放地点")

TOOLING_COLUMNS: dict[str, tuple[str, ...]] = {
    "工艺类型": ("工艺类型",),
    "一级分总成零件名称": ("一级分总成零件名称",),
    "分总成组件或分序模具名称": ("分总成组件或分序模具名称",),
    "模具制造供应商": ("模具制造供应商",),
    "模具存放地点": ("模具存放地点",),
    "零件质量评估": ("零件质量评估",),
    "模具分供方及实物VS 数据&标准验收": ("模具分供方及实物VS 数据&标准验收", "模具分供方及实物VS数据&标准验收"),
    "模具量产性能评估": ("模具量产性能评估",),
    "模具维保评估": ("模具维保评估",),
    "零件外观符合要求": ("零件外观符合要求",),
    "零件尺寸符合要求": ("零件尺寸符合要求",),
    "零件性能符合要求": ("零件性能符合要求",),
    "模具分供方是否符合IR报告要求": ("模具分供方是否符合IR报告要求",),
    "模具实物符合设计数据": ("模具实物符合设计数据",),
    "模具是否存在重大加工缺陷如违规烧焊等": ("模具是否存在重大加工缺陷如违规烧焊等",),
    "实物钢材选型符合模具标准": ("实物钢材选型符合模具标准",),
    "实物标准件(包含注塑模具热流道，冲压模具氮气弹簧等)符合模具标准": ("实物标准件(包含注塑模具热流道，冲压模具氮气弹簧等)符合模具标准", "实物标准件符合模具标准"),
    "模具生产节拍符合IR要求": ("模具生产节拍符合IR要求",),
    "模具生产良率符合IR要求": ("模具生产良率符合IR要求",),
    "模具性能符合要求生产平顺无异常": ("模具性能符合要求，生产平顺无异常", "模具性能符合要求生产平顺无异常"),
    "模具总体产能符合IR要求": ("模具总体产能符合IR要求",),
    "模具维保手册齐全": ("模具维保手册齐全",),
    "模具数据保存完整": ("模具数据保存完整",),
    "模具备件准备充分": ("模具备件准备充分",),
    "模具设计尺寸": ("模具设计尺寸",),
    "实物照片": ("实物照片",),
    "实物确认": ("实物确认(有/无)", "实物确认"),
}

TOOLING_GROUPS = ("零件质量评估", "模具分供方及实物VS 数据&标准验收", "模具量产性能评估", "模具维保评估")

TOOLING_FILLED = (
    "一级分总成零件名称",
    "分总成组件或分序模具名称",
    "模具制造供应商",
    "模具存放地点",
    "零件外观符合要求",
    "零件尺寸符合要求",
    "零件性能符合要求",
    "模具分供方是否符合IR报告要求",
    "模具实物符合设计数据",
    "模具是否存在重大加工缺陷如违规烧焊等",
    "实物钢材选型符合模具标准",
    "实物标准件(包含注塑模具热流道，冲压模具氮气弹簧等)符合模具标准",
    "模具生产节拍符合IR要求",
    "模具生产良率符合IR要求",
    "模具性能符合要求生产平顺无异常",
    "模具总体产能符合IR要求",
    "模具维保手册齐全",
    "模具数据保存完整",
    "模具备件准备充分",
)

TOOLING_REQUIRED = ("工艺类型", *TOOLING_FILLED[:4], *TOOLING_GROUPS, *TOOLING_FILLED[4:])


def select_tooling_sheets(carrier: CarrierWorkbook) -> tuple[tuple[Worksheet, ...], ReadScope]:
    """Visible sheets named “模具验收报告”或“模具验收文件” (not “变更”); only when none is, those with a “工艺类型” header."""
    assert carrier.workbook is not None
    scope = carrier.select_sheets()[1]
    usable = [sheet for sheet in carrier.workbook.worksheets if sheet.sheet_state == "visible" and "变更" not in sheet.title]
    names = {squash(name) for name in TOOLING_NAMES}
    named = [sheet for sheet in usable if squash(sheet.title) in names]
    if named:
        return tuple(named), scope
    return tuple(sheet for sheet in usable if _mentions_exactly(sheet, "工艺类型")), scope


def _mentions_exactly(ws: Worksheet, word: str, *, max_rows: int = 120, max_cols: int = 80) -> bool:
    key = squash(word)
    return any(
        squash(value) == key
        for values in ws.iter_rows(min_row=1, max_row=min(ws.max_row or 1, max_rows), max_col=min(ws.max_column or 1, max_cols), values_only=True)
        for value in values
        if value is not None
    )


@dataclass
class ToolingLayout:
    """Where each wanted header sits and the first data row beneath all of them."""

    view: SheetView
    header: dict[str, Cell] = field(default_factory=dict)
    missing: tuple[str, ...] = ()

    def col(self, role: str) -> int:
        return self.header[role].col

    def start_row(self, roles: Sequence[str]) -> int:
        return max(self.view.span(self.header[role].row, self.header[role].col)[2] + 1 for role in roles)


def tooling_layout(view: SheetView, roles: Sequence[str]) -> ToolingLayout:
    """Header row = the row (with the row below it) carrying most of the anchor headers; each role is matched within those two rows."""
    anchors = [squash(word) for word in TOOLING_ANCHORS]
    by_row: dict[int, list[Cell]] = {}
    for cell in view.anchors(max_rows=121, max_cols=80):
        by_row.setdefault(cell.row, []).append(cell)
    best: tuple[int, int] | None = None
    for row in range(1, min(view.max_row, 120) + 1):
        own = [squash(cell.text) for cell in by_row.get(row, ())]
        if not any(key in text for key in anchors for text in own):
            continue
        texts = [*own, *(squash(cell.text) for cell in by_row.get(row + 1, ()))]
        hits = sum(1 for key in anchors if any(key in text for text in texts))
        if hits >= 2 and (best is None or hits > best[0]):
            best = (hits, row)
    layout = ToolingLayout(view)
    if best is None:
        layout.missing = tuple(roles)
        return layout
    header_row = best[1]
    band = [*by_row.get(header_row, ()), *by_row.get(header_row + 1, ())]
    missing: list[str] = []
    for role in roles:
        keys = [squash(alias) for alias in TOOLING_COLUMNS[role]]
        hit = next((cell for cell in band if squash(cell.text) in keys), None) or next((cell for cell in band if any(len(key) >= 4 and key in squash(cell.text) for key in keys)), None)
        if hit is None:
            missing.append(role)
        else:
            layout.header[role] = hit
    layout.missing = tuple(missing)
    return layout


def tooling_rows(layout: ToolingLayout, process_col: int, start_row: int, last_col: int) -> Iterator[int]:
    """Rows whose “工艺类型” (read through its merged range) has content, from the header down; stop at a blank one or a “编制” row."""
    view = layout.view
    seen = False
    for row in range(start_row, view.max_row + 1):
        if any(squash(view.text(row, col)).startswith("编制") for col in range(1, min(view.max_col, last_col) + 1)):
            break
        process = "".join(view.text(row, process_col).split())
        if not process:
            if seen:
                break
            continue
        seen = True
        if "请填写" in process:
            continue
        yield row


def _tooling_fact(cell: Cell) -> Read[Any] | Unread:
    return Unread(cell.unread, cell.source) if cell.unread else Read(cell.value, cell.source)


def _head_label(carrier: CarrierWorkbook, sheets: Sequence[Worksheet], aliases: Sequence[str], *, max_rows: int = 120, max_cols: int = 40) -> tuple[SheetView, Cell] | None:
    for sheet in sheets:
        view = SheetView(carrier, sheet)
        labels = find_labels(view, aliases, max_rows=max_rows, max_cols=max_cols)
        if labels:
            return view, labels[0]
    return None


TOOLING_FIELDS = {"零件供应商名称": (("零件供应商名称(Supplier name)", "零件供应商名称"), 4), "提交日期": (("提交日期(Submit date)", "提交日期"), 3)}


def tooling_header_fields(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    sheets, scope = select_tooling_sheets(carrier)
    facts: dict[str, RawFact[Any]] = {}
    for role in roles:
        aliases, reach = TOOLING_FIELDS[role]
        hit = _head_label(carrier, sheets, aliases)
        if not hit:
            facts[role] = MissingSlot(scope)
            continue
        view, label = hit
        value = first_right(view, label, reach)
        if value is None:
            facts[role] = MissingSlot(ReadScope(total=1, checked=1, searched_sources=(label.source,)))
        elif value.unread:
            facts[role] = Unread(value.unread, value.source)
        else:
            facts[role] = Read(value.value, value.source, label.source)
    return facts


def _picture_area(view: SheetView, label: Cell, first_row: int, last_row: int, first_col: int, last_col: int) -> PictureArea:
    pictures = sheet_pictures(view.ws)
    hits = pictures_in(pictures, row_min=first_row, row_max=last_row, col_min=first_col, col_max=last_col)
    image = picture_source(view.carrier, view.ws, hits[0]) if hits else None
    error = "有图片无法定位到单元格" if any(p.box is None for p in pictures) else None
    return PictureArea(label.source, image, error)


def tooling_photos(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, FormValue]:
    (role,) = roles
    sheets, scope = select_tooling_sheets(carrier)
    areas = []
    for sheet in sheets:
        view = SheetView(carrier, sheet)
        layout = tooling_layout(view, roles)
        if not layout.missing:
            start, col = layout.start_row(roles), layout.col(role)
            areas.append(_picture_area(view, layout.header[role], start, max(view.max_row, start), col, col))
    return {role: tuple(areas) or MissingSlot(scope)}


def tooling_signatures(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, FormValue]:
    sheets, scope = select_tooling_sheets(carrier)
    aliases = {"编制": ("编制Edit：", "编制Edit", "编制"), "审核": ("审核Check：", "审核Check", "审核"), "批准": ("批准Approve：", "批准Approve", "批准")}
    labels = {role: hit for role, names in aliases.items() if (hit := _head_label(carrier, sheets, names))}
    result: dict[str, FormValue] = {}
    for role in roles:
        if role not in labels:
            result[role] = MissingSlot(scope)
            continue
        view, label = labels[role]
        stop = min((other.col - 1 for v, other in labels.values() if v.ws is view.ws and other.row == label.row and other.col > label.col), default=label.col + 8)
        stop = min(stop, label.col + 8)
        value = first_right(view, label, stop - view.span(label.row, label.col)[3])
        area = _picture_area(view, label, max(1, label.row - 1), label.row + 1, label.col, stop)
        result[role] = SignatureBox(area, _tooling_fact(value) if value else None)
    return result
