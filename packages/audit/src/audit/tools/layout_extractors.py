"""Cross-customer declarative layout extractors: where is it, and what is physically written there.

Every extractor is a pure function of a worksheet (or of already-read cell texts) and a declaration. It returns what it
read as ``Read`` / ``MissingSlot`` / ``Unread`` together with the ``ReadScope`` that says how much of the declared search
was actually covered. No extractor values what it reads: ``""``, ``"/"``, ``"NA"``, ``0`` and ``False`` are all written
values and come back as ``Read``. ``Unread`` is reserved for a genuine failure to observe (an Excel error cell, a formula
without a cached result, a machine transcription the reader could not make out, a conflicting or truncated search), and
``MissingSlot`` only for a label, column or option that a completely searched region does not contain.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

from documents.table.address import ref
from openpyxl import Workbook
from openpyxl.worksheet.cell_range import CellRange
from openpyxl.worksheet.worksheet import Worksheet

from audit.contracts import EvidenceSource
from audit.models import ExcelCell, ExcelRange, ExcelSheet
from audit.proofs import NonEmptyExpect
from audit.tools.audit_ir import MissingSlot, RawFact, Read, ReadScope, RowFilter, Unread, UnreadGap, serial_is_data
from audit.tools.compare import compact
from audit.tools.row_fields import split_unit_header
from audit.tools.scan_transcription import TRANSCRIBED, UNREADABLE
from audit.tools.visual import VisualReading

# ── Reading one sheet ─────────────────────────────────────────────────────────────────────────────


def _blank(value: object) -> bool:
    """Nothing is written. ``0``, ``False``, ``"/"`` and ``"NA"`` are written."""
    return value is None or (isinstance(value, str) and not value.strip())


def _text(value: object) -> str:
    return "" if value is None else str(value)


def _gap(point_id: str, scope_label: str, reason: str, sources: Iterable[EvidenceSource | None] = ()) -> UnreadGap:
    return UnreadGap(point_id=point_id, merge_scope="clause", scope_label=scope_label, reason=reason, sources=tuple(dict.fromkeys(s for s in sources if s is not None)))


class WorksheetFacts:
    """One worksheet, its merged ranges indexed once, and the only place a cell becomes a fact."""

    def __init__(self, sheet: Worksheet, file_version_id: str, uncomputed: Callable[[Worksheet, int, int], bool] | None) -> None:
        self.sheet = sheet
        self.file_version_id = file_version_id
        self.uncomputed = uncomputed
        self.max_row: int = sheet.max_row or 1
        self.max_col: int = sheet.max_column or 1
        self.merges: dict[tuple[int, int], CellRange] = {}
        for merged in sheet.merged_cells.ranges:
            if merged.min_row == merged.max_row and merged.min_col == merged.max_col:
                continue
            for row in range(merged.min_row, merged.max_row + 1):
                for col in range(merged.min_col, merged.max_col + 1):
                    self.merges[(row, col)] = merged

    def anchor(self, row: int, col: int) -> tuple[int, int]:
        merged = self.merges.get((row, col))
        return (merged.min_row, merged.min_col) if merged is not None else (row, col)

    def bounds(self, row: int, col: int) -> tuple[int, int, int, int]:
        merged = self.merges.get((row, col))
        return (merged.min_row, merged.min_col, merged.max_row, merged.max_col) if merged is not None else (row, col, row, col)

    def peek(self, row: int, col: int) -> tuple[Any, str | None, int, int]:
        """Value and data type of the cell that physically holds this position's content (a merged range's top-left)."""
        anchor_row, anchor_col = self.anchor(row, col)
        if anchor_row > self.max_row or anchor_col > self.max_col:
            return None, None, anchor_row, anchor_col
        cell = self.sheet.cell(anchor_row, anchor_col)
        return cell.value, getattr(cell, "data_type", None), anchor_row, anchor_col

    def physical(self, row: int, col: int) -> Any:
        """What this very cell holds. A covered cell of a merged range holds nothing."""
        if row > self.max_row or col > self.max_col:
            return None
        return self.sheet.cell(row, col).value

    def text(self, row: int, col: int) -> str:
        return _text(self.peek(row, col)[0])

    def uncalculated(self, value: object, anchor_row: int, anchor_col: int) -> bool:
        return value is None and self.uncomputed is not None and bool(self.uncomputed(self.sheet, anchor_row, anchor_col))

    def is_filled(self, row: int, col: int) -> bool:
        value, _, anchor_row, anchor_col = self.peek(row, col)
        return not _blank(value) or self.uncalculated(value, anchor_row, anchor_col)

    def source(self, row: int, col: int, excerpt: str = "") -> EvidenceSource:
        return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=ExcelCell(sheet=self.sheet.title, cell=ref(row, col)), excerpt=excerpt[:500])

    def region(self, first_row: int, first_col: int, last_row: int, last_col: int) -> EvidenceSource:
        locator = ExcelRange(sheet=self.sheet.title, start=ref(max(1, first_row), max(1, first_col)), end=ref(max(1, last_row), max(1, last_col)))
        return EvidenceSource(file_version_id=self.file_version_id, kind="structure", locator=locator)

    def read(self, row: int, col: int, *, label_source: EvidenceSource | None = None) -> Read[Any] | Unread:
        """The written content at a position, resolved through its merged range, or why it cannot be observed."""
        value, data_type, anchor_row, anchor_col = self.peek(row, col)
        excerpt = _text(value)
        source = self.source(anchor_row, anchor_col, excerpt)
        where = ref(anchor_row, anchor_col)
        if data_type == "e":
            return Unread(f"单元格{where}是Excel错误值“{excerpt}”", source)
        if self.uncalculated(value, anchor_row, anchor_col):
            return Unread("单元格是尚无计算结果的公式", source)
        if isinstance(value, str) and UNREADABLE in value:
            return Unread(f"单元格{where}机器转写看不清", self.source(anchor_row, anchor_col, f"{TRANSCRIBED}{value}"))
        return Read("" if value is None else value, source, label_source)


def distinct_table_heading(grid: WorksheetFacts, row: int, last_col: int) -> bool:
    """Identify a standalone history or sign-off heading after a detail-table footer."""
    written = (text for col in range(1, last_col + 1) if (text := compact(grid.physical(row, col))))
    return next(written, "") in {
        "变更履历",
        "变更履历表",
        "更新履历",
        "更改记录",
        "修订历史",
        "修订记录",
        "修订履历",
        "revisionhistory",
        "changehistory",
        "签署栏",
        "签字栏",
        "sign-off",
        "signoff",
    } and not next(written, "")


# ── 1. select_sheets ──────────────────────────────────────────────────────────────────────────────


def select_sheets(
    workbook: Workbook,
    *,
    file_version_id: str,
    include: Sequence[str] = (),
    exact_title: bool = False,
    exclude: Sequence[str] = (),
    content_anchors: Sequence[str] = (),
    fallback_all: bool = False,
    max_anchor_rows: int = 30,
    max_anchor_cols: int = 20,
    empty_basis: str | None = None,
) -> tuple[tuple[Worksheet, ...], ReadScope]:
    """Select worksheets by declared title terms, then by content anchors, then (if declared) all of them.

    Each step runs only when the one before selected nothing. A tab named ``Sheet1`` is therefore still found by what it
    says in its top-left corner. Titles and corner texts are only compared, never judged.
    """
    excluded = [key for term in exclude if (key := compact(term))]
    eligible = [sheet for sheet in workbook.worksheets if not any(key in compact(sheet.title) for key in excluded)]
    included = [key for term in include if (key := compact(term))]
    anchors = [key for term in content_anchors if (key := compact(term))]

    selected = [sheet for sheet in eligible if any((key == compact(sheet.title) if exact_title else key in compact(sheet.title)) for key in included)] if included else []
    scan_content = not selected and bool(anchors)
    if scan_content:
        for sheet in eligible:
            rows = sheet.iter_rows(min_row=1, max_row=min(sheet.max_row or 1, max_anchor_rows), min_col=1, max_col=min(sheet.max_column or 1, max_anchor_cols), values_only=True)
            if any(any(key in compact(value) for key in anchors) for row in rows for value in row if not _blank(value)):
                selected.append(sheet)
    if not selected and fallback_all:
        selected = list(eligible)

    searched = tuple(
        EvidenceSource(
            file_version_id=file_version_id,
            kind="structure",
            locator=ExcelRange(sheet=sheet.title, start="A1", end=ref(max(1, min(sheet.max_row or 1, max_anchor_rows)), max(1, min(sheet.max_column or 1, max_anchor_cols))))
            if scan_content
            else ExcelSheet(sheet=sheet.title),
        )
        for sheet in eligible
    )
    if not eligible:
        # The names of excluded sheets witness that there was no eligible sheet.
        searched = tuple(EvidenceSource(file_version_id=file_version_id, kind="structure", locator=ExcelSheet(sheet=sheet.title)) for sheet in workbook.worksheets)
    scope = ReadScope(total=len(eligible), checked=len(eligible), unread=(), empty_basis=None if selected else empty_basis, searched_sources=searched)
    return tuple(selected), scope


# ── 2. bind_fields ────────────────────────────────────────────────────────────────────────────────

_LABEL_SPLIT = re.compile(r"[:：]")


@dataclass(frozen=True, slots=True)
class FieldBindSpec:
    aliases: tuple[str, ...]
    directions: tuple[Literal["inline", "right", "below"], ...] = ("inline", "right")
    max_offset: int = 4
    stop_labels: tuple[str, ...] = ()
    any_written: NonEmptyExpect | None = None
    stop_rows: tuple[str, ...] = ()


def _prefix(line: str) -> tuple[str, str] | None:
    """The label before the first colon of a line, and what follows it."""
    found = _LABEL_SPLIT.search(line)
    return None if found is None else (line[: found.start()], line[found.end() :])


def _is_label(text: str, known: frozenset[str]) -> bool:
    if compact(text) in known:
        return True
    return any((split := _prefix(line)) is not None and compact(split[0]) in known for line in text.splitlines())


def _bind_value(grid: WorksheetFacts, spec: FieldBindSpec, known: frozenset[str], label: tuple[int, int, int, int], label_source: EvidenceSource) -> RawFact[Any]:
    """The value cell a label points at, never another field's label.

    Scanning goes across blank cells only and stops before any known label; when nothing is written before then, the
    value is the written-blank cell right next to the label. A label with no cell of its own beside it (the next cell is
    already another label) has no value slot. Both labels delimit that absence.
    """
    first_row, first_col, last_row, last_col = label
    boundaries = [label_source]
    stop_rows = {compact(label) for label in spec.stop_rows}
    blank_neighbour: Read[Any] | Unread | None = None
    for direction in spec.directions:
        if direction == "inline":
            continue
        for offset in range(1, spec.max_offset + 1):
            row, col = (first_row, last_col + offset) if direction == "right" else (last_row + offset, first_col)
            if offset > 1 and (row > grid.max_row or col > grid.max_col):
                break
            if direction == "below" and stop_rows:
                stop = next((c for c in range(1, grid.max_col + 1) if compact(grid.text(row, c)) in stop_rows), None)
                if stop is not None:
                    boundaries.append(grid.source(row, stop, grid.text(row, stop)))
                    break
            if grid.is_filled(row, col):
                if _is_label(grid.text(row, col), known):
                    boundaries.append(grid.source(row, col, grid.text(row, col)))
                    break
                fact = grid.read(row, col, label_source=label_source)
                if spec.any_written is None or isinstance(fact, Read) and not spec.any_written.is_violated_by(_text(fact.raw)):
                    return fact
                if isinstance(fact, Unread) or blank_neighbour is None:
                    blank_neighbour = fact
                continue
            if offset == 1 and blank_neighbour is None:
                blank_neighbour = grid.read(row, col, label_source=label_source)
    if blank_neighbour is not None:
        return blank_neighbour
    return MissingSlot(ReadScope(total=len(boundaries), checked=len(boundaries), searched_sources=tuple(boundaries)))


def _single(found: Sequence[RawFact[Any]], file_scope: str) -> tuple[RawFact[Any], tuple[EvidenceSource, ...]]:
    """Collapse every place a role was bound into one fact; disagreement is not resolved by picking one."""
    unread = next((fact for fact in found if isinstance(fact, Unread)), None)
    if unread is not None:
        return unread, ()
    reads: list[Read[Any]] = [fact for fact in found if isinstance(fact, Read)]
    values = {compact(fact.raw) for fact in reads if not _blank(fact.raw)}
    if len(values) > 1:
        sources = tuple(fact.source for fact in reads)
        return Unread(file_scope, sources[0]), sources
    return next((fact for fact in reads if not _blank(fact.raw)), reads[0] if reads else found[0]), ()


def bind_fields(
    sheet: Worksheet,
    specs: Mapping[str, FieldBindSpec],
    *,
    file_version_id: str,
    max_rows: int = 60,
    max_cols: int = 30,
    search_area: Literal["sheet", "header"] = "sheet",
    uncomputed: Callable[[Worksheet, int, int], bool] | None = None,
) -> tuple[dict[str, RawFact[Any]], ReadScope]:
    """Bind each declared field role to the value written beside its label in the sheet's head area.

    A label matches as a whole cell (a trailing colon is ignored) or as the text before the first colon of one of the
    cell's lines, always against a complete alias, so ``公司`` never binds ``公司代码：C01``. A role found at several
    places with different written values is ``Unread``, with both locations in the search receipt.
    """
    grid = WorksheetFacts(sheet, file_version_id, uncomputed)
    rows, cols = min(grid.max_row, max_rows), min(grid.max_col, max_cols)
    wanted = {role: frozenset(key for alias in spec.aliases if (key := compact(alias))) for role, spec in specs.items()}
    known = frozenset(key for keys in wanted.values() for key in keys) | frozenset(key for spec in specs.values() for label in spec.stop_labels if (key := compact(label)))
    searched = grid.region(1, 1, rows, cols)

    uncertain: Unread | None = None
    found: dict[str, list[RawFact[Any]]] = {role: [] for role in specs}
    for row in range(1, rows + 1):
        for col in range(1, cols + 1):
            bounds = grid.bounds(row, col)
            if (row, col) != bounds[:2]:
                continue
            candidate = grid.read(row, col)
            if isinstance(candidate, Unread):
                uncertain = uncertain or candidate
                continue
            text = _text(candidate.raw)
            if not text.strip():
                continue
            label_source = candidate.source
            whole = compact(text)
            for role, spec in specs.items():
                directed = any(direction != "inline" for direction in spec.directions)
                if whole in wanted[role]:
                    found[role].append(_bind_value(grid, spec, known, bounds, label_source) if directed else Read("", label_source, label_source, text))
                    continue
                if "inline" not in spec.directions:
                    continue
                for line in text.splitlines():
                    split = _prefix(line)
                    if split is None or compact(split[0]) not in wanted[role]:
                        continue
                    remainder = split[1].strip()
                    if not remainder:
                        found[role].append(_bind_value(grid, spec, known, bounds, label_source) if directed else Read("", label_source, label_source, split[0].strip()))
                    elif UNREADABLE in remainder:
                        found[role].append(Unread(f"单元格{ref(row, col)}机器转写看不清", grid.source(row, col, f"{TRANSCRIBED}{text}")))
                    else:
                        found[role].append(Read(remainder, label_source, label_source, split[0].strip()))
                    break

    truncated = search_area == "sheet" and (grid.max_row > max_rows or grid.max_col > max_cols)
    result: dict[str, RawFact[Any]] = {}
    gaps: list[UnreadGap] = []
    for role in specs:
        label = f"字段“{role}”"
        if found[role]:
            fact, sources = _single(found[role], f"字段“{role}”在工作表“{sheet.title}”出现多处且取值不一致")
        elif uncertain is not None:
            fact, sources = uncertain, ()
        elif truncated:
            fact, sources = Unread(f"工作表“{sheet.title}”超出头部字段扫描范围，未能确认“{role}”是否存在", searched), ()
        else:
            fact, sources = MissingSlot(ReadScope(total=1, checked=1, unread=(), searched_sources=(searched,))), ()
        result[role] = fact
        if isinstance(fact, Unread):
            gaps.append(_gap(f"{sheet.title}!{role}", label, fact.reason, (*sources, fact.source)))
    return result, ReadScope(total=len(specs), checked=len(specs) - len(gaps), unread=tuple(gaps), searched_sources=(searched,))


# ── 3. scan_detail_rows ───────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ColumnBindSpec:
    aliases: tuple[str, ...]
    exact: bool = False
    unit_header: bool = False
    exclude: tuple[str, ...] = ()
    adjacent_to: str | None = None

    def matcher(self) -> Callable[[str], bool]:
        """Use the same caption grammar for finding a table and binding its actual columns."""
        aliases = frozenset(key for alias in self.aliases if (key := compact(alias)))
        exclude = tuple(key for word in self.exclude if (key := compact(word)))

        def matches(text: str) -> bool:
            key = compact(text)
            if not key or any(word in key for word in exclude):
                return False
            return key in aliases if self.exact else any(alias in key for alias in aliases)

        return matches


@dataclass(frozen=True, slots=True)
class DetailRow:
    row_index: int
    fields: Mapping[str, RawFact[Any]]
    units: Mapping[str, tuple[str, EvidenceSource]]


@dataclass(frozen=True, slots=True)
class _Column:
    col: int
    header: EvidenceSource
    unit: str | None


def _header_match(labels: Sequence[tuple[int, int, str]], spec: ColumnBindSpec, matches: Callable[[str], bool]) -> tuple[bool, str | None]:
    """Whether a column's header (its own, bottom label, or its parent and own label together) names this role."""
    own = labels[-1][2]
    variants = [own] if len(labels) == 1 else [own, "".join(label[2] for label in labels)]
    for variant in variants:
        if spec.unit_header:
            plain, unit = split_unit_header(variant)
            if unit is not None and matches(plain):
                return True, unit
        if matches(variant):
            return True, None
    return False, None


class IncompleteTable(UnreadGap):
    """The search did not cover the whole table, independent of unread fields in individual rows."""

    structural: bool = True


class HeaderGap(UnreadGap):
    """No unique binding of the requested columns in this layout."""


def header_failure(scope: ReadScope) -> HeaderGap | None:
    return next((gap for gap in scope.unread if isinstance(gap, HeaderGap)), None)


class MissingTableHeader(HeaderGap):
    """An independently missing column is still absent if another heading is ambiguous."""

    missing: tuple[str, ...] = ()


def _failure(
    grid: WorksheetFacts, reason: str, searched: EvidenceSource, headers: dict[str, EvidenceSource], *, missing: tuple[str, ...]
) -> tuple[tuple[DetailRow, ...], dict[str, EvidenceSource], ReadScope]:
    sources = (searched,)
    gap: HeaderGap
    if missing:
        loc = searched.locator
        assert isinstance(loc, ExcelRange)
        area = CellRange(f"{loc.start}:{loc.end}")
        for row, col in area.cells:
            fact = grid.read(row, col)
            if isinstance(fact, Unread):
                reason = fact.reason
                sources = (fact.source,) if fact.source else (searched,)
                break
        else:
            gap = MissingTableHeader(point_id=f"{grid.sheet.title}!表头", scope_label="明细表表头", reason=reason, sources=sources, missing=missing)
            return (), headers, ReadScope(total=0, checked=0, unread=(gap,), searched_sources=(searched,))
    gap = HeaderGap(point_id=f"{grid.sheet.title}!表头", scope_label="明细表表头", reason=reason, sources=sources)
    return (), headers, ReadScope(total=0, checked=0, unread=(gap,), searched_sources=(searched,))


def scan_detail_rows(
    sheet: Worksheet,
    *,
    file_version_id: str,
    columns: Mapping[str, ColumnBindSpec],
    required_columns: Collection[str] = (),
    header_max_row: int = 40,
    header_min_row: int = 1,
    header_band: int = 1,
    header_only: bool = False,
    max_cols: int = 60,
    max_rows: int = 5000,
    inherit_merged: Collection[str] = (),
    anchor_columns: Collection[str] = (),
    row_filter: RowFilter | None = None,
    skip_merged_heading: bool = False,
    resolve_key: Callable[[RawFact[Any]], RawFact[Any]] | None = None,
    stop_tokens: Collection[str] = (),
    stop_before_field: str | None = None,
    stop_after_empty: int | None = None,
    empty_basis: str | None = None,
    uncomputed: Callable[[Worksheet, int, int], bool] | None = None,
) -> tuple[tuple[DetailRow, ...], dict[str, EvidenceSource], ReadScope]:
    """Locate the header band by declared column roles, then read every data row beneath it, one fact per role.

    ``header_band`` rows form the header: a parent label merged across several columns and each child label beneath it, or
    a label merged down the whole band, are both read through their merged ranges. Rows are kept as written: a ``/`` is
    ``Read("/")`` for the caller to interpret. A cell under a vertical merge that begins in the data area carries its
    group's value only for roles in ``inherit_merged`` (cited at the merge's top-left cell); for other roles the covered
    cell is its own blank. A horizontally merged row (a section subheader) reads as its one text in every column.
    When stop_after_empty is set, the row filter defines which rows count as empty. Unread rows must stay in scope.
    A detail row with any ``Unread`` field is a gap in the returned scope.
    """
    grid = WorksheetFacts(sheet, file_version_id, uncomputed)
    title = sheet.title
    last_col = min(grid.max_col, max_cols)
    band = max(1, header_band)
    compiled = {role: spec.matcher() for role, spec in columns.items()}

    def header_labels(row: int, col: int) -> list[tuple[int, int, str]]:
        labels: list[tuple[int, int, str]] = []
        for index in range(row, row + band):
            anchor_row, anchor_col = grid.anchor(index, col)
            text = grid.text(index, col)
            if text.strip() and not any(label[:2] == (anchor_row, anchor_col) for label in labels):
                labels.append((anchor_row, anchor_col, text))
        return labels

    # One candidate header start row at a time; every column is matched by its own label and, under a merged parent, parent plus own.
    required = frozenset(required_columns)
    best: tuple[tuple[bool, int, int], int, dict[str, dict[tuple[int, int], tuple[int, str, str | None]]], tuple[str, ...]] | None = None
    for start in range(header_min_row, min(grid.max_row, header_max_row) + 1):
        if start + band - 1 > grid.max_row:
            break
        found: dict[str, dict[tuple[int, int], tuple[int, str, str | None]]] = {role: {} for role in columns}
        for col in range(1, last_col + 1):
            labels = header_labels(start, col)
            if not labels:
                continue
            for role, spec in columns.items():
                hit, unit = _header_match(labels, spec, compiled[role])
                if hit:
                    found[role].setdefault(labels[-1][:2], (col, labels[-1][2], unit))
        # Repeated captions can denote different roles. Bind by the declared
        # neighbouring header, never by the first matching value in a data row.
        for role, spec in columns.items():
            if spec.adjacent_to and found[role]:
                neighbours = found[spec.adjacent_to]
                if len(neighbours) == 1:
                    col = next(iter(neighbours.values()))[0]
                    found[role] = {pos: hit for pos, hit in found[role].items() if hit[0] == col + 1}
        # Required roles need separate leaf columns. A merged parent or optional alias can be shared.
        by_column: dict[int, list[str]] = {}
        for role, hits in found.items():
            if role in required and len(hits) == 1:
                by_column.setdefault(next(iter(hits))[1], []).append(role)
        satisfied = len(by_column) == len(required)
        score = (satisfied, sum(1 for hits in found.values() if hits), -start)
        if any(found.values()) and (best is None or score > best[0]):
            shared = tuple(role for roles in by_column.values() if len(roles) > 1 for role in roles)
            best = (score, start, found, shared)
            # A later continuation with more optional fields cannot erase an earlier table.
            if required_columns and satisfied and band == 1:
                break

    if best is None:
        searched = grid.region(header_min_row, 1, min(grid.max_row, header_max_row + band - 1), last_col)
        return _failure(grid, f"工作表“{title}”前{header_max_row}行未找到明细表头", searched, {}, missing=tuple(required_columns))
    _, start, found, shared = best
    searched_header = grid.region(start, 1, start + band - 1, last_col)

    bound: dict[str, _Column] = {}
    ambiguous: dict[str, EvidenceSource] = {}
    header_sources: dict[str, EvidenceSource] = {}
    for role, hits in found.items():
        if role in shared:
            continue
        if len(hits) == 1:
            (anchor_row, anchor_col), (_, text, unit) = next(iter(hits.items()))
            header = grid.source(anchor_row, anchor_col, text)
            bound[role] = _Column(anchor_col, header, unit)
            header_sources[role] = header
        elif hits:
            (anchor_row, anchor_col), (_, text, _) = next(iter(hits.items()))
            ambiguous[role] = grid.source(anchor_row, anchor_col, text)
    missing = [role for role in required_columns if role not in found or not found[role]]
    duplicated = [role for role in required_columns if role in ambiguous]
    if missing or duplicated or shared:
        parts = [f"缺少必需列{'、'.join(missing)}"] if missing else []
        parts += [f"必需列{'、'.join(duplicated)}在表头出现多处"] if duplicated else []
        if shared:
            parts.append(f"必需列{'、'.join(shared)}未分列填写")
        return _failure(grid, f"工作表“{title}”表头未能确定：" + "；".join(parts), searched_header, header_sources, missing=(*missing, *shared))

    data_start = start + band
    header_scope = ReadScope(total=1, checked=1, unread=(), searched_sources=(searched_header,))
    if header_only:
        return (), header_sources, header_scope
    last_row = min(grid.max_row, max_rows)
    stops = tuple(key for token in stop_tokens if (key := compact(token)))
    inherit = frozenset(inherit_merged)
    anchors = [bound[role].col for role in anchor_columns if role in bound]
    bound_columns = tuple(dict.fromkeys(column.col for column in bound.values()))
    units = {role: (column.unit, column.header) for role, column in bound.items() if column.unit is not None}

    def repeated_header(row: int) -> bool:
        if len(bound_columns) < 2 or row + band - 1 > last_row:
            return False
        matches = {}
        for role, column in bound.items():
            labels = header_labels(row, column.col)
            if labels and labels[0][0] == row and _header_match(labels, columns[role], compiled[role])[0]:
                matches[role] = labels[-1][:2]
        return len(set(matches.values())) >= 2 and (bool(required_columns) and all(role in matches for role in required_columns) or (not anchors or any(role in matches for role in anchor_columns)))

    def leading_text(row: int) -> str:
        return next((compact(value) for col in range(1, last_col + 1) if not _blank(value := grid.physical(row, col))), "")

    def stops_here(row: int) -> bool:
        if stop_before_field is not None:
            # A section label sits before the bound field. The same words inside its data cell remain a value.
            field = bound.get(stop_before_field)
            return field is not None and next((compact(value) for col in range(1, field.col) if not _blank(value := grid.physical(row, col))), "") in stops
        keys = [grid.physical(row, col) for col in anchors]
        if any(compact(key).startswith(stops) for key in keys):
            return True
        if not leading_text(row).startswith(stops):
            return False
        if any(serial_is_data(key) for key in keys):
            return False
        return not ((row_filter is None or row_filter.criterion != "numbered") and any(not _blank(key) for key in keys) and sum(grid.is_filled(row, col) for col in bound_columns) >= 2)

    def after_stop(row: int) -> tuple[int | None, UnreadGap | None]:
        unclassified = False
        end = last_row
        for following in range(row + 1, last_row + 1):
            if repeated_header(following):
                return following, None
            if distinct_table_heading(grid, following, last_col):
                end = following - 1
                break
            if not unclassified:
                keys = [grid.read(following, col) for col in anchors]
                unread_key = any(isinstance(key, Unread) for key in keys)
                active_key = any(isinstance(key, Read) and not _blank(key.raw) for key in keys)
                unclassified = (
                    unread_key
                    and any(grid.is_filled(following, col) for col in bound_columns if col not in anchors)
                    or active_key
                    and any(isinstance(grid.read(following, col), Unread) for col in bound_columns)
                )
        if not unclassified:
            return None, None
        return None, IncompleteTable(
            point_id=f"{title}!表尾未闭合",
            scope_label="表尾后续区域",
            reason="结束标记之后仍有无法核实的明细行",
            sources=(grid.region(row + 1, 1, end, last_col),),
        )

    detail: list[DetailRow] = []
    gaps: list[UnreadGap] = []
    checked = 0
    scanned = data_start - 1
    skip_until = data_start
    for row in range(data_start, last_row + 1):
        if row < skip_until:
            continue
        if stop_after_empty is not None and row - (detail[-1].row_index if detail else data_start - 1) > stop_after_empty:
            break
        scanned = row
        if repeated_header(row):
            skip_until = row + band
            scanned = skip_until - 1
            continue
        if stops and stops_here(row):
            if stop_after_empty is None:
                resume, gap = after_stop(row)
                if gap is not None:
                    gaps.append(gap)
                if resume is not None:
                    skip_until = resume + band
                    scanned = skip_until - 1
                    continue
            scanned = row - 1
            break
        if all((row, column.col) not in grid.merges and _blank(grid.physical(row, column.col)) and not grid.uncalculated(None, row, column.col) for column in bound.values()):
            continue
        fields: dict[str, RawFact[Any]] = {}
        for role in columns:
            if role in bound:
                column = bound[role]
                merged = grid.merges.get((row, column.col))
                if merged is not None and row > merged.min_row and not (role in inherit and merged.min_row >= data_start):
                    fields[role] = Read("", grid.source(row, column.col), column.header)
                else:
                    fields[role] = grid.read(row, column.col, label_source=column.header)
            elif role in ambiguous:
                fields[role] = Unread(f"列“{role}”在工作表“{title}”表头出现多处，无法确定取哪一列", ambiguous[role])
            else:
                fields[role] = MissingSlot(header_scope)
        if skip_merged_heading and len(bound) > 1 and len({grid.anchor(row, col.col) for col in bound.values()}) == 1 and all(isinstance(fields[role], Read) for role in bound):
            continue
        if anchor_columns and all(isinstance(fact := fields.get(role), Read) and isinstance(fact.raw, str) and not fact.raw.strip() for role in anchor_columns):
            continue
        if row_filter is not None and not row_filter.includes(fields):
            # A conversion can lose a key. Exclusion requires a readable original.
            if resolve_key is None or not row_filter.includes({role: resolve_key(fields[role]) for role in row_filter.roles}):
                continue
        detail.append(DetailRow(row, fields, units))
        unread = [fact for fact in fields.values() if isinstance(fact, Unread)]
        if unread:
            gaps.append(_gap(f"{title}!R{row}", f"第{row}行", "；".join(dict.fromkeys(fact.reason for fact in unread)), (fact.source for fact in unread)))
        else:
            checked += 1

    table = grid.region(start, 1, max(scanned, data_start - 1), last_col)
    if grid.max_row > max_rows and scanned == max_rows:
        beyond = grid.region(max_rows + 1, 1, grid.max_row, last_col)
        gaps.append(IncompleteTable(point_id=f"{title}!行数", scope_label="明细表行数", reason=f"工作表“{title}”共{grid.max_row}行，超出明细行扫描上限{max_rows}行，其后各行未读取", sources=(beyond,)))
    scope = ReadScope(total=len(detail), checked=checked, unread=tuple(gaps), empty_basis=empty_basis if not detail and not gaps else None, searched_sources=(table,))
    return tuple(detail), header_sources, scope


# ── 4. observe_checkbox ───────────────────────────────────────────────────────────────────────────

_CHECKED = frozenset("☑✓✔√■●▣")
_UNCHECKED = frozenset("□☐▢○")
# A glyph, or an empty / ticked bracket pair: [ ] [x] [X] ( ) (√) (✓) （ ） （√） （✓）. Matched after NFKC normalization.
_GLYPH = re.compile(r"[\[(]\s*([xX✓✔√])?\s*[\])]|[☑✓✔√■●▣□☐▢○]")
_NO_FIELDS: Mapping[str, str] = MappingProxyType({})


def _fold(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split()).casefold()


@dataclass(frozen=True, slots=True)
class _Token:
    start: int
    end: int
    option: str | None
    checked: bool
    source: EvidenceSource


def _tokens(text: str, source: EvidenceSource, options: Mapping[str, re.Pattern[str]]) -> tuple[str, list[_Token]]:
    """Option labels (the longest at each place) and checkbox glyphs of one text, with raw NFKC character spans."""
    norm = unicodedata.normalize("NFKC", text).casefold()
    labels: list[tuple[int, int, str]] = []
    for option, pattern in options.items():
        labels += [(hit.start(), hit.end(), option) for hit in pattern.finditer(norm)]
    accepted: list[tuple[int, int, str]] = []
    for start, end, option in sorted(labels, key=lambda item: (item[0], -(item[1] - item[0]))):
        if not accepted or start >= accepted[-1][1]:
            accepted.append((start, end, option))
    tokens = [_Token(start, end, option, False, source) for start, end, option in accepted]
    for hit in _GLYPH.finditer(norm):
        if any(start <= hit.start() < end or start < hit.end() <= end for start, end, _ in accepted):
            continue
        tokens.append(_Token(hit.start(), hit.end(), None, hit.group(1) is not None or hit.group(0) in _CHECKED, source))
    return norm, sorted(tokens, key=lambda token: token.start)


def observe_checkbox(
    options: Sequence[str],
    *,
    file_version_id: str,
    cell_texts: Sequence[tuple[str, EvidenceSource]] = (),
    visual_reading: VisualReading | None = None,
    visual_field_map: Mapping[str, str] = _NO_FIELDS,
) -> tuple[dict[str, RawFact[bool]], ReadScope]:
    """Which of the options a form's check boxes mark, from the cells' own glyphs first and the image only for the rest.

    Within one text, ``☑ 量产  □ 试生产`` pairs each glyph with the label after it and ``量产☑  试生产□`` with the label
    before it; when one option lacks a glyph, whitespace proximity disambiguates which option each glyph marks (equidistant
    ambiguous neighbours remain ``Unread``). Across cells only contiguous lone-glyph / lone-label cells pair. A label with no
    glyph beside it is never read as unchecked: it is ``Unread`` unless the image settles it.
    """
    del file_version_id  # Every source here is already located by the caller's cells or the image reading.
    order = tuple(dict.fromkeys(options))
    option_patterns = {option: re.compile(r"\s*".join(re.escape(ch) for ch in folded)) for option in order if (folded := _fold(option))}
    searched = tuple(dict.fromkeys(source for _, source in cell_texts))
    unreadable = next((source for text, source in cell_texts if UNREADABLE in text), None)

    marked: dict[str, list[tuple[bool, EvidenceSource, EvidenceSource]]] = {}
    bare: dict[str, EvidenceSource] = {}
    ambiguous_options: dict[str, EvidenceSource] = {}

    def is_balanced_alternating(stream: Sequence[_Token]) -> bool:
        if len(stream) < 2 or len(stream) % 2 != 0:
            return False
        first_is_glyph = stream[0].option is None
        return all((token.option is None) == (index % 2 == 0 if first_is_glyph else index % 2 == 1) for index, token in enumerate(stream))

    def pair_alternating(stream: Sequence[_Token]) -> None:
        glyph_first = bool(stream) and stream[0].option is None
        index = 0
        while index < len(stream):
            token = stream[index]
            following = stream[index + 1] if index + 1 < len(stream) else None
            leads = token.option is None if glyph_first else token.option is not None
            if leads and following is not None and (following.option is not None) == glyph_first:
                glyph, label = (token, following) if glyph_first else (following, token)
                assert label.option is not None
                marked.setdefault(label.option, []).append((glyph.checked, glyph.source, label.source))
                index += 2
                continue
            if token.option is not None:
                bare.setdefault(token.option, token.source)
            index += 1

    def pair_cell(norm: str, stream: Sequence[_Token]) -> None:
        if is_balanced_alternating(stream):
            pair_alternating(stream)
            return

        def gap(left: _Token, right: _Token) -> tuple[bool, int]:
            between = norm[left.end : right.start]
            return ("\n" in between or "\r" in between, len(between))

        paired_labels: set[int] = set()
        for index, token in enumerate(stream):
            if token.option is not None:
                continue
            left_idx = index - 1 if index > 0 and stream[index - 1].option is not None and (index - 1) not in paired_labels else None
            right_idx = index + 1 if index + 1 < len(stream) and stream[index + 1].option is not None and (index + 1) not in paired_labels else None
            if left_idx is not None and right_idx is not None:
                d_left = gap(stream[left_idx], token)
                d_right = gap(token, stream[right_idx])
                if d_left == d_right:
                    for idx in (left_idx, right_idx):
                        opt = stream[idx].option
                        assert opt is not None
                        ambiguous_options.setdefault(opt, stream[idx].source)
                    paired_labels.update((left_idx, right_idx))
                    continue
                chosen = left_idx if d_left < d_right else right_idx
            elif left_idx is not None:
                chosen = left_idx
            elif right_idx is not None:
                chosen = right_idx
            else:
                continue
            label = stream[chosen]
            assert label.option is not None
            marked.setdefault(label.option, []).append((token.checked, token.source, label.source))
            paired_labels.add(chosen)

        for index, token in enumerate(stream):
            if token.option is not None and index not in paired_labels:
                bare.setdefault(token.option, token.source)

    # A cell with its own glyph and label settles itself, and flushes any pending lone cell before it so non-adjacent
    # cells across an intervening cell never falsely pair.
    lone: list[_Token] = []
    for text, source in cell_texts:
        norm, tokens = _tokens(text, source, option_patterns)
        if len(tokens) == 1:
            lone += tokens
        else:
            if lone and (tokens or text.strip()):
                pair_alternating(lone)
                lone.clear()
            if tokens:
                pair_cell(norm, tokens)
    if lone:
        pair_alternating(lone)

    absent = ReadScope(total=len(cell_texts), checked=len(cell_texts), unread=(), searched_sources=searched)
    result: dict[str, RawFact[bool]] = {}
    gaps: list[UnreadGap] = []
    used: list[EvidenceSource] = list(searched)
    for option in order:
        fact: RawFact[bool]
        states = marked.get(option, [])
        field = visual_field_map.get(option) if visual_field_map else None
        if option in ambiguous_options and not states:
            fact = Unread(f"选项“{option}”复选框符号归属不明确", ambiguous_options[option])
        elif states:
            if {state for state, _, _ in states} == {True, False}:
                fact = Unread(f"选项“{option}”复选框符号状态冲突", states[0][1])
            else:
                fact = Read(states[0][0], states[0][1], states[0][2])
        elif visual_reading is not None and field:
            state = visual_reading.state(field)
            settled = state in ("present", "absent")
            witnesses = visual_reading.witnesses(field, state == "present") if settled else ()
            cited = witnesses[0] if witnesses else None
            used += [source for source in (cited,) if source is not None]
            if settled and cited is not None:
                fact = Read(state == "present", cited, bare.get(option))
            else:
                why = visual_reading.unavailable_reason or ("图像中看不清" if state == "unreadable" else "图像观察未取得")
                fact = Unread(f"选项“{option}”{why}", cited)
        elif option in bare:
            fact = Unread(f"选项“{option}”仅见文字标签，未见勾选符号且无图像观察", bare[option])
        elif unreadable is not None:
            fact = Unread(f"选项“{option}”所在文字含〔看不清〕，未能确认", unreadable)
        else:
            fact = MissingSlot(absent)
        result[option] = fact
        if isinstance(fact, Unread):
            gaps.append(_gap(option, f"选项“{option}”", fact.reason, (fact.source,) if not states else tuple(source for _, source, _ in states)))
    scope = ReadScope(total=len(order), checked=len(order) - len(gaps), unread=tuple(gaps), searched_sources=tuple(dict.fromkeys(used)))
    return result, scope


__all__ = [
    "ColumnBindSpec",
    "DetailRow",
    "FieldBindSpec",
    "bind_fields",
    "observe_checkbox",
    "scan_detail_rows",
    "select_sheets",
]
