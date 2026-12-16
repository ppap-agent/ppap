"""Read cells in UAES forms within the declared worksheet search bounds."""

import unicodedata
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

from documents.files.text_rows import scanned_pages
from documents.original import Original
from documents.pdf import PdfSpec
from documents.pdf.observations import workbook_cell_sources
from documents.table.address import ref

from audit.checker_lib.uaes.evidence import OriginalReads, Place
from audit.checker_lib.uaes.resources import WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS
from audit.clauses import UnreadableOriginal
from audit.contracts import AuditEvidence, AuditInput, EvidenceSource
from audit.engine.rule_engine import Cell, ReadAbort, RuleContext, Sheet
from audit.engine.rule_engine.context import unable
from audit.engine.rule_engine.contracts import RuleResource
from audit.evidence import native_pdf_cells
from audit.models import PdfCell, PdfPage
from audit.tools.audit_ir import SourceCoverage
from audit.tools.batch import original_name, version_of
from audit.tools.compare import compact
from audit.tools.read import FormInputError, evidence_source, table_view
from audit.tools.scan_transcription import TRANSCRIBED, Manifest, TranscribedPage, compare, readable_pdf


def sheet_extent(sheet: Sheet) -> tuple[int, int]:
    return min(sheet.ws.max_row, WHOLE_SHEET_ROWS), min(sheet.ws.max_column, WHOLE_SHEET_COLS)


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
    alternatives: dict[tuple[int, int], tuple[str, str]]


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

    def scan_sheets(self) -> tuple[ScanSheet, ...]:
        """For fully ruled scans retain the original panel boundaries instead of stitching repeated headers."""
        import fitz
        from openpyxl import Workbook

        doc = self.reads.doc
        if doc.path.suffix.lower() != ".pdf":
            return ()
        manifest = self._copy_of(doc)[1]
        if not manifest.transcribed or any(not p.pair.grids for p in manifest.transcribed):
            return ()
        result = []
        with fitz.open(doc.path) as original:
            if set(manifest.pages).union(p.page for p in manifest.failed) != set(range(1, len(original) + 1)):
                return ()
            book = Workbook()
            book.remove(book.active)
            self.scope.bind_workbook(book, doc.file_version_id)
            for p in manifest.transcribed:
                page = original[p.page - 1]
                visible, _ = compare(*p.pair.readings)
                for index, grid in enumerate(p.pair.grids):
                    ws = book.create_sheet(f"第{p.page}页表{index + 1}")
                    _, columns, body = visible.tables[index]
                    for row in (columns, *body):
                        ws.append(row)
                    readings = [reading.tables[index] for reading in p.pair.readings]
                    sites = p.cell_sites(page, grid)
                    alternatives = {}
                    for top, left, bottom, right in grid.spans:
                        anchor = top + 1, left + 1
                        if bottom > top + 1 or right > left + 1:
                            ws.merge_cells(start_row=top + 1, start_column=left + 1, end_row=bottom, end_column=right)
                        a, b = ((table.rows[top - 1] if top else table.columns)[left] for table in readings)
                        if a and b:
                            alternatives[anchor] = a, b
                    result.append(ScanSheet(self.scope, ws, p.page, sites, alternatives))
        return tuple(result)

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
        if mapped is not None and self.transcribed_page(self.scope.version_for_worksheet(ws), mapped[0]):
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
            if self.transcribed_page(version, page):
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
            if read_original_text:
                import fitz

                with fitz.open(doc.path) as document:
                    original_page = document[page - 1]
                    original_page.set_rotation(0)
                    value = original_page.get_text(clip=fitz.Rect(bbox))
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
