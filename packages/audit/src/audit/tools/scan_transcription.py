"""A readable copy of a PDF whose scanned table pages the platform vision model has transcribed.

A scanned page is turned upright, read twice at two resolutions, and the two readings are compared cell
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
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import copy_context
from dataclasses import dataclass
from itertools import accumulate, batched, combinations
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal, Self

import fitz
from documents.model_calls import model_call_scope
from documents.pdf.scan_grid import ScanGrid, indexed_images, ruled_grids
from pydantic import Field, ValidationError, model_validator

from audit.clause_execution import ClauseExecution, active_clause
from audit.contracts import EvidenceSource
from audit.engine.runtime import ReadPace, get_runtime
from audit.models import Artifact, ModelObservation, PdfPage
from audit.proofs import ReadFailure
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
Rotation = Literal[0, 90, 180, 270]
ORIENTATION_ORDERS: tuple[tuple[Rotation, ...], ...] = ((0, 90, 180, 270), (180, 270, 0, 90), (270, 180, 90, 0))

TRANSCRIPTION_PROMPT = (
    "图像是一页扫描的表格类文件。逐字转写页面上的文字：不判断、不补全、不翻译、不改写，拼写、大小写、符号和标点照原样。"
    "title 是页面标题，没有写 null。"
    "header 是表格以外的文字，按从上到下的顺序：带标签的写成 label 和 value（例如表格上方的编制、日期，下方的批准、审核），"
    "标签后没有值的 value 写空字符串；不带标签的文字（例如表单编号、公司名称）label 写原文，value 写空字符串。"
    "tables 是页面上的每一张表格，按从上到下的顺序：title 是表格自己的标题，没有写 null；"
    "columns 是列头，多行表头用“/”连接上下层；rows 是每一数据行，按 columns 的顺序给每一格的原文，"
    "每行的格数与 columns 相同；空格写空字符串，看不清的格写 null；合并格的值只写在它的第一格，其余格写空字符串。"
    "非表格图形如流程图不要改编成表格，按图中原文转写到 header，不推测连线。只返回 JSON。"
)


class _Header(ModelObservation):
    label: str | None
    value: str | None


class _Table(ModelObservation):
    title: str | None
    columns: list[str | None]
    rows: list[list[str | None]]

    def same_grid(self, other: Self) -> bool:
        width = len(self.columns)
        if not width or width != len(other.columns) or len(self.rows) != len(other.rows):
            return False
        if any(len(row) != width for table in (self, other) for row in table.rows):
            return False
        # A heading may be worded differently, but an identified column cannot move.
        left, right = ([compact(label or "") for label in table.columns] for table in (self, other))
        shared = set(left).intersection(right) - {""}
        return all(a == b or (a not in shared and b not in shared) for a, b in zip(left, right, strict=True))


class _Reading(ModelObservation):
    title: str | None
    header: list[_Header]
    tables: list[_Table]

    @classmethod
    def of(cls, answer: object) -> Self | None:
        try:
            return cls.model_validate(answer)
        except ValidationError:
            return None

    def same_grid(self, other: Self) -> bool:
        return len(self.tables) == len(other.tables) and all(a.same_grid(b) for a, b in zip(self.tables, other.tables, strict=True))

    @property
    def empty(self) -> bool:
        texts = [
            self.title,
            *(text for pair in self.header for text in (pair.label, pair.value)),
            *(text for table in self.tables for text in (*table.columns, *(cell for row in table.rows for cell in row))),
        ]
        return not any(text and text.strip() for text in texts)


TRANSCRIPTION_SCHEMA = _Reading.model_json_schema()


class _CellText(ModelObservation):
    text: str | None


class _PrintedCell(ModelObservation):
    index: int
    text: str | None


class _Cells(ModelObservation):
    cells: list[_PrintedCell]

    def confirmed_positions(self, indices: list[int]) -> dict[int, str | None]:
        counts = Counter(cell.index for cell in self.cells)
        # A foreign address casts doubt on the whole tile's numbering.
        if any(not 1 <= index <= len(indices) for index in counts):
            return {}
        return {indices[c.index - 1]: c.text for c in self.cells if counts[c.index] == 1}


CELL_PROMPT = (
    "图中每个蓝底白字序号的右侧是一格独立的扫描原文。按蓝色序号逐格填写 index 和 text，不能跳号、换格或串行。"
    "保留原文、符号和换行，竖排文字顺读。勾选框如实抄作✓或□，实心方块写■，保留选项文字与顺序。确实空白写空字符串。"
    "遇到遮挡、截字、不可辨认、格内还有多个独立单元格或图形无法转写时写 null。不要猜测、补写、计算或给出判定。"
)
CELL_SCHEMA = _Cells.model_json_schema()


class ScanPair(Artifact):
    """Two independent readings of the same upright page, before resolving any disputed cell."""

    rotation: Rotation
    dpis: tuple[int, int]
    readings: tuple[_Reading, _Reading]
    grids: tuple[ScanGrid, ...] = Field(default=(), exclude_if=lambda grids: not grids)

    def disputed_headings(self, printed: Mapping[int, str]) -> dict[int, tuple[str, str]]:
        """Recover competing labels for one uniquely identifiable table. The printed cell stays unread."""

        def matches(row: tuple[str, ...]) -> bool:
            return sum(bool(text.strip()) for text in row) == len(printed) and all(1 <= i <= len(row) and same_text(row[i - 1], text) for i, text in printed.items())

        page, _ = compare(*self.readings)
        candidates = [i for i, (_, columns, _) in enumerate(page.tables) if matches(columns)]
        if len(candidates) != 1 or any(matches(row) for _, _, rows in page.tables for row in rows):
            return {}
        left, right = (reading.tables[candidates[0]].columns for reading in self.readings)
        if not self.readings[0].tables[candidates[0]].same_grid(self.readings[1].tables[candidates[0]]):
            return {}  # Positions from one grid do not identify columns in a different grid.
        return {i: (a, b) for i, (a, b) in enumerate(zip(left, right, strict=True), 1) if printed.get(i) == UNREADABLE and a and b}

    def header_tokens(self, label: re.Pattern[str]) -> tuple[str, ...] | None:
        """A repeated or bilingual label may span lines. Compare the entire role, never its common subset."""

        def values(reading: _Reading) -> tuple[str, ...] | None:
            fields = [field.value for field in reading.header if label.fullmatch(field.label or "")]
            if not fields:
                return None
            if any(not value for value in fields):
                return ()
            return tuple(token for value in fields if value for token in value.split())

        first, second = map(values, self.readings)
        return first if first == second else ()

    @model_validator(mode="after")
    def comparable(self) -> Self:
        first, second = self.readings
        if not set(self.dpis) <= set(READING_DPIS) or self.dpis[0] >= self.dpis[1] or (first.empty and second.empty) or not _compatible(first, second):
            raise ValueError("incompatible_scan_readings")
        if self.grids:
            for reading in self.readings:
                if reading.title or reading.header or len(reading.tables) != len(self.grids):
                    raise ValueError("incompatible_scan_grid")
                for grid, table in zip(self.grids, reading.tables, strict=True):
                    if table.title or len(table.rows) + 2 != len(grid.ys) or any(len(row) + 1 != len(grid.xs) for row in (table.columns, *table.rows)):
                        raise ValueError("incompatible_scan_grid")
        return self


@dataclass(frozen=True)
class TranscribedPage:
    page: int
    pair: ScanPair
    unreadable: tuple[str, ...]
    seconds: tuple[float, ...]

    def row_pair(self, row: int) -> tuple[tuple[str | None, ...], ...]:
        """One-based physical row of a single ruled table, before resolving disagreements."""
        return tuple(tuple(table.columns if row == 1 else table.rows[row - 2]) for observation in self.pair.readings for table in observation.tables)

    def cell_sites(self, page: fitz.Page, grid: ScanGrid) -> dict[tuple[int, int], PdfPage]:
        """Map each one-based printed cell anchor back to the original page, including both rotations."""
        matrix = render_matrix(page, self.pair.dpis[0], self.pair.rotation)
        bounds = (page.rect * matrix).irect
        to_original = fitz.Matrix(1, 0, 0, 1, bounds.x0, bounds.y0) * ~matrix * page.derotation_matrix
        sites = {}
        for span in grid.spans:
            rect = fitz.Rect(grid.box(span)) * to_original & (page.rect * page.derotation_matrix)
            sites[span[0] + 1, span[1] + 1] = PdfPage(page=self.page, region=(rect.x0, rect.y0, rect.x1, rect.y1))
        return sites

    def confirms_cell(self, original: Path, source: EvidenceSource) -> bool:
        """Re-read just the original cell without disclosing its proposed value or the threshold."""
        from audit.tools.visual import read_detail, visual_frame

        site = source.locator
        if not isinstance(site, PdfPage) or site.page != self.page or not site.region:
            return False
        with fitz.open(original) as pdf:
            page = pdf[self.page - 1]
            clip = fitz.Rect(site.region) * page.rotation_matrix
            zoom = min(12, 1600 / max(clip.width, clip.height))
            crop = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom).prerotate(self.pair.rotation), clip=clip).tobytes("png")
        prompt = "只逐字抄录这一格的完整原文。忽略表格线和水印。笔画模糊、被遮挡或有多种可能时返回 null，不猜测。"
        result = read_detail(crop, prompt, _CellText, visual_frame(site, version=source.file_version_id))
        return isinstance(result, _CellText) and result.text is not None and result.text.strip() == source.excerpt.strip()

    def read_headings(self, original: Path, version: str, rows: set[int], roles: Sequence[str]) -> dict[tuple[int, int], str]:
        """Read labelled crops at both resolutions. Reconcile roles without replacing the original readings."""
        from audit.tools.visual import read_detail, visual_frame

        (grid,) = self.pair.grids
        indices = {i for i, (r, _, _, _) in enumerate(grid.spans) if r + 1 in rows}
        frame = visual_frame(PdfPage(page=self.page), version=version)
        request = "图中每个蓝色序号右边是一格独立表头。按序号填写 index。根据实际可见的中英文，text 只填写以下同义的完整列名之一，其他列或不清楚时填 null。不要根据列顺序推测。列名：" + "、".join(
            roles
        )
        reads = []
        with fitz.open(original) as document:
            for dpi in self.pair.dpis:
                raster = _render(document, self.page - 1, dpi, self.pair.rotation)
                labels = {}
                for keys, tile in indexed_images(raster, self.pair.grids, dpi / READING_DPIS[0], limit=12, selected=indices, enlarge=True):
                    observed = read_detail(tile, request + f"本图共 {len(keys)} 格。", _Cells, frame)
                    if not isinstance(observed, ReadFailure):
                        labels.update(observed.confirmed_positions(keys))
                reads.append(labels)
        first, second = reads
        # A group heading and a leaf can share a name. The layout binds
        # unique roles only after identifying the level of each agreed cell.
        return {(grid.spans[i][0] + 1, grid.spans[i][1] + 1): role for i, role in first.items() if role and role in roles and second.get(i) == role}


@dataclass(frozen=True)
class FailedPage:
    page: int
    # A code, never model output: orientation_disputed, table_shape_mismatch, no_text, model_failed:<code>, ...
    code: str

    @property
    def failure(self) -> ReadFailure | None:
        if self.code in {"no_text", "no_scan_text", "table_shape_mismatch", "orientation_disputed"}:
            return None
        return ReadFailure.from_code(self.code.removeprefix("model_failed:"))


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

    @property
    def partial_pages(self) -> tuple[int, ...]:
        """These pages have confirmed cells but an incomplete table inventory."""
        return tuple(page.page for page in self.transcribed if not page.pair.readings[0].tables or not page.pair.readings[0].same_grid(page.pair.readings[1]))


def readable_pdf(path: str | Path, *, version: str | None = None, bind_tables: bool = False) -> tuple[str, Manifest]:
    """Use the original version and page as the identity, never the temporary copy's path."""
    from audit.proofs import ImageReading
    from audit.tools.visual import visual_frame

    run = active_clause.get()
    runtime = get_runtime()
    prepare = getattr(runtime, "readable_pdf", None)
    if Path(path).suffix.lower() != ".pdf":
        return str(path), Manifest()
    if not (run and (run.collect_images or bind_tables) and version):
        return prepare(path) if callable(prepare) else (str(path), Manifest())
    if version not in run.scans:
        if run.supplied is not None:
            frozen = getattr(runtime, "frozen_pdf", None)
            if callable(frozen):
                result = frozen(version, lambda resources: _reconstruct(Path(path), version, run, resources))
            else:
                result = _reconstruct(Path(path), version, run, run.resources)
        else:
            result = prepare(path) if callable(prepare) else (str(path), Manifest())
        run.scans[version] = result
        manifest = result[1]
        failures = {entry.page: entry.failure for entry in manifest.failed if entry.failure}
        for number in sorted(set(manifest.pages).union(failures)):
            frame = visual_frame(PdfPage(page=number), version=version)
            page = manifest.page(number)
            facts = page.pair.model_dump(mode="json") if page else {}
            run.image_readings.append(ImageReading(operation="scanned_table", frames=(frame,), facts=facts, failure=failures.get(number)))
    return run.scans[version]


def _reconstruct(path: Path, version: str, run: ClauseExecution, resources: ExitStack) -> tuple[str, Manifest]:
    from documents.files.text_rows import page_scanned

    assert run.supplied is not None
    scans = {}
    failed = {}
    for reading in run.supplied.image_readings[len(run.image_readings) :]:
        frame = reading.frames[0]
        if reading.operation != "scanned_table" or frame.file_version_id != version:
            break
        if not isinstance(frame.locator, PdfPage):
            break
        try:
            if reading.facts:
                scans[frame.locator.page] = ScanPair.model_validate(reading.facts)
            if reading.failure:
                failed[frame.locator.page] = "model_failed:" + reading.failure.value
        except ValidationError:
            break
    if not scans and not failed:
        return str(path), Manifest()
    with fitz.open(path) as doc:
        if any(number > len(doc) or not page_scanned(doc[number - 1]) for number in scans.keys() | failed.keys()):
            return str(path), Manifest()
        for number, pair in scans.items():
            if pair.grids and pair.grids != ruled_grids(doc[number - 1], pair.rotation, _render(doc, number - 1, READING_DPIS[0], pair.rotation)):
                return str(path), Manifest()
        output = resources.enter_context(NamedTemporaryFile(suffix=".pdf"))
        manifest = _draw_scans(doc, Path(output.name), scans, failed, {})
        return (output.name if manifest.transcribed else str(path)), manifest


def page_span(pages: Sequence[int]) -> str:
    """第3–4、7页 style: consecutive pages joined by a dash."""
    runs: list[list[int]] = []
    for number in sorted(set(pages)):
        if runs and number == runs[-1][-1] + 1:
            runs[-1].append(number)
        else:
            runs.append([number])
    return "、".join(str(run[0]) if len(run) == 1 else f"{run[0]}–{run[-1]}" for run in runs)


def unread_scan_pages(path: str | Path, manifest: Manifest) -> list[int]:
    """A partly aligned page can supply evidence but cannot prove complete coverage."""
    from documents.files.text_rows import page_scanned

    gaps = set(manifest.partial_pages)
    with fitz.open(path) as document:
        gaps.update(page.number + 1 for page in document if page.get_image_info() and page_scanned(page))
    return sorted(gaps)


def _ordered_rows(raw: dict) -> dict:
    """Only a complete, unique label-to-value bijection can replace a positional row in a fresh answer."""
    if not isinstance(raw.get("tables"), list):
        return raw
    tables = []
    for table in raw["tables"]:
        if not isinstance(table, dict) or not isinstance(table.get("columns"), list) or not isinstance(table.get("rows"), list):
            return raw
        columns = table["columns"]
        if not columns or not all(isinstance(name, str) and name.strip() for name in columns) or len({compact(name) for name in columns}) != len(columns):
            tables.append(table)
            continue
        rows = [[row[name] for name in columns] if isinstance(row, dict) and row.keys() == set(columns) else row for row in table["rows"]]
        tables.append({**table, "rows": rows})
    return {**raw, "tables": tables}


def _default_read(images: list[bytes], prompt: str, schema: dict, name: str) -> dict:
    from documents.ai import AIError
    from jsonschema import Draft202012Validator

    from audit.tools.visual import _request_image, normalize_observation

    # The receipt is the pair of readings bound to this page, not an individual orientation vote.
    raw = _request_image(images, prompt, {"name": name, "schema": schema})
    if name in {"scanned_table", "scanned_cells"}:
        try:
            if name == "scanned_cells":
                return normalize_observation(_Cells, raw).model_dump(mode="json")
            return normalize_observation(_Reading, _ordered_rows(raw)).model_dump(mode="json")
        except ValidationError:
            raise AIError("invalid_output") from None
    if not Draft202012Validator(schema).is_valid(raw):
        raise AIError("invalid_output")
    return raw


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


def render_matrix(page: fitz.Page, dpi: int, rotation: int) -> fitz.Matrix:
    # Keep two distinct scales even on oversized engineering drawings.
    scale = dpi * min(1 / 72, 4000 / (max(READING_DPIS) * max(1, page.rect.width, page.rect.height)))
    return fitz.Matrix(scale, scale).prerotate(rotation)


def _render(document: fitz.Document, index: int, dpi: int, rotation: int) -> bytes:
    """The page as the model sees it: rendered, then turned clockwise by `rotation` degrees."""
    page = document[index]
    return page.get_pixmap(matrix=render_matrix(page, dpi, rotation)).tobytes("png")


def _vote(answer: Any, order: tuple[Rotation, ...]) -> Rotation | None:
    if isinstance(answer, dict) and type(answer.get("upright")) is int and 1 <= answer["upright"] <= 4:
        return order[answer["upright"] - 1]
    return None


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


def _outside(first: _Reading, second: _Reading, unreadable: list[str]) -> tuple[str, tuple[tuple[str, str], ...]]:
    """Confirm complete label/value pairs. Ordering may change, but a value cannot migrate between labels."""
    title = _agreed(first.title, second.title, "标题", unreadable) if first.title or second.title else ""

    def header_label(text: str | None) -> str | None:
        if text is None:
            return None
        return re.sub(rf"(?<=[{_CJK}])[:：]\s*[/／]?\s*(?=[A-Za-z])", "", text.rstrip(" :："))

    remaining = list(second.header)
    header = []
    for field in first.header:
        label = field.label
        candidates = [other for other in remaining if same_text(header_label(label), header_label(other.label))]
        # Preserve token boundaries and case in identifiers, including those split across lines.
        match = next((other for other in candidates if field.value is not None and other.value is not None and field.value.split() == other.value.split()), None)
        if match:
            remaining.remove(match)
            header.append((label or "", field.value or ""))
        else:
            unreadable.append(f"“{label or '无标签的文字'}”")
            header.append((label if candidates and label else UNREADABLE, UNREADABLE))
    if remaining:
        unreadable.append("表格以外的文字")
        header.append((UNREADABLE, ""))
    return title, tuple(header)


def _align(left: _Table, right: _Table) -> tuple[_Table, _Table] | None:
    """Keep the original grid if possible. Otherwise align only unique ordered columns and rows.

    The larger grid must have been observed as a whole. Never zip after an insertion,
    infer which cell a short row omitted, or combine a wider table with a taller one.
    Only the drawing uses these projections. The receipt retains both raw observations.
    """
    if left.same_grid(right):
        return left, right
    if left.title != right.title:
        return None
    if len(left.columns) < len(right.columns) or (len(left.columns) == len(right.columns) and len(left.rows) < len(right.rows)):
        left, right = right, left
    if len(left.rows) < len(right.rows) or not right.columns:
        return None

    labels = [compact(label or "") for label in left.columns]
    other = [compact(label or "") for label in right.columns]
    if len(labels) == len(other):
        # A repeated heading need not invalidate unique columns on the same row.
        # Exclude every disputed position. A moved heading rules out positional alignment.
        counts, other_counts = Counter(labels), Counter(other)
        unique = {key: i for i, key in enumerate(labels) if key and counts[key] == other_counts[key] == 1}
        if any(key in unique and unique[key] != i for i, key in enumerate(other)):
            return None
        shared = selected = list(unique.values())
    else:
        # A missing column requires a complete, unambiguous subsequence of labels.
        indices = {label: i for i, label in enumerate(labels) if label}
        if len(indices) != len(labels) or not set(other) <= indices.keys():
            return None
        shared = [indices[label] for label in other]
        if shared != sorted(set(shared)):
            return None
        selected = list(range(len(other)))

    def keys(table: _Table, selected: list[int]) -> list[tuple[str | None, ...] | None]:
        result = []
        for row in table.rows:
            values = tuple(row[i] for i in selected) if len(row) == len(table.columns) else ()
            result.append(values if any(value and value.strip() for value in values) else None)
        return result

    a = keys(left, shared)
    b = keys(right, selected)
    counts_a, counts_b = Counter(a), Counter(b)
    matches = {key: i for i, key in enumerate(b) if key is not None and counts_a[key] == counts_b[key] == 1}
    # No row visible only in the second observation may disappear. With equal
    # heights a disputed row occupies its slot. Otherwise prove a full subsequence.
    if not matches:
        return None
    if len(a) == len(b):
        if any(matches[key] != i for i, key in enumerate(a) if key in matches):
            return None
    elif [matches[key] for key in a if key in matches] != list(range(len(b))):
        return None
    # A ragged or unmatched row has no dependable column identity, even for leading cells.
    unknown: list[str | None] = [None] * len(left.columns)
    positions = dict(zip(shared, selected, strict=True))
    right_rows = []
    for key in a:
        if key is None or key not in matches:
            right_rows.append(unknown)
            continue
        row = right.rows[matches[key]]
        right_rows.append([row[positions[i]] if i in positions else None for i in range(len(left.columns))])
    return (
        _Table(title=left.title, columns=left.columns, rows=[row if len(row) == len(left.columns) else unknown for row in left.rows]),
        _Table(title=right.title, columns=[right.columns[positions[i]] if i in positions else None for i in range(len(left.columns))], rows=right_rows),
    )


def _compatible(first: _Reading, second: _Reading) -> bool:
    return len(first.tables) == len(second.tables) and all(_align(a, b) is not None for a, b in zip(first.tables, second.tables, strict=True))


def compare(first: _Reading, second: _Reading) -> tuple[_Page, list[str]]:
    """Compare frozen observations, keeping only values bound to the same position in both."""
    unreadable: list[str] = []
    title, header = _outside(first, second, unreadable)
    tables = []
    for number, (left, right) in enumerate(zip(first.tables, second.tables, strict=True), 1):
        aligned = _align(left, right)
        if aligned is None:
            raise ValueError("incompatible_scan_readings")
        a_table, b_table = aligned
        table_title = _agreed(a_table.title, b_table.title, f"表{number}标题", unreadable) if (a_table.title or b_table.title) else ""
        columns = tuple(_agreed(a, b, f"表{number}列头第{index}列", unreadable) for index, (a, b) in enumerate(zip(a_table.columns, b_table.columns, strict=True), 1))
        rows = []
        for row_number, (row_a, row_b) in enumerate(zip(a_table.rows, b_table.rows, strict=True), 1):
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


def _draw(original: fitz.Rect, page: _Page, landscape: bool, grids: tuple[ScanGrid, ...] = ()) -> fitz.Document:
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
    above += [(_wrap(font, f"{label.rstrip(':：')}：{' '.join(value.splitlines())}" if value else label, usable, _SIZE), _SIZE) for label, value in page.header]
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
        # The CJK PDF font lacks the ballot-box glyphs. Preserve an actual
        # check separately from a filled square, which is a different mark.
        text = "\n".join(lines).replace("☑", "✓").replace("☐", "□")
        while vector.insert_textbox(rect, text, fontname=_FONT_NAME, fontsize=size, lineheight=_LEADING) < 0 and size > 2:
            size -= 0.5

    y = _MARGIN
    for lines, size in above:
        step = len(lines) * size * _LEADING
        write(fitz.Rect(_MARGIN, y, width - _MARGIN, y + step + size), lines, size)
        y += step + 2
    for i, (caption, grid, widths, heights) in enumerate(laid):
        if caption:
            step = len(caption) * _SIZE * _LEADING
            write(fitz.Rect(_MARGIN, y, width - _MARGIN, y + step + _SIZE), caption, _SIZE)
            y += step
        xs = list(accumulate(widths, initial=_MARGIN))
        ys = list(accumulate(heights, initial=y))
        spans = {(a, b): (c, d) for a, b, c, d in grids[i].spans} if grids else {}
        for r, row in enumerate(grid):
            for col, cell in enumerate(row):
                if grids and (r, col) not in spans and cell != UNREADABLE:
                    continue  # Covered by a merged cell. An unresolved slot stays visible.
                bottom, right = spans.get((r, col), (r + 1, col + 1))
                box = fitz.Rect(xs[col], ys[r], xs[right], ys[bottom])
                vector.draw_rect(box, color=(0, 0, 0), width=0.5)
                if cell:
                    write(box + (_PAD, _PAD, -_PAD, _PAD), _wrap(font, cell, box.width - 2 * _PAD, _SIZE), _SIZE)
        y = ys[-1]
        y += _SIZE
    return drawn


# Pipeline -----------------------------------------------------------------------------------------------------------


def transcribe_scanned_pages(source: Path, output: Path, *, pages: Sequence[int] | None = None, read: Read | None = None, workers: int = WORKERS) -> Manifest:
    """Write `output`, the readable copy of `source`, when at least one scanned page could be transcribed.

    `pages` defaults to the same scans selected for classification. Each reading runs on the bounded pool; PyMuPDF stays
    on this thread. Pages without a dependable orientation or a comparable pair keep their scans.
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
        readings: dict[int, ScanPair] = {}
        try:
            # The executor bounds active requests only. Bound queued bitmaps as well.
            width = max(1, min(workers, WORKERS) // 2)
            pace = ReadPace(len(wanted), width)
            for wave, batch in enumerate(batched(wanted, width), 1):
                rotation = _orient(document, list(batch), pool, failed, seconds)
                readings.update(_transcribe(document, rotation, pool, failed, seconds))
                pace.completed(wave * width)
        finally:
            pool.close()
        return _draw_scans(document, output, readings, failed, seconds)


def _draw_scans(document: fitz.Document, output: Path, readings: dict[int, ScanPair], failed: dict[int, str], seconds: dict[int, list[float]]) -> Manifest:
    transcribed = []
    for number, pair in sorted(readings.items()):
        page, unreadable = compare(*pair.readings)
        try:
            # Repeating the native page number or watermark tells us nothing about
            # the image. Keep the original scan in both execution and host replay.
            if not page.tables:
                native = compact(document[number - 1].get_text())
                fields = (page.title, *(value for field in page.header for value in field))
                if native and all(value == UNREADABLE or compact(value) in native for value in fields):
                    failed[number] = "no_scan_text"
                    continue
            drawn = _draw(document[number - 1].rect, page, pair.rotation in (90, 270), pair.grids)
        except Exception:
            failed[number] = "draw_failed"
            continue
        with drawn:
            document.delete_page(number - 1)
            document.insert_pdf(drawn, start_at=number - 1)
        transcribed.append(TranscribedPage(number, pair, tuple(unreadable), tuple(round(value, 2) for value in seconds.get(number, ()))))
    if transcribed:
        document.subset_fonts()
        document.save(output, garbage=3, deflate=True)
    return Manifest(tuple(transcribed), tuple(FailedPage(number, code) for number, code in sorted(failed.items())))


def _orient(document: fitz.Document, pages: list[int], pool: _Pool, failed: dict[int, str], seconds: dict[int, list[float]]) -> dict[int, Rotation]:
    """The clockwise turn each page needs, agreed by two votes, or by two of three when the first two differ."""
    views = {}
    for number in pages:
        try:
            views[number] = {turn: _render(document, number - 1, ORIENTATION_DPI, turn) for turn in (0, 90, 180, 270)}
        except Exception:
            failed[number] = "render_failed"
    pages = list(views)

    def ask(number: int, order: tuple[Rotation, ...]):
        with model_call_scope(scan_page=str(number), scan_stage="orientation"):
            return pool.submit([views[number][turn] for turn in order], ORIENTATION_PROMPT, ORIENTATION_SCHEMA, "page_orientation")

    votes: dict[int, list[Rotation | None]] = {number: [] for number in pages}
    errors: dict[int, str] = {}

    def collect(number: int, future, order: tuple[Rotation, ...]) -> None:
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


def _project(grids: tuple[ScanGrid, ...], observed: dict[int, str | None]) -> _Reading:
    """Freeze both readings on the original grid. Unresolved shapes and missing tags are never blanks."""
    tables = []
    index = 0
    for grid in grids:
        rows: list[list[str | None]] = [[None] * (len(grid.xs) - 1) for _ in grid.ys[:-1]]
        for top, left, bottom, right in grid.spans:
            for row in rows[top:bottom]:
                row[left:right] = [""] * (right - left)
            rows[top][left] = observed.get(index)
            index += 1
        tables.append(_Table(title=None, columns=rows[0], rows=rows[1:]))
    return _Reading(title=None, header=[], tables=tables)


def _read_grid(document: fitz.Document, number: int, turn: Rotation, pool: _Pool, failed: dict[int, str], seconds: list[float]) -> ScanPair | None:
    """For ruled scans the reader owns every coordinate. OCR returns only addressed text."""
    image = _render(document, number - 1, READING_DPIS[0], turn)
    grids = ruled_grids(document[number - 1], turn, image)
    if not grids:
        return None
    dpis = (READING_DPIS[0], READING_DPIS[1])
    observations: list[_Reading] = []
    for dpi in dpis:
        if dpi != dpis[0]:
            image = _render(document, number - 1, dpi, turn)
        observed: dict[int, str | None] = {}
        selected: set[int] | None = None
        # A malformed reply may affect just one quoted passage. Subdivide only its unresolved cells.
        for limit in (80, 16, 4):
            retry: set[int] = set()
            with model_call_scope(scan_page=str(number), scan_dpi=str(dpi), scan_stage="transcription" if selected is None else "reread"):
                tiles = indexed_images(image, grids, dpi / dpis[0], limit=limit, selected=selected)
                for batch in batched(tiles, WORKERS):
                    futures = [(indices, pool.submit([tile], CELL_PROMPT + f"本图共 {len(indices)} 格，序号从 1 到 {len(indices)}。", CELL_SCHEMA, "scanned_cells")) for indices, tile in batch]
                    for indices, future in futures:
                        elapsed, answer = future.result()
                        seconds.append(elapsed)
                        if isinstance(answer, BaseException):
                            reason = _failure(answer)
                        else:
                            try:
                                result = _Cells.model_validate(answer)
                            except ValidationError:
                                reason = "model_failed:invalid_output"
                            else:
                                values = result.confirmed_positions(indices)
                                observed.update(values)
                                retry.update(set(indices) - values.keys())
                                continue
                        # Never resubmit a timeout or a request with unknown completion.
                        if reason in {"model_failed:invalid_output", "model_failed:token_limit"}:
                            retry.update(indices)
                        else:
                            failed.setdefault(number, reason)
            if not retry:
                break
            selected = retry
        else:
            failed.setdefault(number, "model_failed:incomplete_cells")
        observations.append(_project(grids, observed))
    if not any(not observation.empty for observation in observations):
        failed.setdefault(number, "no_text")
        return None
    return ScanPair(rotation=turn, dpis=dpis, readings=(observations[0], observations[1]), grids=grids)


def _transcribe(document: fitz.Document, rotation: dict[int, Rotation], pool: _Pool, failed: dict[int, str], seconds: dict[int, list[float]]):
    """Prefer a complete pair. Only after the last read can a partial alignment be used."""
    out: dict[int, ScanPair] = {}
    readings: dict[int, list[tuple[int, _Reading | str]]] = {}
    for number, turn in rotation.items():
        try:
            grid = _read_grid(document, number, turn, pool, failed, seconds[number])
        except (RuntimeError, ValueError, OSError):
            failed[number] = "render_failed"
            continue
        if grid:
            out[number] = grid
        elif number not in failed:
            readings[number] = []

    def collect(number: int, dpi: int, future) -> None:
        spent, answer = future.result()
        seconds[number].append(spent)
        reading = _failure(answer) if isinstance(answer, BaseException) else (_Reading.of(answer) or "model_failed:invalid_output")
        readings[number].append((dpi, reading))

    def ask(number: int, dpi: int):
        try:
            image = _render(document, number - 1, dpi, rotation[number])
        except Exception:
            failed[number] = "render_failed"
            return None
        with model_call_scope(scan_page=str(number), scan_dpi=str(dpi), scan_stage="transcription"):
            return pool.submit([image], TRANSCRIPTION_PROMPT, TRANSCRIPTION_SCHEMA, "scanned_table")

    first = {number: [(dpi, ask(number, dpi)) for dpi in READING_DPIS[:2]] for number in readings}
    for number, futures in first.items():
        for dpi, future in futures:
            if future is not None:
                collect(number, dpi, future)
    third = {number: ask(number, READING_DPIS[2]) for number in readings if number not in failed and _pair(readings[number]) is None}
    for number, future in third.items():
        if future is not None:
            collect(number, READING_DPIS[2], future)
    for number in readings:
        if number in failed:
            continue
        pair = _pair(readings[number])
        if pair is None:
            failed[number] = next((reading for _dpi, reading in readings[number] if isinstance(reading, str)), "table_shape_mismatch")
        elif all(reading.empty for _dpi, reading in pair):
            failed[number] = "no_text"
        else:
            out[number] = ScanPair(rotation=rotation[number], dpis=(pair[0][0], pair[1][0]), readings=(pair[0][1], pair[1][1]))
    return out


def _pair(readings: list[tuple[int, _Reading | str]]):
    done = [(dpi, reading) for dpi, reading in readings if isinstance(reading, _Reading)]
    for left, right in combinations(done, 2):
        if left[1].same_grid(right[1]):
            return left, right
    if len(readings) < len(READING_DPIS):
        return None
    # Keep one pair, never a union. Ties follow the fixed DPI order, not request completion.
    best, most = None, -1
    for left, right in combinations(done, 2):
        if not _compatible(left[1], right[1]):
            continue
        page, _ = compare(left[1], right[1])
        known = sum(
            1
            for _, columns, rows in page.tables
            for row in rows
            for heading, value in zip(columns, row, strict=True)
            if heading.strip() and heading != UNREADABLE and value.strip() and value != UNREADABLE
        )
        if known > most:
            best, most = (left, right), known
    return best
