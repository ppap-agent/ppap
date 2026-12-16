"""Select printed cells before OCR. Only visible rulings can separate cells on a scan."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from itertools import pairwise

import cv2
import fitz
import numpy as np

# Indices into the upright raster. A span ends just before its last row and column.
Span = tuple[int, int, int, int]
# Two nearby peaks from one skewed ruling form one axis. Test the full
# neighbourhood on both sides of that same axis when deciding a local merge.
_SKEW = 3


@dataclass(frozen=True)
class ScanGrid:
    xs: tuple[int, ...]
    ys: tuple[int, ...]
    spans: tuple[Span, ...]

    def box(self, span: Span) -> tuple[int, int, int, int]:
        top, left, bottom, right = span
        return self.xs[left], self.ys[top], self.xs[right], self.ys[bottom]


def _rulings(pixels: np.ndarray, *, vertical: bool) -> tuple[list[int], np.ndarray]:
    # Compare to the paper on BOTH sides. One edge of a redaction isn't a ruling.
    ink = pixels.astype(np.int16)
    strokes = ink[3:-3] + 10 < np.minimum(ink[6:], ink[:-6])
    near = ink[3:-3] + 10 < np.minimum(ink[5:-1], ink[1:-5])
    if vertical:
        # In narrow columns the paper between a divider and a redaction
        # may be only two pixels wide. Still require contrast on both sides.
        strokes |= near
    joined = cv2.morphologyEx(strokes.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((1, 5), np.uint8))
    # Bridge small gaps from compression, but discard isolated glyph strokes.
    lines = cv2.morphologyEx(joined, cv2.MORPH_OPEN, np.ones((1, 27), np.uint8))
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
    if not vertical:
        # Once the horizontal axis is established, retain dividers just above a filled cell.
        joined = cv2.morphologyEx((strokes | near).astype(np.uint8), cv2.MORPH_CLOSE, np.ones((1, 5), np.uint8))
    return coordinates, cv2.morphologyEx(joined, cv2.MORPH_OPEN, np.ones((1, 11), np.uint8))


def _spans(xs: list[int], ys: list[int], vertical: np.ndarray, horizontal: np.ndarray) -> tuple[Span, ...]:
    """Join adjacent slots without a divider. An L-shaped opening cannot certify any constituent."""
    rows, cols = len(ys) - 1, len(xs) - 1
    slots = np.zeros((2 * rows - 1, 2 * cols - 1), np.uint8)
    slots[::2, ::2] = 1

    def open_edges(canvas: np.ndarray, along: list[int], across: list[int], strokes: np.ndarray) -> None:
        for j, x in enumerate(across[1:-1]):
            center = x - 3  # The contrast filter omits the outer three pixels.
            line = strokes[max(0, center - _SKEW) : center + _SKEW + 1].any(axis=0)
            for i, (y, end) in enumerate(pairwise(along)):
                edge = line[y + 2 : end - 2]
                # Short strokes floating between two rulings are often a label
                # across merged cells. A short separator must join the grid.
                detached = not edge[:_SKEW].any() and not edge[-_SKEW:].any()
                floating = edge.size >= 11 and edge.sum() < (27 if detached else 2 * _SKEW)
                if edge.mean() < 0.35 or floating:
                    canvas[2 * i, 2 * j + 1] = 1

    open_edges(slots, ys, xs, vertical)
    open_edges(slots.T, xs, ys, horizontal)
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


def ruled_grids(page: fitz.Page, turn: int, rendered: bytes) -> tuple[ScanGrid, ...]:
    """Use a fixed raster to enumerate grid positions for both readings, including each panel's margins."""
    image = cv2.imdecode(np.frombuffer(rendered, np.uint8), cv2.IMREAD_GRAYSCALE)
    height, width = image.shape
    grids = []
    for start, end in _panels(page, turn, height):
        panel = image[start:end]
        if min(panel.shape) < 24:
            return ()
        xs, vertical = _rulings(panel.T, vertical=True)
        ys, horizontal = _rulings(panel, vertical=False)
        # Sparse forms and diagrams require the whole-page reader. Do not treat their boxes as a table.
        if len(xs) < 2 or len(ys) < 4 or (len(xs) - 1) * (len(ys) - 1) < 40 or len(xs) * len(ys) > 5000:
            return ()
        if ys[-1] - ys[0] < len(panel) / 4:
            return ()
        # A scan clipped at the edge of an open table may lack the outer
        # border. Keep the column bounded by the remaining horizontal lines.
        lefts, rights = [], []
        for y in ys:
            cols = np.flatnonzero(horizontal[y - 3])
            lefts.append(int(cols[0]))
            rights.append(int(cols[-1]))
        if xs[0] - sorted(lefts)[1] > 8:
            xs.insert(0, min(lefts))
        if sorted(rights)[-2] - xs[-1] > 8:
            xs.append(max(rights))
        spans = _spans(xs, ys, vertical, horizontal)
        if len(spans) < (len(xs) - 1) * (len(ys) - 1) / 4:
            return ()
        # Include any writing to either side of the extreme ruling.
        if xs[0] > 6 and np.any(np.less(panel[:, : xs[0] - 5], 160)):
            xs[0] = 0
        if width - xs[-1] > 6 and np.any(np.less(panel[:, xs[-1] + 5 :], 160)):
            xs[-1] = width
        # The title, notes and signatures outside the ruling belong to this same panel.
        if ys[0] > 6:
            spans = ((0, 0, 1, len(xs) - 1), *((a + 1, b, c + 1, d) for a, b, c, d in spans))
            ys.insert(0, 0)
        if len(panel) - ys[-1] > 6:
            spans += ((len(ys) - 1, 0, len(ys), len(xs) - 1),)
            ys.append(len(panel))
        grids.append(ScanGrid(tuple(xs), tuple(start + y for y in ys), spans))
    return tuple(grids)


def indexed_images(rendered: bytes, grids: tuple[ScanGrid, ...], scale: float, *, limit: int, selected: set[int] | None, enlarge: bool = False) -> Iterator[tuple[list[int], bytes]]:
    """Pack crops with visible address tags. A clipped response cannot shift any subsequent cell."""
    pixels = cv2.imdecode(np.frombuffer(rendered, np.uint8), cv2.IMREAD_COLOR)
    width, height = 1536, 1440
    sheet = np.full((height, width, 3), 235, np.uint8)
    x, y, line_height = 0, 0, 0
    keys: list[int] = []
    for i, (grid, span) in enumerate((g, s) for g in grids for s in g.spans):
        if selected is not None and i not in selected:
            continue
        x0, y0, x1, y1 = (round(n * scale) for n in grid.box(span))
        crop = pixels[y0:y1, x0:x1]
        h, w = crop.shape[:2]
        if min(h, w) < 4:
            continue
        zoom = min(4.0 if enlarge else 3.0, max(1.0, (165 if enlarge else 62) / h, 46 / w), (width - 75) / w, (height - 12) / h)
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
