"""Bind diagnostics to actual operands; failing to locate an optional annotation never changes a decision."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from hashlib import sha256
from typing import Any

import fitz
from documents.original import Original
from documents.table.address import ref

from audit.checker_lib.uaes.table_read import TableRead
from audit.checker_lib.uaes.tables import TableFacts
from audit.contracts import EvidenceSource
from audit.engine.rule_engine import GuardStop, Sheet
from audit.tools.read import evidence_source


def cell_site(read: TableRead | TableFacts, sheet: Sheet, row: int, column: int | None) -> EvidenceSource | None:
    """Cite the merged native anchor or mapped original PDF region, not a conversion address."""
    if column is None:
        return None
    try:
        facts = read if isinstance(read, TableFacts) else read.facts
        return facts.cite(sheet, row, column)
    except GuardStop:
        return None


def examined_range(read: TableRead | TableFacts, sheet: Sheet, top: int, left: int, bottom: int, right: int) -> EvidenceSource | None:
    """Identify a native range the caller already examined. Geometry alone does not prove absence.

    A PDF original has no cells: the range is the one original page its mapped cells were converted from (evidence of a
    PDF is located by page). A range over several pages, or none of whose cells were mapped back, has no site."""
    facts = read if isinstance(read, TableFacts) else read.facts
    version = facts.scope.version_for_worksheet(sheet.ws)
    doc, _ = facts.originals[version]
    if doc.path.suffix.lower() == ".pdf":
        pages = {facts.page_of(sheet.ws, row, column) for row in range(top, bottom + 1) for column in range(left, right + 1)} - {None}
        (page,) = pages if len(pages) == 1 else (None,)
        site = None if page is None else evidence_source(doc.file_version_id, {"kind": "pdf_page", "page": page}, "")
    else:
        site = native_range_site(doc, sheet.title, top, left, bottom, right)
    if site is not None:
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
    key = "\0".join(source.locator for source in sources)
    return f"{name}:{sha256(key.encode()).hexdigest()[:16]}" if key else name
