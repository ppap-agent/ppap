"""Summary reports layout, roles and original observations."""

from __future__ import annotations

import re
import struct
from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import fitz
from documents.files.printed import PrintedPage, printed_blocks, printed_text
from documents.original import Original
from documents.pdf.scan_grid import graphic_covers
from documents.table.address import ref
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.report_headers import FIXTURE_REPORT_FIELDS, absent_header, fixture_header_sheets
from audit.clauses import UnreadableOriginal
from audit.contracts import EvidenceSource, GroupContextInput
from audit.evidence import native_pdf_cells
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, ExcelRange, ModelObservation, PdfCell, PdfPage
from audit.proofs import InSetExpect, ReadScope
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread, serial_is_data
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    FormValue,
    PictureArea,
    SignatureBox,
    open_carrier_workbook,
)
from audit.tools.compare import FieldLabel, FollowingLine, compact, inline_field_value
from audit.tools.layout_extractors import ColumnBindSpec
from audit.tools.scan_transcription import UNREADABLE, render_matrix
from audit.tools.visual import transcribe


def written(value: object) -> str:
    return "" if value is None else str(value).strip()


def is_blank(value: object, tokens: Sequence[str] = ()) -> bool:
    text = written(value)
    return not text or compact(text) in {compact(token) for token in tokens if token.strip()}


def _line_label(line: str) -> str:
    return re.split(r"[:：]", line, maxsplit=1)[0]


class Cells:
    """One worksheet read cell by cell: merged blocks resolve to their anchor, and every cell can be cited."""

    def __init__(self, carrier: CarrierWorkbook, sheet: Worksheet) -> None:
        self.carrier = carrier
        self.sheet = sheet
        self.max_row = sheet.max_row or 1
        self.max_col = sheet.max_column or 1
        self._merged: dict[tuple[int, int], tuple[int, int, int, int]] = {}
        for block in sheet.merged_cells.ranges:
            if block.min_row == block.max_row and block.min_col == block.max_col:
                continue
            for row in range(block.min_row, block.max_row + 1):
                for col in range(block.min_col, block.max_col + 1):
                    self._merged[(row, col)] = (block.min_row, block.min_col, block.max_row, block.max_col)

    def bounds(self, row: int, col: int) -> tuple[int, int, int, int]:
        return self._merged.get((row, col), (row, col, row, col))

    def anchor(self, row: int, col: int) -> tuple[int, int]:
        top, left, _, _ = self.bounds(row, col)
        return top, left

    def raw(self, row: int, col: int) -> Any:
        top, left = self.anchor(row, col)
        if top > self.max_row or left > self.max_col:
            return None
        return self.sheet.cell(top, left).value

    def text(self, row: int, col: int) -> str:
        return written(self.raw(row, col))

    def filled(self, row: int, col: int) -> bool:
        return bool(self.text(row, col))

    def unread_reason(self, row: int, col: int) -> str | None:
        top, left = self.anchor(row, col)
        if top > self.max_row or left > self.max_col:
            return None
        cell = self.sheet.cell(top, left)
        where = ref(top, left)
        if getattr(cell, "data_type", None) == "e":
            return f"单元格{where}是Excel错误值“{written(cell.value)}”"
        if cell.value is None and self.carrier.uncomputed(self.sheet, top, left):
            return f"单元格{where}是尚无计算结果的公式"
        if isinstance(cell.value, str) and UNREADABLE in cell.value:
            return f"单元格{where}机器转写看不清"
        if cell.value is not None and written(cell.value) and self.carrier.source_format in {"pdf", "docx"}:
            probe = EvidenceSource(
                file_version_id=self.carrier.file_version_id,
                kind="structure",
                locator=ExcelCell(sheet=self.sheet.title, cell=where),
                excerpt=written(cell.value)[:500],
            )
            if self.carrier.try_translate_source(probe) is None:
                return f"单元格{where}转换文字未能在原件定位核实"
        return None

    def source(self, row: int, col: int) -> EvidenceSource:
        top, left = self.anchor(row, col)
        locator = ExcelCell(sheet=self.sheet.title, cell=ref(top, left))
        return self.carrier.translate_source(EvidenceSource(file_version_id=self.carrier.file_version_id, kind="structure", locator=locator, excerpt=self.text(top, left)[:500]))

    def region(self, first_row: int, first_col: int, last_row: int, last_col: int) -> EvidenceSource:
        last_row, last_col = min(max(1, last_row), self.max_row), min(max(1, last_col), self.max_col)
        locator = ExcelRange(sheet=self.sheet.title, start=ref(max(1, first_row), max(1, first_col)), end=ref(last_row, last_col))
        return EvidenceSource(file_version_id=self.carrier.file_version_id, kind="structure", locator=locator)

    def labelled(self, aliases: Sequence[str], *, rows: int, cols: int, contains: bool = False, lines: bool = False) -> list[tuple[int, int]]:
        """Anchors of the cells whose text is (or, with ``contains``, includes) one alias, in reading order.

        With ``lines`` a cell also counts when one of its lines is the label, alone or before a colon (``零件号 ：`` over ``Part #``).
        """
        wanted = [key for alias in aliases if (key := compact(alias))]
        found: list[tuple[int, int]] = []
        for row in range(1, min(self.max_row, rows) + 1):
            for col in range(1, min(self.max_col, cols) + 1):
                if self.anchor(row, col) != (row, col):
                    continue
                text = self.text(row, col)
                key = compact(text)
                if not key:
                    continue
                if any(item in key for item in wanted) if contains else key in wanted:
                    found.append((row, col))
                elif lines and any(compact(_line_label(line)) in wanted for line in text.splitlines()):
                    found.append((row, col))
        return found

    def inline_value(self, row: int, col: int, aliases: Sequence[str]) -> Read[str] | None:
        """What follows ``label：`` inside the label's own cell, empty when the label stands alone."""
        wanted = {compact(alias) for alias in aliases}
        for line in self.text(row, col).splitlines():
            parts = re.split(r"[:：]", line, maxsplit=1)
            if len(parts) == 2 and compact(parts[0]) in wanted and parts[1].strip():
                return Read(parts[1].strip(), self.source(row, col), inline_label=parts[0].strip())
        return None

    def right_value(self, row: int, col: int, width: int) -> tuple[int, int] | None:
        """The first written cell to the right of a label block, within ``width`` columns."""
        _, _, _, last_col = self.bounds(row, col)
        for offset in range(width + 1):
            target = last_col + 1 + offset
            if target > self.max_col:
                break
            if self.filled(row, target):
                return self.anchor(row, target)
        return None


def sheet_cells(carrier: CarrierWorkbook) -> list[Worksheet]:
    return list(carrier.workbook.worksheets) if carrier.workbook is not None else []


FIXTURE_RESPONSIBLE = ("检具认可负责人：verifiedbytpm", "检具认可负责人", "verifiedbytpm")

FIXTURE_DATE = ("日期date:", "日期date", "日期")

FIXTURE_ATTACHMENT = ("1.所附文件attachment", "所附文件attachment", "所附文件")

FIXTURE_STATUS_HEADERS = ("状态", "结果", "结论", "status")

FIXTURE_ATTACHMENT_STOP = ("备注", "remark", "2.结论", "结论", "conclusion")

FIXTURE_CONCLUSION = ("2.结论conclusion", "结论conclusion", "2.结论", "2. 结论")

FIXTURE_CONCLUSION_PROMPT = "认可状态及后续是否有行动措施"

FIXTURE_CONCLUSION_MISSING = ("", "na", "n/a", "none", "nan")

_RESPONSIBLE_NAME = re.compile(r"检具(?:认可)?负责人\s*[:：]?\s*([^\s_,，。;；:：]{2,40})", re.IGNORECASE)

_RESPONSIBLE_PLACEHOLDERS = {"负责人", "姓名", "签名", "name", "none", "nan"}

FIXTURE_LIST_COLUMNS: dict[str, ColumnBindSpec] = {
    "序号": ColumnBindSpec(("序号", "no."), exact=True),
    "零件号": ColumnBindSpec(("零件号", "part#"), exact=True),
    "零件名称": ColumnBindSpec(("零件名称", "partname"), exact=True),
    "检具号": ColumnBindSpec(("检具号", "tool#"), exact=True),
    "检具名称": ColumnBindSpec(("检具名称",), exact=True),
    "检具数量": ColumnBindSpec(("检具数量",), exact=True),
}

_ATTACHMENT_BLANK_STREAK = 6


def fixture_list_sheets(carrier: CarrierWorkbook) -> list[Worksheet]:
    if carrier.source_format != "pdf":
        named = [s for s in sheet_cells(carrier) if "检具清单" in compact(s.title) and "指南" not in s.title]
        if named:
            return named
    return fixture_header_sheets(carrier, "检具清单", ("序号", "零件号", "检具号", "检具名称"), rows=30, cols=20)


def fixture_report_sheets(carrier: CarrierWorkbook) -> list[Worksheet]:
    if carrier.source_format != "pdf":
        named = [s for s in sheet_cells(carrier) if "检具认可报告" in compact(s.title) and "指南" not in s.title]
        if named:
            return named
    return fixture_header_sheets(carrier, "检具认可报告", ("检具认可报告", "所附文件"), rows=30, cols=20)


def _region_scope(grid: Cells, rows: int, cols: int) -> ReadScope:
    return ReadScope(total=1, checked=1, searched_sources=(grid.region(1, 1, rows, cols),))


def _read_fact(grid: Cells, row: int, col: int) -> Read[str] | Unread:
    top, left = grid.anchor(row, col)
    value = grid.text(top, left)
    source = EvidenceSource(file_version_id=grid.carrier.file_version_id, kind="structure", locator=ExcelCell(sheet=grid.sheet.title, cell=ref(top, left)), excerpt=value[:500])
    reason = grid.unread_reason(row, col)
    if reason is not None:
        return Unread(reason, grid.carrier.translate_source(source, unread=True))
    fact = grid.carrier.translate_fact(Read(value, source))
    assert not isinstance(fact, MissingSlot)
    return fact


def _value_right_of(grid: Cells, label: tuple[int, int], width: int, known: frozenset[str]) -> Read[str] | Unread:
    """The value written right of a label block, never another label; an empty field is read at the cell beside the label."""
    row, col = label
    _, _, _, last_col = grid.bounds(row, col)
    beside: int | None = None
    for offset in range(width):
        target = last_col + 1 + offset
        if target > grid.max_col:
            break
        beside = target if beside is None else beside
        if grid.filled(row, target):
            if compact(grid.text(row, target)) in known:
                break
            return _read_fact(grid, row, target)
        if grid.unread_reason(row, target) is not None:
            return _read_fact(grid, row, target)
    if beside is None or compact(grid.text(row, beside)) in known:
        return Unread("标签右侧没有可独立核实的填写位置", grid.source(row, col))
    return _read_fact(grid, row, beside)


def _missing(grid: Cells, rows: int, cols: int) -> MissingSlot:
    return MissingSlot(_region_scope(grid, rows, cols))


def _report_fact(grid: Cells, aliases: Sequence[str], known: frozenset[str], *, rows: int, cols: int, width: int) -> Read[str] | Unread | MissingSlot:
    positions = grid.labelled(aliases, rows=rows, cols=cols, lines=True)
    if not positions:
        return _missing(grid, rows, cols)
    facts = [grid.inline_value(*position, aliases) or _value_right_of(grid, position, width, known) for position in positions]
    unread = next((fact for fact in facts if isinstance(fact, Unread)), None)
    if unread is not None:
        return unread
    return next((fact for fact in facts if isinstance(fact, Read) and fact.raw), facts[0])


_REPORT_ROWS, _REPORT_COLS = 80, 12


def _report_known() -> frozenset[str]:
    labels = [alias for _, aliases in FIXTURE_REPORT_FIELDS for alias in aliases] + list(FIXTURE_RESPONSIBLE) + list(FIXTURE_DATE) + list(FIXTURE_ATTACHMENT) + list(FIXTURE_CONCLUSION)
    return frozenset(compact(label) for label in labels)


@dataclass(frozen=True)
class Attachment:
    name: str
    status: Read[str] | Unread
    label: Read[str]


def attachment_rows(grid: Cells) -> tuple[list[Attachment], bool]:
    """The files listed under “所附文件”, each with the status written beside it, and whether the area exists at all."""
    headers = grid.labelled(FIXTURE_ATTACHMENT, rows=_REPORT_ROWS, cols=_REPORT_COLS)
    if not headers:
        return [], False
    head_row, head_col = headers[0]
    status_col: int | None = None
    for col in range(1, min(grid.max_col, _REPORT_COLS) + 1):
        if col != head_col and compact(grid.text(head_row, col)) in {compact(item) for item in FIXTURE_STATUS_HEADERS}:
            status_col = col
            break
    stops = tuple(compact(item) for item in FIXTURE_ATTACHMENT_STOP)
    found: list[Attachment] = []
    blank = 0
    for row in range(head_row + 1, grid.max_row + 1):
        name = grid.text(row, head_col)
        key = compact(name)
        if key and any(key.startswith(stop) for stop in stops):
            break
        if not key:
            blank += 1
            if blank >= _ATTACHMENT_BLANK_STREAK:
                break
            continue
        blank = 0
        if key in {compact(item) for item in FIXTURE_ATTACHMENT}:
            continue
        _, _, _, last_col = grid.bounds(row, head_col)
        target = status_col if status_col is not None else last_col + 1
        found.append(Attachment(name, _read_fact(grid, row, target), Read(name, grid.source(row, head_col))))
    return found, True


def conclusion_text(grid: Cells, *, missing_tokens: Sequence[str]) -> tuple[Read[str] | Unread | MissingSlot, str]:
    """The written conclusion: what stands right of, below, and diagonally below the “结论” label, minus the printed prompt."""
    positions = grid.labelled(FIXTURE_CONCLUSION, rows=_REPORT_ROWS, cols=_REPORT_COLS, lines=True)
    if not positions:
        return _missing(grid, _REPORT_ROWS, _REPORT_COLS), ""
    row, col = positions[0]
    top, left, bottom, right = grid.bounds(row, col)
    cells: list[tuple[int, int]] = []
    beside = grid.right_value(row, col, 5)
    if beside is not None:
        cells.append(beside)
    if bottom + 1 <= grid.max_row:
        cells.append(grid.anchor(bottom + 1, left))
        if right + 1 <= grid.max_col:
            cells.append(grid.anchor(bottom + 1, right + 1))
    cells = list(dict.fromkeys(cells))
    for item in cells:
        reason = grid.unread_reason(*item)
        if reason is not None:
            return Unread(reason, grid.source(*item)), ""
    merged = "".join(compact(grid.text(*item)) for item in cells if grid.text(*item))
    merged = re.sub(r"[（）()]+|" + re.escape(FIXTURE_CONCLUSION_PROMPT), "", merged).strip()
    written_value = "" if merged.lower() in {item.lower() for item in missing_tokens} else merged
    witness_cell = next((item for item in cells if grid.text(*item)), None)
    source = grid.source(*witness_cell) if witness_cell is not None else grid.source(row, col)
    return Read(written_value, source, grid.source(row, col)), written_value


def _responsible_ok(grid: Cells) -> tuple[bool, EvidenceSource | None]:
    for row, col in grid.labelled(("技术中心检具负责人",), rows=_REPORT_ROWS, cols=_REPORT_COLS, contains=True):
        match = _RESPONSIBLE_NAME.search(grid.text(row, col))
        if match is not None and match.group(1).strip().lower() not in _RESPONSIBLE_PLACEHOLDERS:
            return True, grid.source(row, col)
    return False, None


TOOLING_SHEET_NAMES = ("模具验收文件", "模具验收报告")

TOOLING_SHEET_EXCLUDE = ("变更",)

TOOLING_HEADER_ANCHORS = ("工艺类型", "一级分总成零件名称", "模具制造供应商", "模具存放地点")

TOOLING_STOP = ("编制edit", "编制")

TOOLING_ROLES: dict[str, tuple[str, ...]] = {
    "工艺类型": ("工艺类型",),
    "一级分总成零件名称": ("一级分总成零件名称",),
    "分总成组件或分序模具名称": ("分总成组件或分序模具名称",),
    "模具制造供应商": ("模具制造供应商",),
    "模具存放地点": ("模具存放地点",),
    "零件质量评估": ("零件质量评估",),
    "模具分供方及实物VS数据&标准验收": ("模具分供方及实物VS 数据&标准验收", "模具分供方及实物VS数据&标准验收"),
    "模具量产性能评估": ("模具量产性能评估",),
    "模具维保评估": ("模具维保评估",),
    "模具设计尺寸": ("模具设计尺寸",),
    "实物照片": ("实物照片",),
    "实物确认": ("实物确认(有/无)", "实物确认"),
}

_ASSESSMENTS = (
    "零件质量评估",
    "模具分供方及实物VS数据&标准验收",
    "模具量产性能评估",
    "模具维保评估",
)

TOOLING_REQUIRED_FILLED = ("一级分总成零件名称", "分总成组件或分序模具名称", "模具制造供应商", "模具存放地点", *_ASSESSMENTS)

TOOLING_HEADER_BAND = 2

TOOLING_HEADER_HIT = 3

TOOLING_HEADER_MAX_ROW = 120

TOOLING_HEADER_MAX_COL = 80

_BOUNDARY = set(" \t\r\n/\\-_—－:：,，;；()（）[]【】")


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in text)


def _flat(text: str) -> str:
    return " ".join(text.split()).lower()


def _boundary_contains(text: str, alias: str) -> bool:
    if len(alias) < 2:
        return False
    start = 0
    while (index := text.find(alias, start)) >= 0:
        end = index + len(alias)
        if (index == 0 or text[index - 1] in _BOUNDARY) and (end == len(text) or text[end] in _BOUNDARY):
            return True
        start = index + 1
    return False


def header_rank(text: str, aliases: Sequence[str]) -> int:
    """How well a header cell names a column: 3 identical, 2 the alias as a whole word, 1 a loose non-CJK containment."""
    flat = _flat(text)
    keys = [_flat(alias) for alias in aliases if alias.strip()]
    if not flat or not keys:
        return 0
    if flat in keys:
        return 3
    if any(_boundary_contains(flat, key) for key in keys):
        return 2
    squeezed = "".join(flat.split())
    for key in keys:
        if not _has_cjk(key) and len("".join(key.split())) >= 2 and "".join(key.split()) in squeezed:
            return 1
    return 0


@dataclass(frozen=True)
class ToolingHeader:
    grid: Cells
    row: int
    columns: Mapping[str, int]
    cells: Mapping[str, tuple[int, int]]

    def source(self, role: str) -> EvidenceSource:
        return self.grid.source(*self.cells[role])

    def field(self, row: int, role: str, *, presence_only: bool) -> Read[bool] | Read[str] | Unread:
        grid = self.grid
        col = self.columns[role]
        scan = grid.carrier.scan_table(grid.sheet)
        if role in _ASSESSMENTS and scan:
            last = grid.bounds(*self.cells[role])[3]
            if last > col:
                # The criterion names the whole group. One child alone cannot
                # establish either complete absence or complete presence.
                states = {None if grid.unread_reason(row, c) else grid.filled(row, c) for c in range(col, last + 1)}
                if None in states or len(states) != 1:
                    return Unread(f"{role}各子列的填写情况未能一致确认", grid.carrier.translate_source(grid.region(row, col, row, last), unread=True))
        fact = _read_fact(grid, row, col)
        if presence_only and scan and role not in _ASSESSMENTS and isinstance(fact, Unread):
            r, c, _, end = grid.bounds(row, col)
            if c == end and UNREADABLE in grid.text(r, c) and all(compact(line[c - 1]) not in ("", UNREADABLE) for line in scan.row_pair(r)):
                return Read(True, grid.carrier.translate_source(grid.region(r, c, r, c)))
        return fact


def tooling_header(grid: Cells) -> ToolingHeader | None:
    """The header row (at least three of the four anchor columns) and, for each role, the nearest best-ranked header cell within two rows."""
    last_row, last_col = min(grid.max_row, TOOLING_HEADER_MAX_ROW), min(grid.max_col, TOOLING_HEADER_MAX_COL)
    anchors = [TOOLING_ROLES[role] for role in TOOLING_HEADER_ANCHORS]
    best: tuple[int, int, int] | None = None
    header_row: int | None = None
    for row in range(1, last_row + 1):
        hits = score = 0
        for aliases in anchors:
            rank = max((header_rank(grid.text(row, col), aliases) for col in range(1, last_col + 1)), default=0)
            if rank > 0:
                hits += 1
                score += rank
        if hits < min(TOOLING_HEADER_HIT, len(anchors)):
            continue
        candidate = (hits, score, -row)
        if best is None or candidate > best:
            best, header_row = candidate, row
    if scan := grid.carrier.scan_table(grid.sheet):
        # A compact bilingual heading can be lost when OCR disagrees about its English line.
        # Use the first readings only to locate the band. Both enlarged views must name the same column.
        bands = []
        for r in range(1, last_row + 1):
            headings = [text for row in scan.row_pair(r) for text in row if text]
            matched = [role for role, labels in TOOLING_ROLES.items() if any(header_rank(text, labels) for text in headings)]
            if "工艺类型" in matched and len(matched) >= TOOLING_HEADER_HIT:
                bands.append(r)
        if bands:
            row = bands[0]
            labels = scan.read_headings(grid.carrier.doc.path, grid.carrier.file_version_id, {r for r in (row - 1, row) if r > 0}, tuple(TOOLING_ROLES))
            # A leaf under an assessment heading describes that group. It
            # cannot supply a second top-level role elsewhere on the form.
            groups = {pos: role for pos, role in labels.items() if pos[0] < row and role in _ASSESSMENTS and grid.bounds(*pos)[3] > pos[1]}
            children = {c for pos in groups for c in range(pos[1], grid.bounds(*pos)[3] + 1)}
            top = groups | {pos: role for pos, role in labels.items() if pos[0] == row and pos[1] not in children}
            counts = Counter(top.values())
            positions = {role: pos for pos, role in top.items() if counts[role] == 1}
            if positions.get("工艺类型", (0, 0))[0] == row and len(positions) >= TOOLING_HEADER_HIT:
                return ToolingHeader(grid, row, {role: c for role, (_, c) in positions.items()}, positions)
    if header_row is None:
        return None
    found: dict[str, tuple[int, int, int, int, int, int]] = {}
    for row in range(max(1, header_row - TOOLING_HEADER_BAND), min(grid.max_row, header_row + TOOLING_HEADER_BAND) + 1):
        for col in range(1, last_col + 1):
            text = grid.text(row, col)
            if not text:
                continue
            for role, aliases in TOOLING_ROLES.items():
                rank = header_rank(text, aliases)
                if rank == 0:
                    continue
                key = (rank, -abs(row - header_row), -row, -col)
                if role not in found or key > found[role][:4]:
                    found[role] = (*key, row, col)
    columns = {role: hit[5] for role, hit in found.items()}
    cells = {role: grid.anchor(hit[4], hit[5]) for role, hit in found.items()}
    return ToolingHeader(grid, header_row, columns, cells)


def tooling_sheets(carrier: CarrierWorkbook) -> list[Worksheet]:
    """Visible worksheets named exactly as a mould acceptance report; when no name fits, the ones whose header can be located."""
    banned = [compact(word) for word in TOOLING_SHEET_EXCLUDE]
    visible = [sheet for sheet in sheet_cells(carrier) if sheet.sheet_state == "visible" and not any(word in compact(sheet.title) for word in banned)]
    names = {compact(name) for name in TOOLING_SHEET_NAMES}
    named = [sheet for sheet in visible if compact(sheet.title) in names]
    if named:
        return named
    return [sheet for sheet in visible if tooling_header(Cells(carrier, sheet)) is not None]


@dataclass(frozen=True)
class ToolRow:
    index: int
    process: Read[bool] | Read[str] | Unread


def _is_blank_merged_subrow(grid: Cells, row: int, process_col: int) -> bool:
    if grid.anchor(row, process_col) == (row, process_col):
        return False
    return all(not grid.filled(row, col) for col in range(1, grid.max_col + 1) if col != process_col and grid.anchor(row, col) == (row, col))


def _is_repeated_header(header: ToolingHeader, row: int) -> bool:
    grid = header.grid
    process = header.columns.get("工艺类型")
    if process is None or header_rank(grid.text(row, process), TOOLING_ROLES["工艺类型"]) == 0 or compact(grid.text(row, process)) not in {compact("工艺类型toolingtype"), compact("工艺类型")}:
        return False
    hits = sum(1 for role, col in header.columns.items() if header_rank(grid.text(row, col), TOOLING_ROLES[role]) > 0)
    return hits >= 2


def tooling_data_rows(header: ToolingHeader) -> tuple[list[ToolRow], int | None]:
    """Rows from the header down while the process type is written; a merged type covers its rows, a template prompt row is not checked."""
    grid = header.grid
    process_col = header.columns["工艺类型"]
    rows: list[ToolRow] = []
    scan = grid.carrier.scan_table(grid.sheet)
    stops = [compact(marker) for marker in TOOLING_STOP]
    for row in range(header.row + 1, grid.max_row + 1):
        if any(any(stop in compact(grid.text(row, col)) for stop in stops) for col in range(1, grid.max_col + 1) if grid.anchor(row, col) == (row, col) and grid.filled(row, col)):
            break
        process = compact(grid.text(row, process_col))
        if not process:
            break
        if _is_repeated_header(header, row):
            continue
        if "请填写" in process or _is_blank_merged_subrow(grid, row, process_col):
            continue
        if scan and UNREADABLE in process:
            r, c = grid.anchor(row, process_col)
            values = [compact(line[c - 1]) for line in scan.row_pair(r)]
            if not all(value and not any(word in value for word in ("请填写", "工艺类型", "编制", UNREADABLE)) for value in values):
                return rows, row
            rows.append(ToolRow(row, Read(True, grid.carrier.translate_source(grid.region(r, c, r, c)))))
        else:
            rows.append(ToolRow(row, _read_fact(grid, row, process_col)))
    return rows, None


def _row_scope(grid: Cells, header: ToolingHeader, rows: Sequence[ToolRow]) -> ReadScope:
    last = rows[-1].index if rows else header.row
    return ReadScope(total=1, checked=1, searched_sources=(grid.region(header.row, 1, last, min(grid.max_col, TOOLING_HEADER_MAX_COL)),))


TOOLING_FIELDS = {
    "零件供应商名称": (("零件供应商名称(suppliername)", "零件供应商名称"), 4),
    "提交日期": (("提交日期(submitdate)", "提交日期"), 3),
}


def tooling_header_fields(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    sheets = tooling_sheets(carrier)
    if not sheets:
        return absent_header(carrier, roles)
    grid = Cells(carrier, sheets[0])
    rows, cols = min(grid.max_row, 120), min(grid.max_col, 40)
    known = frozenset(compact(label) for aliases, _ in TOOLING_FIELDS.values() for label in aliases)
    facts: dict[str, RawFact[Any]] = {}
    for role in roles:
        aliases, width = TOOLING_FIELDS[role]
        positions = grid.labelled(aliases, rows=rows, cols=cols, lines=True)
        if not positions:
            facts[role] = carrier.translate_fact(_missing(grid, rows, cols))
            continue
        position = positions[0]
        fact = grid.inline_value(*position, aliases) or _value_right_of(grid, position, width, known)
        facts[role] = carrier.translate_fact(fact)
    return facts


Anchor = tuple[int, int, int, int]  # first row, first column, last row, last column (one-based)


class PicturesUnreadable(RuntimeError):
    """The positions of the pictures of an original could not be read; presence is then unknown, not absent."""


def xls_picture_anchors(path: Path) -> dict[int, list[Anchor]]:
    """One-based BIFF picture anchors of each worksheet of an ``.xls`` file; drawings that are not pictures never count."""
    import olefile

    with olefile.OleFileIO(path) as container:
        name = "Workbook" if container.exists("Workbook") else "Book"
        stream = container.openstream(name).read()
    sheet_index = -1
    active: int | None = None
    pending: list[Anchor] = []
    found: dict[int, list[Anchor]] = {}
    position = 0
    while position + 4 <= len(stream):
        record, length = struct.unpack_from("<HH", stream, position)
        start, end = position + 4, position + 4 + length
        if end > len(stream):
            break
        data = stream[start:end]
        position = end
        if record == 0x0809 and length >= 4:  # BOF
            if struct.unpack_from("<H", data, 2)[0] == 0x0010:
                sheet_index += 1
                active, pending = sheet_index, []
            continue
        if record == 0x000A:  # EOF
            active, pending = None, []
            continue
        if active is None:
            continue
        if record == 0x00EC:  # MSODRAWING
            search = 0
            while True:
                marker = data.find(b"\x10\xf0", search)
                if marker < 2 or marker + 24 > len(data):
                    break
                if struct.unpack_from("<I", data, marker + 2)[0] == 18:
                    _, col_min, _, row_min, _, col_max, _, row_max, _ = struct.unpack_from("<9H", data, marker + 6)
                    pending.append((row_min + 1, col_min + 1, row_max + 1, col_max + 1))
                search = marker + 2
            continue
        if record != 0x005D or length < 10 or not pending:  # OBJ
            continue
        anchor = pending.pop(0)
        if struct.unpack_from("<H", data, 4)[0] == 8:  # picture
            found.setdefault(active, []).append(anchor)
    return found


def picture_anchors(carrier: CarrierWorkbook, sheet: Worksheet) -> list[Anchor]:
    if carrier.source_format in {"xlsx", "xlsm"}:
        anchors: list[Anchor] = []
        for image in getattr(sheet, "_images", ()):
            start = getattr(image.anchor, "_from", None)
            if start is None:
                continue
            end = getattr(image.anchor, "to", None) or start
            anchors.append((start.row + 1, start.col + 1, end.row + 1, end.col + 1))
        return anchors
    if carrier.source_format == "xls":
        try:
            index = list(sheet.parent.worksheets).index(sheet)
            return xls_picture_anchors(carrier.doc.path).get(index, [])
        except (OSError, ValueError, struct.error) as exc:
            raise PicturesUnreadable("无法读取原件中的图片位置") from exc
        except Exception as exc:
            if type(exc).__name__ == "OleFileError":
                raise PicturesUnreadable("无法读取原件中的图片位置") from exc
            raise
    return []


def _pdf_spans(page: Any) -> tuple[list[dict[str, Any]], list[tuple[float, float, float, float]]]:
    spans = [span for block in printed_blocks(page) for line in block["lines"] for span in line["spans"]]
    bounds = page.rect * page.derotation_matrix
    images = [image["bbox"] for image in page.get_image_info() if bounds.intersects(image["bbox"])]
    return spans, images


def pdf_picture_under_column(path: Path, label: str) -> tuple[int, ...]:
    """Pages where a picture lies below (and overlapping horizontally) the column title ``label``."""
    pages: list[int] = []
    try:
        with fitz.open(path) as document:
            for number, page in enumerate(document, 1):
                spans, images = _pdf_spans(page)
                for span in spans:
                    if label not in "".join(str(span.get("text", "")).split()):
                        continue
                    left, _, right, bottom = (float(value) for value in span.get("bbox", (0, 0, 0, 0)))
                    top = float(span.get("bbox", (0, 0, 0, 0))[3])
                    if any(box[2] >= left and box[0] <= right and box[1] >= top for box in images):
                        pages.append(number)
                        break
    except (OSError, ValueError, RuntimeError) as exc:
        raise PicturesUnreadable(f"无法读取原PDF“{label}”列的图片位置") from exc
    return tuple(dict.fromkeys(pages))


def pdf_signature_pictures(path: Path) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Pages where a picture sits in the 编制 band and in the 审核 band, read from the labels' own positions."""
    compiler_pages: list[int] = []
    reviewer_pages: list[int] = []
    try:
        with fitz.open(path) as document:
            for number, page in enumerate(document, 1):
                spans, images = _pdf_spans(page)

                def label(*tokens: str) -> dict[str, Any] | None:
                    return next((span for span in spans if any(token in "".join(str(span.get("text", "")).lower().split()) for token in tokens)), None)

                compiler, reviewer, approval = label("编制", "edit"), label("审核", "check"), label("批准", "approve")
                if compiler is None or reviewer is None:
                    continue

                def in_band(box: Sequence[float], x_max: float) -> bool:
                    x_min, y_min, y_max = float(box[2]), float(box[1]) - 3, float(box[3]) + 3
                    return any(item[2] >= x_min and item[0] <= x_max and item[3] >= y_min and item[1] <= y_max for item in images)

                if in_band(compiler["bbox"], float(reviewer["bbox"][0])):
                    compiler_pages.append(number)
                if in_band(reviewer["bbox"], float(approval["bbox"][0]) if approval is not None else float(page.rect.width)):
                    reviewer_pages.append(number)
    except (OSError, ValueError, RuntimeError) as exc:
        raise PicturesUnreadable("无法读取原PDF的签名图片位置") from exc
    return tuple(dict.fromkeys(compiler_pages)), tuple(dict.fromkeys(reviewer_pages))


def _picture_area(carrier: CarrierWorkbook, sheet: Worksheet, label: EvidenceSource, anchors: Sequence[Anchor], pages: tuple[int, ...], error: str | None = None) -> PictureArea:
    image = None
    if anchors:
        row, col, *_ = anchors[0]
        image = EvidenceSource(file_version_id=carrier.file_version_id, kind="visual", locator=ExcelCell(sheet=sheet.title, cell=ref(row, col)))
    elif pages:
        if isinstance(label.locator, (PdfCell, PdfPage)) and label.locator.page in pages:
            image = EvidenceSource(file_version_id=carrier.file_version_id, kind="visual", locator=PdfPage(page=label.locator.page))
        elif not isinstance(label.locator, (PdfCell, PdfPage)):
            error = "未能将原件插图与当前字段定位到同一页"
    if any(getattr(item.anchor, "_from", None) is None for item in getattr(sheet, "_images", ())):
        error = "有图片无法定位到单元格"
    return PictureArea(label, image, error)


class _PhotoColumn(ModelObservation):
    photograph: bool | None


class _SignatureMarks(ModelObservation):
    editor: bool | None
    reviewer: bool | None


def _scanned_marks(grid: Cells, *, signatures: Mapping[str, tuple[int, int, int]] | None = None) -> dict[str, PictureArea]:
    """A raster page is neither a picture in the photo column nor a signature in either box."""
    if not grid.carrier.scans.transcribed:
        return {}
    pages = grid.carrier.located_sources((grid.region(1, 1, grid.max_row, grid.max_col),))
    if len(pages) != 1 or not isinstance(pages[0].locator, PdfPage):
        return {}
    site = pages[0]
    number = pages[0].locator.page
    scan = grid.carrier.scans.page(number)
    if scan is None:
        return {}
    photo = signatures is None
    prompt = (
        "定位实物照片列。该列标题下的数据区域是否有实物照片？表格线、底色、文字、扫描页本身均不是照片。"
        if photo
        else "分别定位编制(editor)、审核(reviewer)，只看各自标签右侧到下一个标签之前。分别是否有手写签名笔迹或签名图片？不得互借，印刷提示和其他栏签字不算。"
    )
    observations = []
    table = grid.carrier.scan_table(grid.sheet)
    box = None
    regions: dict[str, Anchor] = {}
    obscured: set[str] = set()
    blocked: dict[str, PictureArea] = {}
    covers: set[tuple[int, int, int, int]] = set()
    if table is not None:
        layout = table.pair.grids[0]

        if signatures is None:
            header = tooling_header(grid)
            if header and "实物照片" in header.cells:
                r, c, bottom, right = grid.bounds(*header.cells["实物照片"])
                box = layout.box((r - 1, c - 1, grid.max_row, right))
                regions["实物照片"] = bottom + 1, c, grid.max_row, right
        else:
            for role, (r, left, right) in signatures.items():
                regions[role] = r, left, r, right
            if len(signatures) == 2:
                # Include both signing boxes and the next printed boundary when visible.
                rows = [row for row, _, _ in signatures.values()]
                end = max(right for _, _, right in signatures.values())
                box = layout.box((min(rows) - 1, 0, max(rows), min(end + 1, grid.max_col)))
    with fitz.open(grid.carrier.doc.path) as original:
        page = original[number - 1]
        for dpi in scan.pair.dpis:
            matrix = render_matrix(page, dpi, scan.pair.rotation)
            pixels = page.get_pixmap(matrix=matrix)
            factor = dpi / scan.pair.dpis[0]
            if factor == 1 and table and regions:
                # A clear picture elsewhere in the same column suffices. A
                # negative answer cannot establish absence behind a cover.
                marked = table.ink[0]
                masks = graphic_covers(pixels, layout, marked)
                for role, (top, left, bottom, right) in regions.items():
                    anchors = {grid.anchor(r, c) for r in range(top, bottom + 1) for c in range(left, right + 1)}
                    if hidden := anchors & masks.keys():
                        obscured.add(role)
                        covers.update(masks[key] for key in hidden)
                        if not (anchors - hidden) & marked.keys():
                            blocked[role] = PictureArea(site, None, f"原页上的{role}区域有遮挡")
                if len(blocked) == (1 if photo else 2):
                    return blocked
            for hidden_box in covers:
                hidden_rect = fitz.IRect(*(round(v * factor) for v in hidden_box))
                hidden_rect += (pixels.x, pixels.y, pixels.x, pixels.y)
                pixels.set_rect(hidden_rect, (255, 255, 255))
            if box:
                # The footprint belongs to the upright raster, including rotated scans.
                rect = fitz.IRect(*(round(v * factor) for v in box))
                rect += (pixels.x, pixels.y, pixels.x, pixels.y)
                crop = fitz.Pixmap(pixels.colorspace, rect, False)
                crop.copy(pixels, rect)
                pixels = fitz.Pixmap(crop, crop.width * 2, crop.height * 2)
            image = pixels.tobytes("png")
            request = prompt + "只能确认完整可见的区域。无标签、被挡、模糊或位置不确定时给 null。"
            if photo:
                column = transcribe([image], request, _PhotoColumn, frames=(site,))
                observations.append({"实物照片": column.photograph})
            else:
                marks = transcribe([image], request, _SignatureMarks, frames=(site,))
                observations.append({"编制": marks.editor, "审核": marks.reviewer})
    first, second = observations
    areas = {}
    for role, seen in first.items():
        if role in blocked:
            areas[role] = blocked[role]
        elif seen and second[role]:
            areas[role] = PictureArea(site, site)
        elif seen is False and second[role] is False and role not in obscured:
            areas[role] = PictureArea(site, None)
        else:
            areas[role] = PictureArea(site, None, f"原页上的{role}区域未能一致读清")
    return areas


def tooling_photos(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, FormValue]:
    (role,) = roles
    areas: list[PictureArea | MissingSlot] = []
    for sheet in tooling_sheets(carrier):
        grid = Cells(carrier, sheet)
        if scanned := _scanned_marks(grid):
            areas.append(scanned[role])
            continue
        header = tooling_header(grid)
        if not header or role not in header.columns:
            areas.append(MissingSlot(_region_scope(grid, min(grid.max_row, TOOLING_HEADER_MAX_ROW), min(grid.max_col, TOOLING_HEADER_MAX_COL))))
            continue
        col, start = header.columns[role], header.cells[role][0] + 1
        label = header.source(role)
        try:
            anchors = picture_anchors(carrier, sheet)
            if carrier.source_format == "xls":
                hits = [box for box in anchors if box[2] >= start and box[1] <= col <= box[3]]
            else:
                hits = [box for box in anchors if box[0] >= start and box[1] == col]
            pages = pdf_picture_under_column(carrier.doc.path, role) if carrier.source_format == "pdf" else ()
            areas.append(_picture_area(carrier, sheet, label, hits, pages))
        except PicturesUnreadable as exc:
            areas.append(PictureArea(label, None, str(exc)))
    return {role: tuple(areas) or MissingSlot(carrier.select_sheets()[1])}


def tooling_signatures(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, FormValue]:
    sheets = tooling_sheets(carrier)
    if not sheets:
        return dict.fromkeys(roles, MissingSlot(carrier.select_sheets()[1]))
    sheet = sheets[0]
    grid = Cells(carrier, sheet)
    rows, cols = min(grid.max_row, 120), min(grid.max_col, 40)
    aliases = {"编制": ("编制Edit", "编制"), "审核": ("审核Check", "审核"), "批准": ("批准Approve", "批准")}
    labels = {role: cells[0] for role, names in aliases.items() if (cells := grid.labelled(names, rows=rows, cols=cols, lines=True))}
    signatures = {}
    for role in roles:
        if role in labels:
            row, col = labels[role]
            right = grid.bounds(row, col)[3]
            stop = min((c - 1 for r, c in labels.values() if r == row and c > right), default=right + 8)
            signatures[role] = (row, right + 1, min(stop, right + 8))
    scanned = _scanned_marks(grid, signatures=signatures)
    error = None
    pages: dict[str, tuple[int, ...]] = {}
    try:
        anchors = picture_anchors(carrier, sheet)
        if carrier.source_format == "pdf":
            pages["编制"], pages["审核"] = pdf_signature_pictures(carrier.doc.path)
    except PicturesUnreadable as exc:
        anchors = []
        error = str(exc)
    result: dict[str, FormValue] = {}
    for role in roles:
        if role not in labels:
            result[role] = SignatureBox(scanned[role], Unread(f"未能确认{role}的文字签名", scanned[role].label)) if role in scanned else MissingSlot(_region_scope(grid, rows, cols))
            continue
        row, col = labels[role]
        _, start, stop = signatures[role]
        hits = [box for box in anchors if box[0] <= row <= box[2] and start <= box[1] <= stop]
        area = scanned.get(role) or _picture_area(carrier, sheet, grid.source(row, col), hits, pages.get(role, ()), error)
        value = grid.inline_value(row, col, aliases[role])
        text = value or (_value_right_of(grid, (row, col), stop - start + 1, frozenset()) if start <= min(stop, grid.max_col) else None)
        result[role] = SignatureBox(area, text)
    return result


DPVR_SHEET_TERMS = ("试验报告", "检测报告", "dvp", "dpvr", "test report")

DPVR_HEADER_ANCHORS: tuple[tuple[str, ...], ...] = (
    ("序号",),
    ("试验报告编号", "检测报告编号", "报告编号", "文件编号", "编号"),
    ("试验类型", "试验阶段", "测试阶段", "项目阶段"),
    ("实际试验结果", "结果判定", "判定结果", "判定结论", "检测结论", "结论", "试验结果", "判定"),
)

DPVR_PASS_RESULTS = InSetExpect(allowed=("符合", "通过", "合格", "P", "pass"), case_insensitive=True)

DPVR_TEST_TYPE_FIELDS = ("试验类型", "试验阶段", "测试阶段", "项目阶段", "Test type")

DPVR_RESULT_FIELDS = ("结果判定", "判定结果", "判定结论", "检测结论", "结论", "Result judgment", "Conclusion")

DPVR_SAMPLE_FIELDS = ("样品数量", "样本数量", "测试样品数量", "试验样本描述", "Sample quantity")

DPVR_TEST_TYPES = InSetExpect(allowed=("DV", "PV", "DV测试", "DV阶段", "PV测试", "PV阶段"), case_insensitive=True)

DPVR_FOREIGN_LABELS = (
    "样品名称",
    "试验项目",
    "试验标准",
    "试验设备",
    "设备有效日期",
    "试验室温",
    "试验人员",
    "试验地点",
    "试验起止日期",
    "样品状态描述",
    "试验方法",
    "试验要求",
    "试验数据",
    "实际试验结果",
    "试验结果",
    "判定结果",
    "编制",
    "备注",
    "页码",
    "Sample name",
    "Test item",
    "Test standard",
    "Equipment",
    "Test operator",
    "Test site",
    "Start and end date",
    "Test method",
    "Test requirements",
    "Remark",
    "Result",
    "Judgment",
    "Compiler",
    "Page",
)

DPVR_PHASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("前", ("试验前", "beforethetest")),
    ("中", ("试验中", "inprocess")),
    (
        "后",
        (
            "试验后",
            "afterthetest",
        ),
    ),
)

DPVR_PHASE_NAMES = {"前": "试验前", "中": "试验中", "后": "试验后"}

DPVR_COLUMNS: dict[str, ColumnBindSpec] = {
    "序号": ColumnBindSpec(("序号", "序列号", "NO", "No."), exact=True),
    "试验报告编号": ColumnBindSpec(("试验报告编号", "检测报告编号", "报告编号", "文件编号", "编号", "Report No"), exact=True),
    "实际试验结果": ColumnBindSpec(("实际试验结果", "结果判定 Result judgment", "结果判定", "判定结果", "判定结论", "检测结论", "结论", "Conclusion", "试验结果", "判定"), exact=True),
    "试验类型": ColumnBindSpec(("试验类型", "试验阶段", "测试阶段", "项目阶段"), exact=True),
    "试验前图片": ColumnBindSpec(("试验前图片", "测试前照片", "试验前"), exact=True),
    "试验中图片": ColumnBindSpec(("试验中图片", "测试中照片", "试验中", "实验中"), exact=True),
    "试验后图片": ColumnBindSpec(("试验后图片", "测试后照片", "试验后"), exact=True),
    "试验样本描述": ColumnBindSpec(("试验样本描述", "样品数量", "样本数量", "样品数", "样本数"), exact=True),
    "数量": ColumnBindSpec(("数量",), exact=True),
}

DPVR_CELL_ROWS, DPVR_CELL_COLS = 180, 80


def label_key(value: object) -> str:
    return re.sub(r"[\s:：()（）/\\._,，;；-]+", "", str(value or "").strip().lower())


def matches_any_label(value: object, labels: Sequence[str]) -> bool:
    key = label_key(value)
    return bool(key) and any(label_key(label) in key for label in labels if label_key(label))


def is_layered_value(value: object, labels: Sequence[str]) -> bool:
    text = written(value)
    return bool(text) and not matches_any_label(text, tuple(dict.fromkeys((*labels, *DPVR_FOREIGN_LABELS))))


_REPORT_SERIAL_HEADERS = {label_key(name) for name in DPVR_COLUMNS["序号"].aliases}

_REPORT_FIELD_HEADERS: dict[tuple[str, ...], tuple[str, ...]] = {
    labels: tuple(sorted((label_key(name) for name in labels), key=len, reverse=True)) for labels in (DPVR_RESULT_FIELDS, DPVR_TEST_TYPE_FIELDS)
}


def field_label_only(value: object, headers: Sequence[str]) -> bool:
    key = label_key(value)
    if not key:
        return False
    for label in headers:
        key = key.replace(label, "")
    return not key


def phase_keys(value: object) -> set[str]:
    key = label_key(value)
    return {phase for phase, tokens in DPVR_PHASES if any(token in key for token in tokens)}


@dataclass(frozen=True)
class Dpvr:
    """What a test report offers the six clauses: its report sheets, the original PDF (when it is one) and its page texts."""

    carrier: CarrierWorkbook
    sheets: tuple[Worksheet, ...]
    pdf: Path | None

    def obscured_field(self, role: str) -> Unread | None:
        """Only needed when the full report search found no matching field."""
        if self.pdf is None:
            return None
        try:
            with fitz.open(self.pdf) as document:
                for page in document:
                    obscured: list[fitz.Rect] = []
                    printed_text(page, obscured=obscured)
                    if obscured:
                        site = PdfPage(page=page.number + 1, region=tuple(obscured[0]))
                        return Unread(f"报告原件有遮挡，无法确认是否缺少{role}。", EvidenceSource(file_version_id=self.carrier.file_version_id, kind="structure", locator=site))
        except Exception as exc:
            raise UnreadableOriginal("PDF 文字层读取失败，未能核实报告内容。", None) from exc
        return None


def dpvr_sheets(carrier: CarrierWorkbook) -> tuple[Worksheet, ...]:
    sheets = sheet_cells(carrier)
    named = [sheet for sheet in sheets if any(term in sheet.title.lower() for term in DPVR_SHEET_TERMS)]
    if named:
        return tuple(named)
    found = []
    for sheet in sheets:
        grid = Cells(carrier, sheet)
        for row in range(1, min(grid.max_row, 180) + 1):
            texts = [compact(grid.text(row, col)) for col in range(1, min(grid.max_col, 100) + 1)]
            if sum(1 for aliases in DPVR_HEADER_ANCHORS if any(compact(alias) in text for alias in aliases for text in texts if text)) >= 2:
                found.append(sheet)
                break
    return tuple(found)


def open_dpvr(carrier: CarrierWorkbook) -> Dpvr:
    return Dpvr(carrier, dpvr_sheets(carrier), carrier.doc.path if carrier.source_format == "pdf" else None)


def field_values_at(grid: Cells, row: int, col: int, labels: Sequence[str], *, first_only: bool) -> Iterator[Read[str] | Unread]:
    """Read the first field to the right and the contiguous values below this field label."""
    right = grid.bounds(row, col)[3] + 1
    for target in range(right, min(grid.max_col, right + 8) + 1):
        if grid.filled(row, target) or grid.unread_reason(row, target):
            fact = _read_fact(grid, row, target)
            if isinstance(fact, Unread) or is_layered_value(fact.raw, labels):
                yield fact
                if first_only:
                    return
            break
    blanks = 0
    for below in range(grid.bounds(row, col)[2] + 1, min(grid.max_row, row + 20) + 1):
        if not grid.filled(below, col) and not grid.unread_reason(below, col):
            blanks += 1
            if blanks >= 2:
                break
            continue
        blanks = 0
        fact = _read_fact(grid, below, col)
        if isinstance(fact, Read) and not is_layered_value(fact.raw, labels):
            break
        yield fact
        if first_only:
            return


def _report_header(value: object, aliases: Collection[str]) -> bool:
    return isinstance(value, str) and any(label_key(line) in aliases for line in value.splitlines())


def workbook_summary_fields(grid: Cells, table: Mapping[str, Any], headers: Sequence[str]) -> tuple[list[Read[str] | Unread], set[tuple[int, int]]]:
    """Read the named columns for every numbered row and locate standalone labels in the same sheet."""
    serials: dict[int, list[int]] = {}
    results: dict[int, list[int]] = {}
    labels: set[tuple[int, int]] = set()
    facts: list[Read[str] | Unread] = []
    for address, cell in table["cells"].items():
        value = cell["value"]
        if cell["state"] != "known" or not isinstance(value, str):
            continue
        if _report_header(value, _REPORT_SERIAL_HEADERS):
            row, col = coordinate_to_tuple(address)
            serials.setdefault(row, []).append(col)
        elif _report_header(value, headers) or field_label_only(value, headers):
            row, col = coordinate_to_tuple(address)
            results.setdefault(row, []).append(col)
            labels.add((row, col))
        elif field_label_only(re.split(r"[:：=]", value, maxsplit=1)[0], headers):
            labels.add(coordinate_to_tuple(address))

    sections = sorted(serials)
    for top, end in zip(sections, [*sections[1:], grid.max_row + 1]):
        if len(serials[top]) != 1 or top not in results:
            continue
        serial = serials[top][0]
        columns = sorted(results[top])
        labels.difference_update((top, col) for col in columns)
        for row in range(top + 1, end):
            if serial_is_data(grid.raw(row, serial)):
                facts.extend(_read_fact(grid, row, col) for col in columns)
    return facts, labels


def _cell_phase(grid: Cells, row: int, col: int, text: str, headers: Sequence[str]) -> Read[str] | Unread | None:
    """Read a phase on the label line or the immediately following line within this same original cell."""
    lines = text.splitlines()
    first = re.split(r"[:：=]", lines[0], maxsplit=1)
    label = first[0].strip()
    if not field_label_only(label, headers):
        return None
    selector: FieldLabel
    if len(first) == 2 and first[1].strip():
        selector = label
    elif len(lines) > 1 and not field_label_only(text, headers):
        selector = FollowingLine(after_label=label)
    else:
        return None
    cell = _read_fact(grid, row, col)
    if isinstance(cell, Unread):
        return cell
    value = inline_field_value(cell.raw, selector)
    if value is None:
        return Unread("同一原件格中的试验类型标签不能唯一确定字段值", cell.source)
    return Read(value, cell.source, inline_label=selector)


def workbook_field_facts(report: Dpvr, labels: Sequence[str], *, field_headers: Sequence[str] = (), column_headers: Collection[PdfCell] = (), phase: bool = False) -> list[Read[str] | Unread]:
    facts: list[Read[str] | Unread] = []
    numbered: list[Read[str] | Unread] = []
    tables = {table["id"]: table for table in report.carrier.doc.snapshot["tables"]} if field_headers and report.carrier.source_format in {"xlsx", "xls", "xlsm"} else {}
    for sheet in report.sheets:
        grid = Cells(report.carrier, sheet)
        sites: Iterable[tuple[int, int]]
        if sheet.title in tables:
            values, standalone = workbook_summary_fields(grid, tables[sheet.title], field_headers)
            numbered.extend(values)
            sites = sorted(standalone)
        else:
            sites = ((row, col) for row in range(1, min(grid.max_row, DPVR_CELL_ROWS) + 1) for col in range(1, min(grid.max_col, DPVR_CELL_COLS) + 1))
        for row, col in sites:
            if grid.anchor(row, col) != (row, col):
                continue
            text = grid.text(row, col)
            if not text or len(text.splitlines()) > 4 or len(text) > 160 or not matches_any_label(text, labels):
                continue
            if report.pdf is not None and field_headers and grid.unread_reason(row, col):
                continue
            if column_headers and grid.source(row, col).locator in column_headers:
                continue
            if phase and (same_cell := _cell_phase(grid, row, col, text, field_headers)) is not None:
                facts.append(same_cell)
                continue
            values = list(field_values_at(grid, row, col, labels, first_only=phase))
            if field_headers and not values and field_label_only(text, field_headers):
                # The adjacent blank is an original value only when its own cell can be read.
                right = grid.bounds(row, col)[3] + 1
                if grid.filled(row, right):
                    below = grid.bounds(row, col)[2] + 1
                    if not grid.filled(below, col):
                        values.append(_read_fact(grid, below, col))
                    else:
                        values.append(Unread(f"“{text}”右侧及下方均是其他字段，填写位置未核实。", grid.source(row, col)))
                else:
                    values.append(_read_fact(grid, row, right))
            facts.extend(values)
    return [*numbered, *dict.fromkeys(facts)]


def _pdf_column_cell(cells: Sequence[tuple[PdfCell, dict[str, Any]]], bounds: fitz.Rect, tolerance: float) -> tuple[PdfCell, dict[str, Any]] | None:
    matches = []
    for loc, cell in cells:
        left, _, right, _ = cell["source"]["bbox"]
        if abs(left - bounds.x0) <= tolerance and abs(right - bounds.x1) <= tolerance:
            matches.append((loc, cell))
    return matches[0] if len(matches) == 1 else None


def pdf_summary_fields(report: Dpvr, field_headers: Sequence[str]) -> tuple[list[Read[str] | Unread], dict[PdfCell, fitz.Rect]]:
    """Bind numbered summary rows to the original serial and conclusion columns, including continued pages."""
    facts: list[Read[str] | Unread] = []
    headers: dict[PdfCell, fitz.Rect] = {}
    if report.pdf is None:
        return facts, headers
    # Across pages the grid column index may change when an unrelated table ends.
    # Continue only the same physical columns with the next serial at the top of the next page.
    columns: tuple[fitz.Rect, ...] | None = None
    last_page = 0
    last_serial = ""
    for table in report.carrier.doc.snapshot.get("tables", ()):
        page = table["page"]
        if page != last_page + 1:
            columns = None
        tolerance = table["vector_boundary_tolerance"]
        rows: dict[int, list[tuple[PdfCell, dict[str, Any]]]] = {}
        for address, cell in table["cells"].items():
            row, col = coordinate_to_tuple(address)
            loc = PdfCell(page=page, row=row, column=col)
            rows.setdefault(row, []).append((loc, cell))
        for row, cells in sorted(rows.items()):
            serial_heads = [c for _, c in cells if c["state"] == "known" and _report_header(c["value"], _REPORT_SERIAL_HEADERS)]
            if serial_heads:
                result_heads = {
                    loc: fitz.Rect(c["source"]["bbox"]) for loc, c in cells if c["state"] == "known" and (_report_header(c["value"], field_headers) or field_label_only(c["value"], field_headers))
                }
                columns = None
                last_serial = ""
                if len(serial_heads) == 1 and result_heads:
                    headers.update(result_heads)
                    columns = (fitz.Rect(serial_heads[0]["source"]["bbox"]), *sorted(result_heads.values(), key=lambda box: box.x0))
                continue
            if columns is None:
                continue

            serial_cell = _pdf_column_cell(cells, columns[0], tolerance)
            serial = written(serial_cell[1]["value"]) if serial_cell and serial_cell[1]["state"] == "known" else ""
            if row == 1 and (not serial.isdecimal() or not last_serial.isdecimal() or int(serial) != int(last_serial) + 1):
                columns = None
                continue
            results = [_pdf_column_cell(cells, bounds, tolerance) for bounds in columns[1:]]
            if not serial_is_data(serial):
                # A ruled section title or an empty numbered field is still inside the same table.
                # A break in its column structure or another header ends the binding.
                section = any(
                    c["state"] == "known" and c["source"]["bbox"][0] <= min(col.x0 for col in columns) + tolerance and c["source"]["bbox"][2] >= max(col.x1 for col in columns) - tolerance
                    for _, c in cells
                )
                empty_results = all(result is not None and result[1]["state"] == "known" and not written(result[1]["value"]) for result in results)
                if row == table["rows"] or not (section or serial_cell and empty_results):
                    columns = None
                continue
            last_serial = serial
            for index, result in enumerate(results, 1):
                if result is None:
                    facts.append(Unread(f"第{page}页第{row}行已识别序号，第{index}个已声明字段的原件位置未能核实"))
                    continue
                loc, cell = result
                raw = written(cell["value"])
                source = EvidenceSource(file_version_id=report.carrier.file_version_id, kind="structure", locator=loc, excerpt=raw[:500] if cell["state"] == "known" else "")
                facts.append(Read(raw, source) if cell["state"] == "known" else Unread("编号行的字段值未读清", source))
        last_page = page
    return facts, headers


def report_field_facts(report: Dpvr, labels: tuple[str, ...], *, phase: bool = False) -> list[Read[str] | Unread]:
    field_headers = _REPORT_FIELD_HEADERS[labels]
    if report.pdf is None:
        return workbook_field_facts(report, labels, field_headers=field_headers, phase=phase)
    facts, headers = pdf_summary_fields(report, field_headers)
    facts = list(dict.fromkeys((*facts, *workbook_field_facts(report, labels, field_headers=field_headers, column_headers=headers, phase=phase))))
    native = pdf_field_values(report, labels, column_headers=headers, next_line=phase)
    if not native:
        return facts
    # A PDF table cell and a native text rectangle can describe the very same answer.
    cell_bounds = {loc: bounds for (_, bounds), (loc, _) in native_pdf_cells(report.carrier.doc.snapshot).items()} if facts else {}
    covered = []
    for fact in facts:
        if not isinstance(fact, Read) or not isinstance(loc := fact.source.locator, (PdfCell, PdfPage)):
            continue
        bounds = cell_bounds.get(loc) if isinstance(loc, PdfCell) else loc.region
        if bounds:
            covered.append((loc.page, fitz.Rect(bounds), fact.raw))
    for item in native:
        if isinstance(item, Unread):
            facts.append(item)
            continue
        loc = item.source.locator
        if isinstance(loc, PdfPage) and loc.region and any(page == loc.page and value == item.raw and box.contains(fitz.Rect(loc.region)) for page, box, value in covered):
            continue
        facts.append(item)
    return facts


def pdf_field_values(
    report: Dpvr, labels: Sequence[str], *, column_headers: Mapping[PdfCell, fitz.Rect] | None = None, next_line: bool = False, suffix: re.Pattern[str] | None = None
) -> list[Read[str] | Unread]:
    """Read original inline fields, their right-hand value, or the next line when the clause specifies it."""
    if report.pdf is None:
        return []
    values: list[Read[str] | Unread] = []
    names = tuple(sorted((label_key(label) for label in labels), key=len, reverse=True))
    try:
        with fitz.open(report.pdf) as document:
            for page in document:
                page.set_rotation(0)
                view = PrintedPage(page)
                if not matches_any_label(view.text(), labels):
                    continue
                obscured = view.obscured
                lines = [(fitz.Rect(line["bbox"]), "".join(char["c"] for span in line["spans"] for char in span["chars"]).strip()) for line in view.lines]
                inline_boxes = [box for loc, box in (column_headers or {}).items() if loc.page == page.number + 1]
                for index, (box, content) in enumerate(lines):
                    parts = re.split(r"[:：]", content, maxsplit=1)
                    if suffix and len(parts) == 1 and (match := suffix.fullmatch(content)):
                        parts = list(match.groups())
                    label = parts[0].strip()
                    if not field_label_only(label, names) or any(covered.contains(box) for covered in inline_boxes):
                        continue
                    locator = PdfPage(page=page.number + 1, region=tuple(box))
                    source = EvidenceSource(file_version_id=report.carrier.file_version_id, kind="structure", locator=locator, excerpt=content[:500])
                    if any(box.intersects(mask) for mask in obscured):
                        values.append(Unread("报告原件字段有遮挡。", source))
                        inline_boxes.append(box)
                    elif len(parts) == 2 and (value := parts[1].strip()):
                        values.append(Read(value, source, inline_label=label if re.search(r"[:：]", content) else None))
                        inline_boxes.append(box)
                    elif next_line:
                        # The full bilingual label is one operand; its English half is never a value.
                        inline_boxes.append(box)
                        right = [(area.x0, j) for j, (area, _) in enumerate(lines) if area.x0 >= box.x1 and min(area.y1, box.y1) > max(area.y0, box.y0)]
                        selector: FieldLabel | None = None
                        if right:
                            value_box, value = lines[min(right)[1]]
                        elif index + 1 < len(lines):
                            value_box, value = lines[index + 1]
                            if value_box.y0 <= box.y0 or value_box.x0 >= box.x1 or value_box.x1 <= box.x0:
                                value = ""
                            value_box = box | value_box
                            selector = FollowingLine(after_label=label)
                        else:
                            value_box, value = box, ""
                        if value and not re.search(r"[:：]", value) and is_layered_value(value, labels) and not any((box | value_box).intersects(mask) for mask in obscured):
                            excerpt = view.text(value_box).strip()
                            if (inline_field_value(excerpt, selector) if selector is not None else excerpt) == value:
                                place = PdfPage(page=page.number + 1, region=tuple(value_box))
                                value_source = EvidenceSource(file_version_id=report.carrier.file_version_id, kind="structure", locator=place, excerpt=excerpt[:500])
                                values.append(Read(value, value_source, label_source=source, inline_label=selector))
                                continue
                        values.append(Unread(f"{label}标签后的原件填写位置未读清。", source))
                if next_line:
                    # Only complete field labels count. A mention inside a remark is not another field.
                    continue
                words = view.words
                for label in labels:
                    for anchor in view.search(label):
                        if any(box.contains(anchor) for box in inline_boxes):
                            continue
                        groups: dict[tuple[int, int], list[Any]] = {}
                        for word in words:
                            if word[0] < anchor.x1 + 2 or min(word[3], anchor.y1) <= max(word[1], anchor.y0):
                                continue
                            groups.setdefault((word[5], word[6]), []).append(word)
                        candidates = sorted(groups.values(), key=lambda group: min(word[0] for word in group))
                        end = max(word[2] for word in candidates[0]) if candidates else page.rect.x1
                        slot = fitz.Rect(anchor.x1, anchor.y0, end, anchor.y1)
                        if any(slot.intersects(mask) for mask in obscured):
                            locator = PdfPage(page=page.number + 1, region=tuple(anchor | slot))
                            values.append(Unread("报告字段右侧的原件填写位置有遮挡。", EvidenceSource(file_version_id=report.carrier.file_version_id, kind="structure", locator=locator)))
                            continue
                        if candidates:
                            value = " ".join(word[4] for word in sorted(candidates[0], key=lambda word: word[0]))
                            if is_layered_value(value, labels):
                                words_at_value = candidates[0]
                                box = fitz.Rect(words_at_value[0][:4])
                                for word in words_at_value[1:]:
                                    box |= fitz.Rect(word[:4])
                                locator = PdfPage(page=page.number + 1, region=(box.x0, box.y0, box.x1, box.y1))
                                values.append(Read(value, EvidenceSource(file_version_id=report.carrier.file_version_id, kind="structure", locator=locator, excerpt=value[:500])))
    except Exception as exc:
        raise UnreadableOriginal("PDF 字段读取失败，未能核实全部原件位置。", None) from exc
    return list(dict.fromkeys(values))


def pdf_report_numbers(report: Dpvr) -> list[Read[str]]:
    """Bind the complete report label to its printed value before testing the PDF identifier format."""
    names = ("试验报告编号", "检测报告编号", "报告编号", "文件编号", "编号")
    # "编号No." is the same field written in both languages, not another field.
    labels = (*names, *(name + "No" for name in names), "Report No")
    number = r"(?=[A-Za-z0-9_-]*[0-9])[A-Za-z0-9][A-Za-z0-9_-]{3,}"
    suffix = re.compile(r"(.*?(?:编号(?:\s*No)?|Report\s*No)[)）.]*)\s*(" + number + ")", re.IGNORECASE)
    fields = pdf_field_values(report, labels, next_line=True, suffix=suffix)
    return [field for field in fields if isinstance(field, Read) and re.fullmatch(number, field.raw)]


@contextmanager
def phase_report(doc: Original, batch: GroupContextInput) -> Iterator[Original | CarrierWorkbook]:
    """PDF evidence comes from native pages. A converted spreadsheet cannot establish picture positions."""
    if doc.path.suffix.lower() == ".pdf":
        yield doc
    else:
        with open_carrier_workbook(doc, doc_type=PpapDocumentType.DPVR) as carrier:
            yield carrier
