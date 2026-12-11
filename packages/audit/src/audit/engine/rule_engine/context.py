from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, NoReturn, Protocol

from documents.original import scalar
from documents.table.address import ref
from openpyxl.worksheet.worksheet import Worksheet

from audit.clause_scope import ClauseScope

from . import resolver
from .contracts import Decision, DomainTokensModel, RuleResource, SheetModel
from .excel_ops import DefaultExcelOps

MAX_CELL_READS = 32
_EMPTY_RESOURCE = RuleResource(
    sheets=MappingProxyType({}),
    sections=MappingProxyType({}),
    columns=MappingProxyType({}),
    field_blocks=MappingProxyType({}),
    fields=MappingProxyType({}),
    tokens=DomainTokensModel(),
)


class ReadAbort(Exception):
    """Structured short-circuit used by typed rule context."""

    def __init__(self, decision: Decision, message: str) -> None:
        super().__init__(message)
        self.decision = decision
        self.message = message

    @property
    def status(self) -> str:
        if self.decision == Decision.UNABLE:
            return "UNABLE"
        return "ERR" if self.decision == Decision.ERR else "NG"


class MissingStructure(ReadAbort):
    """A sheet, section, column or field the rule needs was not found where the resource looks for it.
    ``labels`` are the words that would name it on an original."""

    def __init__(self, decision: Decision, message: str, labels: tuple[str, ...] = ()) -> None:
        super().__init__(decision, message)
        self.labels = labels


def _compact(text: str) -> str:
    return "".join(str(text).split()).casefold()


def converted_structure_stop(stop: ReadAbort, metadata: object) -> ReadAbort:
    """On a workbook our PDF conversion produced, a structure missing from the conversion is unread, not absent, unless
    the original's own text layer has text and names it nowhere: then the original lacks it."""
    if not (isinstance(stop, MissingStructure) and stop.status == "NG" and isinstance(metadata, dict) and metadata.get("source_pdf_url")):
        return stop
    text = _pdf_text(str(metadata["source_pdf_url"]))
    labels = [_compact(label) for label in stop.labels if _compact(label)]
    if text and labels and not any(label in text for label in labels):
        return stop
    return ReadAbort(Decision.UNABLE, f"{stop.message.rstrip('。')}：原件为PDF，表格由转换得到，转换结果中没有不等于原件缺少，需人工复核。")


def _pdf_text(path: str) -> str:
    """The original's compacted text layer; empty when it has none or cannot be read."""
    try:
        import fitz

        with fitz.open(path) as document:
            return _compact("".join(page.get_text() for page in document))
    except Exception:
        return ""


def unable(message: str) -> ReadAbort:
    return ReadAbort(Decision.UNABLE, message)


@dataclass(frozen=True, slots=True)
class ResolvedSection:
    ws: Worksheet
    section_name: str
    header_row: int


@dataclass(frozen=True, slots=True)
class ResolvedColumn:
    column_name: str
    header_col: int
    data_start_row: int
    headers: tuple[tuple[int, str | None], ...] = ()

    def heading_for(self, row: int, first: int) -> tuple[int, str | None]:
        """The actual header governing this row (including on repeated form pages)."""
        if not self.headers:
            return first, None
        if self.data_start_row > first:
            index = bisect_right(self.headers, row, key=lambda item: item[0]) - 1
        else:
            index = bisect_left(self.headers, row, key=lambda item: item[0])
        if not 0 <= index < len(self.headers):
            raise ValueError("row is outside the bound column's data region")
        return self.headers[index]


@dataclass(frozen=True, slots=True)
class ResolvedFieldBlock:
    block_name: str
    worksheets: tuple[Worksheet, ...]


@dataclass(frozen=True, slots=True)
class ResolvedField:
    field_name: str
    ws: Worksheet
    label_row: int
    label_col: int
    value_row: int | None
    value_col: int | None


class ExcelOps(Protocol):
    def iter_filled_cell_positions(self, ws: Worksheet, *, row_min: int, row_max: int, col_min: int, col_max: int) -> Iterator[tuple[int, int]]: ...

    def iter_effective_row_values(
        self,
        ws: Worksheet,
        row: int,
    ) -> Iterator[str]: ...

    def get_effective_cell_value(
        self,
        ws: Worksheet,
        row: int,
        col: int,
        strip: bool = True,
        lower: bool = False,
        remove_whitespace: bool = False,
    ) -> str: ...

    def is_filled(self, x: Any) -> bool: ...

    def get_detailed_merge_info(self, ws: Worksheet, row: int, col: int) -> Any: ...

    def get_checkbox_controls(
        self,
        ws: Worksheet,
        source_path: str | None = None,
    ) -> list[tuple[int, int, bool]]: ...

    def get_checkbox_labels(self, ws: Worksheet, source_path: str | None = None) -> list[tuple[str, bool]] | None: ...

    def get_sheet_images_base64(self, ws: Worksheet) -> list[str]: ...

    def detect_sheet_stamp_signals(self, ws: Worksheet) -> tuple[bool, bool]: ...


class RuleContext(ClauseScope):
    def __init__(
        self,
        ops: ExcelOps | None,
        workbook: Any,
        resource: RuleResource | None = None,
        source_path: str | None = None,
        *,
        file_version_id: str = "",
    ) -> None:
        super().__init__()
        self._ops = DefaultExcelOps() if ops is None else ops
        self._workbook = workbook
        self._resource = _EMPTY_RESOURCE if resource is None else resource
        self._source_path = source_path
        self._sheet_cache: dict[str, Worksheet] = {}
        self._section_cache: dict[tuple[int, str], ResolvedSection] = {}
        self._column_cache: dict[tuple[int, str], tuple[dict[str, tuple[int, int]], set[str]]] = {}
        self._field_block_cache: dict[str, ResolvedFieldBlock] = {}
        self._field_cache: dict[tuple[str, str], ResolvedField | None] = {}
        self._group_cache: dict[tuple[int, str, str], tuple[tuple[int, str], ...]] = {}
        self._cells: list[tuple[str, str, int, int]] = []
        self._cell_index: set[tuple[str, str, int, int]] = set()
        self._cell_excerpts: dict[tuple[str, str, int, int], str] = {}
        self._cells_truncated = False
        self._build_notes: list[tuple[str, str, str]] = []
        self._build_seen: set[tuple[str, str, str]] = set()
        self._file_version_id = str(file_version_id or "").strip()
        self._workbook_versions: dict[int, str] = {}
        self._version_workbooks: dict[str, Any] = {}
        self._dimensions: dict[int, tuple[int, int]] = {}

    @property
    def resource(self) -> RuleResource:
        return self._resource

    @property
    def ops(self) -> ExcelOps:
        return self._ops

    @property
    def workbook(self) -> Any:
        return self._workbook

    @property
    def source_path(self) -> str | None:
        return self._source_path

    def bind_workbook(self, workbook: Any, file_version_id: str) -> None:
        """Attribute later Fluent reads of this workbook to one file version."""
        version = str(file_version_id or "").strip()
        if not version or workbook is None:
            return
        self._workbook_versions[id(workbook)] = version
        self._version_workbooks[version] = workbook

    @contextmanager
    def reading(self, workbook: Any, file_version_id: str) -> Iterator[RuleContext]:
        """Read a related workbook with this resource; its cells stay evidence of that file version."""
        self.bind_workbook(workbook, file_version_id)
        saved = (self._workbook, self._sheet_cache, self._field_block_cache, self._field_cache)
        self._workbook, self._sheet_cache, self._field_block_cache, self._field_cache = workbook, {}, {}, {}
        try:
            yield self
        finally:
            self._workbook, self._sheet_cache, self._field_block_cache, self._field_cache = saved

    def version_for_worksheet(self, worksheet: Any) -> str:
        workbook = getattr(worksheet, "parent", None)
        if workbook is not None and id(workbook) in self._workbook_versions:
            return self._workbook_versions[id(workbook)]
        if workbook is self._workbook:
            return self._file_version_id
        return ""

    def note_cell(self, sheet: str, row: int, column: int, *, file_version_id: str = "", excerpt: str | None = None) -> None:
        """Remember one cell that exists on a bound workbook. The caller cannot supply the excerpt."""
        del excerpt
        title = str(sheet or "").strip()
        version = str(file_version_id or "").strip() or self._file_version_id
        if not title or type(row) is not int or type(column) is not int or row < 1 or column < 1 or not version:
            return
        workbook = self._version_workbooks.get(version)
        if workbook is None:
            return
        try:
            worksheet = workbook[title]
        except Exception:
            return
        # openpyxl recounts a sheet's dimensions on every access; measure each sheet once.
        dimensions = self._dimensions.get(id(worksheet))
        if dimensions is None:
            dimensions = self._dimensions[id(worksheet)] = (int(getattr(worksheet, "max_row", 0) or 0), int(getattr(worksheet, "max_column", 0) or 0))
        if row > dimensions[0] or column > dimensions[1]:
            return
        merged = self._ops.get_detailed_merge_info(worksheet, row, column)
        source = worksheet.cell(row=merged.min_row, column=merged.min_col) if merged else worksheet.cell(row=row, column=column)
        if getattr(source, "data_type", None) == "e":
            self.note_unreadable_cell()
            stored = ""
        else:
            value = getattr(source, "value", None)
            stored = "" if value is None else str(scalar(value)).replace("\n", " ").replace("\r", " ").strip()[:500]
        key = (version, title, row, column)
        if key in self._cell_index:
            return
        version_count = sum(1 for item in self._cells if item[0] == version)
        if version_count >= MAX_CELL_READS:
            for index, item in enumerate(self._cells):
                if item[0] != version:
                    continue
                dropped = self._cells.pop(index)
                self._cell_index.discard(dropped)
                self._cell_excerpts.pop(dropped, None)
                self._cells_truncated = True
                break
        self._cell_index.add(key)
        self._cells.append(key)
        self._cell_excerpts[key] = stored

    def cell_excerpt(self, version: str, sheet: str, row: int, column: int) -> str:
        return self._cell_excerpts.get((version, sheet, row, column), "")

    def cell_reads(self) -> tuple[tuple[str, str, int, int], ...]:
        return tuple(self._cells)

    def cell_reads_truncated(self) -> bool:
        return self._cells_truncated

    def read_sources(self) -> list[dict[str, Any]]:
        """Cells this check has read so far. A question keeps this set when the result is built."""
        return self._question_sources()

    def ask(self, question_id: str, question: str, candidates: tuple[tuple[str, str, str], ...] | list[tuple[str, str, str]]) -> None:
        self.add_question(question_id, question, candidates, sources=self._question_sources())

    def _question_sources(self) -> list[dict[str, Any]]:
        sources: list[dict[str, Any]] = []
        for version, sheet, row, column in self._cells:
            cell = ref(row, column)
            sources.append(
                {
                    "document_id": version or self._file_version_id,
                    "locator": {"kind": "xlsx_cell", "sheet": sheet, "cell": cell},
                    "excerpt": self.cell_excerpt(version, sheet, row, column),
                }
            )
        return sources

    def note_build(self, *, kind: str, location: str, basis: str) -> None:
        """Keep a shared build fact. This is not an assertion and does not change status."""
        kind_text = str(kind or "").strip()
        location_text = str(location or "").strip()
        basis_text = str(basis or "").strip()
        if kind_text not in {"conflict", "exclusion"} or not location_text or not basis_text:
            return
        item = (kind_text, location_text, basis_text)
        if item in self._build_seen:
            return
        self._build_seen.add(item)
        self._build_notes.append(item)

    def build_notes(self) -> tuple[tuple[str, str, str], ...]:
        return tuple(self._build_notes)

    def note_search(self, *, found: bool, exhausted: bool, label: str) -> None:
        """A search miss is not confirmed absence unless the range was exhausted."""
        self.record_execution()
        if found or exhausted:
            return
        self.note_unresolved(f"{label}搜索未完成，不能确认不存在")

    def _raise_or_ignore(self, decision: Decision, message: str, labels: tuple[str, ...] = ()) -> None:
        if decision == Decision.IGNORE:
            return
        raise MissingStructure(decision, message, labels)

    def _fail(self, decision: Decision, message: str) -> NoReturn:
        raise ReadAbort(decision, message)

    def sheet(
        self,
        canonical_name: str,
    ) -> Worksheet:
        if canonical_name in self._sheet_cache:
            return self._sheet_cache[canonical_name]

        selected = self._resolve_sheet_candidates(
            canonical_name,
            on_missing=Decision.NG,
        )
        if len(selected) > 1:
            self._fail(
                Decision.NG,
                f"工作表[{canonical_name}]匹配到多个候选: {[sheet.title for sheet in selected]}",
            )

        ws = selected[0]
        self._sheet_cache[canonical_name] = ws
        return ws

    def find_sheets(
        self,
        canonical_name: str,
        *,
        on_missing: Decision = Decision.NG,
    ) -> list[Worksheet]:
        return self._resolve_sheet_candidates(
            canonical_name,
            on_missing=on_missing,
        )

    def section(
        self,
        ws: Worksheet,
        canonical_name: str,
    ) -> ResolvedSection:
        section_spec = self._resource.sections.get(canonical_name)
        if section_spec is None:
            self._fail(Decision.NG, f"未定义数据区规范: {canonical_name}")

        cache_key = (id(ws), canonical_name)
        if cache_key in self._section_cache:
            return self._section_cache[cache_key]

        if not any(
            candidate is ws
            for candidate in self._resolve_sheet_candidates(
                section_spec.sheet_name,
                on_missing=Decision.NG,
            )
        ):
            self._fail(
                Decision.NG,
                f"工作表[{ws.title}]不属于数据区[{canonical_name}]绑定的工作表[{section_spec.sheet_name}]",
            )

        try:
            header_row = resolver.find_header_row(
                self._ops,
                ws,
                keyword_map={anchor: self._resource.columns[anchor].aliases for anchor in section_spec.header_anchors},
                header_hit=section_spec.header_hit,
                max_row=section_spec.header_search_max_row,
                max_col=section_spec.header_search_max_col,
                compact_match=section_spec.header_compact_match,
            )
        except Exception as exc:
            self._fail(
                Decision.ERR,
                f"数据区定位异常[{canonical_name}]: {exc}",
            )

        if header_row is None:
            self._fail(Decision.NG, f"未定位到数据区[{canonical_name}]表头")

        resolved = ResolvedSection(ws=ws, section_name=canonical_name, header_row=header_row)
        self._section_cache[cache_key] = resolved
        return resolved

    def column(
        self,
        section: ResolvedSection,
        canonical_name: str,
    ) -> ResolvedColumn:
        resolved = self._resolve_column(section, canonical_name, on_missing=Decision.NG)
        if resolved is None:
            self._fail(Decision.NG, f"缺少列[{canonical_name}]")
        return resolved

    def optional_column(
        self,
        section: ResolvedSection,
        canonical_name: str,
    ) -> ResolvedColumn | None:
        return self._resolve_column(section, canonical_name, on_missing=Decision.IGNORE)

    def field_block(self, canonical_name: str) -> ResolvedFieldBlock:
        if canonical_name in self._field_block_cache:
            return self._field_block_cache[canonical_name]

        block_spec = self._resource.field_blocks.get(canonical_name)
        if block_spec is None:
            self._fail(Decision.NG, f"未定义字段块规范: {canonical_name}")

        sheets = tuple(
            self._resolve_sheet_candidates(
                block_spec.sheet_name,
                on_missing=Decision.NG,
            )
        )
        resolved = ResolvedFieldBlock(block_name=canonical_name, worksheets=sheets)
        self._field_block_cache[canonical_name] = resolved
        return resolved

    def field(
        self,
        block: ResolvedFieldBlock,
        canonical_name: str,
    ) -> ResolvedField:
        resolved = self._resolve_field(block, canonical_name, on_missing=Decision.NG)
        assert resolved is not None
        return resolved

    def optional_field(
        self,
        block: ResolvedFieldBlock,
        canonical_name: str,
    ) -> ResolvedField | None:
        return self._resolve_field(block, canonical_name, on_missing=Decision.IGNORE)

    def section_group_value(
        self,
        section: ResolvedSection,
        canonical_name: str,
        row_index: int,
    ) -> str | None:
        markers = self.section_group_markers(section, canonical_name)
        current: str | None = None
        for marker_row, marker_value in markers:
            if marker_row > row_index:
                break
            current = marker_value
        return current

    def section_group_markers(
        self,
        section: ResolvedSection,
        canonical_name: str,
    ) -> tuple[tuple[int, str], ...]:
        cache_key = (id(section.ws), section.section_name, canonical_name)
        if cache_key in self._group_cache:
            return self._group_cache[cache_key]

        section_spec = self._resource.sections.get(section.section_name)
        if section_spec is None:
            self._fail(Decision.NG, f"未定义数据区规范: {section.section_name}")

        group_spec = next(
            (group for group in section_spec.groups if group.canonical_name == canonical_name),
            None,
        )
        if group_spec is None:
            self._fail(
                Decision.NG,
                f"数据区[{section.section_name}]未定义逻辑分区[{canonical_name}]",
            )

        scan_columns: list[int] = []
        for source in group_spec.scan_columns:
            if isinstance(source, int):
                scan_columns.append(source)
                continue
            column = self._resolve_column(section, source, on_missing=Decision.NG)
            assert column is not None
            scan_columns.append(column.header_col)

        marker_map = {value.canonical_value: value.aliases for value in group_spec.values}
        conflicts: list[tuple[int, str, tuple[str, ...]]] = []

        try:
            markers = resolver.find_section_group_markers(
                self._ops,
                section.ws,
                scan_columns=tuple(scan_columns),
                marker_map=marker_map,
                conflicts=conflicts,
            )
        except Exception as exc:
            self._fail(
                Decision.ERR,
                f"逻辑分区定位异常[{canonical_name}]: {exc}",
            )

        for row_number, text, values in conflicts:
            joined = "、".join(values)
            self.note_build(
                kind="conflict",
                location=f"{section.ws.title}!{row_number}",
                basis=f"“{text}”同时匹配{joined}，不作为分区标记",
            )

        if not markers:
            self._fail(
                Decision.NG,
                f"未识别到逻辑分区[{canonical_name}]标记",
            )

        self._group_cache[cache_key] = markers
        return markers

    def _resolve_column(
        self,
        section: ResolvedSection,
        canonical_name: str,
        *,
        on_missing: Decision,
    ) -> ResolvedColumn | None:
        column_spec = self._resource.columns.get(canonical_name)
        if column_spec is None:
            self._raise_or_ignore(on_missing, f"未定义列规范: {canonical_name}")
            return None
        if column_spec.section_name != section.section_name:
            self._raise_or_ignore(
                on_missing,
                f"列[{canonical_name}]不属于数据区[{section.section_name}]",
            )
            return None

        try:
            mapping, missing = self._resolve_section_columns(section)
        except Exception as exc:
            self._raise_or_ignore(
                Decision.ERR,
                f"列定位异常[{canonical_name}]: {exc}",
            )
            return None

        if canonical_name in missing or canonical_name not in mapping:
            self._raise_or_ignore(on_missing, f"缺少列[{canonical_name}]", (canonical_name, *column_spec.aliases))
            return None

        header_row, header_col = mapping[canonical_name]
        direction = self._resource.sections[section.section_name].direction
        data_start = resolver.data_start_row(
            self._ops,
            section.ws,
            header_row,
            header_col,
            direction=direction,
        )
        return ResolvedColumn(
            column_name=canonical_name,
            header_col=header_col,
            data_start_row=data_start,
        )

    def _require_readable_field_search(self, block: ResolvedFieldBlock, canonical_name: str) -> None:
        """A bounded label-search miss cannot establish absence through errors."""
        spec = self._resource.field_blocks[block.block_name]
        for ws in block.worksheets:
            for row in ws.iter_rows(max_row=min(ws.max_row, spec.search_max_row), max_col=min(ws.max_column, spec.search_max_col)):
                for cell in row:
                    if getattr(cell, "data_type", None) == "e":
                        self.note_unreadable_cell()
                        self.note_cell(ws.title, cell.row, cell.column, file_version_id=self.version_for_worksheet(ws))
                        raise ReadAbort(Decision.UNABLE, f"字段[{canonical_name}]的搜索区域含不可读单元格，不能确认字段不存在")

    def _resolve_field(
        self,
        block: ResolvedFieldBlock,
        canonical_name: str,
        *,
        on_missing: Decision,
    ) -> ResolvedField | None:
        field_spec = self._resource.fields.get(canonical_name)
        if field_spec is None:
            self._raise_or_ignore(on_missing, f"未定义字段规范: {canonical_name}")
            return None
        if field_spec.block_name != block.block_name:
            self._raise_or_ignore(
                on_missing,
                f"字段[{canonical_name}]不属于字段块[{block.block_name}]",
            )
            return None

        cache_key = (block.block_name, canonical_name)
        if cache_key in self._field_cache:
            cached = self._field_cache[cache_key]
            if cached is None:
                self._require_readable_field_search(block, canonical_name)
                self._raise_or_ignore(on_missing, f"缺少字段[{canonical_name}]")
                return None
            return cached

        block_spec = self._resource.field_blocks[block.block_name]
        block_field_specs = tuple(spec for spec in self._resource.fields.values() if spec.block_name == block.block_name)
        blocked_aliases = tuple(alias for spec in block_field_specs for alias in spec.aliases)
        stop_tokens = tuple(alias for spec in block_field_specs if spec.canonical_name != canonical_name for alias in spec.aliases)
        # A label found by prefix may carry its value in the same cell; it still ends another field's value scan.
        prefix_stop_tokens = tuple(alias for spec in block_field_specs if spec.canonical_name != canonical_name and spec.label_match_mode == "prefix" for alias in spec.aliases)
        missing_tokens = tuple(field_spec.missing_tokens) + tuple(self._resource.tokens.missing_tokens)
        value_reject_tokens = tuple(field_spec.value_reject_tokens)
        for ws in block.worksheets:
            try:
                label_cell = resolver.find_field_label(
                    self._ops,
                    ws,
                    aliases=field_spec.aliases,
                    max_row=block_spec.search_max_row,
                    max_col=block_spec.search_max_col,
                    match_mode=field_spec.label_match_mode,
                )
            except Exception as exc:
                self._raise_or_ignore(
                    Decision.ERR,
                    f"字段定位异常[{canonical_name}]: {exc}",
                )
                return None

            if label_cell is None:
                continue

            label_row, label_col = label_cell
            value_row: int | None = label_row
            value_col: int | None = label_col
            if field_spec.value_mode == "right":
                try:
                    value_cell = resolver.find_value_right_of_label(
                        self._ops,
                        ws,
                        row=label_row,
                        col=label_col,
                        scan_width=field_spec.scan_width,
                        blocked_aliases=blocked_aliases,
                        missing_tokens=missing_tokens,
                        value_reject_tokens=value_reject_tokens,
                        stop_tokens=stop_tokens,
                        stop_on_next_label=field_spec.stop_on_next_label,
                        prefix_stop_tokens=prefix_stop_tokens,
                    )
                except Exception as exc:
                    self._raise_or_ignore(
                        Decision.ERR,
                        f"字段值定位异常[{canonical_name}]: {exc}",
                    )
                    return None
                if value_cell is None:
                    value_row = None
                    value_col = None
                else:
                    value_row, value_col = value_cell
            elif field_spec.value_mode == "left":
                try:
                    value_cell = resolver.find_value_left_of_label(
                        self._ops,
                        ws,
                        row=label_row,
                        col=label_col,
                        scan_width=field_spec.scan_width,
                        blocked_aliases=blocked_aliases,
                        missing_tokens=missing_tokens,
                        value_reject_tokens=value_reject_tokens,
                        stop_tokens=stop_tokens,
                        stop_on_next_label=field_spec.stop_on_next_label,
                    )
                except Exception as exc:
                    self._raise_or_ignore(
                        Decision.ERR,
                        f"字段值定位异常[{canonical_name}]: {exc}",
                    )
                    return None
                if value_cell is None:
                    value_row = None
                    value_col = None
                else:
                    value_row, value_col = value_cell
            elif field_spec.value_mode in {"below", "below_right"}:
                merged = self._ops.get_detailed_merge_info(ws, label_row, label_col)
                anchor_row = merged.max_row if merged else label_row
                anchor_min_col = merged.min_col if merged else label_col
                anchor_max_col = merged.max_col if merged else label_col
                candidate_row = anchor_row + 1
                candidate_col = anchor_min_col if field_spec.value_mode == "below" else (anchor_max_col + 1)
                if candidate_row > ws.max_row or candidate_col > ws.max_column:
                    value_row = None
                    value_col = None
                else:
                    value_row = candidate_row
                    value_col = candidate_col
            elif field_spec.value_mode == "right_band":
                try:
                    value_cell = resolver.find_value_in_right_band(
                        self._ops,
                        ws,
                        row=label_row,
                        col=label_col,
                        scan_width=field_spec.scan_width,
                        blocked_aliases=blocked_aliases,
                        missing_tokens=missing_tokens,
                        value_reject_tokens=value_reject_tokens,
                        stop_tokens=stop_tokens,
                        stop_on_next_label=field_spec.stop_on_next_label,
                    )
                except Exception as exc:
                    self._raise_or_ignore(
                        Decision.ERR,
                        f"字段值定位异常[{canonical_name}]: {exc}",
                    )
                    return None
                if value_cell is None:
                    value_row = None
                    value_col = None
                else:
                    value_row, value_col = value_cell

            resolved = ResolvedField(
                field_name=canonical_name,
                ws=ws,
                label_row=label_row,
                label_col=label_col,
                value_row=value_row,
                value_col=value_col,
            )
            self._field_cache[cache_key] = resolved
            return resolved

        self._require_readable_field_search(block, canonical_name)
        self._field_cache[cache_key] = None
        self._raise_or_ignore(on_missing, f"缺少字段[{canonical_name}]", (canonical_name, *field_spec.aliases))
        return None

    def _resolve_section_columns(
        self,
        section: ResolvedSection,
    ) -> tuple[dict[str, tuple[int, int]], set[str]]:
        cache_key = (id(section.ws), section.section_name)
        if cache_key in self._column_cache:
            return self._column_cache[cache_key]

        section_spec = self._resource.sections[section.section_name]
        columns_in_section = {name: spec.aliases for name, spec in self._resource.columns.items() if spec.section_name == section.section_name}
        mapping, missing = resolver.find_columns_near_header(
            self._ops,
            section.ws,
            header_row=section.header_row,
            keyword_map=columns_in_section,
            band=section_spec.column_band,
            max_col=section_spec.header_search_max_col,
            compact_match=section_spec.header_compact_match,
        )
        self._column_cache[cache_key] = (mapping, missing)
        return mapping, missing

    def _resolve_sheet_candidates(
        self,
        canonical_name: str,
        *,
        on_missing: Decision = Decision.NG,
    ) -> list[Worksheet]:
        sheet_spec = self._resource.sheets.get(canonical_name)

        if sheet_spec is None:
            self._raise_or_ignore(on_missing, f"未定义工作表规范: {canonical_name}")
            return []

        try:
            selected = self._select_worksheets_by_spec(sheet_spec)
        except Exception as exc:
            self._fail(Decision.ERR, f"工作表定位异常[{canonical_name}]: {exc}")

        if not selected:
            self._raise_or_ignore(on_missing, f"未找到工作表[{canonical_name}]", (canonical_name, *sheet_spec.include_keywords))
            return []
        return list(selected)

    def _select_worksheets_by_spec(self, sheet_spec: SheetModel) -> list[Worksheet]:
        workbook = self._workbook
        if not hasattr(workbook, "sheetnames"):
            return []

        includes = tuple(keyword.lower() for keyword in sheet_spec.include_keywords if str(keyword).strip())
        if not includes:
            includes = (str(sheet_spec.canonical_name).strip().lower(),)
        excludes = [keyword.lower() for keyword in sheet_spec.exclude_keywords]
        match_mode = sheet_spec.match_mode

        def _is_visible(sheet_name: str) -> bool:
            if not sheet_spec.visible_only:
                return True
            return bool(workbook[sheet_name].sheet_state == "visible")

        def _is_include(sheet_name_lower: str) -> bool:
            if not includes:
                return True
            if match_mode == "contains":
                return any(keyword in sheet_name_lower for keyword in includes)
            return any(keyword == sheet_name_lower for keyword in includes)

        visible_candidates: list[Worksheet] = []
        selected: list[Worksheet] = []
        for sheet_name in workbook.sheetnames:
            if not _is_visible(sheet_name):
                continue
            sheet_name_lower = sheet_name.lower()
            if any(keyword in sheet_name_lower for keyword in excludes):
                continue
            ws = workbook[sheet_name]
            visible_candidates.append(ws)
            if not _is_include(sheet_name_lower):
                continue
            selected.append(ws)
        if selected:
            if sheet_spec.default_first and len(selected) > 1:
                return [selected[0]]
            return selected

        if sheet_spec.default_first:
            if visible_candidates:
                return [visible_candidates[0]]

        # Name-based include miss: allow a content-based fallback when a
        # section bound to this canonical sheet can be located on the worksheet.
        content_selected = [ws for ws in visible_candidates if self._matches_bound_section_header(sheet_spec.canonical_name, ws)]
        if content_selected:
            if sheet_spec.default_first and len(content_selected) > 1:
                return [content_selected[0]]
            return content_selected
        return selected

    def _matches_bound_section_header(self, canonical_sheet_name: str, ws: Worksheet) -> bool:
        section_specs = [spec for spec in self._resource.sections.values() if spec.sheet_name == canonical_sheet_name]
        if not section_specs:
            return False

        for section_spec in section_specs:
            try:
                keyword_map = {anchor: self._resource.columns[anchor].aliases for anchor in section_spec.header_anchors}
            except KeyError:
                continue
            try:
                header_row = resolver.find_header_row(
                    self._ops,
                    ws,
                    keyword_map=keyword_map,
                    header_hit=section_spec.header_hit,
                    max_row=section_spec.header_search_max_row,
                    max_col=section_spec.header_search_max_col,
                    compact_match=section_spec.header_compact_match,
                )
            except Exception:
                continue
            if header_row is not None:
                if section_spec.sheet_identity_anchors:
                    identity_map = {anchor: self._resource.columns[anchor].aliases for anchor in section_spec.sheet_identity_anchors}
                    _mapping, missing = resolver.find_columns_near_header(
                        self._ops,
                        ws,
                        header_row=header_row,
                        keyword_map=identity_map,
                        band=section_spec.column_band,
                        max_col=section_spec.header_search_max_col,
                        compact_match=section_spec.header_compact_match,
                    )
                    if missing:
                        continue
                return True
        return False
