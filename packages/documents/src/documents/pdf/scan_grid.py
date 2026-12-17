"""Select printed cells before OCR. Only visible rulings can separate cells on a scan."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import Enum
from itertools import pairwise

import cv2
import fitz
import numpy as np

# Indices into the upright raster. A span ends just before its last row and column.
Span = tuple[int, int, int, int]
# Two nearby peaks from one skewed ruling form one axis. Test the full
# neighbourhood on both sides of that same axis when deciding a local merge.
_SKEW = 3
_RULING_LENGTH = 27
_MIN_SUPPORT = 0.35
_COVER_THICKNESS = 4 * _SKEW
READING_DPIS = (150, 200, 250)


def render_matrix(page: fitz.Page, dpi: int, rotation: int) -> fitz.Matrix:
    # Keep two distinct scales even on oversized engineering drawings.
    scale = dpi * min(1 / 72, 4000 / (max(READING_DPIS) * max(1, page.rect.width, page.rect.height)))
    return fitz.Matrix(scale, scale).prerotate(rotation)


def empty_vector_grid(page: fitz.Page) -> bool:
    """Only repeated, closed rulings on white paper. Keep the native grid but skip optical reads."""
    if page.first_annot or page.first_widget or any(kind != "fill-path" for kind, _ in page.get_bboxlog()):
        return False

    Axis = dict[tuple[float, float], set[tuple[float, float]]]
    rows: Axis = {}
    columns: Axis = {}
    ink = None
    for drawing in page.get_drawings():
        items = drawing["items"]
        if drawing["type"] != "f" or drawing["fill_opacity"] != 1 or len(items) != 1 or items[0][0] != "re":
            return False
        if not rows and not columns and drawing["fill"] == (1, 1, 1):
            continue
        if ink is None:
            ink = drawing["fill"]
        elif ink != drawing["fill"]:
            return False
        x0, y0, x1, y1 = (round(coordinate, 3) for coordinate in drawing["rect"])
        if y1 - y0 < x1 - x0:
            rows.setdefault((y0, y1), set()).add((x0, x1))
        elif x1 - x0 < y1 - y0:
            columns.setdefault((x0, x1), set()).add((y0, y1))
        else:
            return False

    def closed(lines: Axis, across: Axis) -> bool:
        if len(lines) < 3 or len({frozenset(spans) for spans in lines.values()}) != 1:
            return False
        if max(b - a for a, b in lines) >= min(c - b for (_, b), (c, _) in pairwise(sorted(lines))):
            return False
        starts, ends = {a for a, _ in across}, {b for _, b in across}
        spans = next(iter(lines.values()))
        return all(a in starts and b in ends for a, b in spans) and all(any(a <= left < right <= b for a, b in spans) for left, right in across)

    return closed(rows, columns) and closed(columns, rows)


@dataclass(frozen=True)
class ScanGrid:
    xs: tuple[int, ...]
    ys: tuple[int, ...]
    spans: tuple[Span, ...]
    # A skewed ruling may cross one column above or below the table-wide axis.
    # Adjacent cells share this edge in every crop and in the original locator.
    row_offsets: tuple[tuple[int, ...], ...] = ()

    def box(self, span: Span) -> tuple[int, int, int, int]:
        top, left, bottom, right = span

        def edge(row: int) -> int:
            offsets = self.row_offsets[row] if self.row_offsets else ()
            return self.ys[row] + (offsets[left] if offsets else 0)

        return self.xs[left], edge(top), self.xs[right], edge(bottom)

    def shifted(self, left: int, top: int) -> ScanGrid:
        return ScanGrid(tuple(left + x for x in self.xs), tuple(top + y for y in self.ys), self.spans, self.row_offsets)


def _rulings(pixels: np.ndarray, *, vertical: bool, columns: tuple[list[int], np.ndarray] | None = None) -> tuple[list[int], np.ndarray]:
    # Compare to the paper on BOTH sides. One edge of a redaction isn't a ruling.
    ink = pixels.astype(np.int16)
    strokes = ink[3:-3] + 10 < np.minimum(ink[6:], ink[:-6])
    # Even a single pixel of paper can separate the ruling from a
    # filled block. The edge of the block itself has only one light side.
    for offset in (1, 2):
        strokes |= ink[3:-3] + 10 < np.minimum(ink[3 + offset : -3 + offset], ink[3 - offset : -3 - offset])
    joined = cv2.morphologyEx(strokes.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((1, 5), np.uint8))
    # Bridge small gaps from compression, but discard isolated glyph strokes.
    lines = cv2.morphologyEx(joined, cv2.MORPH_OPEN, np.ones((1, _RULING_LENGTH), np.uint8))
    strength = lines.mean(axis=1)
    # Text can form short recurring vertical strokes in a long list. Prefer
    # full-height dividers unless a mixed form has only its outer frame.
    cutoff = max(0.14, 0.46 * strength.max()) if vertical else 0.14
    peaks = np.flatnonzero(strength > cutoff)
    if vertical and np.count_nonzero(np.diff(peaks) > 2 * _SKEW + 1) < 2:
        peaks = np.flatnonzero(strength > 0.14)
    coordinates = []
    for group in np.split(peaks, np.flatnonzero(np.diff(peaks) > 2 * _SKEW + 1) + 1):
        if not len(group):
            continue
        peak = int(group[np.argmax(strength[group])])
        # Separate words on the same baseline can add up to a strong peak.
        # Require an unbroken segment carrying a share of the projected ink.
        runs = np.diff(np.flatnonzero(np.r_[True, lines[peak] == 0, True])) - 1
        if runs.max() >= lines[peak].sum() / 8:
            coordinates.append(peak + 3)
    edges = cv2.morphologyEx(joined, cv2.MORPH_OPEN, np.ones((1, 11), np.uint8))
    if columns is not None:
        # Gap filling joins glyphs on the same baseline. A divider must also
        # have continuous ink before closing. Keep short dividers inside a
        # column group even when they occupy very little of the page width.
        solid = cv2.morphologyEx(strokes.astype(np.uint8), cv2.MORPH_OPEN, np.ones((1, 12), np.uint8))
        coordinates = [y for y in coordinates if solid[max(0, y - 6) : y + 1].any(axis=0).sum() >= lines[y - 3].sum() / 4]
        coordinates = _row_dividers(*columns, coordinates, edges, strokes, pixels)
    return coordinates, edges


def _row_dividers(xs: list[int], vertical: np.ndarray, ys: list[int], horizontal: np.ndarray, ink: np.ndarray, pixels: np.ndarray) -> list[int]:
    """Detect local splits by intersections, including partial rows under a merged heading."""
    if not xs or not ys:
        return ys
    # Measure each possible edge between neighbouring column rulings. Both
    # ends must meet vertical ink; underlines above the table do not qualify.
    sides = cv2.dilate(vertical, np.ones((2 * _SKEW + 1, 1), np.uint8))
    side = np.greater(cv2.boxFilter(sides, cv2.CV_32F, (_RULING_LENGTH, 1))[:, 3:-3], 0.4)
    strokes = cv2.dilate(horizontal, np.ones((3, 1), np.uint8))
    solid = cv2.morphologyEx(ink.astype(np.uint8), cv2.MORPH_OPEN, np.ones((1, 25), np.uint8))
    continuous = cv2.dilate(solid, np.ones((3, 1), np.uint8)).any(axis=1)
    support = np.zeros(len(horizontal), dtype=np.int32)
    split = np.zeros(len(horizontal), dtype=bool)
    # Contrast alone also finds the shadow under a filled rectangle. A
    # local edge must reach both junctions without a strip of paper, and
    # have space for writing on either side.
    paper = np.greater(cv2.erode(pixels, np.ones((3, 1), np.uint8))[3:-3], 240)
    filled = cv2.boxFilter((pixels < 128).astype(np.uint8), cv2.CV_32F, (1, 5))
    local: list[tuple[int, int, np.ndarray]] = []
    for left, right in pairwise(xs):
        joined = strokes[:, left + 2 : right - 2].mean(axis=1) > 0.65
        coverage = ink[:, left + 2 : right - 2].mean(axis=1)
        meets = strokes[:, left : left + 2 * _SKEW].any(axis=1) & strokes[:, right - 2 * _SKEW : right].any(axis=1)
        edge = joined & meets & side[left - 3] & side[right - 3]
        shade = np.pad(filled[:, left:right].mean(axis=1), 4, mode="edge")
        room = np.maximum(shade[:-14], shade[14:]) < 0.5
        crosses = ~paper[:, left:right].any(axis=1)
        support += edge & (coverage > 0.5) & room
        # A subdivision can be confined to a single field. In that case
        # require a solid line across that field, not isolated text strokes.
        # A diagonal stroke may cover one junction. In that case the
        # horizontal ink must reach the known axis without any gap.
        split |= joined & crosses & room & (side[left - 3] | side[right - 3]) & solid[:, left:right].any(axis=1)
        local.append((left, right, crosses & room))
    peaks = np.flatnonzero(((support >= 2) & continuous) | split)
    rows = [y for y in ys if support[max(0, y - 6) : y + 1].max() >= 2 or horizontal[max(0, y - 6) : y + 1].any(axis=0).mean() > 0.75]
    if not rows:
        return []
    bottom = rows[-1]
    for group in np.split(peaks, np.flatnonzero(np.diff(peaks) > 2 * _SKEW + 1) + 1):
        if not len(group):
            continue
        peak = int(group[np.argmax(support[group])]) + 3
        if rows[0] < peak < bottom and all(abs(y - peak) > 2 * _SKEW + 1 for y in rows) and any(valid[peak - 3] for _, _, valid in local):
            # Never extend a local edge through text in adjacent fields.
            for left, right, valid in local:
                if not valid[peak - 3]:
                    horizontal[peak - 3 - _SKEW : peak - 2 + _SKEW, left:right] = 0
            rows.append(peak)
    return sorted(rows)


def _drift(axis: list[int], i: int, length: int) -> int:
    return min(max(_SKEW, round(length / 100)), (axis[i] - axis[i - 1]) // 3, (axis[i + 1] - axis[i]) // 3)


def _row_offsets(xs: list[int], ys: list[int], spans: tuple[Span, ...], horizontal: np.ndarray, vertical: np.ndarray) -> tuple[tuple[int, ...], ...]:
    """Move a shared edge only when one continuous ruling joins both column lines."""
    starts = {(top, col) for top, col, _, right in spans if right == col + 1}
    ends = {(bottom, col) for _, col, bottom, right in spans if right == col + 1}
    offsets: dict[int, list[int]] = {}
    for row, col in starts & ends:
        x, right, y = xs[col], xs[col + 1], ys[row]
        drift = _drift(ys, row, horizontal.shape[1])
        if drift <= _SKEW or x < 2 * _SKEW or right + _SKEW >= horizontal.shape[1]:
            continue
        # Both masks omit the three-pixel margin of the contrast filter.
        lo = max(3, y - drift)
        band = horizontal[lo - 3 : y + drift - 2]
        # A ruling can end at both uprights. Their ink removes the horizontal
        # contrast at each intersection, so test the full open interval.
        lines = np.flatnonzero(band[:, x + 1 : right].all(axis=1)) + lo
        if not len(lines) or np.any(np.diff(lines) != 1):
            continue
        at = int(lines[len(lines) // 2])
        if abs(at - y) <= _SKEW:
            continue
        if all(vertical[p - 3 - _SKEW : p - 3 + _SKEW + 1, at - _SKEW : at + _SKEW + 1].any(axis=0).all() for p in (x, right)):
            offsets.setdefault(row, [0] * (len(xs) - 1))[col] = at - y
    return tuple(tuple(offsets.get(i, ())) for i in range(len(ys))) if offsets else ()


def _spans(xs: list[int], ys: list[int], vertical: np.ndarray, horizontal: np.ndarray, panel: np.ndarray) -> tuple[Span, ...]:
    """Join adjacent slots without a divider. An L-shaped opening cannot certify any constituent."""
    rows, cols = len(ys) - 1, len(xs) - 1
    slots = np.zeros((2 * rows - 1, 2 * cols - 1), np.uint8)
    slots[::2, ::2] = 1

    # A light, flat area can be tinted paper. A dark overlay can obscure a ruling.
    flat = cv2.morphologyEx(panel, cv2.MORPH_GRADIENT, np.ones((_COVER_THICKNESS, _COVER_THICKNESS), np.uint8)) == 0
    background = (panel > 240) | (flat & (panel >= 128))

    def open_edges(canvas: np.ndarray, along: list[int], across: list[int], strokes: np.ndarray, image: np.ndarray, paper: np.ndarray) -> None:
        for j, x in enumerate(across[1:-1]):
            # Only a complete or anchored stroke can move farther than a local wobble.
            drift = _drift(across, j + 1, image.shape[1])
            paths = np.arange(max(3, x - drift), min(len(image) - 3, x + drift + 1))
            near = abs(paths - x) <= _SKEW
            rails = strokes[paths - 3]  # The contrast filter trims three pixels at both ends.
            line = rails[near].any(axis=0)
            for i, (y, end) in enumerate(pairwise(along)):
                band = slice(y + 2, end - 2)
                edge = line[band]
                segments = rails[:, band]
                if segments.all(axis=1).any():
                    continue
                if not paper[x, y:end].any() and (edge.any() or np.ptp(image[x, y:end]) >= 10):
                    continue

                # Tilted stroke within the axis band. A one-ended text stem
                # does not bridge an open strip of paper.
                start, stop = edge[:_SKEW].any(), edge[-_SKEW:].any()
                space = paper[paths[near], band].all(axis=0).sum()
                attached = (start and stop) or ((start or stop) and space < _SKEW)
                long_line = space <= 2 * _SKEW and edge.sum() >= _RULING_LENGTH
                if edge.mean() >= _MIN_SUPPORT and (attached or long_line):
                    continue

                # Compare each straight path with both its neighbours.
                ink = image[paths, band].astype(np.int16)
                sides = np.minimum(image[paths - _SKEW, band], image[paths + _SKEW, band])
                contrast = ink + 10 < sides
                gaps = paper[paths, y:end]
                holes = gaps.sum(axis=1)
                anchored = segments[:, :_SKEW].any(axis=1) | segments[:, -_SKEW:].any(axis=1)
                on_paper = (contrast & (sides > 240)).sum(axis=1) >= _SKEW
                supported = on_paper | (anchored & (contrast.sum(axis=1) >= _SKEW))
                if np.any(near & (holes == 0) & supported):
                    continue

                # Any gap needs stronger evidence on this same local stroke.
                if edge.size >= 4 * _SKEW:
                    strong = contrast.mean(axis=1) >= _MIN_SUPPORT
                    joined = ~gaps[:, :_SKEW].any(axis=1) & ~gaps[:, -_SKEW:].any(axis=1)
                    if np.any(near & strong & joined & on_paper & (holes <= _SKEW)):
                        continue
                    # A faint path in the wider drift band must continue across a junction.
                    top = (y >= _SKEW) & rails[:, y - _SKEW : y + 2 * _SKEW].all(axis=1)
                    bottom = (end + _SKEW <= rails.shape[1]) & rails[:, end - 2 * _SKEW : end + _SKEW].all(axis=1)
                    unbroken = (~gaps[:, 2:-2] | (ink < sides)).all(axis=1)
                    if np.any(strong & unbroken & (top | bottom)):
                        continue
                canvas[2 * i, 2 * j + 1] = 1

    open_edges(slots, ys, xs, vertical, panel.T, background.T)
    open_edges(slots.T, xs, ys, horizontal, panel, background)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(slots, connectivity=4)
    spans = []
    for index in range(1, count):
        x, y, w, h, _ = map(int, stats[index])
        group = labels[y : y + h, x : x + w]
        if np.all(group[::2, :] == index) and np.all(group[:, ::2] == index):
            spans.append((y // 2, x // 2, (y + h + 1) // 2, (x + w + 1) // 2))
    return tuple(spans)


def _panels(page: fitz.Page, turn: int, height: int) -> list[tuple[int, int]]:
    """Split full-width, vertically stacked scans. Overlays, tiles and masks stay on the rendered page."""
    matrix = page.rotation_matrix * fitz.Matrix(turn)
    full = page.rect * fitz.Matrix(turn)
    boxes = sorted((fitz.Rect(i["bbox"]) * matrix & full for i in page.get_image_info()), key=lambda r: r.y0)
    if len(boxes) < 2 or any(b.width < full.width * 0.8 or b.height < full.height * 0.15 for b in boxes) or any(a.y1 >= b.y0 for a, b in pairwise(boxes)):
        return [(0, height)]
    cuts = [round(((a.y1 + b.y0) / 2 - full.y0) * height / full.height) for a, b in pairwise(boxes)]
    return list(pairwise([0, *cuts, height]))


def _panel_grid(panel: np.ndarray) -> ScanGrid | None:
    if min(panel.shape) < 24:
        return None
    xs, vertical = _rulings(panel.T, vertical=True)
    if len(xs) < 2:
        return None
    ys, horizontal = _rulings(panel, vertical=False, columns=(xs, vertical))
    # Sparse forms and diagrams require the whole-page reader. Do not treat their boxes as a table.
    if len(ys) < 4 or (len(xs) - 1) * (len(ys) - 1) < 40 or len(xs) * len(ys) > 5000:
        return None
    if ys[-1] - ys[0] < len(panel) / 4:
        return None
    # A scan clipped at the edge of an open table may lack the outer
    # border. Keep the column bounded by the remaining horizontal lines.
    lefts, rights = [], []
    for y in ys:
        cols = np.flatnonzero(horizontal[max(0, y - 6) : y + 1].any(axis=0))
        lefts.append(int(cols[0]))
        rights.append(int(cols[-1]))
    if xs[0] - sorted(lefts)[1] > 8:
        xs.insert(0, min(lefts))
    if sorted(rights)[-2] - xs[-1] > 8:
        xs.append(max(rights))
    spans = _spans(xs, ys, vertical, horizontal, panel)
    if len(spans) < (len(xs) - 1) * (len(ys) - 1) / 4:
        return None
    # A watermark or a margin note outside the frame cannot enlarge a field.
    # The title, notes and signatures outside the ruling belong to this same panel.
    if ys[0] > 6:
        spans = ((0, 0, 1, len(xs) - 1), *((a + 1, b, c + 1, d) for a, b, c, d in spans))
        ys.insert(0, 0)
    if len(panel) - ys[-1] > 6:
        spans += ((len(ys) - 1, 0, len(ys), len(xs) - 1),)
        ys.append(len(panel))
    return ScanGrid(tuple(xs), tuple(ys), spans, _row_offsets(xs, ys, spans, horizontal, vertical))


def embedded_grids(page: fitz.Page, turn: int) -> Iterator[tuple[fitz.Rect, ScanGrid]]:
    """Locate independent table images in the visible composite of a native page."""
    matrix = render_matrix(page, READING_DPIS[0], turn)
    bounds = (page.rect * matrix).irect
    seen = set()
    native = None
    for image in page.get_image_info():
        rect = fitz.Rect(image["bbox"]) & (page.rect * page.derotation_matrix)
        clip = rect * page.rotation_matrix
        if rect in seen or min((clip * matrix).width, (clip * matrix).height) < _RULING_LENGTH:
            continue
        seen.add(rect)
        pixels = page.get_pixmap(matrix=matrix, clip=clip, colorspace=fitz.csGRAY)
        panel = np.frombuffer(pixels.samples_mv, np.uint8).reshape((pixels.height, pixels.width))
        if np.ptp(panel) == 0:
            continue
        grid = _panel_grid(panel)
        if not grid:
            continue
        # A picture inside a native form (e.g. a chart) or behind its ruling
        # belongs to that form. It does not establish a second, independent table.
        if native is None:
            paths = page.get_drawings()
            native = [fitz.Rect(t.bbox) for t in page.find_tables(paths=paths).tables] if paths else []
        if any(rect.intersects(table) for table in native):
            continue
        to_panel = page.rotation_matrix * matrix * fitz.Matrix(1, 0, 0, 1, -pixels.x, -pixels.y)
        if not _native_grid_text(page, rect, panel, grid, to_panel):
            yield rect, grid.shifted(pixels.x - bounds.x0, pixels.y - bounds.y0)


def ruled_grids(page: fitz.Page, turn: int, rendered: bytes) -> tuple[ScanGrid, ...]:
    """Use a fixed raster to enumerate grid positions for both readings, including each panel's margins."""
    image = cv2.imdecode(np.frombuffer(rendered, np.uint8), cv2.IMREAD_GRAYSCALE)
    grids = []
    for start, end in _panels(page, turn, len(image)):
        grid = _panel_grid(image[start:end])
        if not grid:
            return ()
        grids.append(grid.shifted(0, start))
    return tuple(grids)


def focused_cell(page: fitz.Page, cell: fitz.Rect, turn: int) -> bytes:
    """Keep neighbouring glyphs for scale. Mark the target outside its bounds, even at a page edge."""
    margin = max(24, min(cell.width, cell.height))
    window = (cell + (-margin, -margin, margin, margin)) & page.rect
    scale = min(4, 1440 / max(window.width, window.height))
    matrix = fitz.Matrix(scale, scale).prerotate(turn)
    pix = page.get_pixmap(matrix=matrix, clip=window)
    pixels = cv2.imdecode(np.frombuffer(pix.tobytes("png"), np.uint8), cv2.IMREAD_COLOR)
    zoom = min(3, 1440 / max(pixels.shape[:2]))
    view = _boxed_cell(pixels, (cell * matrix) - (pix.x, pix.y, pix.x, pix.y), zoom)
    return cv2.imencode(".png", view)[1].tobytes()


def _boxed_cell(pixels: np.ndarray, cell: fitz.Rect, zoom: float) -> np.ndarray:
    enlarged = cv2.resize(pixels, None, fx=zoom, fy=zoom, interpolation=cv2.INTER_CUBIC)
    border = 10
    view = cv2.copyMakeBorder(enlarged, border, border, border, border, cv2.BORDER_CONSTANT, value=(255, 255, 255))
    x0, y0, x1, y1 = (cell * fitz.Matrix(zoom, zoom)).irect
    cv2.rectangle(view, (x0 + border - 5, y0 + border - 5), (x1 + border + 5, y1 + border + 5), (220, 80, 0), 2)
    return view


class CellInk(Enum):
    TRACES = "traces"
    OBSCURED = "obscured"
    BLOCK = "block"


_PAPER_CONTRAST = 20


def _solid(ink: np.ndarray, rows: int, cols: int) -> np.ndarray:
    return cv2.erode(ink, np.ones((rows, cols), np.uint8), borderType=cv2.BORDER_CONSTANT, borderValue=(0,))


def _cover(patch: np.ndarray) -> CellInk:
    """Require a solid core and visible margins on all sides. Never infer what a block covers."""
    if not patch.size:
        return CellInk.TRACES
    h, w = patch.shape
    edges = (patch[0], patch[-1], patch[:, 0], patch[:, -1])
    paper = max(float(edge.mean()) for edge in edges)
    # Light lettering on a dark field has the opposite polarity. A solid
    # black field with no lighter strokes still has no readable content.
    if patch.max() >= 128 and all(edge.max() < 128 for edge in edges):
        patch = 255 - patch
        paper = 255 - paper
    dark = patch < 128
    if not dark[h // 4 : h - h // 4, w // 4 : w - w // 4].all():
        # A single redacted line can be narrow in a tall or wide field.
        # Require both thickness beyond a ruling and length beyond a glyph.
        thickness = _COVER_THICKNESS
        blocks = (
            (max(thickness, h // 5), max(thickness, w // 5)),
            (thickness, max(3 * thickness, w // 2)),
            (max(3 * thickness, h // 2), thickness),
        )
        # A grey cover contrasts with the surrounding paper. Require a flat
        # interior so that textured shadows and dense text do not qualify.
        shade = paper - _PAPER_CONTRAST
        area = np.count_nonzero(patch < max(128, shade))
        for rows, cols in blocks:
            if area < rows * cols or h < rows or w < cols:
                continue
            kernel = np.ones((rows, cols), np.uint8)
            lightest = cv2.dilate(patch, kernel, borderType=cv2.BORDER_CONSTANT, borderValue=(255,))
            if lightest.min() < 128:
                return CellInk.OBSCURED
            contrast = np.subtract(lightest, cv2.erode(patch, kernel))
            if (np.less(lightest, shade) & (contrast <= _PAPER_CONTRAST)).any():
                return CellInk.OBSCURED
        return CellInk.TRACES
    for axis in (0, 1):
        # A block touching a border can continue in the next field. An
        # off-centre one can leave another line of the same field visible.
        filled = dark.mean(axis=axis) > 0.5
        start, end = int(filled.argmax()), int(filled[::-1].argmax())
        if not start or not end or abs(start - end) > 2 * _SKEW:
            return CellInk.OBSCURED
        trace = dark.any(axis=axis)
        if trace[: max(0, start - _SKEW)].any() or trace[len(trace) - end + _SKEW :].any():
            return CellInk.OBSCURED
    return CellInk.BLOCK


def _interior(gray: np.ndarray, box: tuple[int, int, int, int]) -> np.ndarray:
    left, top, right, bottom = box
    return gray[top + _SKEW + 1 : bottom - _SKEW, left + _SKEW + 1 : right - _SKEW]


def _filter_ink(gray: np.ndarray) -> np.ndarray:
    # A median filter alone erases one-pixel dashes. Keep horizontal strokes
    # while still rejecting isolated compression specks.
    strokes = cv2.morphologyEx(gray, cv2.MORPH_CLOSE, np.ones((1, 3), np.uint8))
    return np.minimum(cv2.medianBlur(gray, 3), strokes)


def _has_ink(patch: np.ndarray) -> bool:
    # A faint stroke on white paper still has local contrast. A uniformly
    # off-white background alone does not establish a mark.
    return not patch.size or patch.min() < 220 or np.ptp(patch) > _PAPER_CONTRAST


def _native_grid_text(page: fitz.Page, rect: fitz.Rect, panel: np.ndarray, grid: ScanGrid, to_panel: fitz.Matrix) -> bool:
    """A raster frame can carry native print. Require every cell's ink to be accounted for."""
    from documents.files.printed import printed_blocks

    obscured: list[fitz.Rect] = []
    gray = _filter_ink(panel)
    remainder = gray.copy()
    printed = False
    for block in printed_blocks(page, rect, raw=True, obscured=obscured):
        for line in block["lines"]:
            for span in line["spans"]:
                if span["alpha"] != 255:
                    return False
                for char in span["chars"]:
                    if char["c"].strip():
                        x, y, right, bottom = (fitz.Rect(char["bbox"]) * to_panel).irect
                        remainder[max(y, 0) : bottom, max(x, 0) : right] = 255
                        printed = True
    if not printed or obscured:
        return False
    for span in grid.spans:
        box = grid.box(span)
        ink = _interior(remainder, box)
        # A divider can continue through a merged margin. Ignore only the
        # full-height stroke on a known axis, not a short mark beside it.
        for axis in grid.xs[span[1] + 1 : span[3]]:
            x = axis - box[0] - _SKEW - 1
            band = ink[:, max(0, x - _SKEW) : x + _SKEW + 1]
            band[:, (band < 255 - _PAPER_CONTRAST).all(axis=0)] = 255
        if _has_ink(ink) or _cover(_interior(gray, box)) is not CellInk.TRACES:
            return False
    # Irregular joins can leave unassigned slots. Also check those and the
    # margins outside the frame, away from the rulings already inspected.
    for image, lines in ((remainder, grid.ys), (remainder.T, grid.xs)):
        for line in lines:
            image[max(0, line - _SKEW) : line + _SKEW + 1] = 255
    return not _has_ink(_interior(remainder, (0, 0, panel.shape[1], panel.shape[0])))


def marked_cells(page: fitz.Page, matrix: fitz.Matrix, grids: tuple[ScanGrid, ...]) -> Iterator[dict[tuple[int, int], CellInk]]:
    """An ink trace or obstruction prevents a blank finding. It cannot prove a transcription."""
    pix = page.get_pixmap(matrix=matrix, colorspace=fitz.csGRAY)
    gray = _filter_ink(np.frombuffer(pix.samples_mv, np.uint8).reshape((pix.height, pix.width)))
    for grid in grids:
        marked = {}
        for span in grid.spans:
            interior = _interior(gray, grid.box(span))
            if _has_ink(interior):
                marked[span[0] + 1, span[1] + 1] = _cover(interior)
        yield marked


def graphic_covers(pixels: fitz.Pixmap, grid: ScanGrid, marks: Mapping[tuple[int, int], CellInk]) -> dict[tuple[int, int], tuple[int, int, int, int]]:
    """Exclude flat covers from graphic evidence. A textured shadow can still be inspected for pictures."""
    pix = fitz.Pixmap(fitz.csGRAY, pixels)
    gray = np.frombuffer(pix.samples, np.uint8).reshape((pix.height, pix.width))
    covers = {}
    for span in grid.spans:
        key = span[0] + 1, span[1] + 1
        if marks.get(key) not in (CellInk.BLOCK, CellInk.OBSCURED):
            continue
        box = grid.box(span)
        patch = _interior(gray, box)
        core = _solid((patch < 128).astype(np.uint8), _COVER_THICKNESS, _COVER_THICKNESS)
        if not core.any() or np.ptp(patch[core != 0]) <= _PAPER_CONTRAST:
            covers[key] = box
    return covers


def labelled_grid(rendered: bytes, grid: ScanGrid, scale: float, *, through_row: int | None = None) -> bytes:
    """Show the table or its header band with the same one-based physical addresses."""
    pixels = cv2.imdecode(np.frombuffer(rendered, np.uint8), cv2.IMREAD_COLOR)
    xs, ys = ([round((p - axis[0]) * scale) for p in axis] for axis in (grid.xs, grid.ys))
    left, top = round(grid.xs[0] * scale), round(grid.ys[0] * scale)
    bottom = top + ys[-1]
    if through_row is not None:
        # Match the cited anchors, including the end of any vertical merge.
        # Neighbouring rows in that extension keep their own printed numbers.
        anchors = [span for span in grid.spans if span[0] < through_row]
        bottom = round(max(grid.box(span)[3] for span in anchors) * scale)
        ys = ys[: max(span[2] for span in anchors) + 1]
    panel = pixels[top:bottom, left : left + xs[-1]]
    border = 40
    image = cv2.copyMakeBorder(panel, border, border, border, border, cv2.BORDER_CONSTANT, value=(255, 255, 255))
    for horizontal, axis in ((True, xs), (False, ys)):
        for number, (a, b) in enumerate(pairwise(axis), 1):
            label = str(number)
            size = min(0.65, (b - a) / (24 * len(label)))
            (width, height), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, size, 1)
            center = border + (a + b) // 2
            for side in (border // 2, image.shape[0 if horizontal else 1] - border // 2):
                x, y = (center, side) if horizontal else (side, center)
                cv2.putText(image, label, (x - width // 2, y + height // 2), cv2.FONT_HERSHEY_SIMPLEX, size, (180, 50, 0), 1, cv2.LINE_AA)
    return cv2.imencode(".png", image)[1].tobytes()


def indexed_images(
    rendered: bytes,
    grids: tuple[ScanGrid, ...],
    scale: float,
    *,
    limit: int,
    selected: set[int] | None,
    enlarge: bool = False,
    by_column: bool = False,
    context: bool = False,
) -> Iterator[tuple[list[int], bytes]]:
    """Pack crops with visible address tags. A clipped response cannot shift any subsequent cell."""
    pixels = cv2.imdecode(np.frombuffer(rendered, np.uint8), cv2.IMREAD_COLOR)
    width, height = 1536, 1440
    sheet = np.full((height, width, 3), 235, np.uint8)
    x, y, line_height = 0, 0, 0
    keys: list[int] = []
    # Keep stable physical addresses while changing the neighbours in the second view.
    cells = [(i, g, s) for i, (g, s) in enumerate((g, s) for g in grids for s in g.spans)]
    if by_column:
        cells.sort(key=lambda item: (item[1].ys[0], item[2][1], item[2][0]))
    for i, grid, span in cells:
        if selected is not None and i not in selected:
            continue
        x0, y0, x1, y1 = (round(n * scale) for n in grid.box(span))
        crop = pixels[y0:y1, x0:x1]
        h, w = crop.shape[:2]
        if min(h, w) < 4:
            continue
        zoom = min(4.0 if enlarge else 3.0, max(1.5, (165 if enlarge else 80) / h, (96 if enlarge else 64) / w), (width - 75) / w, (height - 12) / h)
        if context:
            margin = min(36, max(12, min(w, h) // 3))
            left, top = max(0, x0 - margin), max(0, y0 - margin)
            crop = pixels[top : y1 + margin, left : x1 + margin]
            target = fitz.Rect(x0 - left, y0 - top, x1 - left, y1 - top)
            pic = _boxed_cell(crop, target, min(zoom, (width - 95) / crop.shape[1], (height - 32) / crop.shape[0]))
        else:
            pic = cv2.resize(crop, None, fx=zoom, fy=zoom, interpolation=cv2.INTER_CUBIC)
        h, w = pic.shape[:2]
        if x + 67 + w > width:
            x, y, line_height = 0, y + line_height, 0
        if keys and (y + max(h, 28) + 8 > height or len(keys) == limit):
            yield keys, cv2.imencode(".png", sheet[: y + line_height])[1].tobytes()
            x, y, line_height = 0, 0, 0
            keys = []
            sheet.fill(235)
        keys.append(i)
        cv2.rectangle(sheet, (x + 3, y + 4), (x + 55, y + 27), (180, 50, 0), -1)
        cv2.putText(sheet, str(len(keys)), (x + 10, y + 22), cv2.FONT_HERSHEY_SIMPLEX, 0.62, (255, 255, 255), 1, cv2.LINE_AA)
        sheet[y + 4 : y + 4 + h, x + 56 : x + 56 + w] = pic
        x += w + 67
        line_height = max(line_height, max(h, 28) + 8)
    if keys:
        yield keys, cv2.imencode(".png", sheet[: y + line_height])[1].tobytes()
