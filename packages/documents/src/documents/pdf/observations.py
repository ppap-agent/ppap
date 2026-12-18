"""Observe original PDF pages and grids in page coordinates."""

from __future__ import annotations

import functools
import math
import unicodedata
from bisect import bisect_left, bisect_right
from pathlib import Path
from typing import Any

from documents.files.printed import line_rectangles, printed_text_blocks
from documents.read_limits import ReadLimits, within
from documents.table.address import ref

# A path whose every segment is horizontal or vertical is a table ruling, cell border,
# underline or shading; anything else (a slanted stroke, a curve) is a mark. A segment
# counts as horizontal/vertical when it leaves the axis by at most 0.5 pt or by 1 degree
# (producers emit long rulings slightly skewed; a drawn mark is clearly slanted).
_RULING_AXIS_TOLERANCE = 0.5
_RULING_AXIS_SLOPE = math.tan(math.radians(1.0))


def is_table_ruling(drawing: dict[str, Any]) -> bool:
    """True for a path made only of axis-aligned lines and rectangles (grid, borders, shading)."""
    for item in drawing.get("items") or ():
        operator = item[0]
        if operator == "re":
            continue
        if operator == "l":
            segments = [(item[1], item[2])]
        elif operator == "qu":
            quad = item[1]
            segments = [(quad.ul, quad.ur), (quad.ur, quad.lr), (quad.lr, quad.ll), (quad.ll, quad.ul)]
        else:
            return False
        if not all(_axis_aligned(start, end) for start, end in segments):
            return False
    return True


def _axis_aligned(start: Any, end: Any) -> bool:
    short, long = sorted((abs(float(end.x) - float(start.x)), abs(float(end.y) - float(start.y))))
    return short <= max(_RULING_AXIS_TOLERANCE, _RULING_AXIS_SLOPE * long)


def native_form_text(page: Any, *, printed_labels: bool = False, unread_regions: list[Any] | None = None) -> str | None:
    """Read native form text. When requested, collect all graphic regions a printed-label search still needs to inspect."""
    import fitz
    from pymupdf.table import DEFAULT_SNAP_TOLERANCE

    obscured: list[fitz.Rect] = []
    text = "".join(block[4] for block in printed_text_blocks(page, obscured=obscured))
    if obscured:
        if unread_regions is None:
            return None
        unread_regions.extend(obscured)
    empty = not text.strip()
    if (empty and not printed_labels) or any(unicodedata.category(c) in {"Co", "Cn"} or c == "�" for c in text):
        return None
    if page.rotation or page.cropbox_position != fitz.Point(0, 0) or page.first_annot or page.first_widget:
        return None
    if any(kind == "fill-shade" or (empty and kind in {"fill-text", "stroke-text"}) for kind, _ in page.get_bboxlog()):
        return None
    images = page.get_image_info()
    if images:
        if unread_regions is None:
            return None
        unread_regions.extend(fitz.Rect(image["bbox"]) for image in images)
    paths = page.get_drawings()
    if not paths:
        return text

    def filled_block(path: dict[str, Any]) -> bool:
        return path.get("type") == "f" and len(path["items"]) == 1 and path["items"][0][0] == "re" and min(path["rect"].width, path["rect"].height) > DEFAULT_SNAP_TOLERANCE

    # A coloured rectangle cannot provide the grid that certifies its own four edges.
    # TableFinder.cells also retains ruled cells on pages with no printed words.
    if printed_labels:
        rulings = [path for path in paths if not filled_block(path)]
        cells = page.find_tables(paths=rulings).cells if rulings else []
    else:
        cells = [cell for table in page.find_tables(paths=paths).tables for cell in table.cells if cell]
    backgrounds: list[fitz.Rect] = []
    uncertain_paths: list[dict[str, Any]] = []
    for path in paths:
        box = path["rect"]
        if not path["items"] or not is_table_ruling(path):
            if unread_regions is None:
                return None
            uncertain_paths.append(path)
            continue
        white_rectangle = len(path["items"]) == 1 and path["items"][0][0] == "re" and all(color is None or min(color) == 1 for color in (path["color"], path["fill"]))
        # White marks on a previously painted cell background can be lettering.
        if white_rectangle and not any(_intersects(box, background) for background in backgrounds):
            continue
        if printed_labels and not empty and filled_block(path) and any(all(abs(a - b) <= DEFAULT_SNAP_TOLERANCE for a, b in zip(box, cell, strict=True)) for cell in cells):
            if not white_rectangle:
                backgrounds.append(box)
            continue
        if cells and max(min(box.width, box.height), path.get("width") or 0) <= DEFAULT_SNAP_TOLERANCE and max(box.width, box.height) > DEFAULT_SNAP_TOLERANCE:
            if printed_labels and _covered_by_grid_edges(box, cells, DEFAULT_SNAP_TOLERANCE):
                continue
            if not printed_labels and (
                box.height <= box.width or any(min(abs(x - (box.x0 + box.x1) / 2) for x in (cell[0], cell[2])) <= DEFAULT_SNAP_TOLERANCE and cell[1] <= box.y1 and cell[3] >= box.y0 for cell in cells)
            ):
                continue
        if unread_regions is None:
            return None
        uncertain_paths.append(path)
    if uncertain_paths and unread_regions is not None:
        cells_and_rules = _native_input_cell_paths(page, paths) if printed_labels and not images else set()
        for path in uncertain_paths:
            if path["seqno"] not in cells_and_rules:
                margin = max(1, path.get("width") or 0)
                unread_regions.append(path["rect"] + (-margin, -margin, margin, margin))
    return text


def _native_input_cell_paths(page: Any, paths: list[dict[str, Any]]) -> set[int]:
    """Recognize filled input cells with printed values and a full-width bottom rule, even when their sides are open."""
    import fitz

    # All paint must be accounted for. In particular, white vector letters on a coloured field must not disappear.
    if not all(p["type"] == "f" and p["fill_opacity"] == 1 and len(p["items"]) == 1 and p["items"][0][0] == "re" for p in paths):
        return set()
    clips: list[fitz.Rect] = []
    unclipped: set[int] = set()
    for item in page.get_drawings(extended=True):
        clips = clips[: item["level"]]
        if item["type"] == "clip" and len(item["items"]) == 1 and item["items"][0][0] == "re":
            clips.append(item["scissor"])
        elif item["type"] != "f":
            return set()
        elif all(area.contains(item["rect"]) for area in clips):
            unclipped.add(item["seqno"])
    spans = page.get_texttrace()
    if not spans:
        return set()
    first_text, last_text = min(s["seqno"] for s in spans), max(s["seqno"] for s in spans)
    ink = [fitz.Rect(s["bbox"]) for s in spans if s["type"] == 0 and s["opacity"] == 1 and any(chr(c[0]).strip() for c in s["chars"])]
    panels = [p for p in paths if p["seqno"] < first_text and p["seqno"] in unclipped]
    rules = [p for p in paths if p["seqno"] > last_text and p["seqno"] in unclipped and 0 < p["rect"].height < p["rect"].width]
    established: set[int] = set()
    for rule in rules:
        edge = rule["rect"]
        tol = edge.height
        for panel in panels:
            box = panel["rect"]
            if panel["fill"] == rule["fill"] or not box.width > box.height > 4 * tol or max(abs(edge.x0 - box.x0), abs(edge.x1 - box.x1), abs(edge.y1 - box.y1)) > tol:
                continue
            # A native label in the adjoining tile and a native value above the line identify this as one row of fields.
            interior = fitz.Rect(box.x0, box.y0, box.x1, edge.y0)
            if not any(interior.contains(text) for text in ink):
                continue
            adjacent = [
                q["rect"]
                for q in panels
                if q["fill"] != panel["fill"] and max(abs(q["rect"].y0 - box.y0), abs(q["rect"].y1 - box.y1)) <= tol and min(abs(q["rect"].x1 - box.x0), abs(q["rect"].x0 - box.x1)) <= tol
            ]
            if not any(neighbour.contains(text) for neighbour in adjacent for text in ink):
                continue
            # No other painted rectangle may enter the interior of the field; adjacent edges may overlap by one ruling.
            center = fitz.Rect(box.x0 + tol, box.y0 + tol, box.x1 - tol, edge.y0)
            if any(p is not panel and p is not rule and (center.intersects(p["rect"]) or box.contains(p["rect"])) for p in paths):
                continue
            if any(edge.intersects(text) for text in ink):
                continue
            established.update((panel["seqno"], rule["seqno"]))
    return established


def _covered_by_grid_edges(box: Any, cells: list[Any], tolerance: float) -> bool:
    """A grid ruling follows one or more cell edges over its entire length."""
    axis = 0 if box.height > box.width else 1
    along = 1 - axis
    center = (box[axis] + box[axis + 2]) / 2
    edges = sorted((cell[along], cell[along + 2]) for cell in cells if min(abs(center - cell[axis]), abs(center - cell[axis + 2])) <= tolerance)
    end = box[along]
    for start, stop in edges:
        if start > end + tolerance:
            break
        end = max(end, stop)
    return end >= box[along + 2] - tolerance


def _finite(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def valid_pdf_bbox(bbox: Any, width: Any, height: Any) -> bool:
    return (
        isinstance(bbox, list)
        and len(bbox) == 4
        and all(_finite(value) for value in bbox)
        and _finite(width)
        and _finite(height)
        and 0 <= bbox[0] < bbox[2] <= width
        and 0 <= bbox[1] < bbox[3] <= height
    )


class _UnresolvedGrid(ValueError):
    """A page's line reconstruction cannot establish usable cell coordinates."""


def _intersects(a: Any, b: Any) -> bool:
    return max(a[0], b[0]) < min(a[2], b[2]) and max(a[1], b[1]) < min(a[3], b[3])


_Corners = frozenset[tuple[float, float]]


def _stroke_corners(drawings: list[dict[str, Any]]) -> _Corners:
    """Endpoints shared by horizontal and vertical strokes in the original drawing."""
    horizontal: set[tuple[float, float]] = set()
    vertical: set[tuple[float, float]] = set()
    for path in drawings:
        for item in path["items"]:
            if item[0] != "l":
                continue
            start, end = item[1], item[2]
            if start == end:
                continue
            if start.y == end.y:
                horizontal.update((tuple(start), tuple(end)))
            elif start.x == end.x:
                vertical.update((tuple(start), tuple(end)))
    return frozenset(horizontal & vertical)


def _line_inside(start: Any, end: Any, cell: list[float], tolerance: float, corners: _Corners = frozenset()) -> bool:
    """Intersect a segment with the open cell, excluding grid-boundary strokes."""
    for axis in (0, 1):
        if start[axis] != end[axis] or not any(abs(start[axis] - cell[edge]) <= tolerance for edge in (axis, axis + 2)):
            continue
        along = 1 - axis
        first, last = sorted((start, end), key=lambda p: p[along])
        # Only an actual corner can explain a shortfall at a reconstructed outer edge.
        left = tolerance if tuple(first) in corners else 0
        right = tolerance if tuple(last) in corners else 0
        if first[along] <= cell[along] + left and last[along] >= cell[along + 2] - right:
            return False
    low, high = 0.0, 1.0
    for axis in (0, 1):
        delta = end[axis] - start[axis]
        if delta == 0:
            if not cell[axis] < start[axis] < cell[axis + 2]:
                return False
        else:
            first, last = sorted(((cell[axis] - start[axis]) / delta, (cell[axis + 2] - start[axis]) / delta))
            low, high = max(low, first), min(high, last)
    return low < high


def _rectangle_inside(rect: Any, cell: list[float], tolerance: float, *, filled: bool, stroked: bool) -> bool:
    # A rectangle surrounding the entire cell is a border / uniform background.
    # This is a geometric distinction, independent of colour and field meaning.
    if rect[0] <= cell[0] + tolerance and rect[1] <= cell[1] + tolerance and rect[2] >= cell[2] - tolerance and rect[3] >= cell[3] - tolerance:
        return False
    # Exported table rules can be filled thin rectangles rather than strokes.
    # Require a full edge; crossing only one corner does not establish a rule.
    half_border = 1.5 * tolerance
    for axis in (0, 1):
        along = 1 - axis
        thickness = rect[axis + 2] - rect[axis]
        center = (rect[axis] + rect[axis + 2]) / 2.0
        on_edge = any(
            max(abs(rect[axis] - cell[edge]), abs(rect[axis + 2] - cell[edge])) <= tolerance or (thickness <= 3.0 * tolerance and abs(center - cell[edge]) <= tolerance) for edge in (axis, axis + 2)
        )
        if not on_edge:
            continue
        if rect[along] <= cell[along] + half_border and rect[along + 2] >= cell[along + 2] - half_border:
            return False
        # A collinear border of the adjoining cell can meet this cell's corner within half a border thickness.
        inside_along = min(rect[along + 2], cell[along + 2]) - max(rect[along], cell[along])
        if filled and 0 < inside_along <= half_border and (rect[along + 2] - rect[along]) > 3.0 * tolerance:
            return False
    # A neighbour's background or rule can spill over a shared edge: it enters by a sliver and reaches well beyond it.
    # A thin bar straddling a reconstructed boundary is neither cell's spill and stays a mark in both.
    for axis in (0, 1):
        inside = min(rect[axis + 2], cell[axis + 2]) - max(rect[axis], cell[axis])
        if filled and 0 < inside <= tolerance and (rect[axis + 2] - rect[axis]) - inside > tolerance:
            return False
    if filled and _intersects(rect, cell):
        return True
    # A fill-only rectangle draws no outline: its edges are not strokes.
    corners = ((rect[0], rect[1]), (rect[2], rect[1]), (rect[2], rect[3]), (rect[0], rect[3]))
    return stroked and any(_line_inside(corners[index], corners[(index + 1) % 4], cell, tolerance) for index in range(4))


def _vector_inside(path: dict[str, Any], cell: list[float], tolerance: float, corners: _Corners) -> bool:
    """Keep unexplained path geometry; never infer a graphic's business meaning."""
    items, filled = path["items"], path.get("fill") is not None
    # Exported grids fill their rules as one path of thin rectangles drawn with lines: judge each as a rectangle.
    if filled and (rectangles := line_rectangles(items)) is not None:
        stroked = path.get("color") is not None
        return any(_rectangle_inside(rect, cell, tolerance, filled=True, stroked=stroked) for rect in rectangles)
    # General fills can cover a cell even when every contour is outside it.
    # Only axis-aligned rectangle fills have the background exception above.
    if filled and any(item[0] != "re" for item in items) and _intersects(path["rect"], cell):
        return True
    first = last = None
    for item in items:
        kind = item[0]
        if kind == "re":
            if _rectangle_inside(item[1], cell, tolerance, filled=filled, stroked=path.get("color") is not None):
                return True
        elif kind == "l":
            if _line_inside(item[1], item[2], cell, tolerance, corners):
                return True
            if last != item[1]:
                first = item[1]
            last = item[2]
        elif kind == "c":
            # The control hull contains the curve. Ambiguous intersections stay
            # unknown rather than treating an unparsed curve as blank evidence.
            points = item[1:]
            bounds = [min(point.x for point in points), min(point.y for point in points), max(point.x for point in points), max(point.y for point in points)]
            if _intersects(bounds, cell):
                return True
            if last != points[0]:
                first = points[0]
            last = points[-1]
        elif kind == "qu":
            quad = item[1]
            points = (quad.ul, quad.ur, quad.lr, quad.ll)
            if any(_line_inside(points[index], points[(index + 1) % 4], cell, tolerance) for index in range(4)):
                return True
        elif _intersects(path["rect"], cell):
            return True
    return bool(path.get("closePath") and first is not None and last is not None and _line_inside(last, first, cell, tolerance))


def converted_cell_sources(extraction: Any) -> dict[tuple[int, int, int], tuple[int, list[float]]]:
    """(sheet index, row, column) of each converted workbook cell -> (page number, cell bbox) on its original page."""
    from documents.pdf._stitch import _build_boundary_index_map, _remap_cell_columns

    sources: dict[tuple[int, int, int], tuple[int, list[float]]] = {}
    groups = [group for group in extraction.groups if group.success and group.table_grid is not None]
    for sheet, group in enumerate(groups):
        if group.cell_sources:
            for (row, col), source in group.cell_sources.items():
                sources[(sheet, row, col)] = source
            continue
        offset = 0
        pages = [page for page in group.page_results if page.success and page.page_index in group.pages]
        for page in pages:
            grid = page.table_grid
            skip = int(page.page_index in group.dropped_headings)
            boundaries = _build_boundary_index_map(grid.cols, group.table_grid.cols)
            for cell in grid.cells:
                if cell.row_end < skip:
                    continue
                first, _last = _remap_cell_columns(cell, boundaries)
                bbox = [grid.cols[cell.col_start], grid.rows[cell.row_start], grid.cols[cell.col_end + 1], grid.rows[cell.row_end + 1]]
                if page.frame is not None:
                    sources[(sheet, max(cell.row_start, skip) - skip + offset + 1, first + 1)] = (page.page_index + 1, page.frame.to_original(bbox))
            offset += len(grid.rows) - 1 - skip
    return sources


def workbook_cell_sources(path: str, spec, workbook) -> tuple[dict[tuple[int, int, int], tuple[int, list[float]]], float]:
    """Match a converted workbook to the actual PDF grids before reusing their page geometry."""
    from documents.pdf import extract_pdf_tables

    extraction = extract_pdf_tables(Path(path).read_bytes(), spec=spec)
    grids = [group.table_grid for group in extraction.groups if group.success and group.table_grid is not None]
    shapes = [(len(grid.rows) - 1, len(grid.cols) - 1) for grid in grids]
    written = [(sheet.max_row, sheet.max_column) for sheet in workbook.worksheets]
    match = len(written) == len(shapes) and all(r <= rows and c <= cols for (r, c), (rows, cols) in zip(written, shapes))
    return converted_cell_sources(extraction) if match else {}, extraction.spec.extraction.line_tolerance


def graphic_inside(path: str, page_number: int, bbox: list[float], tolerance: float, *, letters_only: bool = False) -> bool:
    """Table dividers cannot encode a letter. They can still count as marks."""
    drawings, images, corners = _page_graphics(path, page_number)
    if any(_intersects(bbox, image) for image in images):
        return True
    # A converted grid can put an edge on the outside of a thick, full-width rule.
    # Measure from the printed centre only when the rule crosses both sides of this cell.
    top, bottom = bbox[1], bbox[3]
    for drawing in drawings:
        items = drawing["items"]
        if len(items) != 1 or items[0][0] != "re" or drawing.get("fill") is None:
            continue
        x0, y0, x1, y1 = items[0][1]
        if x0 < bbox[0] and x1 > bbox[2] and tolerance < y1 - y0 <= 2 * tolerance:
            if y0 <= bbox[1] <= y1:
                top = (y0 + y1) / 2
            if y0 <= bbox[3] <= y1:
                bottom = (y0 + y1) / 2
    bbox = [bbox[0], top, bbox[2], bottom]
    for drawing in drawings:
        if not _vector_inside(drawing, bbox, tolerance, corners):
            continue
        items = drawing["items"]
        if letters_only and len(items) == 1 and items[0][0] == "re" and drawing.get("fill") is not None:
            left, top, right, bottom = items[0][1]
            if left <= bbox[0] and right >= bbox[2] and bottom - top <= tolerance:
                continue
            # The vertical grid line can stop at the inner edge of the crossing horizontal rule.
            width = right - left
            if width <= tolerance and top <= bbox[1] + tolerance + width and bottom >= bbox[3] - tolerance - width:
                if any(max(abs(left - edge), abs(right - edge)) <= tolerance for edge in (bbox[0], bbox[2])):
                    continue
        return True
    return False


@functools.lru_cache(maxsize=32)
def _page_graphics(path: str, page_number: int) -> tuple[list[dict[str, Any]], list[list[float]], _Corners]:
    import fitz

    with fitz.open(path) as document:
        page = document[page_number - 1]
        drawings = page.get_drawings()
        return drawings, [list(image["bbox"]) for image in page.get_image_info()], _stroke_corners(drawings)


def _path_bounds(path: dict[str, Any]) -> tuple[float, float, float, float]:
    """Every point a path check can touch, including curve control points."""
    xs, ys = [path["rect"][0], path["rect"][2]], [path["rect"][1], path["rect"][3]]
    for item in path["items"]:
        if item[0] == "re":
            xs += [item[1][0], item[1][2]]
            ys += [item[1][1], item[1][3]]
        elif item[0] == "qu":
            points = (item[1].ul, item[1].ur, item[1].lr, item[1].ll)
            xs += [point.x for point in points]
            ys += [point.y for point in points]
        else:
            xs += [point.x for point in item[1:]]
            ys += [point.y for point in item[1:]]
    return min(xs), min(ys), max(xs), max(ys)


def _table(grid: Any, page: Any, limits: ReadLimits, geometry_tolerance: float, obscured: list[Any]) -> dict[str, Any]:
    axes = (grid.rows, grid.cols)
    if any(len(axis) < 2 or not all(_finite(value) for value in axis) or any(a >= b for a, b in zip(axis, axis[1:])) for axis in axes):
        raise _UnresolvedGrid("invalid_grid_boundaries")
    rows, cols = len(grid.rows) - 1, len(grid.cols) - 1
    within(rows, 100000, "PDF rows")
    within(cols, 16384, "PDF columns")
    number = page.number + 1
    images = [image["bbox"] for image in page.get_image_info()]
    drawings = page.get_drawings()

    corners = _stroke_corners(drawings)
    # Index paths by grid row band. A path can only reach a cell its bounds overlap,
    # so this narrows the candidates without changing any per-cell decision.
    bounds = [_path_bounds(drawing) for drawing in drawings]
    bands: list[list[int]] = [[] for _ in range(rows)]
    for index, (_x0, y0, _x1, y1) in enumerate(bounds):
        for band in range(max(0, bisect_left(grid.rows, y0) - 1), min(rows, bisect_right(grid.rows, y1))):
            bands[band].append(index)

    def observed(row: int, column: int, last_row: int, last_column: int, value: str | None, *, reconstructed: bool) -> dict[str, Any]:
        bbox = [grid.cols[column], grid.rows[row], grid.cols[last_column + 1], grid.rows[last_row + 1]]
        overlap = any(_intersects(bbox, image) for image in images)
        candidates = sorted({index for band in range(row, last_row + 1) for index in bands[band] if bounds[index][0] <= bbox[2] and bounds[index][2] >= bbox[0]})
        vector_paths = [index + 1 for index in candidates if _vector_inside(drawings[index], bbox, geometry_tolerance, corners)]
        if not valid_pdf_bbox(bbox, page.rect.width, page.rect.height):
            state = "unknown_geometry"
        elif not reconstructed:
            state = "unknown_uncovered_grid"
        # A rectangle over print is not an empty cell background.
        elif any(_intersects(bbox, region) for region in obscured) or ((overlap or vector_paths) and not (value or "").strip()):
            state = "unknown_visual_evidence"
        else:
            state = "known"
        cell: dict[str, Any] = {"value": value, "state": state, "source": {"page": number, "bbox": bbox}}
        if overlap:
            cell["image_overlap"] = True
        if vector_paths:
            cell["visual_overlap"] = True
            cell["vector_path_indices"] = vector_paths
        return cell

    cells = {ref(row + 1, col + 1): observed(row, col, row, col, None, reconstructed=False) for row in range(rows) for col in range(cols)}
    merges = []
    occupied: set[int] = set()
    for cell in grid.cells:
        r1, r2, c1, c2 = cell.row_start, cell.row_end, cell.col_start, cell.col_end
        if any(type(value) is not int for value in (r1, r2, c1, c2)) or not (0 <= r1 <= r2 < rows and 0 <= c1 <= c2 < cols):
            raise _UnresolvedGrid("invalid_grid_cells")
        if not isinstance(cell.content, str):
            raise ValueError("Invalid PDF native text value")
        for row in range(r1, r2 + 1):
            for col in range(c1, c2 + 1):
                key = row * cols + col
                if key in occupied:
                    raise _UnresolvedGrid("overlapping_grid_cells")
                occupied.add(key)
                del cells[ref(row + 1, col + 1)]
        cells[ref(r1 + 1, c1 + 1)] = observed(r1, c1, r2, c2, cell.content, reconstructed=True)
        if r1 != r2 or c1 != c2:
            merges.append([r1 + 1, c1 + 1, r2 + 1, c2 + 1])
    return {
        "id": f"page-{number}",
        "page": number,
        "rows": rows,
        "cols": cols,
        "cells": cells,
        "merges": merges,
        "coordinate_system": "pdf_points_top_left",
        "vector_path_count": len(drawings),
        "vector_boundary_tolerance": geometry_tolerance,
    }


def snapshot_pdf(raw: bytes, limits: ReadLimits) -> dict[str, Any]:
    import fitz

    from documents.pdf import GroupingMode, GroupingSpec, PdfConversionError, PdfSpec, StitchMode, StitchSpec, extract_pdf_tables

    within(len(raw), limits.source_bytes, "source bytes")
    with fitz.open(stream=raw, filetype="pdf") as document:
        within(len(document), limits.pages, "pages")
        if not len(document):
            raise ValueError("PDF has no pages")
        pages, eligible = [], []
        obscured: list[list[fitz.Rect]] = []
        unresolved: dict[str, str] = {}
        block_count = 0
        for page in document:
            number = page.number + 1
            obscured.append([])
            blocks = [{"bbox": list(block[:4]), "text": block[4]} for block in printed_text_blocks(page, obscured=obscured[-1])]
            block_count += len(blocks)
            within(block_count, limits.blocks, "blocks")
            crop_origin = list(page.cropbox_position)
            pages.append(
                {
                    "page": number,
                    "width": page.rect.width,
                    "height": page.rect.height,
                    "rotation": page.rotation,
                    "crop_origin": crop_origin,
                    "text": "".join(block["text"] for block in blocks),
                    "blocks": blocks,
                    "image_count": len(page.get_images()),
                }
            )
            if obscured[-1]:
                pages[-1]["state"] = "unknown_visual_evidence"
            if page.rotation or crop_origin != [0.0, 0.0]:
                unresolved[str(number)] = "unsupported_page_transform"
            elif sum(1 for drawing in page.get_drawings() for item in drawing["items"] if item[0] in {"l", "re"}) > limits.page_lines:
                # Grid reconstruction grows quadratically with segments; past the budget the page is skipped.
                unresolved[str(number)] = "page_line_budget_exceeded"
            else:
                eligible.append(page.number)
        observations: dict[int, Any] = {}
        if eligible:
            spec = PdfSpec(grouping=GroupingSpec(mode=GroupingMode.EXPLICIT_RANGES, explicit_ranges=tuple((index, index) for index in eligible)), stitch=StitchSpec(mode=StitchMode.NO_STITCH))
            try:
                extraction = extract_pdf_tables(raw, spec=spec)
            except PdfConversionError as error:
                if error.code != "no_successful_groups":
                    raise
            else:
                observations = {page.page_index: page for group in extraction.groups for page in group.page_results}
        tables = []
        visited = merged = 0
        for index in eligible:
            observation = observations.get(index)
            if observation is None or not observation.success or not observation.table_grid.cells:
                unresolved[str(index + 1)] = "native_grid_unavailable"
                continue
            grid = observation.table_grid
            visited += max(0, len(grid.rows) - 1) * max(0, len(grid.cols) - 1)
            merged += sum(cell.row_start != cell.row_end or cell.col_start != cell.col_end for cell in grid.cells)
            within(visited, limits.cells, "cell visits")
            within(merged, limits.merges, "merges")
            try:
                table = _table(grid, document[index], limits, spec.extraction.line_tolerance, obscured[index])
            except _UnresolvedGrid as error:
                unresolved[str(index + 1)] = str(error)
                continue
            tables.append(table)
            within(len(tables), limits.tables, "tables")
        return {
            "pages": pages,
            "tables": tables,
            "coverage": {"page_count": len(pages), "grid_pages": [table["page"] for table in tables], "unresolved_pages": sorted(map(int, unresolved)), "unresolved_reasons": unresolved},
            "limitations": [
                "Native page grids preserve PDF points, not workbook coordinates. Grid extraction does not verify business row roles or field meaning.",
                "Uncovered cells, obscured print and invalid geometry remain unknown. A visible value can coexist with graphics in the same cell.",
                "Vector path indices use original page.get_drawings() order (1-based). Cell-boundary strokes and whole-cell rectangle backgrounds are excluded; other geometry is uninterpreted.",
                "The native parser line tolerance is used only to match full-edge rules and whole-cell rectangles to reconstructed boundaries, not to interpret internal marks.",
                "A native blank describes the selected grid cell interior. It does not establish absence of graphics in a parent region or the business meaning of an enclosing rectangle.",
                "Pages without a usable native grid remain explicit. Scans, vector-only marks and unsupported page transforms require separate interpretation.",
            ],
        }


def drawing_title_image(page) -> tuple[bytes, list[float]]:
    """Render the bottom-right title block and retain its original page coordinates."""
    import fitz

    area = fitz.Rect(page.rect.x1 * 0.55, page.rect.y1 * 0.7, page.rect.x1, page.rect.y1)
    image = page.get_pixmap(dpi=min(200, int(2400 * 72 / area.width)), clip=area).tobytes("png")
    return image, list(area)
