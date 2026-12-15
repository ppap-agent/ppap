"""Bind diagnostics to actual operands; failing to locate an optional annotation never changes a decision."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Sequence
from typing import Any

import fitz
from documents.original import Original
from documents.table.address import ref
from documents.table.reader import visual_region

from audit.checker_lib.uaes.table_read import TableRead
from audit.checker_lib.uaes.tables import TableFacts
from audit.checker_lib.uaes.workbook_drawings import drawing_regions, native_text_table
from audit.contracts import EvidenceSource
from audit.engine.rule_engine import ReadAbort, Sheet
from audit.models import ExcelRange
from audit.tools.read import evidence_source


def cell_site(read: TableRead | TableFacts, sheet: Sheet, row: int, column: int | None) -> EvidenceSource | None:
    """Cite the merged native anchor or mapped original PDF region, not a conversion address."""
    if column is None:
        return None
    try:
        facts = read if isinstance(read, TableFacts) else read.facts
        return facts.cite(sheet, row, column)
    except ReadAbort:
        return None


def examined_range(read: TableRead | TableFacts, sheet: Sheet, top: int, left: int, bottom: int, right: int) -> EvidenceSource | None:
    """Identify a native range the caller already examined. Geometry alone does not prove absence.

    A PDF original has no site: its converted cells never hold the text printed outside the table grid, so a page
    cannot witness that a field or column is missing."""
    facts = read if isinstance(read, TableFacts) else read.facts
    version = facts.scope.version_for_worksheet(sheet.ws)
    doc, _ = facts.originals[version]
    site = native_range_site(doc, sheet.title, top, left, bottom, right)
    if site is not None:
        facts.reads.include((site,))
    return site


def textbox_sites(doc: Original, sheet: str, *, first: int, last: int) -> Iterator[EvidenceSource]:
    """A floating label belongs to its drawing region, never to the cell under it."""
    reader = native_text_table(doc, sheet)
    if reader is None:
        return
    for graphic in reader.table.get("visual_evidence", ()):
        text = graphic.get("textbox_text")
        region = visual_region(graphic)
        if text and region and first <= region[0] <= region[2] <= last:
            area = ExcelRange(sheet=sheet, start=ref(*region[:2]), end=ref(*region[2:]))
            yield evidence_source(doc.file_version_id, area, text, visual=True)


def drawing_rows(doc: Original, sheet: str, height: int, width: int, *, excluded: tuple[range, frozenset[int]] = (range(0), frozenset())) -> set[tuple[int, int]] | None:
    """Return every row band a graphic can occupy outside an explicitly excluded body."""
    boxes = drawing_regions(doc, sheet, height, width)
    if boxes is None:
        return None
    body, columns = excluded
    return {(top, bottom) for top, left, bottom, right in boxes if not (body.start < top <= bottom < body.stop and all(c in columns for c in range(left, right + 1)))}


def readable_text(doc: Original, sheet: str, top: int, bottom: int) -> bool:
    """A second view accounts for floating graphics, never a cell with an unknown value."""
    from openpyxl.utils.cell import coordinate_to_tuple

    reader = native_text_table(doc, sheet)
    return bool(reader and all(cell["state"] == "known" for key, cell in reader.table["cells"].items() if top <= coordinate_to_tuple(key)[0] <= bottom))


def checked_text_range(read: TableRead | TableFacts, sheet: Sheet, top: int, left: int, bottom: int, right: int) -> EvidenceSource | None:
    """A native range can support a negative text search only after every original cell was readable."""
    facts = read if isinstance(read, TableFacts) else read.facts
    version = facts.scope.version_for_worksheet(sheet.ws)
    doc, _ = facts.originals[version]
    site = native_range_site(doc, sheet.title, top, left, bottom, right)
    if site is None or (reader := native_text_table(doc, sheet.title)) is None:
        return None
    try:
        if any(reader.cell(row, col)["state"] != "known" for row in range(top, bottom + 1) for col in range(left, right + 1)):
            return None
    except ValueError:
        return None
    facts.reads.include((site,))
    return site


def native_range_site(doc: Original, sheet: str, top: int, left: int, bottom: int, right: int) -> EvidenceSource | None:
    """Locate a rectangle already searched by a reader, never a conversion worksheet."""
    if doc.path.suffix.lower() not in {".xls", ".xlsx", ".xlsm"} or not (0 < top <= bottom and 0 < left <= right):
        return None
    return evidence_source(doc.file_version_id, {"kind": "xlsx_range", "sheet": sheet, "start": ref(top, left), "end": ref(bottom, right)}, "")


def native_pdf_locator(page: fitz.Page, bounds: Sequence[float] | fitz.Rect | None = None) -> dict[str, Any]:
    """Use a real original-page rectangle only when its unrotated coordinates can be verified."""
    page_ref = {"kind": "pdf_page", "page": page.number + 1}
    if page.rotation or bounds is None:
        return page_ref
    box = fitz.Rect(bounds)
    if not box.is_valid or box.is_empty or not page.rect.contains(box):
        return page_ref
    return {**page_ref, "kind": "pdf_region", "bbox": list(box), "coordinate_system": "pdf_points_unrotated"}


def sites(*sources: EvidenceSource | None) -> tuple[EvidenceSource, ...]:
    """All named operands are required. A missing location must not silently drop one side."""
    if not sources or any(source is None for source in sources):
        return ()
    return tuple(source for i, source in enumerate(sources) if source is not None and source not in sources[:i])


def occurrence(name: str, sources: Iterable[EvidenceSource]) -> str:
    """Keep repeated obligations distinct and the same place stable if a written value is corrected."""
    places = [(source.file_version_id, *source.locator.model_dump().values()) for source in sources]
    return f"{name}:{json.dumps(places, ensure_ascii=False, separators=(',', ':'))}" if places else name
