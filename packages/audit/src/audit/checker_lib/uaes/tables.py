"""Read cells in UAES forms within the declared worksheet search bounds."""

import hashlib
import unicodedata
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from documents.original import Original
from documents.pdf import PdfSpec
from documents.pdf.observations import workbook_cell_sources
from documents.table.address import ref

from audit.checker_lib.uaes.evidence import OriginalReads, Place
from audit.checker_lib.uaes.resources import WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS
from audit.clauses import UnreadableOriginal, Verdict
from audit.contracts import AuditEvidence, AuditInput
from audit.engine.rule_engine import Cell, Decision, GuardStop, RuleContext, Sheet
from audit.engine.rule_engine.context import unable
from audit.engine.rule_engine.contracts import RuleResource
from audit.tools.batch import original_name, version_of
from audit.tools.compare import compact
from audit.tools.read import FormInputError, table_view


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
    page_cells: dict = field(default_factory=dict)

    @contextmanager
    def reading(self, item: AuditInput, layouts: tuple[PdfSpec, ...], names: tuple[str, ...] = (), *, allow_empty_pdf: bool = False) -> Iterator[RuleContext]:
        version = version_of(item)
        doc = Original(version, Path(item.file_url))
        metadata = item.file_metadata or {}
        expected = metadata.get("source_sha256") or metadata.get("sha256")
        if expected and hashlib.sha256(doc.content).hexdigest() != expected:
            raise FormInputError("related_original_changed")
        with open_tables(doc, self.scope.resource, layouts, names) as related:
            if related.scope.workbook is None and not (allow_empty_pdf and doc.path.suffix.lower() == ".pdf"):
                raise unable(f"关联原件“{original_name(item)}”未能读出表格。")
            self.originals.update(related.originals)
            with self.scope.reading(related.scope.workbook, version):
                yield self.scope

    def named(self, place: str) -> str:
        if isinstance(place, Place) and place.cell is not None:
            self.cite(*place.cell)
        return str(place)

    def cite(self, sheet: Any, row: int, column: int) -> None:
        ws = getattr(sheet, "ws", sheet)
        version = self.scope.version_for_worksheet(ws)
        doc, layout = self.originals[version]
        locator, value = cited_cell(self.scope, ws, row, column)
        if doc.path.suffix.lower() == ".pdf":
            if version not in self.page_cells:
                self.page_cells[version], _ = workbook_cell_sources(str(doc.path), layout, ws.parent)
            anchor = ws[locator["cell"]]
            sheet_index = ws.parent.worksheets.index(ws)
            mapped = self.page_cells[version].get((sheet_index, anchor.row, anchor.column))
            if mapped is None:
                raise unable("未能将比对字段定位到 PDF 原页，需复核原件。")
            page, bbox = mapped
            locator = {"kind": "pdf_region", "page": page, "bbox": bbox, "coordinate_system": "pdf_points_unrotated"}
        self.reads.record(locator, value, version)

    def finish(self, decision: Verdict) -> Verdict:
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
            sources = (*evidence.sources, *self.conversion.sources)
            kinds = {source.kind for source in sources}
            evidence = self.conversion.model_copy(update={"sources": sources, "used": "both" if len(kinds) == 2 else next(iter(kinds), "none")})
        if decision.status == "PASS" and self.limitation:
            decision = Verdict("UNABLE", decision.reason + "；" + self.limitation, None)
        return replace(decision, scope=self.scope, evidence=evidence)


@contextmanager
def open_tables(doc: Original, resource: RuleResource, layouts: tuple[PdfSpec, ...], names: tuple[str, ...] = ()) -> Iterator[TableFacts]:
    """Use the first readable layout containing a requested sheet and keep the selected source open."""
    with ExitStack() as opened:
        facts = None
        try:
            for layout in layouts:
                workbook, conversion, gap = opened.enter_context(table_view(doc, layout))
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
