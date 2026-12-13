"""Li Auto shard B (L02 DVP&R, L03 DV/PV report, L09 fixture approval, L10 tooling approval): pure readers and proof builders.

Every function here reads an original through ``CarrierWorkbook`` (workbook, converted PDF) or the PDF itself and returns a
``ClauseProof`` / ``PreparedProof``; every header and column alias is a plain constant of this module.
A blank, ``/`` or ``NA`` is a written value that the clause text interprets; an unreadable cell is a gap, never a defect.
"""

from __future__ import annotations

import re
import struct
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import fitz
from documents.original import Original
from documents.table.address import ref
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.report_headers import absent_header
from audit.checker_lib.tooling import confirmation_rows
from audit.clauses import Finish, PreparedProof, UnreadableOriginal, clause_rule_text
from audit.contracts import EvidenceSource, GroupContextInput
from audit.evidence import native_pdf_cells
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, ExcelRange, ExcelSheet, FileSpan, PdfCell, PdfPage
from audit.proofs import AttachmentConclusion, ClauseProof, ClosedSearch, FixtureList, InSetExpect, PointOutcome, ReadScope, SearchFacts, SearchHit, UnreadGap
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
from audit.tools.compare import FieldLabel, FollowingLine, compact, inline_field_value
from audit.tools.layout_extractors import ColumnBindSpec, DetailRow, FieldBindSpec, MissingTableHeader, header_failure
from audit.tools.scan_transcription import UNREADABLE

SLASH_NA = ("/", "NA", "none", "nan")


# ── Frozen clause text ────────────────────────────────────────────────────────────────────────────


def rule_text_of(doc: Original, batch: GroupContextInput, clause_id: str) -> str:
    return clause_rule_text(doc, batch, customer="理想", clause_id=clause_id)


def written(value: object) -> str:
    return "" if value is None else str(value).strip()


def is_blank(value: object, tokens: Sequence[str] = ()) -> bool:
    text = written(value)
    return not text or compact(text) in {compact(token) for token in tokens if token.strip()}


# ── Proof builder ─────────────────────────────────────────────────────────────────────────────────


@dataclass
class Builder:
    """Collects the outcomes of one clause over one opened carrier."""

    carrier: CarrierWorkbook
    rule_text: str
    outcomes: list[PointOutcome] = field(default_factory=list)
    witnesses: list[EvidenceSource] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)
    scopes: list[ReadScope] = field(default_factory=list)

    def pid(self, base: str) -> str:
        return unique_point_id(self.seen, base)

    def add_scope(self, scope: ReadScope | None) -> None:
        if scope is not None:
            self.scopes.append(scope)

    def witness(self, *sources: EvidenceSource | None) -> None:
        self.witnesses.extend(source for source in sources if source is not None)

    def gap(self, base: str, label: str, reason: str, sources: Iterable[EvidenceSource | None] = ()) -> None:
        self.outcomes.append(undetermined_unread(self.carrier, point_id=self.pid(base), scope_label=label, reason=reason, sources=tuple(s for s in sources if s is not None)))

    def scope_gaps(self, scope: ReadScope) -> None:
        """Rows and cells the reader could not observe stay open gaps on this clause."""
        for item in scope.unread:
            self.outcomes.append(undetermined_unread(self.carrier, point_id=self.pid(item.point_id), scope_label=item.scope_label, reason=item.reason, sources=item.sources))

    def header_failure(self, failure: UnreadGap | None, base: str, requirement: str, quotes: Sequence[str]) -> None:
        assert failure is not None
        if isinstance(failure, MissingTableHeader):
            self.violation(base, requirement, failure.reason, failure.sources, quotes=quotes, scope=ReadScope(total=1, checked=1, searched_sources=failure.sources))
        else:
            self.gap(base, requirement, failure.reason, failure.sources)

    def violation(self, base: str, requirement: str, observation: str, sources: Sequence[EvidenceSource] = (), *, quotes: Sequence[str] = (), scope: ReadScope | None = None) -> None:
        self.outcomes.append(
            violated_scope(
                self.carrier,
                point_id=self.pid(base),
                requirement=requirement,
                observation=observation,
                rule_text=self.rule_text,
                preferred_quotes=quotes,
                sources=sources,
                scope=self.carrier.translate_scope(scope) if scope is not None else None,
            )
        )

    def filled(self, base: str, label: str, fact: Any, *, tokens: Sequence[str] = (), quotes: Sequence[str] = (), scope: ReadScope | None = None) -> bool:
        """Whether a field holds a value; a blank one is a defect cited at the cell, a missing label a defect cited where it was searched."""
        if isinstance(fact, Unread):
            self.gap(base, f"“{label}”", fact.reason, (fact.source,))
            return False
        if isinstance(fact, MissingSlot):
            self.violation(base, f"须填写“{label}”", f"未找到“{label}”字段", fact.searched.searched_sources, quotes=quotes, scope=fact.searched)
            return False
        assert isinstance(fact, Read)
        if is_blank(fact.raw, tokens):
            self.outcomes.append(
                violated_non_empty(
                    self.carrier,
                    point_id=self.pid(base),
                    field=label,
                    source=fact.source,
                    blank_tokens=tokens,
                    rule_text=self.rule_text,
                    preferred_quotes=quotes,
                    scope=self.carrier.translate_scope(scope) if scope is not None else None,
                )
            )
            return False
        self.witness(fact.source)
        return True

    def finish(self, summary: str, *, scope: ReadScope | None = None) -> ClauseProof | PreparedProof:
        outcomes = list(self.outcomes)
        if not outcomes:
            witnesses = tuple(dict.fromkeys(self.witnesses))
            outcomes.append(met_outcome(self.carrier, *witnesses, summary=summary))
        joined = ReadScope.combine(*self.scopes, scope)
        return finish_carrier(self.carrier, outcomes, scope=joined)


def unconfirmed(carrier: CarrierWorkbook, rule_text: str, requirement: str, quotes: Sequence[str] = ()) -> ClauseProof:
    return issue_proof(carrier, rule_text=rule_text, requirement=requirement, preferred_quotes=quotes)


# ── Detail-table reading shared by DVP&R and the tooling report ───────────────────────────────────


def serial_is_data(value: object) -> bool:
    """A numbered row: ``1``, ``1.0``; a section title (``一、…``) or an empty serial is a whole-row merge and is not checked."""
    text = re.sub(r"\s+", "", written(value))
    return bool(text) and re.fullmatch(r"\d+(?:\.\d+)?", text) is not None


@dataclass(frozen=True)
class Table:
    """The rows of one detail table found on one sheet, or why there is none."""

    sheet: Worksheet | None
    rows: tuple[DetailRow, ...]
    headers: Mapping[str, EvidenceSource]
    scope: ReadScope
    failure: UnreadGap | None


def scan_table(
    carrier: CarrierWorkbook,
    sheet: Worksheet,
    columns: Mapping[str, ColumnBindSpec],
    required: Sequence[str],
    *,
    header_band: int | Sequence[int] = 2,
    inherit: Iterable[str] = (),
    anchor: Sequence[str] = (),
    row_filter: RowFilter | None = None,
    skip: Callable[[Mapping[str, Any]], bool] | None = None,
    stop_tokens: Sequence[str] = (),
    header_max_row: int = 40,
) -> Table:
    """Scan one sheet for its numbered rows; ``header_band`` lists the header heights to try, the first that binds every required column wins."""
    bands = (header_band,) if isinstance(header_band, int) else tuple(header_band)
    first: Table | None = None
    for band in bands:
        rows, headers, scope = carrier.scan_detail_rows(
            sheet,
            columns=columns,
            required_columns=tuple(required),
            header_max_row=header_max_row,
            header_band=band,
            inherit_merged=tuple(inherit),
            anchor_columns=tuple(anchor),
            row_filter=row_filter,
            skip_pattern=skip,
            stop_tokens=tuple(stop_tokens),
        )
        table = Table(sheet, rows, headers, scope, header_failure(scope))
        if table.failure is None:
            return table
        if first is None or isinstance(first.failure, MissingTableHeader) and not isinstance(table.failure, MissingTableHeader):
            first = table
    assert first is not None
    return first


# ══════════════════════════════════════════════════════════════════════════════════════════════════
# L02 — 零部件设计验证计划和报告 (DVP&R)
# ══════════════════════════════════════════════════════════════════════════════════════════════════

DVP_SHEET_TERMS = ("dvp&r", "试验项目", "子计划", "工作表", "table")
DVP_SHEET_ANCHORS = ("试验项目", "试验要求", "试验类型")

DVP_HEADER_FIELDS: dict[str, FieldBindSpec] = {
    "版本号": FieldBindSpec(("版本号",), directions=("below",), max_offset=1),
    "修订日期": FieldBindSpec(("修订日期",), directions=("below",), max_offset=1),
    "修订部门/姓名": FieldBindSpec(("修订部门/姓名", "修订部门姓名"), directions=("below",), max_offset=1),
    "零件/总成名称": FieldBindSpec(("零件/总成名称", "零件总成名称"), max_offset=24),
    "适用车型": FieldBindSpec(("适用车型",), max_offset=24),
    "零件/总成编号": FieldBindSpec(("零件/总成编号", "零件总成编号"), max_offset=24),
    "供应商名称": FieldBindSpec(("供应商名称",), max_offset=24),
}

DVP_COLUMNS: dict[str, ColumnBindSpec] = {
    "序号": ColumnBindSpec(("序号", "序列号", "NO", "No."), exact=True),
    "试验项目": ColumnBindSpec(("试验项目",), exact=True),
    "试验要求": ColumnBindSpec(("试验要求",), exact=True),
    "试验标准/方法": ColumnBindSpec(("试验标准/方法", "试验标准方法"), exact=True),
    "试验类型": ColumnBindSpec(("试验类型",), exact=True),
    "完成节点": ColumnBindSpec(("完成节点",), exact=True),
    "试验地点": ColumnBindSpec(("试验地点",), exact=True),
    "数量": ColumnBindSpec(("数量",), exact=True),
    "状态": ColumnBindSpec(("状态",), exact=True),
    "外观属性": ColumnBindSpec(("外观属性",), exact=True),
    "计划开始": ColumnBindSpec(("计划开始",), exact=True),
    "计划结束": ColumnBindSpec(("计划结束",), exact=True),
    "试验实际开始日期": ColumnBindSpec(("试验实际开始日期",), exact=True),
    "试验实际结束日期": ColumnBindSpec(("试验实际结束日期",), exact=True),
    "实际试验结果": ColumnBindSpec(("实际试验结果", "试验结果"), exact=True),
    "试验报告编号": ColumnBindSpec(("试验报告编号", "报告编号", "文件编号"), exact=True),
}

DVP_PLAN_COLUMNS = ("试验项目", "试验要求", "试验标准/方法", "试验类型", "完成节点", "试验地点", "数量", "状态", "外观属性", "计划开始", "计划结束")
DVP_PV = InSetExpect(allowed=("PV",), case_insensitive=True)
DVP_HARD_TOOLING = InSetExpect(allowed=("硬模件",))
DVP_RESULTS = InSetExpect(allowed=("合格", "视同", "偏差认可"))


_DVP_ROWS = RowFilter(("序号",), lambda serial: serial_is_data(serial.raw))


def dvp_sheets(carrier: CarrierWorkbook) -> tuple[tuple[Worksheet, ...], ReadScope]:
    return carrier.select_sheets(include=DVP_SHEET_TERMS, content_anchors=DVP_SHEET_ANCHORS, fallback_all=True, empty_basis="工作簿中没有DVP&R工作表")


def dvp_table(carrier: CarrierWorkbook, roles: Sequence[str]) -> tuple[Table | None, ReadScope]:
    """The numbered-row table of the first sheet that binds every required column, else the first failure."""
    sheets, sheet_scope = dvp_sheets(carrier)
    first: Table | None = None
    for sheet in sheets:
        columns = {role: DVP_COLUMNS[role] for role in roles}
        table = scan_table(carrier, sheet, columns, roles, header_band=(2, 1), inherit=roles, anchor=("序号",), row_filter=_DVP_ROWS, stop_tokens=("职责说明",))
        if table.failure is None:
            return table, sheet_scope
        if first is None or isinstance(first.failure, MissingTableHeader) and not isinstance(table.failure, MissingTableHeader):
            first = table
    return first, sheet_scope


def _no_table(builder: Builder, table: Table | None, sheet_scope: ReadScope, what: str, quotes: Sequence[str]) -> None:
    carrier = builder.carrier
    if table is None:
        builder.violation("dvp-sheet", f"须有{what}", "原件中没有DVP&R工作表", (carrier.file_scope(),), quotes=quotes, scope=sheet_scope)
        return
    builder.header_failure(table.failure, f"dvp-header:{table.sheet.title if table.sheet is not None else ''}", f"须有{what}", quotes)


def _no_rows(builder: Builder, table: Table, quotes: Sequence[str]) -> None:
    builder.violation(
        f"dvp-rows:{table.sheet.title if table.sheet is not None else ''}",
        "DVP&R表中须有“序号”为数字的试验项目行",
        "表中没有任何“序号”为数字的行",
        tuple(table.scope.searched_sources) or (builder.carrier.file_scope(),),
        quotes=quotes,
        scope=ReadScope(total=1, checked=1, searched_sources=table.scope.searched_sources),
    )


def dvp_headers(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    sheets, scope = dvp_sheets(carrier)
    if not sheets:
        return absent_header(carrier, roles, scope)
    return carrier.bind_fields(sheets[0], {role: DVP_HEADER_FIELDS[role] for role in roles}, max_rows=30)[0]


def _dvp_table_read(builder: Builder, roles: Sequence[str], quotes: Sequence[str]) -> Table | None:
    table, sheet_scope = dvp_table(builder.carrier, roles)
    if table is None or table.failure is not None:
        _no_table(builder, table, sheet_scope, "所需列", quotes)
        return None
    builder.add_scope(table.scope)
    builder.scope_gaps(table.scope)
    if not table.rows:
        _no_rows(builder, table, quotes)
        return None
    return table


def dvp_selected(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    builder = Builder(carrier, rule)
    table = _dvp_table_read(builder, columns, ("缺少任一列即不通过", "缺列即不通过", "没有任何序号为数字的行时不通过"))
    rows = tuple((f"r{row.row_index}", row) for row in table.rows) if table else ()
    return SelectedRows(rows, tuple(builder.outcomes))


# ── Reading cells one by one (labels, merged blocks, free-form areas) ─────────────────────────────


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


def pick_sheets(carrier: CarrierWorkbook, terms: Sequence[str], *, exclude: Sequence[str] = (), identity: Sequence[str] = (), rows: int = 30, cols: int = 20) -> list[Worksheet]:
    """Worksheets named for a document part (a guide sheet never counts); when no name fits, the ones whose header holds every identity text."""
    keys, banned = [compact(term) for term in terms], [compact(word) for word in exclude]
    eligible = [sheet for sheet in sheet_cells(carrier) if not any(word in compact(sheet.title) for word in banned)]
    named = [sheet for sheet in eligible if any(key in compact(sheet.title) for key in keys)]
    if named or not identity:
        return named
    wanted = [compact(item) for item in identity]
    found = []
    for sheet in eligible:
        grid = Cells(carrier, sheet)
        head = "".join(compact(grid.text(row, col)) for row in range(1, min(grid.max_row, rows) + 1) for col in range(1, min(grid.max_col, cols) + 1))
        if all(item in head for item in wanted):
            found.append(sheet)
    return found


# ══════════════════════════════════════════════════════════════════════════════════════════════════
# L09 — 检具验收报告 (检具清单 + 检具认可报告)
# ══════════════════════════════════════════════════════════════════════════════════════════════════

FIXTURE_LIST_TERMS = ("检具清单",)
FIXTURE_REPORT_TERMS = ("检具认可报告",)
FIXTURE_GUIDE = ("指南",)
FIXTURE_LIST_IDENTITY = ("序号", "零件号", "检具号", "检具名称")
FIXTURE_REPORT_IDENTITY = ("检具认可报告", "所附文件")

# (display name, label aliases) of the report fields whose value is the first written cell to the right of the label.
FIXTURE_REPORT_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("零件号", ("零件号",)),
    ("零件名", ("零件名",)),
    ("G.D&T图号", ("g.d&t图号",)),
    ("产品图纸更改级别", ("产品图纸更改级别",)),
    ("总成号", ("总成号",)),
    ("年型", ("年型",)),
    ("设计方", ("设计方",)),
    ("制造方", ("制造方",)),
    ("检具号", ("检具号",)),
    ("三坐标检测机构", ("三坐标检测机构",)),
)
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


def _fixture_sheet(builder: Builder, kind: str, found: Sequence[Worksheet], quotes: Sequence[str]) -> Worksheet | None:
    """The one worksheet of a document part; a missing or repeated part is itself the defect."""
    if len(found) == 1:
        return found[0]
    where = builder.carrier.file_scope()
    scope = ReadScope(total=1, checked=1, searched_sources=(where,))
    if not found:
        builder.violation(f"missing:{kind}", f"须有“{kind}”工作表", f"原件中没有“{kind}”工作表", (where,), quotes=quotes, scope=scope)
    else:
        names = "、".join(f"“{sheet.title}”" for sheet in found)
        builder.violation(f"repeated:{kind}", f"“{kind}”工作表只能有一张", f"原件中有{len(found)}张“{kind}”工作表：{names}", (where,), quotes=quotes, scope=scope)
    return None


def fixture_list_sheets(carrier: CarrierWorkbook) -> list[Worksheet]:
    return pick_sheets(carrier, FIXTURE_LIST_TERMS, exclude=FIXTURE_GUIDE, identity=FIXTURE_LIST_IDENTITY)


def fixture_report_sheets(carrier: CarrierWorkbook) -> list[Worksheet]:
    return pick_sheets(carrier, FIXTURE_REPORT_TERMS, exclude=FIXTURE_GUIDE, identity=FIXTURE_REPORT_IDENTITY)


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


def fixture_completeness(carrier: CarrierWorkbook, rule_text: str, obligation: FixtureList) -> ClauseProof | PreparedProof:
    quotes = ("缺任一份则该项判定为NG", "“/”视为已填写")
    builder = Builder(carrier, rule_text)
    listing = _fixture_sheet(builder, "检具清单", fixture_list_sheets(carrier), quotes)
    report = _fixture_sheet(builder, "检具认可报告", fixture_report_sheets(carrier), quotes)
    if listing is None or report is None:
        return builder.finish("")
    _check_report_fields(builder, Cells(carrier, report), quotes)
    _check_fixture_list(builder, listing, quotes, obligation)
    return builder.finish("检具认可报告与检具清单各项均已填写")


def _check_report_fields(builder: Builder, grid: Cells, quotes: Sequence[str]) -> None:
    known = _report_known()
    scope = _region_scope(grid, _REPORT_ROWS, _REPORT_COLS)
    for name, aliases in FIXTURE_REPORT_FIELDS:
        builder.filled(f"report:{name}", name, _report_fact(grid, aliases, known, rows=_REPORT_ROWS, cols=_REPORT_COLS, width=8), quotes=quotes, scope=scope)
    responsible = _report_fact(grid, FIXTURE_RESPONSIBLE, known, rows=_REPORT_ROWS, cols=_REPORT_COLS, width=8)
    if isinstance(responsible, MissingSlot):
        named, source = _responsible_ok(grid)
        if named:
            builder.witness(source)
        else:
            builder.violation(
                "report:检具认可负责人",
                "检具认可报告须写明检具认可负责人（没有该栏时取“技术中心检具负责人”说明中的姓名）",
                "报告上没有“检具认可负责人”栏，“技术中心检具负责人”说明中也没有写出负责人姓名",
                (grid.region(1, 1, _REPORT_ROWS, _REPORT_COLS),),
                quotes=quotes,
                scope=scope,
            )
    else:
        builder.filled("report:检具认可负责人", "检具认可负责人", responsible, quotes=quotes, scope=scope)
    builder.filled("report:日期", "日期", _report_fact(grid, FIXTURE_DATE, known, rows=_REPORT_ROWS, cols=_REPORT_COLS, width=8), quotes=quotes, scope=scope)

    items, present = attachment_rows(grid)
    if not present or not items:
        builder.violation("report:所附文件", "“所附文件”须列出文件项并写明状态", "“所附文件”一项都没有", (grid.region(1, 1, _REPORT_ROWS, _REPORT_COLS),), quotes=quotes, scope=scope)
    for index, item in enumerate(items, 1):
        builder.filled(f"report:所附文件{index}", f"所附文件“{item.name[:20]}”的状态", item.status, quotes=("状态单元格有文字即算不为空",) + tuple(quotes), scope=scope)
    fact, value = conclusion_text(grid, missing_tokens=FIXTURE_CONCLUSION_MISSING)
    if isinstance(fact, Read) and not value:
        builder.outcomes.append(
            violated_non_empty(
                builder.carrier,
                point_id=builder.pid("report:结论"),
                field="结论",
                source=fact.source,
                rule_text=builder.rule_text,
                preferred_quotes=("“结论”（“NA”“N/A”或只有“认可状态及后续是否有行动措施”提示文字视为空）",) + tuple(quotes),
                scope=builder.carrier.translate_scope(scope),
                observation=f"“结论”为“{fact.source.excerpt.strip() or '空白'}”，只有提示文字或NA，未填写有效结论",
            )
        )
    else:
        builder.filled("report:结论", "结论", fact, quotes=quotes, scope=scope)


def _fixture_list_rows(carrier: CarrierWorkbook, sheet: Worksheet) -> Table:
    roles = tuple(FIXTURE_LIST_COLUMNS)

    def merged_note(fields: Mapping[str, Any]) -> bool:
        """A note or sub-heading merged across the whole row reads as one text in every column; it is not a list row."""
        reads = [fact for fact in fields.values() if isinstance(fact, Read)]
        if len(reads) < len(fields) or not all(written(fact.raw) for fact in reads):
            return False
        return len(reads) > 2 and len({compact(fact.raw) for fact in reads}) == 1

    return scan_table(carrier, sheet, FIXTURE_LIST_COLUMNS, roles, header_band=1, inherit=("序号",), skip=merged_note, header_max_row=20)


def _check_fixture_list(builder: Builder, sheet: Worksheet, quotes: Sequence[str], obligation: FixtureList) -> None:
    table = _fixture_list_rows(builder.carrier, sheet)
    if table.failure is not None:
        builder.header_failure(table.failure, f"list-header:{sheet.title}", "“检具清单”须有序号、零件号、零件名称、检具号、检具名称、检具数量列", quotes)
        return
    builder.add_scope(table.scope)
    builder.scope_gaps(table.scope)
    scope = ReadScope(total=1, checked=1, searched_sources=table.scope.searched_sources)
    previous: int | None = None
    for row in table.rows:
        serial = row.fields["序号"]
        if not isinstance(serial, Unread) and (not isinstance(serial, Read) or not written(serial.raw)):
            continue
        if obligation.stop_after_empty and previous is not None and row.row_index - previous - 1 >= obligation.stop_after_empty:
            break
        previous = row.row_index
        for role in ("零件号", "零件名称", "检具号", "检具名称", "检具数量"):
            builder.filled(
                f"list:r{row.row_index}:{role}",
                f"{role}（检具清单第{row.row_index}行）",
                row.fields[role],
                quotes=("这些行的“零件号”、“零件名称”、“检具号”、“检具名称”、“检具数量”列内容均须不为空",) + tuple(quotes),
                scope=scope,
            )


def fixture_conclusion_link(carrier: CarrierWorkbook, rule_text: str, obligation: AttachmentConclusion) -> ClauseProof | PreparedProof:
    quotes = ("“结论”取“结论”字段右侧或下一行的内容", "则“结论”区域内容必须不能为空")
    builder = Builder(carrier, rule_text)
    report = _fixture_sheet(builder, "检具认可报告", fixture_report_sheets(carrier), quotes)
    if report is None:
        return builder.finish("")
    grid = Cells(carrier, report)
    scope = _region_scope(grid, _REPORT_ROWS, _REPORT_COLS)
    items, present = attachment_rows(grid)
    if not present or not items:
        builder.violation("report:所附文件", "“所附文件”区域须有文件项", "“所附文件”区域没有任何文件项", (grid.region(1, 1, _REPORT_ROWS, _REPORT_COLS),), quotes=quotes, scope=scope)
        return builder.finish("")
    negative: list[Attachment] = []
    for index, item in enumerate(items, 1):
        if isinstance(item.status, Unread):
            builder.gap(f"report:所附文件{index}", f"所附文件“{item.name[:20]}”的状态", item.status.reason, (item.status.source,))
        elif obligation.triggered(item.status.raw):
            negative.append(item)
        else:
            builder.witness(item.status.source)
    if negative:
        fact, value = conclusion_text(grid, missing_tokens=("",))
        names = "、".join(item.name[:20] for item in negative[:3])
        if isinstance(fact, Read) and value:
            builder.witness(fact.source, *(item.status.source for item in negative if isinstance(item.status, Read)))
        elif isinstance(fact, Read):
            builder.violation(
                "report:结论",
                "有附件勾选“不合格”或“未完成”时，“结论”须填写",
                f"所附文件“{names}”勾选了不合格或未完成，但“结论”为空白",
                (fact.source, *(item.status.source for item in negative[:3] if isinstance(item.status, Read))),
                quotes=quotes,
                scope=scope,
            )
        elif isinstance(fact, Unread):
            builder.gap("report:结论", "“结论”", fact.reason, (fact.source,))
        else:
            builder.violation(
                "report:结论",
                "有附件勾选“不合格”或“未完成”时，“结论”须填写",
                f"所附文件“{names}”勾选了不合格或未完成，但找不到“结论”字段",
                fact.searched.searched_sources,
                quotes=quotes,
                scope=fact.searched,
            )
    return builder.finish("没有附件勾选不合格或未完成，或其结论已填写")


# ── Visual fallback when a PDF has no table evidence ──────────────────────────────────────────────


# ══════════════════════════════════════════════════════════════════════════════════════════════════
# L10 — 模具验收报告
# ══════════════════════════════════════════════════════════════════════════════════════════════════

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
TOOLING_REQUIRED_FILLED = (
    "一级分总成零件名称",
    "分总成组件或分序模具名称",
    "模具制造供应商",
    "模具存放地点",
    "零件质量评估",
    "模具分供方及实物VS数据&标准验收",
    "模具量产性能评估",
    "模具维保评估",
)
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
    process: str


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


def tooling_data_rows(header: ToolingHeader) -> list[ToolRow]:
    """Rows from the header down while the process type is written; a merged type covers its rows, a template prompt row is not checked."""
    grid = header.grid
    process_col = header.columns["工艺类型"]
    rows: list[ToolRow] = []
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
        rows.append(ToolRow(row, process))
    return rows


def _tooling_header_defect(builder: Builder, sheet: Worksheet, grid: Cells, header: ToolingHeader | None, roles: Sequence[str], quotes: Sequence[str]) -> ToolingHeader | None:
    scope = _region_scope(grid, min(grid.max_row, TOOLING_HEADER_MAX_ROW), min(grid.max_col, TOOLING_HEADER_MAX_COL))
    if header is None:
        builder.violation(f"header:{sheet.title}", "模具验收报告须有含“工艺类型”等列的表头", f"工作表“{sheet.title}”未找到模具验收表头", scope.searched_sources, quotes=quotes, scope=scope)
        return None
    missing = [role for role in roles if role not in header.columns]
    if missing:
        names = "、".join(f"“{role}”" for role in missing)
        builder.violation(
            f"header:{sheet.title}",
            f"模具验收报告须包含{'、'.join(f'“{role}”' for role in roles)}列",
            f"工作表“{sheet.title}”表头缺少{names}列",
            (grid.source(header.row, 1),) + scope.searched_sources,
            quotes=quotes,
            scope=scope,
        )
        return None
    return header


def _row_scope(grid: Cells, header: ToolingHeader, rows: Sequence[ToolRow]) -> ReadScope:
    last = rows[-1].index if rows else header.row
    return ReadScope(total=1, checked=1, searched_sources=(grid.region(header.row, 1, last, min(grid.max_col, TOOLING_HEADER_MAX_COL)),))


def _no_process_rows(builder: Builder, sheet: Worksheet, grid: Cells, header: ToolingHeader, quotes: Sequence[str]) -> None:
    builder.violation(
        f"rows:{sheet.title}",
        "模具验收报告须有“工艺类型”有内容的数据行",
        f"工作表“{sheet.title}”没有任何“工艺类型”有内容的数据行",
        (header.source("工艺类型"),),
        quotes=quotes,
        scope=_row_scope(grid, header, ()),
    )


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


def tooling_items(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    builder = Builder(carrier, rule)
    entries: list[tuple[str, DetailRow]] = []
    sheets = tooling_sheets(carrier)
    if not sheets:
        where = carrier.file_scope()
        builder.violation("sheet:missing", "须有模具验收报告工作表", "原件中没有模具验收报告工作表", (where,), scope=ReadScope(total=1, checked=1, searched_sources=(where,)))
    for sheet in sheets:
        grid = Cells(carrier, sheet)
        header = _tooling_header_defect(builder, sheet, grid, tooling_header(grid), columns, ())
        if not header:
            continue
        rows = tooling_data_rows(header)
        if not rows:
            _no_process_rows(builder, sheet, grid, header, ())
        for item in rows:
            facts = {role: _read_fact(grid, item.index, header.columns[role]) for role in columns}
            entries.append((f"{sheet.title}!R{item.index}", DetailRow(item.index, facts, {})))
    return SelectedRows(tuple(entries), tuple(builder.outcomes))


def tooling_confirmations(carrier: CarrierWorkbook, rule: str, field: str) -> SelectedFields:
    builder = Builder(carrier, rule)
    sheets = tooling_sheets(carrier)
    entries: list[tuple[str, RawFact[Any]]] = []
    if not sheets:
        builder.violation("sheet:missing", "须有模具验收报告工作表", "原件中没有模具验收报告工作表", carrier.select_sheets()[1].searched_sources)
    for sheet in sheets:
        grid = Cells(carrier, sheet)
        header = _tooling_header_defect(builder, sheet, grid, tooling_header(grid), ("工艺类型", field), ())
        if header is None:
            continue
        selected = confirmation_rows(carrier, sheet, header.row + 1, header.columns["工艺类型"], header.columns[field])
        if not selected.entries and not selected.layout:
            _no_process_rows(builder, sheet, grid, header, ())
        entries.extend(selected.entries)
        builder.outcomes.extend(selected.layout)
    return SelectedFields(tuple(entries), tuple(builder.outcomes))


# ── Pictures placed on a tooling report ───────────────────────────────────────────────────────────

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
    blocks = page.get_text("dict").get("blocks", [])
    spans = [span for block in blocks if block.get("type") == 0 for line in block.get("lines", []) for span in line.get("spans", [])]
    images = [tuple(float(value) for value in block.get("bbox", (0, 0, 0, 0))) for block in blocks if block.get("type") == 1]
    return spans, images  # type: ignore[return-value]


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


def tooling_photos(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, FormValue]:
    (role,) = roles
    areas: list[PictureArea | MissingSlot] = []
    for sheet in tooling_sheets(carrier):
        grid = Cells(carrier, sheet)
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
            result[role] = MissingSlot(_region_scope(grid, rows, cols))
            continue
        row, col = labels[role]
        right = grid.bounds(row, col)[3]
        stop = min((c - 1 for r, c in labels.values() if r == row and c > right), default=right + 8)
        hits = [box for box in anchors if box[0] <= row <= box[2] and right < box[1] <= min(stop, right + 8)]
        area = _picture_area(carrier, sheet, grid.source(row, col), hits, pages.get(role, ()), error)
        value = grid.inline_value(row, col, aliases[role])
        text = value or (_value_right_of(grid, (row, col), min(stop - right, 8), frozenset()) if stop > right and right < grid.max_col else None)
        result[role] = SignatureBox(area, text)
    return result


# ══════════════════════════════════════════════════════════════════════════════════════════════════
# L03 — DV报告 / PV报告 / 试验报告
# ══════════════════════════════════════════════════════════════════════════════════════════════════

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


def dedupe(items: Iterable[Read[str]]) -> list[Read[str]]:
    return list(dict.fromkeys(item for item in items if item.raw.strip()))


@dataclass(frozen=True)
class Dpvr:
    """What a test report offers the six clauses: its report sheets, the original PDF (when it is one) and its page texts."""

    carrier: CarrierWorkbook
    sheets: tuple[Worksheet, ...]
    pdf: Path | None

    def pdf_text(self) -> str:
        if self.pdf is None:
            return ""
        try:
            with fitz.open(self.pdf) as document:
                return "\n".join(page.get_text("text") for page in document)
        except Exception as exc:
            raise UnreadableOriginal("PDF 文字层读取失败，未能核实报告内容。", None) from exc

    def pdf_source(self, text: str) -> EvidenceSource:
        """Where a text read from the PDF stands: the page that holds it, or the whole file when no page text holds it."""
        return self.carrier.translate_source(EvidenceSource(file_version_id=self.carrier.file_version_id, kind="structure", locator=FileSpan(), excerpt=text.strip()[:500]))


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


def pdf_field_values(report: Dpvr, labels: Sequence[str], *, column_headers: Mapping[PdfCell, fitz.Rect] | None = None, next_line: bool = False) -> list[Read[str] | Unread]:
    """Read original inline fields, their right-hand value, or the next line when the clause specifies it."""
    if report.pdf is None:
        return []
    values: list[Read[str] | Unread] = []
    names = tuple(sorted((label_key(label) for label in labels), key=len, reverse=True))
    try:
        with fitz.open(report.pdf) as document:
            for page in document:
                page.set_rotation(0)
                text = page.get_text(sort=True)
                if not matches_any_label(text, labels):
                    continue
                inline_boxes = [box for loc, box in (column_headers or {}).items() if loc.page == page.number + 1]
                lines = [
                    (fitz.Rect(line["bbox"]), "".join(span["text"] for span in line["spans"]).strip())
                    for block in page.get_text("dict", flags=fitz.TEXTFLAGS_TEXT)["blocks"]
                    for line in block.get("lines", ())
                ]
                for index, (box, content) in enumerate(lines):
                    parts = re.split(r"[:：]", content, maxsplit=1)
                    label = parts[0].strip()
                    if not field_label_only(label, names) or any(covered.contains(box) for covered in inline_boxes):
                        continue
                    locator = PdfPage(page=page.number + 1, region=tuple(box))
                    source = EvidenceSource(file_version_id=report.carrier.file_version_id, kind="structure", locator=locator, excerpt=content[:500])
                    if len(parts) == 2 and (value := parts[1].strip()):
                        values.append(Read(value, source, inline_label=label))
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
                        if value and not re.search(r"[:：]", value) and is_layered_value(value, labels):
                            excerpt = str(page.get_text(clip=value_box)).strip()
                            if (inline_field_value(excerpt, selector) if selector is not None else excerpt) == value:
                                place = PdfPage(page=page.number + 1, region=tuple(value_box))
                                value_source = EvidenceSource(file_version_id=report.carrier.file_version_id, kind="structure", locator=place, excerpt=excerpt[:500])
                                values.append(Read(value, value_source, label_source=source, inline_label=selector))
                                continue
                        values.append(Unread("试验类型标签后的原件填写位置未读清。", source))
                if next_line:
                    # Every complete phase label was read above. A mention inside a remark is not another field.
                    continue
                words = page.get_text("words")
                for label in labels:
                    for anchor in page.search_for(label):
                        if any(box.contains(anchor) for box in inline_boxes):
                            continue
                        groups: dict[tuple[int, int], list[Any]] = {}
                        for word in words:
                            if word[0] < anchor.x1 + 2 or min(word[3], anchor.y1) <= max(word[1], anchor.y0):
                                continue
                            groups.setdefault((word[5], word[6]), []).append(word)
                        candidates = sorted(groups.values(), key=lambda group: min(word[0] for word in group))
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
    """Report numbers written after the field name in the original PDF: at least four letters, digits, ``-`` or ``_`` with a digit."""
    text = report.pdf_text()
    if not text:
        return []
    found = re.findall(
        r"(?:试验报告编号|检测报告编号|报告编号|文件编号|(?<![一-鿿])编号)\s*(?:[(（]?\s*Report\s*No\s*[)）]?\s*\.?|No\.?)?\s*[:：]?\s*([A-Za-z0-9][A-Za-z0-9_-]{3,})",
        text,
        flags=re.IGNORECASE,
    )
    return dedupe(Read(value, report.pdf_source(value)) for value in found if re.search(r"\d", value))


def dpvr_rows(report: Dpvr, roles: Sequence[str]) -> list[tuple[Worksheet, DetailRow]]:
    """The numbered rows of every report sheet that has the required columns; a sheet without the table contributes none."""
    rows: list[tuple[Worksheet, DetailRow]] = []
    for sheet in report.sheets:
        table = scan_table(
            report.carrier,
            sheet,
            {role: DPVR_COLUMNS[role] for role in roles},
            ("序号",),
            header_band=(1, 2),
            inherit=roles,
            anchor=("序号",),
            row_filter=_DVP_ROWS,
            stop_tokens=("职责说明", "备注", "本页结束"),
            header_max_row=180,
        )
        if table.failure is not None:
            continue
        rows.extend((sheet, row) for row in table.rows)
    return rows


def report_values(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    report = open_dpvr(carrier)
    entries: list[tuple[str, RawFact[Any]]] = []
    if role == "报告编号":
        entries.extend((f"number:{i}", f) for i, f in enumerate(pdf_report_numbers(report), 1))
    elif role == "判定或结论":
        entries.extend((f"result:{i}", f) for i, f in enumerate(report_field_facts(report, DPVR_RESULT_FIELDS), 1))
    elif role == "试验类型":
        entries.extend((f"type:{i}", f) for i, f in enumerate(report_field_facts(report, DPVR_TEST_TYPE_FIELDS, phase=True), 1))
    if not entries and role != "试验类型":
        columns = {"报告编号": ("试验报告编号",), "判定或结论": ("实际试验结果",), "样品数量": ("试验样本描述", "数量")}[role]
        rows = dpvr_rows(report, ("序号", *columns))
        for sheet, row in rows:
            for column in columns:
                fact = row.fields[column]
                if not isinstance(fact, MissingSlot):
                    entries.append((f"{sheet.title}!R{row.row_index}:{role}", fact))
                    break
            else:
                entries.append((f"{sheet.title}!R{row.row_index}:{role}", row.fields[columns[0]]))
    if role == "样品数量":
        numbered = {f.source.location_key for _, f in entries if not isinstance(f, MissingSlot) and f.source}
        values = workbook_field_facts(report, DPVR_SAMPLE_FIELDS) or pdf_field_values(report, DPVR_SAMPLE_FIELDS)
        entries.extend((f"sample:{i}", f) for i, f in enumerate(values, 1) if not f.source or f.source.location_key not in numbered)
    if not entries:
        searched = ReadScope(total=1, checked=1, searched_sources=(carrier.file_scope(),))
        entries.append((role, MissingSlot(searched)))
    return SelectedFields(tuple(entries))


@contextmanager
def phase_report(doc: Original, batch: GroupContextInput) -> Iterator[tuple[Original | CarrierWorkbook, Finish]]:
    """PDF evidence comes from native pages. A converted spreadsheet cannot establish picture positions."""
    if doc.path.suffix.lower() == ".pdf":
        yield doc, lambda proof: proof
    else:
        with open_carrier_workbook(doc, doc_type=PpapDocumentType.DPVR) as carrier:
            yield carrier, lambda proof: PreparedProof(proof, carrier.prepared_evidence(proof))


def dpvr_phase_pictures(report: Original | CarrierWorkbook) -> SearchFacts:
    from documents.files.text_rows import page_scanned

    regions: list[EvidenceSource] = []
    unread: list[EvidenceSource] = []
    hits: dict[str, SearchHit] = {}
    if isinstance(report, Original):
        with fitz.open(report.path) as pdf:
            for number, page in enumerate(pdf, 1):
                source = EvidenceSource(file_version_id=report.file_version_id, kind="structure", locator=PdfPage(page=number))
                regions.append(source)
                if not page.get_image_info():
                    continue
                if page_scanned(page):
                    unread.append(source)
                    continue
                for phase in phase_keys(page.get_text("text")):
                    hits.setdefault(phase, SearchHit((source,), f"{DPVR_PHASE_NAMES[phase]}文字和图片在同一页"))
    else:
        for sheet in sheet_cells(report):
            area = EvidenceSource(file_version_id=report.file_version_id, kind="structure", locator=ExcelSheet(sheet=sheet.title))
            regions.append(area)
            try:
                anchors = picture_anchors(report, sheet)
            except PicturesUnreadable:
                unread.append(area)
                continue
            if not anchors:
                continue
            for phase, location in _phase_anchors(report, sheet, anchors, unread, area):
                source = EvidenceSource(file_version_id=report.file_version_id, kind="visual", locator=location)
                hits.setdefault(phase, SearchHit((source,), f"{DPVR_PHASE_NAMES[phase]}图片位置已核实"))

    missing = {key: f"未找到{name}阶段文字及对应图片" for key, name in DPVR_PHASE_NAMES.items() if key not in hits}
    if not missing:
        return SearchFacts(hits)
    if unread or not regions:
        gap = UnreadGap(point_id="phase:unread", scope_label="试验阶段图片", reason="无法核实全部阶段文字及图片位置，需人工核对", sources=tuple(unread))
        return SearchFacts({**hits, **dict.fromkeys(missing, (gap,))})
    return SearchFacts({**hits, **{key: ClosedSearch(tuple(regions), reason, "按原页、工作表或试验项目行核对阶段图片") for key, reason in missing.items()}})


def _phase_anchors(carrier: CarrierWorkbook, sheet: Worksheet, anchors: Sequence[Anchor], unread: list[EvidenceSource], area: EvidenceSource) -> Iterator[tuple[str, ExcelCell]]:
    columns = {role: DPVR_COLUMNS[role] for role in ("序号", "试验前图片", "试验中图片", "试验后图片")}
    table = scan_table(
        carrier,
        sheet,
        columns,
        ("序号",),
        header_band=(1, 2),
        inherit=("序号",),
        anchor=("序号",),
        row_filter=_DVP_ROWS,
        stop_tokens=("职责说明", "备注", "本页结束"),
        header_max_row=sheet.max_row,
    )
    if table.failure is None and any(role in table.headers for role in columns if role != "序号"):
        rows = {row.row_index for row in table.rows if isinstance(row.fields["序号"], Read)}
        if len(rows) < len(table.rows):
            unread.append(area)
        for phase, name in DPVR_PHASE_NAMES.items():
            header = table.headers.get(name + "图片")
            if header is None or not isinstance(header.locator, ExcelCell):
                continue
            column = coordinate_to_tuple(header.locator.cell)[1]
            for row, col, _, _ in anchors:
                if col == column and row in rows:
                    yield phase, ExcelCell(sheet=sheet.title, cell=ref(row, col))
                    break
        return
    top, left, _, _ = anchors[0]
    location = ExcelCell(sheet=sheet.title, cell=ref(top, left))
    for cells in sheet.iter_rows():
        for cell in cells:
            if cell.data_type == "e":
                if area not in unread:
                    unread.append(area)
            elif isinstance(cell.value, str):
                for phase in phase_keys(cell.value):
                    yield phase, location
