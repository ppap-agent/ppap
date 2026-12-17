"""Read what is printed on one PDF page. Geometry may outlive the text it covers."""

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from functools import cached_property
from itertools import batched
from math import isqrt
from typing import Any, NamedTuple

import fitz


def line_rectangles(items: list[Any]) -> list[list[float]] | None:
    """The rectangles a path of straight lines fills, one per closed axis-aligned subpath; None if any subpath is not one."""
    subpaths: list[list[Any]] = []
    current: list[Any] | None = None
    for item in items:
        if item[0] != "l":
            return None
        if current is None or current[-1] != item[1]:
            current = [item[1]]
            subpaths.append(current)
        current.append(item[2])
        # A subpath closes when it returns to its start; the next one may begin at that same point.
        if len(current) > 3 and current[-1] == current[0]:
            current = None
    rectangles = []
    for points in subpaths:
        corners = points[:-1] if points[-1] == points[0] else points
        xs, ys = {point[0] for point in corners}, {point[1] for point in corners}
        if len(corners) != 4 or len(xs) != 2 or len(ys) != 2 or any(a[0] != b[0] and a[1] != b[1] for a, b in zip(corners, corners[1:] + corners[:1])):
            return None
        rectangles.append([min(xs), min(ys), max(xs), max(ys)])
    return rectangles


class _Overlay(NamedTuple):
    order: int
    box: tuple
    solid: bool


def _overlays(path: dict, min_width: float) -> Iterator[tuple[tuple, bool]]:
    """Return drawing bounds and whether the entire rectangle is opaque."""
    items = path["items"]
    if fill := path.get("fill_opacity"):
        # A nonzero alpha may still render as a solid colour. A compound
        # path may have holes. In either case check the rendered glyph.
        if all(item[0] == "re" for item in items):
            for _, rect, _ in items:
                yield rect, fill == 1 and len(items) == 1
        elif rectangles := line_rectangles(items):
            for bounds in rectangles:
                yield tuple(bounds), fill == 1 and len(rectangles) == 1
        else:
            yield path["rect"], False
    if (stroke := path.get("stroke_opacity")) and path.get("dashes") == "[] 0":
        half = path["width"] / 2
        for item in items:
            if item[0] == "re":
                # Only the four sides are painted. Corner joins need the visible page.
                x, y, right, bottom = item[1]
                for edge in (x, right):
                    yield (edge - half, y - half, edge + half, bottom + half), False
                for edge in (y, bottom):
                    yield (x - half, edge - half, right + half, edge + half), False
                continue
            if item[0] not in ("l", "c"):
                continue
            _, *points = item
            (x, y), (right, bottom) = points[0], points[-1]
            if item[0] == "l" and x == right:
                yield (x - half, min(y, bottom), x + half, max(y, bottom)), stroke == 1
            elif item[0] == "l" and y == bottom:
                yield (min(x, right), y - half, max(x, right), y + half), stroke == 1
            elif path["width"] >= min_width:
                xs, ys = zip(*points)
                yield (min(xs) - half, min(ys) - half, max(xs) + half, max(ys) + half), False


def _covers(page: fitz.Page, min_width: float, paths: bool, images: list[tuple[int, tuple]]) -> Iterator[_Overlay]:
    if paths:
        clips: list[tuple[int, tuple]] = []
        for path in page.get_cdrawings(extended=True):
            while clips and clips[-1][0] >= path["level"]:
                clips.pop()
            if path["type"] == "clip":
                clips.append((path["level"], path["scissor"]))
            elif "seqno" in path:
                for rect, solid in _overlays(path, min_width):
                    if rect[2] - rect[0] < min_width:
                        continue
                    if clips:
                        left, top, right, bottom = clips[-1][1]
                        rect = (max(left, rect[0]), max(top, rect[1]), min(right, rect[2]), min(bottom, rect[3]))
                    yield _Overlay(path["seqno"], rect, solid)
    if images:
        opaque = {image["bbox"] for image in page.get_image_info() if not image["has-mask"]}
        for i, rect in images:
            yield _Overlay(i, rect, rect in opaque)


def _ink_characters(page: fitz.Page) -> Iterator[tuple[dict, tuple]]:
    flags = fitz.TEXTFLAGS_TEXT | fitz.TEXT_IGNORE_ACTUALTEXT | fitz.TEXT_ACCURATE_BBOXES
    for block in page.get_text("rawdict", flags=flags)["blocks"]:
        for line in block["lines"]:
            for span in line["spans"]:
                if span["alpha"]:
                    for char in span["chars"]:
                        yield char, span["bbox"]


def _span_overlays(spans: list[dict], covers: list[_Overlay]) -> list[list[_Overlay]]:
    """Share a vertical search band between nearby spans, preserving both original orders."""
    nearby = [covers] * len(spans)
    if len(spans) < 2 or not covers:
        return nearby
    by_height = sorted(range(len(spans)), key=lambda i: spans[i]["bbox"][1])
    for group in batched(by_height, isqrt(len(spans))):
        top = spans[group[0]]["bbox"][1]
        bottom = max(spans[i]["bbox"][3] for i in group)
        band = [o for o in covers if o.box[1] < bottom and o.box[3] > top]
        for i in group:
            nearby[i] = band
    return nearby


def _covered_glyphs(page: fitz.Page) -> Counter[tuple[float, float]]:
    """Use the actual ink height. A decimal point sits well below the centre of the font box."""
    covered: Counter[tuple[float, float]] = Counter()
    spans = [span for span in page.get_texttrace() if span["type"] != 3 and span["opacity"]]
    if not spans:
        return covered
    # Discard pen strokes narrower than half the narrowest glyph before
    # comparing dense drawing paths with individual text positions.
    horizontal = all(span["dir"] == (1, 0) for span in spans)
    width = min((b[2] - b[0] for span in spans for _, _, _, b in span["chars"]), default=0) if horizontal else 0
    paths = False
    images = []
    for i, (kind, rect) in enumerate(page.get_bboxlog()):
        if kind in ("fill-path", "stroke-path"):
            paths = True
        elif kind == "fill-image":
            images.append((i, rect))
    if not paths and not images and not any(span["color"] == (1, 1, 1) for span in spans):
        return covered
    # A cropped drawing can trace an entire off-page assembly. Only origins in
    # the page's actual text can consume a trace, including repeated origins.
    ink = [(char, box) for char, box in _ink_characters(page) if not char["c"].isspace()]
    origins = {char["origin"] for char, _ in ink}
    spans = [span for span in spans if any(origin in origins for _, _, origin, _ in span["chars"])]
    if not spans:
        return covered
    covers = list(_covers(page, width / 2, paths, images))
    paper = _Overlay(-1, tuple(page.rect * page.derotation_matrix), False)
    candidates: dict[tuple, list[tuple[int, list[_Overlay]]]] = defaultdict(list)
    for span, nearby in zip(spans, _span_overlays(spans, covers), strict=True):
        x0, y0, x1, y1 = span["bbox"]
        overlap = [o for o in nearby if o.box[0] < x1 and o.box[2] > x0 and o.box[1] < y1 and o.box[3] > y0]
        if span["color"] == (1, 1, 1):
            overlap.append(paper)
        if not overlap:
            continue
        for _, _, origin, (x, y, xx, yy) in span["chars"]:
            possible = [o for o in overlap if o.box[0] < xx and o.box[2] > x and o.box[1] < yy and o.box[3] > y]
            if possible:
                candidates[origin].append((span["seqno"], possible))
    if not candidates:
        return covered

    display = pixels = rendered = None
    scale = fitz.Matrix(3, 3)
    rotation = page.rotation_matrix
    for char, span_box in ink:
        occurrences = candidates.get(char["origin"])
        if not occurrences:
            continue
        x, y, xx, yy = char["bbox"]
        order, overlays = occurrences.pop(0)
        for overlay in overlays:
            left, top, right, bottom = overlay.box
            if not (left < (x + xx) / 2 < right and top < (y + yy) / 2 < bottom and bottom - top >= (yy - y) / 2 and right - left >= (xx - x) / 2):
                continue
            if overlay.order < order or not overlay.solid:
                # Backgrounds and translucent covers may leave ink visible. Render once
                # per span, but check each glyph so a visible neighbour cannot vouch for it.
                if pixels is None or rendered != span_box:
                    display = display or page.get_displaylist()
                    pixels = display.get_pixmap(matrix=scale, clip=fitz.Rect(span_box) * rotation, alpha=False)
                    rendered = span_box
                if pixels.color_count(clip=(fitz.Rect(char["bbox"]) * rotation * scale).irect) != 1:
                    continue
            covered[char["origin"]] += 1
            break
    return covered


def _bounds(parts: list[dict]) -> tuple[float, ...]:
    box = fitz.Rect()
    for part in parts:
        box |= fitz.Rect(part["bbox"])
    return tuple(box)


def _in_clip(box: fitz.Rect | None, bounds: tuple) -> bool:
    # Use the same centre rule as native tables, including rounded text and cell edges.
    if box is None:
        return True
    x, y, right, bottom = bounds
    return box.x0 <= (x + right) / 2 < box.x1 and box.y0 <= (y + bottom) / 2 < box.y1


def _exclude_covered(spans: list[dict], covered: Counter, obscured: list[fitz.Rect] | None, clip: fitz.Rect | None) -> None:
    # A number can use several fonts. Remove a covered token before clipping
    # so that neither a suffix nor two surviving digits can become a new value.
    chars = [char for span in spans for char in span["chars"]]
    masked = set()
    for i, char in enumerate(chars):
        if covered[char["origin"]]:
            covered[char["origin"]] -= 1
            masked.add(i)
    if masked:
        for token in re.finditer(r"\S+", "".join(c["c"] for c in chars)):
            if not masked.isdisjoint(range(*token.span())):
                group = chars[token.start() : token.end()]
                box = fitz.Rect(_bounds(group))
                if obscured is not None and (clip is None or box.intersects(clip)):
                    obscured.append(box)
                for char in group:
                    char["c"] = ""
    for span in spans:
        span["chars"] = [c for c in span["chars"] if c["c"] and _in_clip(clip, c["bbox"])]
        if span["chars"]:
            span["bbox"] = _bounds(span["chars"])


def printed_blocks(page: fitz.Page, clip: fitz.Rect | None = None, *, raw: bool = False, obscured: list[fitz.Rect] | None = None) -> Iterator[dict]:
    """Keep the visible spans in original reading order and retain their coordinates."""
    if clip is not None:
        clip = fitz.Rect(clip)
    covered = _covered_glyphs(page)
    filter_chars = bool(covered) or clip is not None
    mode = "rawdict" if raw or filter_chars else "dict"
    flags = fitz.TEXTFLAGS_TEXT | fitz.TEXT_IGNORE_ACTUALTEXT
    for block in page.get_text(mode, flags=flags)["blocks"]:
        lines = []
        for line in block.get("lines", ()):
            spans = [span for span in line["spans"] if span["alpha"]]
            if filter_chars:
                _exclude_covered(spans, covered, obscured, clip)
                spans = [span for span in spans if span["chars"]]
                if not raw:
                    for span in spans:
                        span["text"] = "".join(c["c"] for c in span.pop("chars"))
            if spans:
                if filter_chars or len(spans) != len(line["spans"]):
                    line["bbox"] = _bounds(spans)
                line["spans"] = spans
                lines.append(line)
        if lines:
            block["lines"] = lines
            block["bbox"] = _bounds(lines)
            yield block


def _line_text(line: dict) -> str:
    return "".join(span["text"] for span in line["spans"])


def printed_text_blocks(page: fitz.Page, *, obscured: list[fitz.Rect] | None = None) -> list[tuple]:
    """Text block coordinates and numbers from the original page, in PyMuPDF order."""
    return [(*block["bbox"], "".join(_line_text(line) + "\n" for line in block["lines"]), block["number"], 0) for block in printed_blocks(page, obscured=obscured)]


def printed_lines(page: fitz.Page, clip: fitz.Rect | None = None) -> Iterator[tuple[str, fitz.Rect, bool]]:
    for block in printed_blocks(page, clip):
        for line in block["lines"]:
            yield _line_text(line), fitz.Rect(line["bbox"]), all(span["alpha"] < 128 for span in line["spans"])


def printed_text(page: fitz.Page, clip: fitz.Rect | None = None, *, obscured: list[fitz.Rect] | None = None) -> str:
    return "".join(_line_text(line) + "\n" for block in printed_blocks(page, clip, obscured=obscured) for line in block["lines"])


class PrintedText:
    """Text and positions detached from the input file, usable after the document closes."""

    def __init__(self, page: fitz.Page):
        self.rect = page.rect
        self.obscured: list[fitz.Rect] = []
        self.blocks = list(printed_blocks(page, raw=True, obscured=self.obscured))
        self.lines = [line for block in self.blocks for line in block["lines"]]

    @cached_property
    def words(self) -> list[tuple]:
        return _words(self.blocks)

    def text(self, clip: fitz.Rect | None = None, *, obscured: list[fitz.Rect] | None = None) -> str:
        box = fitz.Rect(clip) if clip is not None else None
        if obscured is not None:
            obscured.extend(rect for rect in self.obscured if box is None or box.intersects(rect))

        lines = []
        for line in self.lines:
            if box is not None:
                left, top, right, bottom = line["bbox"]
                if right <= box.x0 or left >= box.x1 or top >= box.y1 or bottom <= box.y0:
                    continue
            text = "".join(c["c"] for span in line["spans"] for c in span["chars"] if _in_clip(box, c["bbox"]))
            if text:
                lines.append(text + "\n")
        return "".join(lines)


class PrintedPage(PrintedText):
    """A live page can also use the native search and table geometry."""

    def __init__(self, page: fitz.Page):
        super().__init__(page)
        self.page = page

    @cached_property
    def native(self) -> bool:
        # Built-in word, search and table operations also consume the invisible layer.
        return not self.obscured and self.text() == self.page.get_text()

    def search(self, label: str) -> list[fitz.Rect]:
        matches = self.page.search_for(label)
        if not matches or self.native:
            return matches
        return [box for box in matches if label.casefold() in self.text(box).casefold()]


def printed_words(page: fitz.Page, clip: fitz.Rect | None = None, *, sort: bool = False, obscured: list[fitz.Rect] | None = None) -> list[tuple]:
    """Use word boxes from the same visible characters as the text reader."""
    words = _words(printed_blocks(page, clip, raw=True, obscured=obscured))
    return sorted(words, key=lambda word: (word[3], word[0])) if sort else words


def _words(blocks: Iterable[dict]) -> list[tuple]:
    words = []
    for block in blocks:
        for line_no, line in enumerate(block["lines"]):
            chars = [c for span in line["spans"] for c in span["chars"]]
            for i, match in enumerate(re.finditer(r"\S+", "".join(c["c"] for c in chars))):
                box = _bounds(chars[match.start() : match.end()])
                words.append((*box, match.group(), block["number"], line_no, i))
    return words


def printed_table(page: fitz.Page, table: Any, *, obscured: list[fitz.Rect] | None = None) -> list[list[str | None]]:
    """Keep the grid. On mixed pages assign only printed glyphs by centre, as for native cells."""
    view = PrintedPage(page)
    if view.native:
        return table.extract()
    if obscured is not None:
        obscured.extend(box for box in view.obscured if box.intersects(table.bbox))

    def cell_text(cell: tuple | None) -> str | None:
        if cell is None:
            return None
        box = fitz.Rect(cell)
        if any(box.intersects(mask) for mask in view.obscured):
            return None
        return view.text(box).strip()

    return [[cell_text(cell) for cell in row.cells] for row in table.rows]
