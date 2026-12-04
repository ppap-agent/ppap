"""A readable copy of a PDF whose scanned table pages the platform vision model has transcribed.

A page without a text layer is turned upright, read twice at two resolutions, and the two readings are compared cell
by cell. The copy replaces each transcribed page, at its own page number, with a vector page that draws the tables
and writes their text, so table conversion and text readers read it like a native page. A cell the two readings
disagree on (or either could not make out) is written ``〔看不清〕``. A page that cannot be transcribed stays the
original scan. Verdicts stay with the checkers; the copy is never evidence of a position on the original page.
"""

from __future__ import annotations

import re
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import fitz

from audit.engine.runtime import get_runtime
from audit.tools.compare import compact

UNREADABLE = "〔看不清〕"
# Machine-transcribed text as cited: the reader can tell it from text read off a native page.
TRANSCRIBED = "机器转写："

ORIENTATION_DPI = 72
# Two independent readings, at different resolutions so neither repeats the other's request; a third settles a shape tie.
READING_DPIS = (150, 200, 250)
WORKERS = 4

Read = Callable[[list[bytes], str, dict, str], dict]

ORIENTATION_PROMPT = (
    "这四张图是同一页文件按不同角度摆放的样子。找出文字是正的那一张：横排文字从左到右、从上到下阅读，标题在页面上方。title 先抄下那一张最上方的一行文字，upright 再写那一张的序号（1–4）。"
)
ORIENTATION_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "upright"],
    "properties": {"title": {"type": "string"}, "upright": {"type": "integer", "enum": [1, 2, 3, 4]}},
}
# The same four views in different orders: a vote that leans on a position cannot agree with itself.
ORIENTATION_ORDERS = ((0, 90, 180, 270), (180, 270, 0, 90), (270, 180, 90, 0))

TRANSCRIPTION_PROMPT = (
    "图像是一页扫描的表格类文件。逐字转写页面上的文字：不判断、不补全、不翻译、不改写，拼写、大小写、符号和标点照原样。"
    "title 是页面标题，没有写 null。"
    "header 是表格以外的文字，按从上到下的顺序：带标签的写成 label 和 value（例如表格上方的编制、日期，下方的批准、审核），"
    "标签后没有值的 value 写空字符串；不带标签的文字（例如表单编号、公司名称）label 写原文，value 写空字符串。"
    "tables 是页面上的每一张表格，按从上到下的顺序：title 是表格自己的标题，没有写 null；"
    "columns 是列头，多行表头用“/”连接上下层；rows 是每一数据行，按 columns 的顺序给每一格的原文，"
    "每行的格数与 columns 相同；空格写空字符串，看不清的格写 null；合并格的值只写在它的第一格，其余格写空字符串。只返回 JSON。"
)
_TEXT = {"type": ["string", "null"]}
TRANSCRIPTION_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "header", "tables"],
    "properties": {
        "title": _TEXT,
        "header": {
            "type": "array",
            "items": {"type": "object", "additionalProperties": False, "required": ["label", "value"], "properties": {"label": _TEXT, "value": _TEXT}},
        },
        "tables": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["title", "columns", "rows"],
                "properties": {"title": _TEXT, "columns": {"type": "array", "items": _TEXT}, "rows": {"type": "array", "items": {"type": "array", "items": _TEXT}}},
            },
        },
    },
}


@dataclass(frozen=True)
class TranscribedPage:
    page: int
    # Degrees the page image was turned clockwise to read upright.
    rotation: int
    # The cells the two readings disagree on, e.g. 表1第3行“编号”.
    unreadable: tuple[str, ...]
    # The resolutions of the two readings that were compared.
    dpis: tuple[int, int]
    # Seconds of each model reading of this page (orientation votes, then transcriptions).
    seconds: tuple[float, ...]


@dataclass(frozen=True)
class FailedPage:
    page: int
    # A code, never model output: orientation_disputed, table_shape_mismatch, no_text, model_failed:<code>, ...
    code: str


@dataclass(frozen=True)
class Manifest:
    """What a readable copy holds in place of the original's scanned pages."""

    transcribed: tuple[TranscribedPage, ...] = ()
    failed: tuple[FailedPage, ...] = ()

    def page(self, number: int) -> TranscribedPage | None:
        return next((page for page in self.transcribed if page.page == number), None)

    @property
    def pages(self) -> tuple[int, ...]:
        return tuple(page.page for page in self.transcribed)


def readable_pdf(path: str | Path) -> tuple[str, Manifest]:
    """The file a table or text reader opens for this frozen original, and what was transcribed in it.

    Without a runtime that transcribes (no model, or not a PDF), the original itself with an empty manifest.
    """
    runtime = get_runtime()
    prepare = getattr(runtime, "readable_pdf", None) if runtime is not None else None
    if not callable(prepare) or Path(path).suffix.lower() != ".pdf":
        return str(path), Manifest()
    return prepare(path)


def page_span(pages: Sequence[int]) -> str:
    """第3–4、7页 style: consecutive pages joined by a dash."""
    runs: list[list[int]] = []
    for number in sorted(set(pages)):
        if runs and number == runs[-1][-1] + 1:
            runs[-1].append(number)
        else:
            runs.append([number])
    return "、".join(str(run[0]) if len(run) == 1 else f"{run[0]}–{run[-1]}" for run in runs)


def _default_read(images: list[bytes], prompt: str, schema: dict, name: str) -> dict:
    from audit.tools.visual import transcribe

    return transcribe(images, prompt, schema, name=name)


def _failure(error: BaseException) -> str:
    code = getattr(error, "code", None)
    return f"model_failed:{code if isinstance(code, str) and re.fullmatch(r'[a-z_.]{1,64}', code) else type(error).__name__}"


class _Pool:
    """Bounded model reads; each runs in a copy of the caller's context (model access, runtime, call scope)."""

    def __init__(self, read: Read, workers: int) -> None:
        self.read, self.executor = read, ThreadPoolExecutor(max_workers=workers, thread_name_prefix="scan-transcription")

    def submit(self, images: list[bytes], prompt: str, schema: dict, name: str):
        def timed() -> tuple[float, Any]:
            started = time.monotonic()
            try:
                answer: Any = self.read(images, prompt, schema, name)
            except Exception as error:  # A failed reading is a page outcome, never the run's.
                answer = error
            return time.monotonic() - started, answer

        context = copy_context()
        return self.executor.submit(context.run, timed)

    def close(self) -> None:
        self.executor.shutdown(wait=True)


def _render(document: fitz.Document, index: int, dpi: int, rotation: int) -> bytes:
    """The page as the model sees it: rendered, then turned clockwise by `rotation` degrees."""
    return document[index].get_pixmap(matrix=fitz.Matrix(dpi / 72, dpi / 72).prerotate(rotation)).tobytes("png")


def _vote(answer: Any, order: tuple[int, ...]) -> int | None:
    if isinstance(answer, dict) and type(answer.get("upright")) is int and 1 <= answer["upright"] <= 4:
        return order[answer["upright"] - 1]
    return None


def _cells(value: Any) -> list[str | None]:
    return [item if isinstance(item, str) else None for item in value] if isinstance(value, list) else []


@dataclass(frozen=True)
class _Reading:
    title: str | None
    header: tuple[tuple[str | None, str | None], ...]
    tables: tuple[tuple[str | None, tuple[str | None, ...], tuple[tuple[str | None, ...], ...]], ...]

    @classmethod
    def of(cls, answer: Any) -> _Reading | None:
        if not isinstance(answer, dict) or not isinstance(answer.get("tables"), list) or not isinstance(answer.get("header"), list):
            return None
        header = tuple((item.get("label"), item.get("value")) for item in answer["header"] if isinstance(item, dict))
        tables = []
        for table in answer["tables"]:
            if not isinstance(table, dict):
                return None
            columns = tuple(_cells(table.get("columns")))
            rows = tuple(tuple(_cells(row)) for row in table.get("rows") or () if isinstance(row, list))
            tables.append((table.get("title") if isinstance(table.get("title"), str) else None, columns, rows))
        title = answer.get("title") if isinstance(answer.get("title"), str) else None
        return cls(title, tuple((label if isinstance(label, str) else None, value if isinstance(value, str) else None) for label, value in header), tuple(tables))

    @property
    def shape(self) -> tuple:
        return tuple((len(columns), tuple(len(row) for row in rows)) for _title, columns, rows in self.tables)

    @property
    def empty(self) -> bool:
        texts = [self.title, *(text for pair in self.header for text in pair), *(text for _t, columns, rows in self.tables for text in (*columns, *(cell for row in rows for cell in row)))]
        return not any(isinstance(text, str) and text.strip() for text in texts)


_CJK = r"㐀-䶿一-鿿豈-﫿"
# A bilingual cell may join its two languages with a space, a slash or a bar: 塞规 Pin Gauge, 塞规/Pin Gauge.
_LANGUAGE_JOINT = re.compile(rf"(?<=[{_CJK}])[/|\\]+(?=[A-Za-z0-9])|(?<=[A-Za-z0-9.])[/|\\]+(?=[{_CJK}])")
_BRACKETS = str.maketrans("", "", "()[]【】〔〕")
# Curly and straight quotes are one mark read at two resolutions: Xi’an, Xi'an.
_QUOTES = str.maketrans({"‘": "'", "’": "'", "‛": "'", "`": "'", "´": "'", "“": '"', "”": '"', "„": '"', "‟": '"'})


def same_text(left: str | None, right: str | None) -> bool:
    """Whether two readings of one cell say the same: width, spacing, case and the joint between two languages aside."""
    if left is None or right is None:
        return False

    def key(text: str) -> str:
        folded = "".join(unicodedata.normalize("NFKC", text).split()).translate(_QUOTES)
        return compact(_LANGUAGE_JOINT.sub("", folded).translate(_BRACKETS))

    return key(left) == key(right)


def _agreed(left: str | None, right: str | None, where: str, unreadable: list[str]) -> str:
    if left is not None and right is not None and same_text(left, right):
        return left
    if (left or "").strip() == "" and (right or "").strip() == "" and left is not None and right is not None:
        return ""
    unreadable.append(where)
    return UNREADABLE


@dataclass(frozen=True)
class _Page:
    title: str
    header: tuple[tuple[str, str], ...]
    tables: tuple[tuple[str, tuple[str, ...], tuple[tuple[str, ...], ...]], ...]


def _outside_key(text: str) -> str:
    """Text outside the tables, compared as one run: labels may be split, joined or punctuated differently by each reading."""
    folded = "".join(unicodedata.normalize("NFKC", text).split()).replace(":", "").translate(_QUOTES)
    return _LANGUAGE_JOINT.sub("", folded).translate(_BRACKETS).casefold()


def _outside(first: _Reading, second: _Reading, unreadable: list[str]) -> tuple[str, tuple[tuple[str, str], ...]]:
    """The first reading's title and labelled text, each line kept only where the other reading also wrote it.

    The two readings often split a bilingual label or order the page's loose text differently, so a line is
    confirmed by finding it anywhere in the other reading's text outside the tables, not by its position.
    """

    def stream(reading: _Reading) -> str:
        return "".join(_outside_key(text or "") for text in (reading.title, *(text for pair in reading.header for text in pair)))

    other, own = stream(second), stream(first)

    def confirmed(text: str | None, where: str) -> str:
        if text is None:
            unreadable.append(where)
            return UNREADABLE
        lines = []
        for line in text.split("\n"):
            # A line one reading wrote as two (or joined) still counts when each of its words is in the other reading.
            if _outside_key(line) and _outside_key(line) not in other and not all(_outside_key(word) in other for word in line.split()):
                unreadable.append(where)
                line = UNREADABLE
            lines.append(line)
        return "\n".join(lines)

    title = first.title if first.title is not None else second.title
    title = confirmed(title, "标题") if title else ""
    header = []
    for label, value in first.header:
        name = (label or "").split("\n")[0] or "无标签的文字"
        shown = confirmed(label, f"“{name}”")
        if value is not None and not value.strip():
            # A value only the other reading saw under this label is not known to be empty.
            key = _outside_key(label or "")
            seen = [other_value for other_label, other_value in second.header if key and other_label and (key in _outside_key(other_label) or _outside_key(other_label) in key)]
            if any(other_value is None or (_outside_key(other_value) and _outside_key(other_value) not in own) for other_value in seen):
                unreadable.append(f"“{name}”")
                value = UNREADABLE
        header.append((shown, confirmed(value, f"“{name}”") if value is None or value.strip() else value))
    # Text only the other reading saw: something is written there that neither reading confirms.
    if any(_outside_key(text) and _outside_key(text) not in own for pair in second.header for text in pair if text):
        unreadable.append("表格以外的文字")
        header.append((UNREADABLE, ""))
    return title, tuple(header)


def compare(first: _Reading, second: _Reading) -> tuple[_Page, list[str]]:
    """Cell by cell, keeping the first reading's text where both agree. Both readings have the same table shape."""
    unreadable: list[str] = []
    title, header = _outside(first, second, unreadable)
    tables = []
    for number, ((title_a, columns_a, rows_a), (title_b, columns_b, rows_b)) in enumerate(zip(first.tables, second.tables, strict=True), 1):
        table_title = _agreed(title_a, title_b, f"表{number}标题", unreadable) if (title_a or title_b) else ""
        columns = tuple(_agreed(a, b, f"表{number}列头第{index}列", unreadable) for index, (a, b) in enumerate(zip(columns_a, columns_b, strict=True), 1))
        rows = []
        for row_number, (row_a, row_b) in enumerate(zip(rows_a, rows_b, strict=True), 1):
            named = lambda index: columns[index - 1] if index <= len(columns) and columns[index - 1] not in ("", UNREADABLE) else f"第{index}列"  # noqa: E731
            rows.append(tuple(_agreed(a, b, f"表{number}第{row_number}行“{named(index)}”", unreadable) for index, (a, b) in enumerate(zip(row_a, row_b, strict=True), 1)))
        tables.append((table_title, columns, tuple(rows)))
    return _Page(title, header, tuple(tables)), list(dict.fromkeys(unreadable))


# Drawing ------------------------------------------------------------------------------------------------------------

_FONT_NAME = "F0"
_SIZE = 7.0
_TITLE_SIZE = 10.0
_LEADING = 1.25
_MARGIN = 24.0
_PAD = 2.0
_MAX_COLUMN = 260.0
_MAX_WIDTH = 14400.0


def _wrap(font: fitz.Font, text: str, width: float, size: float) -> list[str]:
    """Lines no wider than `width`: the written line breaks, then the last space that fits, else between characters."""
    lines: list[str] = []
    for written in text.split("\n"):
        line = ""
        for char in written:
            if not line or font.text_length(line + char, fontsize=size) <= width:
                line += char
                continue
            space = line.rfind(" ")
            lines.append(line[:space] if space > 0 else line)
            line = (line[space + 1 :] if space > 0 else "") + char
        lines.append(line)
    return lines


def _draw(original: fitz.Rect, page: _Page, landscape: bool) -> fitz.Document:
    """A one-page document that draws the transcribed tables and writes their text, at least the original's size."""
    font = fitz.Font("cjk")
    width, height = (original.height, original.width) if landscape else (original.width, original.height)

    def measure(cell: str) -> float:
        return max(font.text_length(line, fontsize=_SIZE) for line in cell.split("\n"))

    tables = []
    for title, columns, rows in page.tables:
        count = max([len(columns), *(len(row) for row in rows)])
        if not count:
            continue
        # A cell a reading left out of a short row is not known to be empty.
        grid = [[*columns, *[""] * (count - len(columns))], *([*row, *[UNREADABLE] * (count - len(row))] for row in rows)]
        natural = [min(_MAX_COLUMN, max(24.0, max(measure(row[column]) for row in grid) + 2 * _PAD + 2)) for column in range(count)]
        tables.append((title, grid, natural))
    width = min(_MAX_WIDTH, max([width, *(sum(natural) + 2 * _MARGIN for _title, _grid, natural in tables)]))
    usable = width - 2 * _MARGIN
    above = [(_wrap(font, page.title, usable, _TITLE_SIZE), _TITLE_SIZE)] if page.title else []
    above += [(_wrap(font, f"{label.rstrip(':：')}：{value}" if value else label, usable, _SIZE), _SIZE) for label, value in page.header]
    laid = []
    for title, grid, natural in tables:
        scale = min(1.0, usable / sum(natural))
        widths = [value * scale for value in natural]
        heights = [max(len(_wrap(font, cell, w - 2 * _PAD, _SIZE)) for cell, w in zip(row, widths, strict=True)) * _SIZE * _LEADING + 2 * _PAD for row in grid]
        laid.append((_wrap(font, title, usable, _SIZE) if title else [], grid, widths, heights))
    needed = _MARGIN * 2 + sum(len(lines) * size * _LEADING + 2 for lines, size in above)
    needed += sum(len(caption) * _SIZE * _LEADING + sum(heights) + _SIZE for caption, _grid, _widths, heights in laid)
    drawn = fitz.open()
    vector = drawn.new_page(width=width, height=max(height, needed))
    vector.insert_font(fontname=_FONT_NAME, fontbuffer=font.buffer)

    def write(rect: fitz.Rect, lines: list[str], size: float) -> None:
        text = "\n".join(lines)
        while vector.insert_textbox(rect, text, fontname=_FONT_NAME, fontsize=size, lineheight=_LEADING) < 0 and size > 2:
            size -= 0.5

    y = _MARGIN
    for lines, size in above:
        step = len(lines) * size * _LEADING
        write(fitz.Rect(_MARGIN, y, width - _MARGIN, y + step + size), lines, size)
        y += step + 2
    for caption, grid, widths, heights in laid:
        if caption:
            step = len(caption) * _SIZE * _LEADING
            write(fitz.Rect(_MARGIN, y, width - _MARGIN, y + step + _SIZE), caption, _SIZE)
            y += step
        for row, row_height in zip(grid, heights, strict=True):
            x = _MARGIN
            for cell, cell_width in zip(row, widths, strict=True):
                box = fitz.Rect(x, y, x + cell_width, y + row_height)
                vector.draw_rect(box, color=(0, 0, 0), width=0.5)
                if cell:
                    write(box + (_PAD, _PAD, -_PAD, _PAD), _wrap(font, cell, cell_width - 2 * _PAD, _SIZE), _SIZE)
                x += cell_width
            y += row_height
        y += _SIZE
    return drawn


# Pipeline -----------------------------------------------------------------------------------------------------------


def transcribe_scanned_pages(source: Path, output: Path, *, pages: Sequence[int] | None = None, read: Read | None = None, workers: int = WORKERS) -> Manifest:
    """Write `output`, the readable copy of `source`, when at least one scanned page could be transcribed.

    `pages` defaults to the pages without a text layer. Each model reading runs on the bounded pool; PyMuPDF stays
    on this thread. A page whose reading fails, disagrees on its orientation or its table shape keeps its scan.
    """
    from documents.files.text_rows import page_scanned

    read = read or _default_read
    with fitz.open(source) as document:
        wanted = [number for number in (pages if pages is not None else [page.number + 1 for page in document if page_scanned(page)]) if 1 <= number <= len(document)]
        if not wanted:
            return Manifest()
        failed: dict[int, str] = {}
        seconds: dict[int, list[float]] = {number: [] for number in wanted}
        pool = _Pool(read, workers)
        try:
            rotation = _orient(document, wanted, pool, failed, seconds)
            readings = _transcribe(document, rotation, pool, failed, seconds)
        finally:
            pool.close()
        transcribed = []
        for number, (pair, dpis) in readings.items():
            page, unreadable = compare(*pair)
            try:
                drawn = _draw(document[number - 1].rect, page, rotation[number] in (90, 270))
            except Exception:
                failed[number] = "draw_failed"
                continue
            with drawn:
                document.delete_page(number - 1)
                document.insert_pdf(drawn, start_at=number - 1)
            transcribed.append(TranscribedPage(number, rotation[number], tuple(unreadable), dpis, tuple(round(value, 2) for value in seconds[number])))
        if transcribed:
            document.subset_fonts()
            document.save(output, garbage=3, deflate=True)
    return Manifest(tuple(sorted(transcribed, key=lambda page: page.page)), tuple(FailedPage(number, code) for number, code in sorted(failed.items())))


def _orient(document: fitz.Document, pages: list[int], pool: _Pool, failed: dict[int, str], seconds: dict[int, list[float]]) -> dict[int, int]:
    """The clockwise turn each page needs, agreed by two votes, or by two of three when the first two differ."""
    views = {number: {turn: _render(document, number - 1, ORIENTATION_DPI, turn) for turn in (0, 90, 180, 270)} for number in pages}

    def ask(number: int, order: tuple[int, ...]):
        return pool.submit([views[number][turn] for turn in order], ORIENTATION_PROMPT, ORIENTATION_SCHEMA, "page_orientation")

    votes: dict[int, list[int | None]] = {number: [] for number in pages}
    errors: dict[int, str] = {}

    def collect(number: int, future, order: tuple[int, ...]) -> None:
        spent, answer = future.result()
        seconds[number].append(spent)
        if isinstance(answer, BaseException):
            errors.setdefault(number, _failure(answer))
            votes[number].append(None)
        else:
            votes[number].append(_vote(answer, order))

    first = {number: [(ask(number, order), order) for order in ORIENTATION_ORDERS[:2]] for number in pages}
    for number, futures in first.items():
        for future, order in futures:
            collect(number, future, order)
    tie = {number: ask(number, ORIENTATION_ORDERS[2]) for number in pages if votes[number][0] is None or votes[number][0] != votes[number][1]}
    for number, future in tie.items():
        collect(number, future, ORIENTATION_ORDERS[2])
    turns = {}
    for number in pages:
        counted = Counter(vote for vote in votes[number] if vote is not None).most_common(1)
        if counted and counted[0][1] >= 2:
            turns[number] = counted[0][0]
        else:
            failed[number] = errors.get(number, "orientation_disputed")
    return turns


def _transcribe(document: fitz.Document, rotation: dict[int, int], pool: _Pool, failed: dict[int, str], seconds: dict[int, list[float]]):
    """Two readings of the same table shape for each page: the first two, or a third that agrees with one of them."""
    readings: dict[int, list[tuple[int, _Reading | str]]] = {number: [] for number in rotation}

    def collect(number: int, dpi: int, future) -> None:
        spent, answer = future.result()
        seconds[number].append(spent)
        reading = _failure(answer) if isinstance(answer, BaseException) else (_Reading.of(answer) or "model_failed:invalid_output")
        readings[number].append((dpi, reading))

    def ask(number: int, dpi: int):
        return pool.submit([_render(document, number - 1, dpi, rotation[number])], TRANSCRIPTION_PROMPT, TRANSCRIPTION_SCHEMA, "scanned_table")

    first = {number: [(dpi, ask(number, dpi)) for dpi in READING_DPIS[:2]] for number in rotation}
    for number, futures in first.items():
        for dpi, future in futures:
            collect(number, dpi, future)
    third = {number: ask(number, READING_DPIS[2]) for number in rotation if _pair(readings[number]) is None}
    for number, future in third.items():
        collect(number, READING_DPIS[2], future)
    out = {}
    for number in rotation:
        pair = _pair(readings[number])
        if pair is None:
            done = [reading for _dpi, reading in readings[number] if isinstance(reading, _Reading)]
            failed[number] = "table_shape_mismatch" if len(done) >= 2 else next(reading for _dpi, reading in readings[number] if isinstance(reading, str))
        elif all(reading.empty for _dpi, reading in pair):
            failed[number] = "no_text"
        else:
            out[number] = ((pair[0][1], pair[1][1]), (pair[0][0], pair[1][0]))
    return out


def _pair(readings: list[tuple[int, _Reading | str]]):
    done = [(dpi, reading) for dpi, reading in readings if isinstance(reading, _Reading)]
    for index, (dpi, reading) in enumerate(done):
        for other_dpi, other in done[index + 1 :]:
            if reading.shape == other.shape:
                return (dpi, reading), (other_dpi, other)
    return None
