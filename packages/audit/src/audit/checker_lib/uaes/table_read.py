"""Source-scoped operations on frozen table originals. No clause or customer decision is dispatched here."""

from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass
from typing import Any, Literal, TypeVar

from documents.files.text_rows import scanned_pages
from documents.original import Original
from documents.pdf import PdfSpec
from documents.pdf.observations import graphic_inside

from audit.checker_lib.excel import load_workbook
from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.resources import WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS
from audit.checker_lib.uaes.tables import TableFacts, open_tables
from audit.checker_lib.uaes.workbook_drawings import drawing_regions
from audit.contracts import AuditInput, EvidenceSource, GroupContextInput
from audit.engine.rule_engine import RuleContext, Sheet
from audit.engine.rule_engine.contracts import RuleResource
from audit.engine.rule_engine.fluent import Row
from audit.tools.audit_ir import FieldFact, read_field


@dataclass(frozen=True)
class MissingDocument:
    document: str
    part: str | None


@dataclass(frozen=True)
class DocumentPart:
    document: str
    part: str
    actual: str
    source: EvidenceSource


class TableRead:
    """One invocation, its submitted originals, and their evidence. Never share observations across clauses."""

    def __init__(self, doc: Original, batch: GroupContextInput, facts: TableFacts) -> None:
        self.doc, self.batch, self.facts = doc, batch, facts
        self.scope = facts.scope
        self.target = batch.by_audit_id[doc.file_version_id]
        self._formulas: dict[str, Any] = {}
        self.documents: list[MissingDocument | DocumentPart] = []
        self._drawings: dict[tuple[str, str], set[tuple[int, int, int, int]] | None] = {}

    def batch_files(self, *kinds: str) -> list[AuditInput]:
        return list({item.audit_id: item for kind in kinds for item in self.batch.get_files_by_type(kind) if item.audit_id != self.target.audit_id}.values())

    def reading(self, item: AuditInput, layouts: tuple[PdfSpec, ...], names: tuple[str, ...] = ()) -> AbstractContextManager[RuleContext]:
        return self.facts.reading(item, layouts, names)

    def cite(self, sheet: Any, row: int, column: int) -> None:
        self.facts.cite(sheet, row, column)

    def field(self, row: Row, role: str) -> FieldFact:
        """Read only the selected column. The physical header and merged value anchor both survive."""
        return read_field(row, role, cite=self.facts.cite, uncomputed=self.uncomputed)

    def page_region(self, sheet: Sheet, row: int, column: int) -> tuple[int, list[float]] | None:
        """Locate the merged anchor in the source PDF, never use a converted workbook address as PDF evidence."""
        return self.facts.pdf_cell(sheet.ws, row, column)[0]

    def sheet_drawings(self, sheet: Sheet) -> set[tuple[int, int, int, int]] | None:
        """One native inventory per original and worksheet. An unresolved footprint cannot prove a field empty."""
        version = self.scope.version_for_worksheet(sheet.ws)
        key = version, sheet.title
        if key not in self._drawings:
            original, _ = self.facts.originals[version]
            self._drawings[key] = drawing_regions(original, sheet.title, WHOLE_SHEET_ROWS, WHOLE_SHEET_COLS)
        return self._drawings[key]

    def drawn(self, sheet: Sheet, row: int, column: int) -> bool | None:
        version = self.scope.version_for_worksheet(sheet.ws)
        original, _ = self.facts.originals[version]
        if original.path.suffix.lower() == ".pdf":
            region, tolerance = self.facts.pdf_cell(sheet.ws, row, column)
            return None if region is None else graphic_inside(str(original.path), *region, tolerance)

        regions = self.sheet_drawings(sheet)
        if not regions:
            return None if regions is None else False
        merged = self.scope.ops.get_detailed_merge_info(sheet.ws, row, column)
        top, left, bottom, right = (merged.min_row, merged.min_col, merged.max_row, merged.max_col) if merged else (row, column, row, column)
        return any(y0 <= bottom and top <= y1 and x0 <= right and left <= x1 for y0, x0, y1, x1 in regions)

    def uncomputed(self, sheet: Sheet, row: int, column: int) -> bool:
        version = self.scope.version_for_worksheet(sheet.ws)
        original, _ = self.facts.originals[version]
        if original.path.suffix.lower() not in {".xlsx", ".xlsm"}:
            return False
        if version not in self._formulas:
            self._formulas[version] = load_workbook(str(original.path), formulas=True)
        merged = self.scope.ops.get_detailed_merge_info(sheet.ws, row, column)
        if merged:
            row, column = merged.min_row, merged.min_col
        return self._formulas[version][sheet.title].cell(row, column).data_type == "f"

    def unread_pages(self, item: AuditInput | None = None) -> list[int]:
        """Pages of this file (or `item`) still without a text layer: scanned pages the vision model could not transcribe."""
        return scanned_pages(self.facts.readable_path(item or self.target))

    def readable_path(self, item: AuditInput | None = None) -> str:
        """The file a PDF text reader opens for this file (or `item`); scanned pages transcribed into it are noted in the basis."""
        return self.facts.readable_path(item or self.target)

    def need(self, document: str, *, part: str | None = None) -> None:
        self.documents.append(MissingDocument(document, part))

    def wrong_documents(self, document: str, part: str, found: Iterable[tuple[str, EvidenceSource]]) -> None:
        self.documents.extend(DocumentPart(document, part, value, source) for value, source in found)

    def searched_sources(self) -> tuple[EvidenceSource, ...]:
        """What this read cited, with the page receipts of every table conversion it relied on (its own file and each related one)."""
        receipts = (self.facts.conversion, *(coverage.conversion for coverage in self.facts.related_reads))
        return tuple(dict.fromkeys((*self.facts.reads.sources, *(source for receipt in receipts if receipt is not None for source in receipt.sources))))

    def close(self) -> None:
        for book in self._formulas.values():
            book.close()


_T = TypeVar("_T", bound=TableRead)


def read_tables(
    reader_type: type[_T], resource: RuleResource, layouts: tuple[PdfSpec, ...], names: tuple[str, ...] = (), *, pdf: Literal["tables", "pages", "tables_or_pages"] = "tables"
) -> Callable[[Original, GroupContextInput], AbstractContextManager[_T]]:
    """Bind the input layout once; open and close a fresh evidence scope whenever its clause runs."""

    @contextmanager
    def read(doc: Original, batch: GroupContextInput) -> Iterator[_T]:
        with ExitStack() as cleanup:
            is_pdf = doc.path.suffix.lower() == ".pdf"
            if is_pdf and pdf == "pages":
                # Read original pages directly: table conversion is neither evidence for nor a prerequisite of a native-page read.
                scope = RuleContext(None, None, resource, str(doc.path), file_version_id=doc.file_version_id)
                facts = TableFacts(scope, OriginalReads(doc), "", None, {})
            else:
                facts = cleanup.enter_context(open_tables(doc, resource, layouts, names))
                if is_pdf and pdf == "tables_or_pages" and facts.scope.workbook is None:
                    # The declared fallback has no table at all. Only original-page observations can establish a positive verdict;
                    # a partial conversion, when used, retains its normal coverage limitation.
                    facts.limitation = ""
                    facts.conversion = None
            reader = reader_type(doc, batch, facts)
            cleanup.callback(reader.close)
            yield reader

    return read
