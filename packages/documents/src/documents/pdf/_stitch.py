"""Stitching helpers for per-page extraction results."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Literal

from ..table.models import CellRegion, TableGrid
from .result import PageExtraction, PageTileLayout
from .spec import ColumnPolicy, StitchMode, StitchSpec

# Why stacking stopped before a page: its cells overlap once remapped, it starts far down the page, or it writes cells
# beyond the first page's right edge (a wider table that the first page's columns would drop).
StopReason = Literal["overlap", "large_y_gap", "column_overflow"]


@dataclass(frozen=True)
class StitchOutcome:
    table_grid: TableGrid
    consumed_page_count: int
    stop_reason: StopReason | None = None
    large_y_gap: float | None = None
    large_y_gap_threshold: float | None = None
    # Pages (page_index) whose first row was dropped as a repeat of the first page's heading.
    dropped_headings: tuple[int, ...] = ()
    tile_layouts: tuple[PageTileLayout, ...] = ()
    cell_sources: dict[tuple[int, int], tuple[int, list[float]]] = field(default_factory=dict)


def stitch_pages_with_outcome(
    page_results: list[PageExtraction],
    stitch: StitchSpec,
) -> StitchOutcome:
    if stitch.mode == StitchMode.NO_STITCH:
        grid = _no_stitch(page_results)
        return StitchOutcome(
            table_grid=grid,
            consumed_page_count=1,
            stop_reason=None,
            large_y_gap=None,
            large_y_gap_threshold=None,
        )
    return _stack_rows(page_results, stitch)


def _no_stitch(page_results: list[PageExtraction]) -> TableGrid:
    valid = _successful_grids(page_results)
    if len(valid) != 1:
        raise ValueError(f"no_stitch expects exactly one successful page, got={len(valid)}")
    return valid[0]


def _stack_rows(
    page_results: list[PageExtraction],
    stitch: StitchSpec,
) -> StitchOutcome:
    successful_results: list[PageExtraction] = []
    for page_result in _successful_page_results(page_results):
        adjusted = _split_multirow_cells_by_marker_rows(page_result, stitch=stitch)
        adjusted = _split_multirow_value_cells_by_neighbor_labels(adjusted, stitch=stitch)
        successful_results.append(adjusted)
    grids = [page_result.table_grid for page_result in successful_results]
    if not successful_results:
        raise ValueError("no successful page grids to stitch")

    tiled = _try_stitch_2d_tiles(successful_results, stitch)
    if tiled is not None:
        return tiled

    target_cols = _resolve_target_columns(grids, stitch.column_policy)
    if len(target_cols) < 2:
        raise ValueError("stitched target columns must contain at least two boundaries")
    max_cell_col = max(0, len(target_cols) - 2)

    first_grid = successful_results[0].table_grid
    heading = [_row_texts(first_grid, row) for row in range(len(first_grid.rows) - 1)]
    dropped_headings: list[int] = []
    total_rows = 0
    combined_cells: list[CellRegion] = []
    consumed_page_count = 0
    stop_reason: StopReason | None = None
    large_y_gap: float | None = None
    large_y_gap_threshold: float | None = None
    previous_stitched_page: PageExtraction | None = None

    for idx, page_result in enumerate(successful_results):
        grid = page_result.table_grid
        rows_in_grid = max(0, len(grid.rows) - 1)
        if rows_in_grid == 0:
            consumed_page_count = idx + 1
            continue

        skip_local_rows = 1 if (stitch.drop_repeated_header and idx > 0 and _repeats_heading(_row_texts(grid, 0), heading)) else 0
        if skip_local_rows >= rows_in_grid:
            consumed_page_count = idx + 1
            dropped_headings.append(page_result.page_index)
            continue

        if previous_stitched_page is not None:
            gap_split = _resolve_large_y_gap_split(
                previous_page=previous_stitched_page,
                current_page=page_result,
                stitch=stitch,
            )
            if gap_split is not None:
                large_y_gap = gap_split[0]
                large_y_gap_threshold = gap_split[1]
                stop_reason = "large_y_gap"
                break

        boundary_map = _build_boundary_index_map(grid.cols, target_cols)
        row_offset = total_rows
        remapped_page_cells: list[CellRegion] = []
        overflow = False

        for cell in grid.cells:
            if cell.row_end < skip_local_rows:
                continue

            col_start, col_end = _remap_cell_columns(cell, boundary_map)
            if col_start > max_cell_col:
                if stitch.column_policy == ColumnPolicy.FIRST_PAGE:
                    # A written cell right of the first page's columns would be lost: this page is another table.
                    overflow = overflow or bool(cell.content.strip())
                    continue
                col_start = max_cell_col
            if col_end > max_cell_col:
                col_end = max_cell_col

            new_row_start = max(cell.row_start, skip_local_rows) - skip_local_rows + row_offset
            new_row_end = max(cell.row_end, skip_local_rows) - skip_local_rows + row_offset

            remapped_page_cells.append(
                CellRegion(
                    row_start=new_row_start,
                    row_end=new_row_end,
                    col_start=col_start,
                    col_end=col_end,
                    content=cell.content,
                )
            )

        if overflow and idx > 0:
            stop_reason = "column_overflow"
            break

        # Fail-closed for this group: once remapped cells overlap, stop stitching
        # subsequent pages instead of falling back to index projection.
        if _has_overlapping_regions(remapped_page_cells):
            stop_reason = "overlap"
            break

        combined_cells.extend(remapped_page_cells)
        total_rows += rows_in_grid - skip_local_rows
        consumed_page_count = idx + 1
        if skip_local_rows:
            dropped_headings.append(page_result.page_index)
        previous_stitched_page = page_result

    combined_rows = [float(i) for i in range(total_rows + 1)]
    combined_cols = [float(x) for x in target_cols]
    return StitchOutcome(
        table_grid=TableGrid(rows=combined_rows, cols=combined_cols, cells=combined_cells),
        consumed_page_count=consumed_page_count,
        stop_reason=stop_reason,
        large_y_gap=large_y_gap,
        large_y_gap_threshold=large_y_gap_threshold,
        dropped_headings=tuple(dropped_headings),
    )


_DIGITS = re.compile(r"\d")


def _row_texts(grid: TableGrid, row: int) -> tuple[str, ...]:
    """The written cells starting on one row, left to right, whitespace removed."""
    cells = sorted((cell for cell in grid.cells if cell.row_start == row), key=lambda cell: cell.col_start)
    return tuple(text for text in ("".join(cell.content.split()) for cell in cells) if text)


def _repeats_heading(row: tuple[str, ...], heading: list[tuple[str, ...]]) -> bool:
    """A later page's first row repeats the first page's heading when it is blank, reads the same as a row of the first
    page, or reads as the first page's first row but for its digits (a page counter such as 2/4). Any other first row is
    data and is kept."""
    if not row or row in heading:
        return True
    if not heading:
        return False
    loose = [_DIGITS.sub("", text) for text in row]
    return any(loose) and loose == [_DIGITS.sub("", text) for text in heading[0]]


def _successful_grids(page_results: list[PageExtraction]) -> list[TableGrid]:
    return [page_result.table_grid for page_result in _successful_page_results(page_results)]


def _successful_page_results(page_results: list[PageExtraction]) -> list[PageExtraction]:
    return [page_result for page_result in page_results if page_result.success and page_result.table_grid.rows and page_result.table_grid.cols]


def _resolve_target_columns(grids: list[TableGrid], policy: ColumnPolicy) -> list[float]:
    if not grids:
        return []

    if policy == ColumnPolicy.FIRST_PAGE:
        return list(grids[0].cols)

    if policy == ColumnPolicy.STRICT:
        expected = len(grids[0].cols)
        for grid in grids[1:]:
            if len(grid.cols) != expected:
                raise ValueError(f"strict column policy mismatch: expected={expected}, got={len(grid.cols)}")
        return list(grids[0].cols)

    merged = _merge_close_boundaries(
        [boundary for grid in grids for boundary in grid.cols],
        tolerance=0.5,
    )
    return merged


def _merge_close_boundaries(boundaries: list[float], *, tolerance: float) -> list[float]:
    if not boundaries:
        return []
    sorted_values = sorted(boundaries)
    merged: list[float] = [sorted_values[0]]
    for value in sorted_values[1:]:
        if abs(value - merged[-1]) <= tolerance:
            merged[-1] = (merged[-1] + value) / 2.0
        else:
            merged.append(value)
    return merged


def _build_boundary_index_map(source_cols: list[float], target_cols: list[float]) -> list[int]:
    if len(source_cols) < 2:
        raise ValueError("source boundary count < 2")
    if len(target_cols) < 2:
        raise ValueError("target boundary count < 2")

    target_last = len(target_cols) - 1
    mapped = [_nearest_boundary_index(boundary, target_cols) for boundary in source_cols]
    mapped[0] = 0
    mapped[-1] = target_last

    for index in range(1, len(mapped)):
        if mapped[index] < mapped[index - 1]:
            mapped[index] = mapped[index - 1]
    for index in range(len(mapped) - 2, -1, -1):
        if mapped[index] > mapped[index + 1]:
            mapped[index] = mapped[index + 1]

    mapped[0] = 0
    mapped[-1] = target_last
    return mapped


def _nearest_boundary_index(boundary: float, target_cols: list[float]) -> int:
    return min(range(len(target_cols)), key=lambda index: abs(target_cols[index] - boundary))


def _remap_axis_span(start: int, end: int, boundary_map: list[int]) -> tuple[int, int]:
    mapped_left = boundary_map[start]
    mapped_right = boundary_map[end + 1]
    if mapped_right <= mapped_left:
        return mapped_left, mapped_left
    return mapped_left, mapped_right - 1


def _remap_cell_columns(cell: CellRegion, boundary_map: list[int]) -> tuple[int, int]:
    return _remap_axis_span(cell.col_start, cell.col_end, boundary_map)


def _rows_align(ref_rows: list[float], cur_rows: list[float], *, tolerance: float = 3.5) -> bool:
    if len(ref_rows) < 2 or len(cur_rows) < 2:
        return False
    if abs(cur_rows[0] - ref_rows[0]) > tolerance or abs(cur_rows[-1] - ref_rows[-1]) > tolerance:
        return False
    cur_hits = sum(1 for y in cur_rows if min(abs(y - ry) for ry in ref_rows) <= tolerance)
    ref_hits = sum(1 for ry in ref_rows if min(abs(ry - y) for y in cur_rows) <= tolerance)
    return (cur_hits / len(cur_rows)) >= 0.85 and (ref_hits / len(ref_rows)) >= 0.80


def _is_valid_2d_tile_matrix(matrix: list[list[PageExtraction]]) -> bool:
    h = len(matrix)
    w = len(matrix[0]) if h else 0
    if h < 1 or w < 2:
        return False

    first_frame = matrix[0][0].frame
    if first_frame is None or first_frame.width <= 0 or first_frame.height <= 0:
        return False

    for r in range(h):
        for c in range(w):
            frame = matrix[r][c].frame
            grid = matrix[r][c].table_grid
            if frame is None or abs(frame.width - first_frame.width) > 2.0 or abs(frame.height - first_frame.height) > 2.0:
                return False
            if len(grid.rows) < 2 or len(grid.cols) < 2:
                return False

    top_left = matrix[0][0].table_grid
    if len(top_left.rows) < 5 or len(top_left.cols) < 3:
        return False

    if h >= 2:
        for r in range(h - 1):
            if matrix[r][0].table_grid.rows[-1] < first_frame.height * 0.65:
                return False

    for r in range(h):
        ref_rows = matrix[r][0].table_grid.rows
        for c in range(1, w):
            if not _rows_align(ref_rows, matrix[r][c].table_grid.rows):
                return False

    if h >= 2:
        for c in range(w):
            top_cols = matrix[0][c].table_grid.cols
            for r in range(1, h):
                cur_cols = matrix[r][c].table_grid.cols
                if abs(cur_cols[0] - top_cols[0]) > 3.5 or abs(cur_cols[-1] - top_cols[-1]) > 3.5:
                    return False

    heading_0 = [_row_texts(top_left, row) for row in range(len(top_left.rows) - 1)]
    right_limit = first_frame.width - max(top_left.cols[0], 36.0) - 8.0
    for c in range(1, w):
        prev_cols = matrix[0][c - 1].table_grid.cols
        cur_grid = matrix[0][c].table_grid
        cur_cols = cur_grid.cols
        if len(cur_cols) == len(top_left.cols) and max(abs(a - b) for a, b in zip(cur_cols, top_left.cols)) <= 4.0:
            return False
        first_row = _row_texts(cur_grid, 0)
        if first_row and _repeats_heading(first_row, heading_0):
            return False
        first_col_width = cur_cols[1] - cur_cols[0]
        if prev_cols[-1] + first_col_width < right_limit:
            return False

    return True


def _try_stitch_2d_tiles(
    successful_results: list[PageExtraction],
    stitch: StitchSpec,
) -> StitchOutcome | None:
    count = len(successful_results)
    if count < 2 or stitch.column_policy == ColumnPolicy.STRICT:
        return None

    chosen_matrix: list[list[PageExtraction]] | None = None
    for w in (2, 3, 4):
        if count % w != 0:
            continue
        h = count // w
        down_then_over = [[successful_results[c * h + r] for c in range(w)] for r in range(h)]
        if _is_valid_2d_tile_matrix(down_then_over):
            chosen_matrix = down_then_over
            break
        if h >= 2:
            over_then_down = [[successful_results[r * w + c] for c in range(w)] for r in range(h)]
            if _is_valid_2d_tile_matrix(over_then_down):
                chosen_matrix = over_then_down
                break

    if chosen_matrix is None:
        return None

    h = len(chosen_matrix)
    w = len(chosen_matrix[0])
    band_cols_list: list[list[float]] = []
    col_counts: list[int] = []
    for c in range(w):
        merged_cols = _merge_close_boundaries(
            [x for r in range(h) for x in chosen_matrix[r][c].table_grid.cols],
            tolerance=2.5,
        )
        if len(merged_cols) < 2:
            return None
        band_cols_list.append(merged_cols)
        col_counts.append(len(merged_cols) - 1)

    col_offsets: list[int] = []
    running_cols = 0
    for col_count in col_counts:
        col_offsets.append(running_cols)
        running_cols += col_count

    combined_cols: list[float] = list(band_cols_list[0])
    for c in range(1, w):
        shift = combined_cols[-1] - band_cols_list[c][0]
        combined_cols.extend(x + shift for x in band_cols_list[c][1:])

    combined_cells: list[CellRegion] = []
    tile_layouts: list[PageTileLayout] = []
    cell_sources: dict[tuple[int, int], tuple[int, list[float]]] = {}
    row_offset = 0

    for r in range(h):
        band_rows = _merge_close_boundaries(
            [y for c in range(w) for y in chosen_matrix[r][c].table_grid.rows],
            tolerance=2.5,
        )
        if len(band_rows) < 2:
            return None
        band_cells: list[CellRegion] = []
        for c in range(w):
            tile = chosen_matrix[r][c]
            grid = tile.table_grid
            row_map = _build_boundary_index_map(grid.rows, band_rows)
            col_map = _build_boundary_index_map(grid.cols, band_cols_list[c])
            tile_layouts.append(
                PageTileLayout(
                    page_index=tile.page_index,
                    row_offset=row_offset,
                    col_offset=col_offsets[c],
                    col_count=col_counts[c],
                    band_rows=tuple(band_rows),
                    band_cols=tuple(band_cols_list[c]),
                )
            )
            for cell in grid.cells:
                r_start, r_end = _remap_axis_span(cell.row_start, cell.row_end, row_map)
                c_start, c_end = _remap_axis_span(cell.col_start, cell.col_end, col_map)
                new_row_start = row_offset + r_start
                new_row_end = row_offset + r_end
                new_col_start = col_offsets[c] + c_start
                new_col_end = col_offsets[c] + c_end
                band_cells.append(
                    CellRegion(
                        row_start=new_row_start,
                        row_end=new_row_end,
                        col_start=new_col_start,
                        col_end=new_col_end,
                        content=cell.content,
                    )
                )
                if tile.frame is not None:
                    bbox = [
                        grid.cols[cell.col_start],
                        grid.rows[cell.row_start],
                        grid.cols[cell.col_end + 1],
                        grid.rows[cell.row_end + 1],
                    ]
                    cell_sources[(new_row_start + 1, new_col_start + 1)] = (
                        tile.page_index + 1,
                        tile.frame.to_original(bbox),
                    )
        if _has_overlapping_regions(band_cells):
            return None
        combined_cells.extend(band_cells)
        row_offset += len(band_rows) - 1

    combined_rows = [float(i) for i in range(row_offset + 1)]
    return StitchOutcome(
        table_grid=TableGrid(rows=combined_rows, cols=[float(x) for x in combined_cols], cells=combined_cells),
        consumed_page_count=count,
        stop_reason=None,
        tile_layouts=tuple(tile_layouts),
        cell_sources=cell_sources,
    )


def _has_overlapping_regions(cells: list[CellRegion]) -> bool:
    ordered = sorted(cells, key=lambda cell: (cell.row_start, cell.row_end, cell.col_start, cell.col_end))
    active: list[CellRegion] = []
    for cell in ordered:
        active = [other for other in active if other.row_end >= cell.row_start]
        for other in active:
            if cell.col_end >= other.col_start and other.col_end >= cell.col_start:
                return True
        active.append(cell)
    return False


def _resolve_large_y_gap_split(
    *,
    previous_page: PageExtraction,
    current_page: PageExtraction,
    stitch: StitchSpec,
) -> tuple[float, float] | None:
    if not stitch.split_on_large_y_gap:
        return None

    previous_height = previous_page.frame.height if previous_page.frame is not None else None
    if previous_height is None or previous_height <= 0:
        return None

    previous_grid = previous_page.table_grid
    current_grid = current_page.table_grid
    if not previous_grid.rows or not current_grid.rows:
        return None

    previous_bottom = previous_grid.rows[-1]
    current_top = current_grid.rows[0]
    virtual_gap = (previous_height - previous_bottom) + current_top
    threshold = stitch.large_y_gap_ratio * previous_height
    if virtual_gap >= threshold:
        return (virtual_gap, threshold)
    return None


def _split_multirow_cells_by_marker_rows(
    page_result: PageExtraction,
    *,
    stitch: StitchSpec,
) -> PageExtraction:
    markers = tuple(_normalize_marker_text(marker) for marker in stitch.row_split_markers if str(marker).strip())
    if not markers:
        return page_result

    grid = page_result.table_grid
    if len(grid.rows) < 2 or len(grid.cols) < 2 or not grid.cells:
        return page_result

    marker_rows = _resolve_marker_rows(grid=grid, markers=markers)
    if not marker_rows:
        return page_result

    replaced = False
    next_cells: list[CellRegion] = []
    for cell in sorted(grid.cells, key=lambda item: (item.row_start, item.col_start, item.row_end, item.col_end)):
        split_points = sorted(row for row in marker_rows if cell.row_start < row <= cell.row_end)
        if not split_points:
            next_cells.append(cell)
            continue

        segments: list[tuple[int, int]] = []
        seg_start = cell.row_start
        for split_at in split_points:
            seg_end = split_at - 1
            if seg_end >= seg_start:
                segments.append((seg_start, seg_end))
            seg_start = split_at
        if seg_start <= cell.row_end:
            segments.append((seg_start, cell.row_end))

        if len(segments) <= 1:
            next_cells.append(cell)
            continue

        rows = list(range(cell.row_start, cell.row_end + 1))
        row_contents = _split_cell_content_by_rows(page_result=page_result, cell=cell, rows=rows)
        for seg_start, seg_end in segments:
            content = "".join(row_contents.get(row, "") for row in range(seg_start, seg_end + 1)).strip()
            next_cells.append(
                CellRegion(
                    row_start=seg_start,
                    row_end=seg_end,
                    col_start=cell.col_start,
                    col_end=cell.col_end,
                    content=content,
                )
            )
        replaced = True

    if not replaced:
        return page_result

    stitched_grid = TableGrid(rows=list(grid.rows), cols=list(grid.cols), cells=next_cells)
    return replace(page_result, table_grid=stitched_grid, cells_count=len(next_cells))


def _normalize_marker_text(value: str) -> str:
    return "".join(str(value).split()).lower()


def _resolve_marker_rows(*, grid: TableGrid, markers: tuple[str, ...]) -> set[int]:
    marker_rows: set[int] = set()
    row_count = len(grid.rows) - 1
    for row_idx in range(row_count):
        row_text = _normalize_marker_text("".join(str(cell.content or "") for cell in grid.cells if cell.row_start <= row_idx <= cell.row_end and str(cell.content or "").strip()))
        if not row_text:
            continue
        if any(marker in row_text for marker in markers):
            marker_rows.add(row_idx)
    return marker_rows


def _split_multirow_value_cells_by_neighbor_labels(
    page_result: PageExtraction,
    *,
    stitch: StitchSpec,
) -> PageExtraction:
    if not stitch.split_multirow_value_by_neighbor_labels:
        return page_result

    grid = page_result.table_grid
    if len(grid.rows) < 2 or len(grid.cols) < 2 or not grid.cells:
        return page_result

    replaced = False
    next_cells: list[CellRegion] = []

    for cell in sorted(grid.cells, key=lambda item: (item.row_start, item.col_start, item.row_end, item.col_end)):
        split_rows = _resolve_neighbor_label_split_rows(grid=grid, target=cell)
        if not split_rows:
            next_cells.append(cell)
            continue

        row_contents = _split_cell_content_by_rows(page_result=page_result, cell=cell, rows=split_rows)
        for row in split_rows:
            next_cells.append(
                CellRegion(
                    row_start=row,
                    row_end=row,
                    col_start=cell.col_start,
                    col_end=cell.col_end,
                    content=row_contents.get(row, ""),
                )
            )
        replaced = True

    if not replaced:
        return page_result

    stitched_grid = TableGrid(rows=list(grid.rows), cols=list(grid.cols), cells=next_cells)
    return replace(page_result, table_grid=stitched_grid, cells_count=len(next_cells))


def _resolve_neighbor_label_split_rows(*, grid: TableGrid, target: CellRegion) -> list[int]:
    row_span = target.row_end - target.row_start + 1
    col_span = target.col_end - target.col_start + 1
    if row_span < 2 or col_span < 2:
        return []

    split_rows: list[int] = []
    for row_idx in range(target.row_start, target.row_end + 1):
        neighbor = _find_left_neighbor_label_cell(grid=grid, target=target, row_idx=row_idx)
        if neighbor is None:
            return []
        # Keep split conservative: each target row must map to an independent label row.
        if neighbor.row_start != neighbor.row_end:
            return []
        if not str(neighbor.content or "").strip():
            return []
        split_rows.append(row_idx)

    if len(split_rows) < 2:
        return []
    return split_rows


def _find_left_neighbor_label_cell(
    *,
    grid: TableGrid,
    target: CellRegion,
    row_idx: int,
) -> CellRegion | None:
    best: CellRegion | None = None
    best_gap = 10**9
    for cell in grid.cells:
        if cell.col_end >= target.col_start:
            continue
        if cell.row_start > row_idx or cell.row_end < row_idx:
            continue
        gap = target.col_start - cell.col_end
        if gap < 1 or gap > 2:
            continue
        if best is None or gap < best_gap or (gap == best_gap and cell.col_end > best.col_end):
            best = cell
            best_gap = gap
    return best


def _split_cell_content_by_rows(
    *,
    page_result: PageExtraction,
    cell: CellRegion,
    rows: list[int],
) -> dict[int, str]:
    grid = page_result.table_grid
    x0 = float(grid.cols[cell.col_start])
    x1 = float(grid.cols[cell.col_end + 1])
    y0 = float(grid.rows[cell.row_start])
    y1 = float(grid.rows[cell.row_end + 1])

    per_row_spans: dict[int, list[tuple[float, float, str]]] = {row: [] for row in rows}
    for span in page_result.span_boxes:
        if getattr(span, "page", None) != page_result.page_index:
            continue

        center_x = (float(getattr(span, "x0", 0.0)) + float(getattr(span, "x1", 0.0))) / 2.0
        center_y = (float(getattr(span, "y0", 0.0)) + float(getattr(span, "y1", 0.0))) / 2.0
        if center_x < x0 or center_x > x1 or center_y < y0 or center_y > y1:
            continue

        row_idx = _locate_row_band(grid.rows, center_y)
        if row_idx is None or row_idx not in per_row_spans:
            continue
        text = str(getattr(span, "text", "") or "").strip()
        if not text:
            continue
        per_row_spans[row_idx].append((float(getattr(span, "y0", 0.0)), float(getattr(span, "x0", 0.0)), text))

    if not any(per_row_spans.values()):
        return {rows[0]: str(cell.content or "").strip(), **{row: "" for row in rows[1:]}}

    resolved: dict[int, str] = {}
    for row_idx in rows:
        spans = sorted(per_row_spans[row_idx], key=lambda item: (item[0], item[1]))
        resolved[row_idx] = "".join(text for _, _, text in spans).strip()
    return resolved


def _locate_row_band(rows: list[float], y: float) -> int | None:
    if len(rows) < 2:
        return None
    if y <= rows[0]:
        return 0
    if y >= rows[-1]:
        return len(rows) - 2
    for idx in range(len(rows) - 1):
        if rows[idx] <= y <= rows[idx + 1]:
            return idx
    return None
