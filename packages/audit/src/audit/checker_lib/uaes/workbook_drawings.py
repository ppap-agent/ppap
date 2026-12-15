"""Locate native worksheet cells and every drawing that could supply a field's value."""

from collections.abc import Iterable, Sequence

from documents.original import Original
from documents.table.reader import EvidenceBudget, TableReader, visual_region


def native_text_table(doc: Original, sheet_name: str) -> TableReader | None:
    """Read cells and their overlapping drawings from the original worksheet."""
    if doc.path.suffix.lower() not in {".xls", ".xlsx", ".xlsm"}:
        return None
    try:
        table = next((t for t in doc.snapshot.get("tables", ()) if t["id"] == sheet_name), None)
        return TableReader(table, EvidenceBudget()) if table is not None else None
    except (ValueError, OSError):
        return None


def drawing_regions(doc: Original, sheet: str, height: int, width: int) -> set[tuple[int, int, int, int]] | None:
    """Return every possible graphic footprint, or None if the view could omit an object."""
    reader = native_text_table(doc, sheet)
    if not reader or reader.table.get("hidden_rows") or reader.table.get("hidden_columns"):
        return None
    regions: Iterable[Sequence[int] | None]
    if doc.path.suffix.lower() == ".xls":
        import xlrd

        from audit.checker_lib.uaes.flowchart import placed_drawings

        # The XLS snapshot carries cached cell values only. Check native visibility
        # and OfficeArt anchors before accepting the converted print view.
        original = xlrd.open_workbook(file_contents=doc.content, formatting_info=True).sheet_by_name(sheet)
        if original.visibility or any(row.hidden for row in original.rowinfo_map.values()) or any(col.hidden for col in original.colinfo_map.values()):
            return None
        regions = (drawing.place for drawing in placed_drawings(str(doc.path), sheet))
    else:
        graphics = reader.table.get("visual_evidence", ())
        for graphic in graphics:
            # A linked picture's anchor survives even when the file contains no pixels to print.
            if any(r.get("state") == "external_unavailable" and not r.get("cached_by") for r in graphic.get("references", ())):
                return None
        regions = (visual_region(graphic) for graphic in graphics)
    boxes = set()
    for region in regions:
        if region is None:
            return None
        top, left, bottom, right = region
        if not (1 <= top <= bottom <= height and 1 <= left <= right <= width):
            return None
        boxes.add((top, left, bottom, right))
    return boxes
