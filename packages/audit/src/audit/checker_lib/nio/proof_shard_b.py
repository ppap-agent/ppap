"""Shared pure readers for NIO shard B: DVP&R (N06), DV/PV test reports (N07), checking-fixture approval (N11), tooling approval (N12).

Every function is a pure reader of one ``Original``: it opens the Excel (or the confirmed PDF conversion) through
``open_carrier_workbook``, reads what is physically written, and returns a ``ClauseProof``. A missing label, column or sheet of a
completely read workbook is a supplier defect (``Violated``); a cell the reader could not observe is ``Undetermined``. Nothing here
asks a model for a verdict.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from documents.original import Original
from documents.table.address import ref
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.report_headers import NUMBER_LABELS
from audit.checker_lib.tooling import confirmation_rows
from audit.clauses import PreparedProof, SearchInput
from audit.contracts import EvidenceSource
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, ExcelRange, FileSpan
from audit.proofs import (
    AttachmentConclusion,
    ClauseProof,
    FixtureList,
    InSetExpect,
    PhasePictures,
    PointOutcome,
    ReadScope,
    TargetCheckpoint,
    Undetermined,
    UnreadGap,
    Violated,
    is_blank_token,
)
from audit.tools.audit_ir import MissingSlot, RawFact, Read, RowFilter, Unread
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    FormValue,
    PictureArea,
    SelectedFields,
    SelectedRows,
    SignatureBox,
    finish_carrier,
    issue_proof,
    met_outcome,
    open_carrier_workbook,
    undetermined_unread,
    unique_point_id,
    violated_non_empty,
    violated_scope,
)
from audit.tools.compare import compact
from audit.tools.layout_extractors import ColumnBindSpec, DetailRow, FieldBindSpec, MissingTableHeader, header_failure
from audit.tools.layout_extractors import scan_detail_rows as raw_scan_detail_rows
from audit.tools.scan_transcription import UNREADABLE

# ── Preferred quotes: verbatim passages of the frozen clause text ───────────────────────────────────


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


# ── Small text and cell helpers ──────────────────────────────────────────────────────────────────

_SERIAL = re.compile(r"\d+(?:\.\d+)?")
_BLANK_PLACEHOLDERS = ("/", "NA")
_EXCEL_FORMATS = frozenset({"xlsx", "xlsm", "xls"})


def squash(value: object) -> str:
    """Comparable label text: width-folded, case-folded, with spaces and punctuation removed."""
    return re.sub(r"[\W_]+", "", compact(value))


def text_of(value: object) -> str:
    return "" if value is None else str(value)


_TEST_ROWS = RowFilter(("序号",), lambda serial: bool(_SERIAL.fullmatch("".join(text_of(serial.raw).split()))))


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


# ── Pictures ─────────────────────────────────────────────────────────────────────────────────────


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


# ── Findings: the outcomes of one clause ─────────────────────────────────────────────────────────


class Findings:
    """Collects the point outcomes of one clause; no failure and no open point means every read point was met."""

    def __init__(self, carrier: CarrierWorkbook, rule_text: str, quotes: Quotes) -> None:
        self.carrier = carrier
        self.rule_text = rule_text
        self.quotes = quotes
        self.outcomes: list[PointOutcome] = []
        self.witnesses: list[EvidenceSource] = []
        self.target_checks: list[TargetCheckpoint] = []
        self.checked = 0
        self._seen: set[str] = set()

    def point(self, base: str) -> str:
        return unique_point_id(self._seen, base)

    @property
    def open(self) -> bool:
        return any(isinstance(outcome, (Violated, Undetermined)) for outcome in self.outcomes)

    def witness(self, *sources: EvidenceSource) -> None:
        for source in sources:
            if source not in self.witnesses:
                self.witnesses.append(source)

    def blank(self, base: str, field_name: str, source: EvidenceSource, *, tokens: Sequence[str] = (), observation: str | None = None, quotes: tuple[str, ...] | None = None) -> None:
        self.outcomes.append(
            violated_non_empty(
                self.carrier,
                point_id=self.point(base),
                field=field_name,
                source=source,
                blank_tokens=tokens,
                rule_text=self.rule_text,
                preferred_quotes=quotes or self.quotes.rule,
                observation=observation,
            )
        )

    def defect(self, base: str, requirement: str, observation: str, *sources: EvidenceSource, kind: str = "rule") -> None:
        quotes = {"rule": self.quotes.rule, "column": self.quotes.column, "rows": self.quotes.rows, "sheet": self.quotes.sheet}[kind]
        self.outcomes.append(
            violated_scope(
                self.carrier,
                point_id=self.point(base),
                requirement=requirement,
                observation=observation,
                rule_text=self.rule_text,
                preferred_quotes=quotes + self.quotes.rule if kind != "rule" else quotes,
                sources=sources,
            )
        )

    def gap(self, base: str, label: str, reason: str, sources: Sequence[EvidenceSource] = ()) -> None:
        self.outcomes.append(undetermined_unread(self.carrier, point_id=self.point(base), scope_label=label, reason=reason, sources=sources))

    def finish(self, summary: str) -> ClauseProof | PreparedProof:
        outcomes = list(self.outcomes)
        if not outcomes or self.witnesses and not self.open:
            outcomes.append(met_outcome(self.carrier, *self.witnesses, summary=summary))
        total = max(1, self.checked)
        return finish_carrier(self.carrier, outcomes, scope=ReadScope(total=total, checked=total), target_checks=self.target_checks)

    def fact(self, table: TableRead, row: DetailRow, role: str) -> Read[Any] | None:
        """The row's read value of one role, or None after recording why it could not be observed."""
        fact = row.fields.get(role)
        if isinstance(fact, Read):
            return fact
        if isinstance(fact, Unread):
            self.gap(f"{table.sheet.title}!R{row.row_index}!{role}", f"{row_tag(row)}“{role}”", fact.reason, (fact.source,) if fact.source is not None else ())
        return None

    def cell(self, base: str, label: str, cell: Cell) -> Cell | None:
        """A cell that could be observed, else None after recording why it could not."""
        if cell.unread:
            self.gap(base, label, cell.unread, (cell.source,))
            return None
        return cell


# ── Detail tables ────────────────────────────────────────────────────────────────────────────────


@dataclass
class TableRead:
    """One worksheet's detail table: header columns bound by role, data rows, and why a header could not be established."""

    sheet: Worksheet
    rows: tuple[DetailRow, ...] = ()
    headers: Mapping[str, EvidenceSource] = field(default_factory=dict)
    columns: Mapping[str, int] = field(default_factory=dict)
    header_row: int | None = None
    problem: str | None = None
    reason: str = ""
    search: EvidenceSource | None = None
    gaps: tuple[UnreadGap, ...] = ()


def _geometry(headers: Mapping[str, EvidenceSource]) -> tuple[dict[str, int], int | None]:
    columns: dict[str, int] = {}
    rows: list[int] = []
    for role, source in headers.items():
        if isinstance(source.locator, ExcelCell):
            row, col = coordinate_to_tuple(source.locator.cell)
            columns[role] = col
            rows.append(row)
    return columns, min(rows) if rows else None


def read_table(
    carrier: CarrierWorkbook,
    sheet: Worksheet,
    columns: Mapping[str, ColumnBindSpec],
    required: Sequence[str],
    *,
    stop_tokens: Sequence[str] = (),
    header_max_row: int = 120,
    max_cols: int = 80,
    anchor_columns: Sequence[str] = (),
    row_filter: RowFilter | None = _TEST_ROWS,
    inherit_merged: bool = True,
) -> TableRead:
    """Bind the header by column roles (one header row first, then a two-row header) and read every data row beneath it."""
    attempts = []
    for band in (1, 2):
        rows, headers, scope = raw_scan_detail_rows(
            sheet,
            file_version_id=carrier.file_version_id,
            columns=columns,
            required_columns=tuple(required),
            header_max_row=header_max_row,
            header_band=band,
            max_cols=max_cols,
            inherit_merged=tuple(columns) if inherit_merged else (),
            anchor_columns=tuple(anchor_columns),
            row_filter=row_filter,
            stop_tokens=tuple(stop_tokens),
            uncomputed=carrier.uncomputed,
        )
        failure = header_failure(scope)
        attempts.append((rows, headers, scope, failure))
        if failure is None:
            break
    rows, headers, scope, failure = min(attempts, key=lambda attempt: (attempt[3] is not None, isinstance(attempt[3], MissingTableHeader)))
    geometry, header_row = _geometry(headers)
    translated_headers = {role: carrier.translate_source(source) for role, source in headers.items()}
    if failure is not None:
        search = carrier.translate_source(failure.sources[0]) if failure.sources else None
        return TableRead(
            sheet,
            headers=translated_headers,
            columns=geometry,
            header_row=header_row,
            problem="missing" if isinstance(failure, MissingTableHeader) else "unread",
            reason=failure.reason,
            search=search,
        )
    translated_rows = tuple(
        DetailRow(
            row.row_index,
            {role: carrier.translate_fact(fact) for role, fact in row.fields.items()},
            {role: (unit, carrier.translate_source(source)) for role, (unit, source) in row.units.items()},
        )
        for row in rows
    )
    gaps = tuple(gap for gap in scope.unread if gap.point_id.endswith("!行数"))
    search = carrier.translate_source(scope.searched_sources[0]) if scope.searched_sources else None
    return TableRead(sheet, rows=translated_rows, headers=translated_headers, columns=geometry, header_row=header_row, search=search, gaps=gaps)


@dataclass(frozen=True)
class TableSpec:
    doc_type: PpapDocumentType
    kind: str
    select: Callable[[CarrierWorkbook], tuple[tuple[Worksheet, ...], ReadScope]]
    columns: Mapping[str, ColumnBindSpec]
    stop_tokens: tuple[str, ...]
    clause_label: str


def table_problem(found: Findings, table: TableRead, spec: TableSpec) -> bool:
    """Record a header that could not be established. True when the table cannot be read."""
    title = table.sheet.title
    source = table.search or SheetView(found.carrier, table.sheet).head()
    if table.problem == "unread":
        found.gap(f"{title}!header", f"工作表“{title}”表头", table.reason, (source,))
        return True
    if table.problem is not None:
        found.defect(f"{title}!header", f"{spec.kind}表须含所需表头列", table.reason, source, kind="column")
        return True
    for gap in table.gaps:
        found.gap(f"{title}!rows", gap.scope_label, gap.reason, gap.sources)
    return False


def check_tables(
    found: Findings,
    tables: Sequence[TableRead],
    spec: TableSpec,
    scope: ReadScope,
    row_check: Callable[[Findings, TableRead, DetailRow], None],
    *,
    required: Sequence[str],
    each_sheet_needs_rows: bool = False,
    sheet_check: Callable[[Findings, TableRead], bool] | None = None,
) -> None:
    """Check every table's detail rows with ``row_check``; a table that cannot be established or has no test row is a defect."""
    total = 0
    for table in tables:
        sheet = table.sheet
        if table_problem(found, table, spec):
            continue
        found.witness(*(table.headers[role] for role in required if role in table.headers))
        if sheet_check is not None and not sheet_check(found, table):
            continue
        if not table.rows and each_sheet_needs_rows:
            found.defect(
                f"{sheet.title}!rows", f"工作表“{sheet.title}”须有试验项", f"工作表“{sheet.title}”中没有“序号”为数字的试验项", table.search or SheetView(found.carrier, sheet).head(), kind="rows"
            )
            continue
        total += len(table.rows)
        for row in table.rows:
            found.checked += 1
            found.witness(*(fact.source for fact in (row.fields.get("序号"),) if isinstance(fact, Read)))
            row_check(found, table, row)
    if total == 0 and not found.open:
        found.defect("rows", f"须有{spec.clause_label}试验项", f"所有{spec.kind}工作表中都没有“序号”为数字的可检查行", *scope.searched_sources, kind="rows")


def _select_table_rows(
    found: Findings,
    spec: TableSpec,
    required: Sequence[str],
    row_check: Callable[[Findings, TableRead, DetailRow], None],
    *,
    each_sheet_needs_rows: bool = False,
    optional: Sequence[str] = (),
    sheet_check: Callable[[Findings, TableRead], bool] | None = None,
) -> None:
    carrier = found.carrier
    sheets, scope = spec.select(carrier)
    if not sheets:
        found.defect("sheet", f"须有{spec.kind}工作表", f"未找到{spec.kind}工作表（名称或表头均不符）", *scope.searched_sources, kind="sheet")
        return
    columns = {role: bind for role, bind in spec.columns.items() if role in required or role in optional}
    tables = [read_table(carrier, sheet, columns, required, stop_tokens=spec.stop_tokens) for sheet in sheets]
    check_tables(found, tables, spec, scope, row_check, required=required, each_sheet_needs_rows=each_sheet_needs_rows, sheet_check=sheet_check)


def run_table(
    doc: Original,
    rule_text: str,
    spec: TableSpec,
    quotes: Quotes,
    required: Sequence[str],
    row_check: Callable[[Findings, TableRead, DetailRow], None],
    *,
    summary: str,
    each_sheet_needs_rows: bool = False,
    optional: Sequence[str] = (),
    sheet_check: Callable[[Findings, TableRead], bool] | None = None,
) -> ClauseProof | PreparedProof:
    """Read every selected worksheet's detail table and check its rows; a sheet-less original is a defect."""
    with open_carrier_workbook(doc, doc_type=spec.doc_type) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement=f"{spec.kind}表格读取", preferred_quotes=quotes.rule)
        found = Findings(carrier, rule_text, quotes)
        _select_table_rows(found, spec, required, row_check, each_sheet_needs_rows=each_sheet_needs_rows, optional=optional, sheet_check=sheet_check)
        return found.finish(summary)


def filled_check(roles: Sequence[str], *, tokens: Sequence[str] = _BLANK_PLACEHOLDERS) -> Callable[[Findings, TableRead, DetailRow], None]:
    """Every listed column of the row must be written; ``tokens`` are values that count as empty."""

    def check(found: Findings, table: TableRead, row: DetailRow) -> None:
        for role in roles:
            fact = found.fact(table, row, role)
            if fact is not None and is_blank_token(fact.raw, blank_tokens=tokens):
                found.blank(f"{table.sheet.title}!R{row.row_index}!{role}", f"{row_tag(row)}“{role}”", fact.source, tokens=tokens)

    return check


# ── N06 零部件设计验证计划和报告（DVP&R） ───────────────────────────────────────────────────────────

_SERIAL_COLUMN = ColumnBindSpec(("序号", "序列号", "no", "no.", "序号no", "序号no."), exact=True)
_SAMPLE_WORDS = ("样品", "样本", "单次")

DVPR_NAME_TERMS = ("dvp&r", "试验项目", "子计划", "工作表", "table")
DVPR_HEADER_GROUPS = (("序号",), ("试验项目",), ("试验要求",), ("试验类型",))
DVPR_FIELD_SPECS: dict[str, FieldBindSpec] = {
    "版本号": FieldBindSpec(("版本号",), directions=("inline", "below"), max_offset=1),
    "修订日期": FieldBindSpec(("修订日期",), directions=("inline", "below"), max_offset=1),
    "修订部门/姓名": FieldBindSpec(("修订部门/姓名", "修订部门姓名"), directions=("inline", "below"), max_offset=1),
    "零件/总成名称": FieldBindSpec(("零件/总成名称",), directions=("inline", "right"), max_offset=24),
    "适用车型": FieldBindSpec(("适用车型",), directions=("inline", "right"), max_offset=24),
    "零件/总成编号": FieldBindSpec(("零件/总成编号", "零件总成编号"), directions=("inline", "right"), max_offset=24),
    "供应商名称": FieldBindSpec(("供应商名称",), directions=("inline", "right"), max_offset=24),
}
DVPR_COLUMNS: dict[str, ColumnBindSpec] = {
    "序号": _SERIAL_COLUMN,
    "试验项目": ColumnBindSpec(("试验项目",)),
    "试验要求": ColumnBindSpec(("试验要求",)),
    "试验标准/方法": ColumnBindSpec(("试验标准/方法", "试验标准方法")),
    "试验类型": ColumnBindSpec(("试验类型",)),
    "完成节点": ColumnBindSpec(("完成节点",)),
    "试验地点": ColumnBindSpec(("试验地点",)),
    "数量": ColumnBindSpec(("数量",), exclude=_SAMPLE_WORDS),
    "状态": ColumnBindSpec(("状态",)),
    "外观属性": ColumnBindSpec(("外观属性",)),
    "计划开始": ColumnBindSpec(("计划开始",)),
    "计划结束": ColumnBindSpec(("计划结束",)),
    "试验实际开始日期": ColumnBindSpec(("试验实际开始日期",)),
    "试验实际结束日期": ColumnBindSpec(("试验实际结束日期",)),
    "实际试验结果": ColumnBindSpec(("实际试验结果", "试验结果")),
    "试验报告编号": ColumnBindSpec(("试验报告编号", "报告编号", "文件编号")),
}
DVPR_PLAN_ROLES = ("试验项目", "试验要求", "试验标准/方法", "试验类型", "完成节点", "试验地点", "数量", "状态", "外观属性", "计划开始", "计划结束")
DVPR_HARD_TOOLING = InSetExpect(allowed=("硬模件",))
DVPR_VALID_RESULTS = InSetExpect(allowed=("合格", "视同", "偏差认可"))


def select_dvpr_sheets(carrier: CarrierWorkbook) -> tuple[tuple[Worksheet, ...], ReadScope]:
    return select_report_sheets(carrier, names=DVPR_NAME_TERMS, groups=DVPR_HEADER_GROUPS, min_groups=2)


DVPR_SPEC = TableSpec(PpapDocumentType.DVP_R, "DVP&R", select_dvpr_sheets, DVPR_COLUMNS, ("职责说明",), "DVP&R")


def dvpr_fields(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    """Each label belongs to its first matching sheet, including a blank or unread value."""
    from audit.checker_lib.report_headers import absent_header

    sheets, scope = select_dvpr_sheets(carrier)
    bound: dict[str, RawFact[Any]] = {}
    searches: list[ReadScope] = []
    locate = {role: DVPR_COLUMNS[role] for role in ("序号", "试验项目", "试验要求", "试验类型")}
    for sheet in sheets:
        header_row = read_table(carrier, sheet, locate, (), stop_tokens=DVPR_SPEC.stop_tokens).header_row
        end = header_row - 1 if header_row else sheet.max_row
        if end < 1:
            continue
        specs = {role: DVPR_FIELD_SPECS[role] for role in roles if role not in bound}
        fields, searched = carrier.bind_fields(sheet, specs, max_rows=end, max_cols=sheet.max_column, search_area="header")
        searches.append(searched)
        bound.update((key, value) for key, value in fields.items() if not isinstance(value, MissingSlot))
        if len(bound) == len(roles):
            return bound
    return {**absent_header(carrier, roles, ReadScope.combine(*searches) or scope), **bound}


def selected_test_rows(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...], spec: TableSpec, clause: str) -> SelectedRows:
    found = Findings(carrier, rule, QUOTES[clause])
    rows: list[tuple[str, DetailRow]] = []

    def collect(_found: Findings, table: TableRead, row: DetailRow) -> None:
        rows.append((f"{table.sheet.title}!R{row.row_index}", row))

    _select_table_rows(found, spec, columns, collect)
    return SelectedRows(tuple(rows), tuple(found.outcomes))


# ── N07 零部件设计验证报告（DV报告 / PV报告 / 试验报告） ──────────────────────────────────────────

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


def report_numbers(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    found = Findings(carrier, rule, QUOTES["N07:1"])
    sheets, scope = select_dpvr_sheets(carrier)
    if not sheets:
        return SelectedFields(((role, MissingSlot(scope)),))
    required = ("序号", "试验报告编号")
    columns = {role: DPVR_COLUMNS[role] for role in (*required, "试验类型", "实际试验结果")}
    tables = [read_table(carrier, sheet, columns, required, stop_tokens=_DPVR_STOP) for sheet in sheets]
    spec = {"报告编号": FieldBindSpec(NUMBER_LABELS, directions=("inline", "right"), max_offset=8)}
    fields: list[tuple[Worksheet, RawFact[Any]]] = []
    for table in tables:
        last_row = table.header_row - 1 if table.header_row else 20
        if last_row < 1:
            continue
        header, _ = carrier.bind_fields(table.sheet, spec, max_rows=last_row, max_cols=40, search_area="header")
        fact = header["报告编号"]
        if not isinstance(fact, MissingSlot):
            fields.append((table.sheet, fact))
    if fields:
        return SelectedFields(tuple((f"{sheet.title}!number", fact) for sheet, fact in fields))
    entries: list[tuple[str, RawFact[Any]]] = []

    def collect(_found: Findings, table: TableRead, row: DetailRow) -> None:
        entries.append((f"{table.sheet.title}!R{row.row_index}!number", row.fields["试验报告编号"]))

    check_tables(found, tables, DPVR_SPEC, scope, collect, required=required)
    return SelectedFields(tuple(entries), tuple(found.outcomes))


def n07_5(query: SearchInput[PhasePictures]) -> ClauseProof | PreparedProof:
    doc, rule_text = query.doc, query.rule
    quotes = QUOTES["N07:5"]
    phase_roles = tuple(role for _, role in query.obligation.phases)
    with open_carrier_workbook(doc, doc_type=PpapDocumentType.DPVR) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="试验阶段图片检查", preferred_quotes=quotes.rule)
        found = Findings(carrier, rule_text, quotes)
        sheets, scope = select_dpvr_sheets(carrier)
        if not sheets:
            found.defect("sheet", "须有试验报告工作表", "未找到试验报告工作表（名称或表头均不符）", *scope.searched_sources, kind="sheet")
            return found.finish("")
        columns = {role: DPVR_COLUMNS[role] for role in ("序号", *phase_roles)}
        for sheet in sheets:
            table = read_table(carrier, sheet, columns, ("序号",), stop_tokens=_DPVR_STOP)
            if table_problem(found, table, DPVR_SPEC):
                continue
            title = sheet.title
            if not table.rows:
                found.defect(f"{title}!rows", f"工作表“{title}”须有试验项", f"工作表“{title}”中没有“序号”为数字的试验项", table.search or SheetView(carrier, sheet).head(), kind="rows")
                continue
            found.checked += 1
            pictures = sheet_pictures(sheet)
            unplaced = sum(1 for picture in pictures if picture.box is None)
            row_min = min(row.row_index for row in table.rows)
            row_max = max(sheet.max_row or 1, max(row.row_index for row in table.rows))
            missing: list[str] = []
            for phase, role in query.obligation.phases:
                column = table.columns.get(role)
                hits = pictures_in(pictures, row_min=row_min, row_max=row_max, col_min=column, col_max=column) if column is not None else []
                if hits:
                    found.witness(picture_source(carrier, sheet, hits[0]))
                    if role in table.headers:
                        found.witness(table.headers[role])
                else:
                    missing.append(phase)
            if not missing:
                continue
            names = "、".join(f"试验{phase}" for phase in missing)
            where = tuple(table.headers[role] for phase, role in query.obligation.phases if phase in missing and role in table.headers) or (table.search or SheetView(carrier, sheet).head(),)
            if unplaced:
                found.gap(f"{title}!pictures", f"工作表“{title}”的试验阶段图片", f"缺少{names}阶段图片，且有{unplaced}张图片无法定位到单元格，不能确认试验阶段图片", where)
            else:
                found.defect(f"{title}!pictures", f"工作表“{title}”须有试验前、试验中、试验后的图片", f"工作表“{title}”缺少{names}阶段图片（该阶段图片列下没有图片）", *where)
        return found.finish("各试验报告工作表均有试验前、试验中、试验后的图片。")


def _has_sample_column(found: Findings, table: TableRead) -> bool:
    if "试验样本描述" in table.columns or "数量" in table.columns:
        return True
    title = table.sheet.title
    found.defect(
        f"{title}!sample",
        f"工作表“{title}”须有样品数量或样本数量列",
        f"工作表“{title}”表头中没有“样品数量”“样本数量”“样品数”“样本数”“试验样本描述”或“数量”列",
        table.search or SheetView(found.carrier, table.sheet).head(),
        kind="column",
    )
    return False


def sample_quantities(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    found = Findings(carrier, rule, QUOTES["N07:6"])
    entries: list[tuple[str, RawFact[Any]]] = []

    def collect(_found: Findings, table: TableRead, row: DetailRow) -> None:
        column = "试验样本描述" if "试验样本描述" in table.columns else "数量"
        entries.append((f"{table.sheet.title}!R{row.row_index}!{column}", row.fields[column]))

    _select_table_rows(found, DPVR_SPEC, ("序号",), collect, each_sheet_needs_rows=True, optional=("试验样本描述", "数量"), sheet_check=_has_sample_column)
    return SelectedFields(tuple(entries), tuple(found.outcomes))


# ── N11 检具验收报告 ───────────────────────────────────────────────────────────────────────────────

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


def _unique_sheet(found: Findings, sheets: tuple[Worksheet, ...], scope: ReadScope, name: str) -> Worksheet | None:
    if not sheets:
        found.defect(f"sheet!{name}", f"须有{name}", f"未找到{name}（按工作表名称或表头均未识别）", *scope.searched_sources, kind="sheet")
        return None
    if len(sheets) > 1:
        titles = "、".join(f"“{sheet.title}”" for sheet in sheets)
        found.defect(f"sheet!{name}", f"{name}只能有一张工作表", f"识别到多张{name}工作表：{titles}", *(SheetView(found.carrier, sheet).head() for sheet in sheets[:5]), kind="sheet")
        return None
    return sheets[0]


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


def _check_report_fields(found: Findings, view: SheetView) -> None:
    for role, aliases in FIXTURE_REPORT_FIELDS.items():
        _check_field(found, view, role, aliases)
    labels = find_labels(view, FIXTURE_RESPONSIBLE_LABELS, max_rows=80, max_cols=12)
    if labels:
        _check_field(found, view, "检具认可负责人", FIXTURE_RESPONSIBLE_LABELS)
    else:
        narrative = next((cell for cell in view.anchors(max_rows=80, max_cols=12) if "技术中心检具负责人" in squash(cell.text)), None)
        match = FIXTURE_RESPONSIBLE_NAME.search(narrative.text) if narrative is not None else None
        if narrative is not None:
            found.witness(narrative.source)
        if match is None or match.group(1).strip().lower() in FIXTURE_NAME_PLACEHOLDERS:
            where = narrative.source if narrative is not None else view.head(80, 12)
            found.defect("report!检具认可负责人", "检具认可负责人字段或核查叙述须写出负责人姓名", "检具认可报告中没有“检具认可负责人”字段，“技术中心检具负责人”说明文字中也没有写出负责人姓名", where)
    _check_field(found, view, "日期", FIXTURE_DATE_LABELS)


def _check_field(found: Findings, view: SheetView, role: str, aliases: Sequence[str]) -> None:
    base = f"report!{role}"
    labels = find_labels(view, aliases, max_rows=80, max_cols=12)
    if not labels:
        found.defect(base, f"检具认可报告须有“{role}”字段", f"检具认可报告中找不到“{role}”字段", view.head(80, 12))
        return
    label = labels[0]
    value = first_right(view, label, 8)
    if value is not None and value.unread:
        found.gap(base, f"“{role}”字段", value.unread, (value.source,))
        return
    found.checked += 1
    if value is None:
        found.blank(base, f"“{role}”", label.source, observation=f"检具认可报告的“{role}”字段右侧8格内没有内容")
    else:
        found.witness(label.source, value.source)


def _check_attachment_states(found: Findings, items: Sequence[Attachment]) -> None:
    for entry in items:
        name = "".join(entry.item.text.split())
        base = f"report!attachment!{entry.item.row}"
        if entry.status is None or entry.status.blank:
            source = entry.status.source if entry.status is not None else entry.item.source
            found.blank(base, f"所附文件“{name}”的状态", source, observation=f"所附文件“{name}”的状态为空")
        elif entry.status.unread:
            found.gap(base, f"所附文件“{name}”的状态", entry.status.unread, (entry.status.source,))
        else:
            found.witness(entry.status.source)


def _check_fixture_list(found: Findings, carrier: CarrierWorkbook, sheet: Worksheet, obligation: FixtureList) -> None:
    columns = {role: FIXTURE_LIST_COLUMNS[role] for role in (*FIXTURE_LIST_ROLES, "备注")}
    table = read_table(carrier, sheet, columns, FIXTURE_LIST_ROLES, header_max_row=20, max_cols=30, anchor_columns=("序号",), row_filter=None, inherit_merged=False)
    if table_problem(found, table, FIXTURE_LIST_SPEC):
        return
    if obligation.require_numbered_row and not table.rows:
        found.defect(f"{sheet.title}!rows", "检具清单须有“序号”有内容的行", f"检具清单“{sheet.title}”中没有任何“序号”有内容的行", table.search or SheetView(carrier, sheet).head(), kind="rows")
        return
    check = filled_check(FIXTURE_LIST_FILLED, tokens=())
    for row in table.rows:
        found.checked += 1
        check(found, table, row)
    found.witness(*(table.headers[role] for role in FIXTURE_LIST_ROLES if role in table.headers))


def n11_1(carrier: CarrierWorkbook, rule_text: str, obligation: FixtureList) -> ClauseProof | PreparedProof:
    quotes = QUOTES["N11:1"]
    found = Findings(carrier, rule_text, quotes)
    sel = fixture_sheets(carrier)
    list_sheet = _unique_sheet(found, sel.lists, sel.scope, "检具清单")
    report_sheet = _unique_sheet(found, sel.reports, sel.scope, "检具认可报告")
    if report_sheet is not None:
        view = SheetView(carrier, report_sheet)
        _check_report_fields(found, view)
        head, items = read_attachments(view)
        if head is None or not items:
            found.defect("report!attachments", "检具认可报告的“所附文件”区域须列有文件", "“所附文件”区域找不到或没有任何文件", head.source if head is not None else view.head(80, 12))
        else:
            _check_attachment_states(found, items)
        label, cells, conclusion = read_conclusion(view)
        if label is None:
            found.defect("report!结论", "检具认可报告须有“结论”内容", "检具认可报告中找不到“结论”字段", view.head(80, 12))
        elif not conclusion or conclusion.lower() in {"na", "n/a", "none", "nan"}:
            found.defect("report!结论", "“结论”内容不得为空", "检具认可结论为空（只有“NA”或模板提示不算填写）", label.source, *(cell.source for cell in cells))
        else:
            found.witness(label.source, *(cell.source for cell in cells))
    if list_sheet is not None:
        _check_fixture_list(found, carrier, list_sheet, obligation)
    return found.finish("检具认可报告的各字段、所附文件状态和结论，以及检具清单的各序号行均已填写。")


def n11_3(carrier: CarrierWorkbook, rule_text: str, obligation: AttachmentConclusion) -> ClauseProof | PreparedProof:
    quotes = QUOTES["N11:3"]
    found = Findings(carrier, rule_text, quotes)
    sel = fixture_sheets(carrier)
    report_sheet = _unique_sheet(found, sel.reports, sel.scope, "检具认可报告")
    if report_sheet is None:
        return found.finish("")
    view = SheetView(carrier, report_sheet)
    head, items = read_attachments(view)
    if head is None or not items:
        found.defect("report!attachments", "检具认可报告的“所附文件”区域须列有文件", "“所附文件”区域找不到或没有任何文件", head.source if head is not None else view.head(80, 12), kind="rows")
        return found.finish("")
    found.checked = len(items)
    failing: list[Attachment] = []
    for entry in items:
        if entry.status is None:
            continue
        if entry.status.unread:
            found.gap(f"report!attachment!{entry.item.row}", f"所附文件“{entry.item.text.strip()}”的状态", entry.status.unread, (entry.status.source,))
        elif obligation.triggered(entry.status.text):
            failing.append(entry)
    found.witness(head.source, *(entry.item.source for entry in items[:5]))
    if not failing:
        return found.finish("所附文件中没有勾选“不合格”或“未完成”的文件。")
    label, cells, conclusion = read_conclusion(view)
    evidence = [*(entry.status.source for entry in failing if entry.status is not None), *([label.source] if label is not None else []), *(cell.source for cell in cells)]
    if label is None or not conclusion:
        first = failing[0]
        found.defect(
            "report!结论",
            "所附文件勾选“不合格”或“未完成”时，“结论”内容不得为空",
            f"所附文件“{first.item.text.strip()}”勾选了不合格或未完成，但“结论”区域没有内容",
            *evidence,
        )
    else:
        found.witness(*evidence)
    return found.finish("所附文件勾选“不合格”或“未完成”的，“结论”区域均有内容。")


# ── N12 模具验收报告 ───────────────────────────────────────────────────────────────────────────────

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


def tooling_items(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    dimensions = "模具设计尺寸" in columns
    roles = columns if dimensions else TOOLING_REQUIRED
    found = Findings(carrier, rule, QUOTES["N12:3" if dimensions else "N12:2"])
    entries: list[tuple[str, DetailRow]] = []
    sheets, scope = select_tooling_sheets(carrier)
    if not sheets:
        found.defect("sheet", "须有模具验收报告工作表", "未找到模具验收报告工作表（名称或表头均不符）", *scope.searched_sources, kind="sheet")
        return SelectedRows((), tuple(found.outcomes))
    for sheet in sheets:
        view = SheetView(carrier, sheet)
        layout = tooling_layout(view, roles)
        title = sheet.title
        if layout.missing:
            found.defect(
                f"{title}!columns", f"模具验收报告须含{'、'.join(f'“{role}”' for role in roles[:3])}等列", f"工作表“{title}”未找到列：{'、'.join(layout.missing)}", view.head(60, 40), kind="column"
            )
            continue
        last_col = max(layout.col(role) for role in roles)
        rows = list(tooling_rows(layout, layout.col("工艺类型"), layout.start_row(roles), last_col))
        if not rows:
            found.defect(f"{title}!rows", f"工作表“{title}”须有“工艺类型”有内容的数据行", f"工作表“{title}”未找到任何有效的工艺类型数据行", view.head(60, 40), kind="rows")
            continue
        for row in rows:
            facts = {role: _tooling_fact(view.cell(row, layout.col(role))) for role in columns}
            entries.append((f"{title}!R{row}", DetailRow(row, facts, {})))
    return SelectedRows(tuple(entries), tuple(found.outcomes))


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


def tooling_confirmations(carrier: CarrierWorkbook, rule: str, field: str) -> SelectedFields:
    entries: list[tuple[str, RawFact[Any]]] = []
    found = Findings(carrier, rule, QUOTES["N12:6"])
    sheets, scope = select_tooling_sheets(carrier)
    if not sheets:
        found.defect("sheet", "须有模具验收报告工作表", "未找到模具验收报告工作表（名称或表头均不符）", *scope.searched_sources, kind="sheet")
    for sheet in sheets:
        view = SheetView(carrier, sheet)
        roles = ("工艺类型", field)
        layout = tooling_layout(view, roles)
        title = sheet.title
        if layout.missing:
            found.defect(f"{title}!columns", "模具验收报告须含“工艺类型”和“实物确认”列", f"工作表“{title}”未找到列：{'、'.join(layout.missing)}", view.head(60, 40), kind="column")
            continue
        selected = confirmation_rows(carrier, sheet, layout.start_row(roles), layout.col("工艺类型"), layout.col(field))
        if not selected.entries and not selected.layout:
            found.defect(f"{title}!rows", f"工作表“{title}”须有需检查的数据行", f"工作表“{title}”未找到任何有效的工艺类型数据行", view.head(view.max_row, view.max_col), kind="rows")
        entries.extend(selected.entries)
        found.outcomes.extend(selected.layout)
    return SelectedFields(tuple(entries), tuple(found.outcomes))
