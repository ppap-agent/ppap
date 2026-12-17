"""Read cells in UAES forms within the declared worksheet search bounds."""

import unicodedata
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from weakref import WeakKeyDictionary

from documents.files.text_rows import scanned_pages
from documents.original import Original
from documents.pdf import PdfSpec
from documents.pdf.observations import workbook_cell_sources
from documents.pdf.scan_grid import CellInk
from documents.table.address import ref

from audit.checker_lib.uaes.evidence import OriginalReads, Place
from audit.clauses import UnreadableOriginal
from audit.contracts import AuditEvidence, AuditInput, EvidenceSource
from audit.engine.rule_engine import Cell, ReadAbort, RuleContext, Sheet
from audit.engine.rule_engine.context import unable
from audit.engine.rule_engine.contracts import RuleResource
from audit.evidence import native_pdf_cells
from audit.models import PdfCell, PdfPage
from audit.proofs import ScanRecovery
from audit.tools.audit_ir import SourceCoverage
from audit.tools.batch import original_name, version_of
from audit.tools.compare import compact
from audit.tools.read import FormInputError, evidence_source, table_view
from audit.tools.scan_transcription import (
    TRANSCRIBED,
    UNREADABLE,
    GridContext,
    GridSurvey,
    Manifest,
    TranscribedPage,
    consistent_ink,
    read_grid_views,
    readable_pdf,
    same_text,
    single_language_excerpt,
    text_visible,
)


def sheet_extent(sheet: Sheet) -> tuple[int, int]:
    return sheet.ws.max_row, sheet.ws.max_column


def filled_cells(sheet: Sheet, *, row_min: int = 1, row_max: int | None = None) -> list[Cell]:
    """Find nonempty anchors in reading order. Inspecting candidates does not claim evidence."""
    rows, columns = sheet_extent(sheet)
    return sheet.scan_non_empty(row_min=row_min, row_max=min(row_max or rows, rows), col_min=1, col_max=columns)


def cell_text(cell: Cell) -> str:
    """Normalized display text for a candidate cell before it is selected as evidence."""
    value = cell.ws.cell(cell.row_index, cell.col_index).value
    return unicodedata.normalize("NFKC", "" if value is None else str(value)).strip()


# The clause's placeholder words (PSW:1, SSH:2); a hollow box is an unfilled cell.
PLACEHOLDER_WORDS = (
    "见附表",
    "见附件",
    "待定",
    "TBD",
    "NA",
    "N/A",
    "—",
    "-",
    "/",
    "同上",
    "见上",
    "略",
    "*",
    "待补",
    "后续提供",
    "XX",
    "XXXX",
    "123456",
    "#N/A",
    "#REF!",
    "#DIV/0!",
    "#VALUE!",
    "#NAME?",
    "#NUM!",
    "#NULL!",
)


PLACEHOLDERS = {compact(word) for word in PLACEHOLDER_WORDS}


HOLLOW = {"□", "☐"}


def cited_cell(ctx: RuleContext, ws, row: int, column: int) -> tuple[dict, object]:
    """The original cell the reader names. A covered position points to its merged anchor."""
    merged = ctx.ops.get_detailed_merge_info(ws, row, column)
    cell = ws.cell(merged.min_row, merged.min_col) if merged else ws.cell(row, column)
    return {"kind": "xlsx_cell", "sheet": ws.title, "cell": ref(cell.row, cell.column)}, cell.value


@dataclass(frozen=True, slots=True)
class ScanSheet(Sheet):
    """One physical table. The alternate readings can identify a role but never supply a disputed value."""

    page: int
    sites: dict[tuple[int, int], PdfPage]
    observations: dict[tuple[int, int], tuple[str, ...]]
    marked: dict[tuple[int, int], CellInk] = field(default_factory=dict)
    heading_roles: dict[tuple[int, int], tuple[str, ...]] = field(default_factory=dict)
    without_crop: set[tuple[int, int]] = field(default_factory=set)

    def visible_readings(self, key: tuple[int, int]) -> tuple[str, ...]:
        """OCR cannot establish words in an area covered by a solid obstruction."""
        values = self.observations.get(key, ())
        return values if all(consistent_ink(self.marked.get(key), text, context=True) for text in values) else ()

    def confirmed(self, key: tuple[int, int]) -> bool:
        values = self.visible_readings(key)
        cell = self.ws.cell(*key).value
        return text_visible(self.marked.get(key)) and len(values) >= 2 and cell != UNREADABLE and all(same_text(cell, value) for value in values)

    def require_local(self, *, after: int, columns: set[int]) -> None:
        """A repeated table reading is only one observation of a printed rating."""
        for row, col in self.without_crop:
            if row > after and col in columns and (cell := self.ws.cell(row, col)).value:
                cell.value = UNREADABLE

    def independent_views(self, key: tuple[int, int]) -> tuple[str, ...]:
        """Count agreeing table-only views once for scheduling. Keep every reading for conflict checks."""
        readings = self.observations[key]
        if key in self.without_crop and readings and all(same_text(readings[0], text) for text in readings):
            return (readings[0],)
        return readings

    def corroborate(self, readings: dict[tuple[int, int], str], *, view: Literal["table", "survey", "crop"]) -> None:
        """A second legible view can complete a field. A conflict is not settled by voting."""
        for key, text in readings.items():
            prior = self.observations[key]
            # The raw review remains in the proof. A single language already
            # present in both originals neither verifies nor replaces their full text.
            if view == "survey" and len(prior) >= 2 and self.ws.cell(*key).value != UNREADABLE and all(single_language_excerpt(value, text) for value in prior):
                continue
            if view == "crop":
                self.without_crop.discard(key)
            self.observations[key] = (*prior, text)
            # Ink can disprove a blank, but cannot turn a conflicting blank reading into agreement.
            if prior and consistent_ink(self.marked.get(key), text, context=True) and all(same_text(value, text) for value in prior):
                self.ws.cell(*key).value = text
            elif prior:
                self.ws.cell(*key).value = UNREADABLE


@dataclass
class TableFacts:
    """Track original versions and page/cell addresses across the tables used by one clause."""

    scope: RuleContext
    reads: OriginalReads
    limitation: str
    conversion: AuditEvidence | None
    originals: dict[str, tuple[Original, PdfSpec]]
    # Workbook identity matters: one original may be reopened under different
    # PDF layouts. An address in one prepared sheet is not an address in another.
    _layouts: WeakKeyDictionary = field(default_factory=WeakKeyDictionary)
    _geometry: WeakKeyDictionary = field(default_factory=WeakKeyDictionary)
    _pdf_cells: dict[str, dict[tuple[int, tuple[float, ...]], tuple[PdfCell, str]]] = field(default_factory=dict)
    related_reads: list[SourceCoverage] = field(default_factory=list)
    # The readable copy of each PDF read here, and the files with machine-transcribed pages this clause read
    # (version -> name in the basis; "" for this file).
    _readable: dict[str, tuple[str, Manifest]] = field(default_factory=dict)
    _transcribed: dict[str, str] = field(default_factory=dict)
    native_pages: tuple[int, ...] = ()
    _native_book: Any = None
    unlocated_scans: tuple[int, ...] = ()
    _missed: dict[int, dict[int, tuple[ScanSheet, tuple[int, int]]]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        version = self.reads.doc.file_version_id
        if self.scope.workbook is not None and version in self.originals:
            self._layouts[self.scope.workbook] = self.originals[version][1]
            self._note_read(version, self.originals[version][0].path, "")

    def _readable_of(self, version: str, path: Path) -> tuple[str, Manifest]:
        if version not in self._readable:
            self._readable[version] = readable_pdf(path, version=version) if path.suffix.lower() == ".pdf" else (str(path), Manifest())
        return self._readable[version]

    def _note_read(self, version: str, path: Path, name: str) -> None:
        if self._readable_of(version, path)[1].transcribed:
            self._transcribed.setdefault(version, "" if version == self.reads.doc.file_version_id else name)

    def _copy_of(self, item: AuditInput | Original) -> tuple[str, Manifest]:
        if isinstance(item, Original):
            version, path, name = item.file_version_id, item.path, item.path.name
        else:
            version, path, name = version_of(item), Path(item.file_url), original_name(item)
        self._note_read(version, path, name)
        return self._readable[version]

    def readable_path(self, item: AuditInput | Original) -> str:
        """A readable copy can supply individual witnesses even on a partly transcribed page."""
        return self._copy_of(item)[0]

    def unread_pages(self, item: AuditInput | Original) -> list[int]:
        """Excluding a table or a field requires coverage beyond the copy's text layer."""
        path, manifest = self._copy_of(item)
        return sorted(set(scanned_pages(path)).union(manifest.partial_pages))

    def transcribed_page(self, version: str, page: int) -> TranscribedPage | None:
        return self._readable[version][1].page(page) if version in self._readable else None

    def reconciled_scans(self) -> tuple[ScanRecovery, ...]:
        """Only other observations of the exact missed anchors can close a reading gap."""
        recoveries = []
        for page, cells in self._missed.items():
            resolved = tuple(index for index, (sheet, key) in cells.items() if sheet.confirmed(key))
            if resolved:
                partial = resolved if len(resolved) < len(cells) else None
                recoveries.append(ScanRecovery(file_version_id=self.reads.doc.file_version_id, locator=PdfPage(page=page), recovered_cells=partial))
        return tuple(recoveries)

    def scan_sheets(self) -> tuple[ScanSheet, ...]:
        """Keep the original panel boundaries even when adjacent pages have no grid."""
        import fitz
        from openpyxl import Workbook

        doc = self.reads.doc
        if doc.path.suffix.lower() != ".pdf":
            return ()
        manifest = self._copy_of(doc)[1]
        if not manifest.transcribed:
            return ()
        result = []
        with fitz.open(doc.path) as original:
            scans = set(manifest.pages).union(p.page for p in manifest.failed)
            # A caption alone is not another table. A ruled native table on
            # the same sheet as a screenshot still needs its own reading.
            native = {n for n in manifest.mixed_pages if original[n - 1].find_tables().tables}
            self.native_pages = tuple(number for number in range(1, len(original) + 1) if number not in scans or number in native)
            self.unlocated_scans = tuple(p.page for p in manifest.transcribed if not p.pair.grids)
            book = Workbook()
            book.remove(book.active)
            self.scope.bind_workbook(book, doc.file_version_id)
            for p in manifest.transcribed:
                if not p.pair.grids:
                    continue
                page = original[p.page - 1]
                for index, (grid, marked) in enumerate(zip(p.pair.grids, p.ink, strict=True)):
                    ws = book.create_sheet(f"第{p.page}页表{index + 1}")
                    _, columns, body = p.visible.tables[index]
                    for row in (columns, *body):
                        ws.append(row)
                    readings = [reading.tables[index] for reading in p.pair.readings]
                    sites = p.cell_sites(page, grid)
                    observations = {}
                    without_crop = set()
                    for top, left, bottom, right in grid.spans:
                        anchor = top + 1, left + 1
                        if bottom > top + 1 or right > left + 1:
                            ws.merge_cells(start_row=top + 1, start_column=left + 1, end_row=bottom, end_column=right)
                        a, b = ((table.rows[top - 1] if top else table.columns)[left] for table in readings)
                        observations[anchor] = tuple(value for value in (a, b) if value is not None)
                        if b is None:
                            without_crop.add(anchor)
                    sheet = ScanSheet(self.scope, ws, p.page, sites, observations, marked, without_crop=without_crop)
                    result.append(sheet)
                if p.pair.missed:
                    # GridMiss indexes the original page across tables, not a table-local row number.
                    tables = zip(result[-len(p.pair.grids) :], p.pair.grids, strict=True)
                    anchors = [(sheet, (r + 1, c + 1)) for sheet, grid in tables for r, c, *_ in grid.spans]
                    self._missed[p.page] = {index: anchors[index] for gap in p.pair.missed for index in gap.cells}
            sheets = tuple(result)
            missing = [{key for key in sheet.sites if sheet.marked.get(key) is not CellInk.OBSCURED and sheet.ws.cell(*key).value == UNREADABLE} for sheet in sheets]
            fresh = self._read_panels(original, sheets, missing)
            # If both crops were unreadable a single legible view still needs independent support.
            single = [{key for key in values if len(sheet.observations[key]) == 1} for sheet, values in zip(sheets, fresh, strict=True)]
            if any(single):
                self._read_panels(original, sheets, single, enlarge=True)
        return sheets

    def native_neighbors(self) -> Iterator[tuple[int, Sheet]]:
        """Select only native pages, so a stitched scan cannot donate a heading or a carried value."""
        from documents.pdf import GroupingMode, GroupingSpec

        if not self.native_pages:
            return
        doc = self.reads.doc
        groups = GroupingSpec(mode=GroupingMode.EXPLICIT_RANGES, explicit_ranges=tuple((n - 1, n - 1) for n in self.native_pages))
        spec = PdfSpec(grouping=groups)
        with table_view(doc, spec, native_only=True) as (workbook, _, _):
            if workbook is None:
                return
            ctx = RuleContext(None, workbook, self.scope.resource, str(doc.path), file_version_id=doc.file_version_id)
            self.scope.bind_workbook(workbook, doc.file_version_id)
            self._native_book = workbook
            self._geometry[workbook] = workbook_cell_sources(str(doc.path), spec, workbook)
            # A one-page group may have no top-left cell. Bind by the actual converted cells.
            pages = {index: page for (index, _, _), (page, _) in self._geometry[workbook][0].items()}
            for index, ws in enumerate(workbook.worksheets):
                if (page := pages.get(index)) is not None and page in self.native_pages:
                    yield page, Sheet(ctx, ws)

    def _read_panels(self, original, panels: tuple[ScanSheet, ...], targets: list[set[tuple[int, int]]], *, review: bool = False, enlarge: bool = False) -> list[dict[tuple[int, int], str]]:
        doc = self.reads.doc
        scans = self._copy_of(doc)[1].transcribed
        grids = ((page, grid) for page in scans for grid in page.pair.grids)
        schema = GridSurvey if review else GridContext
        views = (page.context_view(original[page.page - 1], doc.file_version_id, grid, wanted, schema=schema, enlarge=enlarge) for (page, grid), wanted in zip(grids, targets, strict=True))
        results = list(read_grid_views(views, review=review))
        for sheet, fresh in zip(panels, results, strict=True):
            sheet.corroborate(fresh, view="survey" if review else "table")
        return results

    def survey_scans(self, panels: tuple[ScanSheet, ...]) -> bool:
        """Review every anchor, including panels where both crops missed the same heading."""
        import fitz

        from audit.tools import survey

        if not panels or not survey.enabled(GridSurvey):
            return False
        with fitz.open(self.reads.doc.path) as original:
            return any(self._read_panels(original, panels, [set(sheet.sites) for sheet in panels], review=True))

    def _copy_cell(self, ws: Any, row: int, column: int) -> tuple[tuple[int, list[float]] | None, float]:
        """The cell's page and area in the PDF the workbook was converted from (the readable copy)."""
        version = self.scope.version_for_worksheet(ws)
        original, selected = self.originals[version]
        if original.path.suffix.lower() != ".pdf":
            return None, 0
        workbook = ws.parent
        if workbook not in self._geometry:
            self._geometry[workbook] = workbook_cell_sources(self._readable_of(version, original.path)[0], self._layouts.get(workbook, selected), workbook)
        cells, tolerance = self._geometry[workbook]
        merged = self.scope.ops.get_detailed_merge_info(ws, row, column)
        anchor = (merged.min_row, merged.min_col) if merged else (row, column)
        return cells.get((workbook.worksheets.index(ws), *anchor)), tolerance

    def pdf_cell(self, ws: Any, row: int, column: int) -> tuple[tuple[int, list[float]] | None, float]:
        """The cell's area on the original PDF page; None on a machine-transcribed page, which has no cell positions."""
        mapped, tolerance = self._copy_cell(ws, row, column)
        if mapped is not None and ws.parent is not self._native_book and self.transcribed_page(self.scope.version_for_worksheet(ws), mapped[0]):
            return None, tolerance
        return mapped, tolerance

    def page_of(self, ws: Any, row: int, column: int) -> int | None:
        """The original page a converted cell is on, transcribed or not."""
        return None if (mapped := self.copy_area(ws, row, column)) is None else mapped[0]

    def copy_area(self, ws: Any, row: int, column: int) -> tuple[int, list[float]] | None:
        """The page and unrotated area of a converted cell in the PDF a reader opens (the readable copy)."""
        return self._copy_cell(ws, row, column)[0]

    def unread_section(self, item: AuditInput, sheet: Sheet, section: str) -> None:
        """The source was opened but a selected table's operands were not bound."""
        version = version_of(item)
        original, _ = self.originals[version]
        if original.path.suffix.lower() != ".pdf":
            address = {"kind": "xlsx_range", "sheet": sheet.title, "start": "A1", "end": ref(sheet.ws.max_row or 1, sheet.ws.max_column or 1)}
            self.reads.record(address, None, version)
            region = f"工作表“{sheet.title}”"
        else:
            # A prepared sheet is not a location in the original PDF. The
            # selected conversion already carries the original page receipts.
            region = "原件中的表格"
        gap = SourceCoverage(version, original_name(item), f"{region}未能完整读取“{section}”。", None)
        if gap not in self.related_reads:
            self.related_reads.append(gap)

    def coverage_gap(self, item: AuditInput) -> str:
        """An all/absence claim needs all the consulted table regions of this original.

        A clause looking only for one positive witness need not ask for complete
        coverage. A native-page observation is a separate read, not a successful
        conversion. A read that never took place certifies nothing.
        """
        version = version_of(item)
        reads = [coverage for coverage in self.related_reads if coverage.version == version]
        if not reads:
            return self.limitation if version == self.reads.doc.file_version_id else "尚未读取该关联原件的表格。"
        return "；".join(dict.fromkeys(coverage.limitation for coverage in reads if coverage.limitation))

    @contextmanager
    def reading(self, item: AuditInput, layouts: tuple[PdfSpec, ...], names: tuple[str, ...] = (), *, allow_empty_pdf: bool = False) -> Iterator[RuleContext]:
        version = version_of(item)
        doc = Original(version, Path(item.file_url))
        with open_tables(doc, self.scope.resource, layouts, names) as related:
            coverage = SourceCoverage(version, original_name(item), related.limitation, related.conversion)
            if coverage not in self.related_reads:
                self.related_reads.append(coverage)
            if related.scope.workbook is None and not (allow_empty_pdf and doc.path.suffix.lower() == ".pdf"):
                raise unable(f"关联原件“{original_name(item)}”未能读出表格。")
            self.originals.update(related.originals)
            self._layouts.update(related._layouts)
            if version in related.originals:
                self._note_read(version, doc.path, original_name(item))
            with self.scope.reading(related.scope.workbook, version):
                yield self.scope

    def named(self, place: str) -> str:
        if isinstance(place, Place) and place.cell is not None:
            self.cite(*place.cell)
        if isinstance(place, Place) and place.source is not None:
            self.reads.include((place.source,))
        return str(place)

    def cite(self, sheet: Any, row: int, column: int, *, read_original_text: bool = False) -> EvidenceSource:
        ws = getattr(sheet, "ws", sheet)
        version = self.scope.version_for_worksheet(ws)
        doc, _ = self.originals[version]
        locator, value = cited_cell(self.scope, ws, row, column)
        if isinstance(sheet, ScanSheet):
            merged = self.scope.ops.get_detailed_merge_info(ws, row, column)
            anchor = (merged.min_row, merged.min_col) if merged else (row, column)
            location = sheet.sites.get(anchor)
            if location is None:
                raise unable("不能确认扫描格在 PDF 原页的位置。")
            source = evidence_source(version, location, value, visual=True)
            self.reads.include((source,))
            return source
        if doc.path.suffix.lower() == ".pdf":
            mapped, _tolerance = self._copy_cell(ws, row, column)
            if mapped is None:
                raise unable("未能将比对字段定位到 PDF 原页，需复核原件。")
            page, bbox = mapped
            if ws.parent is not self._native_book and self.transcribed_page(version, page):
                # A scanned page read by the vision model: the page is the location; the excerpt says it was transcribed.
                source = evidence_source(version, {"kind": "pdf_page", "page": page}, f"{TRANSCRIBED}{'' if value is None else value}", visual=True)
                self.reads.include((source,))
                return source
            if version not in self._pdf_cells:
                self._pdf_cells[version] = native_pdf_cells(doc.snapshot)
            native = self._pdf_cells[version].get((page, tuple(bbox)))
            locator = {"kind": "pdf_region", "page": page, "bbox": bbox, "coordinate_system": "pdf_points_unrotated"}
            if native and (read_original_text or " ".join(native[1].split()) == " ".join(str(value if value is not None else "").split())):
                source = evidence_source(version, native[0], native[1])
                self.reads.include((source,))
                return source
            if read_original_text or (native is None and doc.snapshot["pages"][page - 1].get("state") == "unknown_visual_evidence"):
                import fitz

                original_page = doc.printed_page(page)
                if original_page is None:
                    raise unable(f"PDF 第{page}页无法读取。")
                obscured: list[fitz.Rect] = []
                text = original_page.text(bbox, obscured=obscured)
                if obscured:
                    raise unable(f"PDF 第{page}页对应单元格的文字被遮挡，无法确认原值。")
                if read_original_text:
                    value = text
        source = evidence_source(version, locator, value)
        self.reads.include((source,))
        return source

    def _where(self, version: str) -> str:
        name = self._transcribed.get(version, "")
        return f"《{name}》" if name else ""


@contextmanager
def open_tables(doc: Original, resource: RuleResource, layouts: tuple[PdfSpec, ...], names: tuple[str, ...] = (), *, rows_only: bool = False) -> Iterator[TableFacts]:
    """Use the first readable layout containing a requested sheet and keep the selected source open."""
    with ExitStack() as opened:
        facts = None
        try:
            for layout in layouts:
                workbook, conversion, gap = opened.enter_context(table_view(doc, layout, rows_only))
                if workbook is None and facts is None:
                    scope = RuleContext(None, None, resource, str(doc.path), file_version_id=doc.file_version_id)
                    facts = TableFacts(scope, OriginalReads(doc), gap or "原件未能读出表格。", conversion, {doc.file_version_id: (doc, layout)})
                if workbook is not None:
                    scope = RuleContext(None, workbook, resource, str(doc.path), file_version_id=doc.file_version_id)
                    scope.bind_workbook(workbook, doc.file_version_id)
                    facts = TableFacts(scope, OriginalReads(doc), gap, conversion, {doc.file_version_id: (doc, layout)})
                    if doc.path.suffix.lower() != ".pdf" or not names or any(scope.find_sheets(name) for name in names):
                        break
            if facts is None:
                scope = RuleContext(None, None, resource, str(doc.path), file_version_id=doc.file_version_id)
                facts = TableFacts(scope, OriginalReads(doc), "原件未能读出表格。", None, {})
        except (FormInputError, OSError, RuntimeError, ValueError) as exc:
            raise UnreadableOriginal(f"无法读取{doc.path.suffix[1:].upper()}原件，未取得审核结论。", None) from exc
        yield facts


def required_section(sheet: Sheet, name: str) -> Any:
    try:
        return sheet.section(name)
    except ReadAbort as stop:
        if not stop.missing:
            raise
        raise unable(f"工作表“{sheet.title}”中未能定位{name}的表头，检查程序未能读取，需人工复核。") from None
