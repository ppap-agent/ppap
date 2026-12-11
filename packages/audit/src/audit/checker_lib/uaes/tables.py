"""Read cells in UAES forms within the declared worksheet search bounds."""

import hashlib
import unicodedata
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

from documents.original import Original
from documents.pdf import PdfSpec
from documents.pdf.observations import workbook_cell_sources
from documents.table.address import ref

from audit.checker_lib.uaes.evidence import OriginalReads, Place
from audit.checker_lib.uaes.resources import WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS
from audit.clauses import CheckResult, PreparedProof, UnreadableOriginal, Verdict
from audit.contracts import AuditEvidence, AuditInput, EvidenceDiagnostic, EvidenceSource
from audit.engine.rule_engine import Cell, Decision, GuardStop, RuleContext, Sheet
from audit.engine.rule_engine.context import unable
from audit.engine.rule_engine.contracts import RuleResource
from audit.models import PdfBlock, PdfCell, PdfPage
from audit.proofs import ClauseProof, Undetermined, UnreadGap
from audit.tools.audit_ir import SourceCoverage
from audit.tools.batch import original_name, version_of
from audit.tools.compare import compact
from audit.tools.read import FormInputError, evidence_source, table_view
from audit.tools.scan_transcription import TRANSCRIBED, UNREADABLE, Manifest, page_span, readable_pdf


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
            self._readable[version] = readable_pdf(path) if path.suffix.lower() == ".pdf" else (str(path), Manifest())
        return self._readable[version]

    def _note_read(self, version: str, path: Path, name: str) -> None:
        if self._readable_of(version, path)[1].transcribed:
            self._transcribed.setdefault(version, "" if version == self.reads.doc.file_version_id else name)

    def readable_path(self, item: AuditInput | Original) -> str:
        """The file a PDF text reader opens for `item`: its readable copy when scanned pages were transcribed."""
        if isinstance(item, Original):
            version, path, name = item.file_version_id, item.path, item.path.name
        else:
            version, path, name = version_of(item), Path(item.file_url), original_name(item)
        self._note_read(version, path, name)
        return self._readable_of(version, path)[0]

    def transcribed_page(self, version: str, page: int) -> bool:
        return bool(version in self._readable and self._readable[version][1].page(page))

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
        metadata = item.file_metadata or {}
        expected = metadata.get("source_sha256") or metadata.get("sha256")
        if expected and hashlib.sha256(doc.content).hexdigest() != expected:
            raise FormInputError("related_original_changed")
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

    def cite(self, sheet: Any, row: int, column: int) -> EvidenceSource:
        ws = getattr(sheet, "ws", sheet)
        version = self.scope.version_for_worksheet(ws)
        doc, _ = self.originals[version]
        locator, value = cited_cell(self.scope, ws, row, column)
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
            locator = {"kind": "pdf_region", "page": page, "bbox": bbox, "coordinate_system": "pdf_points_unrotated"}
        source = evidence_source(version, locator, value)
        self.reads.include((source,))
        return source

    def finish_proof(self, proof: ClauseProof, *, priority: str | None = None) -> PreparedProof:
        evidence = self.reads.evidence
        diagnostics = list(self.conversion.diagnostics if self.conversion else ())
        strategies = list(self.conversion.conversion_strategies if self.conversion else ())
        prepared_format = self.conversion.prepared_format if self.conversion else evidence.prepared_format
        for coverage in self.related_reads:
            if receipt := coverage.conversion:
                for item in receipt.diagnostics:
                    note = item.model_copy(update={"message": f"《{coverage.name}》：{item.message}", "blocks_pass": False})
                    if note not in diagnostics:
                        diagnostics.append(note)
                strategies.extend(backend for backend in receipt.conversion_strategies if backend not in strategies)
        if proof.status == "PASS" and self.limitation:
            gap = UnreadGap(point_id="table-conversion-limitation", scope_label="原件表格转换", reason=self.limitation, sources=proof.cited_sources()[:5])
            proof = proof.model_copy(update={"outcomes": (Undetermined(gap=gap),)})
        if self._transcribed:
            reason_text = proof.derive_reason()
            if proof.status == "PASS" or proof.status == "NG" and UNREADABLE in reason_text:
                cited: dict[str, set[int]] = {}
                unreadable_sources: list[EvidenceSource] = []
                for source in proof.cited_sources():
                    if UNREADABLE in source.excerpt and source.file_version_id in self._transcribed and isinstance(source.locator, (PdfPage, PdfBlock, PdfCell)):
                        cited.setdefault(source.file_version_id, set()).add(source.locator.page)
                        if source not in unreadable_sources:
                            unreadable_sources.append(source)
                if not cited and UNREADABLE in reason_text:
                    cited = {version: {page.page for page in self._readable[version][1].transcribed if page.unreadable} for version in self._transcribed}
                    cited = {version: pages for version, pages in cited.items() if pages}
                if cited or UNREADABLE in reason_text:
                    where = "；".join(f"{self._where(version)}第{page_span(sorted(pages))}页" for version, pages in cited.items()) or "转写的"
                    read = reason_text.strip()
                    gap = UnreadGap(
                        point_id="scanned-page-unreadable",
                        scope_label=f"{where}扫描页",
                        reason="有看不清的格（机器两次转写不一致），需对照原件" + (f"。程序读到的情况：{read}" if read else ""),
                        sources=tuple(unreadable_sources),
                    )
                    proof = proof.model_copy(update={"outcomes": (Undetermined(gap=gap),)})
            notes = [f"{self._where(version)}第{page_span(self._readable[version][1].pages)}页是扫描页，内容由机器转写，请对照原件核实。" for version in self._transcribed]
            proof = proof.model_copy(update={"notes": (*proof.notes, *notes)})
            diagnostics.extend(EvidenceDiagnostic(code="scanned_page_transcribed", stage="visual", severity="info", message=text, blocks_pass=False) for text in notes)
        prepared = evidence.model_copy(
            update={
                "prepared_format": prepared_format,
                "diagnostics": tuple(diagnostics),
                "conversion_strategies": tuple(strategies),
            }
        )
        return PreparedProof(proof=proof, evidence=prepared, priority=priority)

    def finish(self, decision: CheckResult) -> Any:
        if isinstance(decision, PreparedProof):
            finished = self.finish_proof(decision.proof, priority=decision.priority)
            return finished if decision.evidence is None else replace(finished, evidence=decision.evidence)
        if isinstance(decision, ClauseProof):
            return self.finish_proof(decision)
        for _ in self.reads.sources:
            self.scope.record_execution()
        # Supplement the specifically cited facts with recorded native cell reads.
        # A converted workbook address must never be presented as a cell of a PDF.
        for version, sheet, row, column in self.scope.cell_reads():
            original, _layout = self.originals[version]
            if original.path.suffix.lower() != ".pdf" and len(self.reads.sources) < 100:
                location = {"kind": "xlsx_cell", "sheet": sheet, "cell": ref(row, column)}
                self.reads.record(location, self.scope.cell_excerpt(version, sheet, row, column), version)
        evidence = self.reads.evidence
        if self.conversion:
            primary_sources = (*evidence.sources, *self.conversion.sources)
            kinds = {source.kind for source in primary_sources}
            evidence = self.conversion.model_copy(update={"sources": primary_sources, "used": "both" if len(kinds) == 2 else next(iter(kinds), "none")})
        # Preserve each selected conversion receipt, including failed pages.
        # These are related documents: never replace the primary file format.
        sources = list(evidence.sources)
        diagnostics = list(evidence.diagnostics)
        strategies = list(evidence.conversion_strategies)
        for coverage in self.related_reads:
            if receipt := coverage.conversion:
                for source in receipt.sources:
                    if source not in sources:
                        sources.append(source)
                for item in receipt.diagnostics:
                    note = item.model_copy(update={"message": f"《{coverage.name}》：{item.message}", "blocks_pass": False})
                    if note not in diagnostics:
                        diagnostics.append(note)
                strategies.extend(backend for backend in receipt.conversion_strategies if backend not in strategies)
        kinds = {source.kind for source in sources}
        evidence = evidence.model_copy(
            update={"sources": tuple(sources), "diagnostics": tuple(diagnostics), "conversion_strategies": tuple(strategies), "used": "both" if len(kinds) == 2 else next(iter(kinds), "none")}
        )
        if decision.status == "PASS" and self.limitation:
            decision = replace(decision, status="UNABLE", reason=self.limitation)
        decision, evidence = self._transcription_basis(decision, evidence)
        return replace(decision, scope=self.scope, evidence=evidence)

    def _where(self, version: str) -> str:
        name = self._transcribed.get(version, "")
        return f"《{name}》" if name else ""

    def _transcription_basis(self, decision: Verdict, evidence: AuditEvidence) -> tuple[Verdict, AuditEvidence]:
        """A conclusion read from a cell the two transcriptions disagree on is not reached; every transcribed read is flagged.

        A pass needs every cited cell legible. A proven failure is not held back by an unclear cell elsewhere in its
        evidence, only by one its own reason relies on (product owner's general reading, 2026-12-04).
        """
        if not self._transcribed:
            return decision, evidence
        if decision.status == "PASS" or decision.status == "NG" and UNREADABLE in decision.reason:
            cited: dict[str, set[int]] = {}
            for source in evidence.sources:
                if UNREADABLE in source.excerpt and source.file_version_id in self._transcribed and isinstance(source.locator, (PdfPage, PdfBlock, PdfCell)):
                    cited.setdefault(source.file_version_id, set()).add(source.locator.page)
            if not cited and UNREADABLE in decision.reason:
                cited = {version: {page.page for page in self._readable[version][1].transcribed if page.unreadable} for version in self._transcribed}
                cited = {version: pages for version, pages in cited.items() if pages}
            if cited or UNREADABLE in decision.reason:
                where = "；".join(f"{self._where(version)}第{page_span(sorted(pages))}页" for version, pages in cited.items()) or "转写的"
                read = decision.reason.strip()
                decision = replace(decision, status="UNABLE", reason=f"{where}扫描页有看不清的格（机器两次转写不一致），需对照原件。" + (f"程序读到的情况：{read}" if read else ""))
        notes = [f"{self._where(version)}第{page_span(self._readable[version][1].pages)}页是扫描页，内容由机器转写，请对照原件核实。" for version in self._transcribed]
        note = "（" + "".join(notes) + "）"
        diagnostics = tuple(evidence.diagnostics) + tuple(EvidenceDiagnostic(code="scanned_page_transcribed", stage="visual", severity="info", message=text, blocks_pass=False) for text in notes)
        return replace(decision, reason=decision.reason.rstrip() + note), evidence.model_copy(update={"diagnostics": diagnostics})


@contextmanager
def open_tables(doc: Original, resource: RuleResource, layouts: tuple[PdfSpec, ...], names: tuple[str, ...] = ()) -> Iterator[TableFacts]:
    """Use the first readable layout containing a requested sheet and keep the selected source open."""
    with ExitStack() as opened:
        facts = None
        try:
            for layout in layouts:
                workbook, conversion, gap = opened.enter_context(table_view(doc, layout))
                if workbook is None and facts is None:
                    scope = RuleContext(None, None, resource, str(doc.path), file_version_id=doc.file_version_id)
                    facts = TableFacts(scope, OriginalReads(doc), gap or "原件未能读出表格。", conversion, {doc.file_version_id: (doc, layout)})
                if workbook is not None:
                    scope = RuleContext(None, workbook, resource, str(doc.path), file_version_id=doc.file_version_id)
                    scope.bind_workbook(workbook, doc.file_version_id)
                    facts = TableFacts(scope, OriginalReads(doc), gap, conversion, {doc.file_version_id: (doc, layout)})
                    if doc.path.suffix.lower() != ".pdf" or not names or any(scope.find_sheets(name, on_missing=Decision.IGNORE) for name in names):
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
    except GuardStop as stop:
        if stop.decision != Decision.NG:
            raise
        raise unable(f"工作表“{sheet.title}”中未能定位{name}的表头，检查程序未能读取，需人工复核。") from None
