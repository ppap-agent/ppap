"""The one wording of an original location that people read: on the web, in both plugins and in the reports.

``location_label`` words one locator. ``file_places`` words one file's places at once, each place once: a sheet named
once with its cells in reading order and filled blocks as ranges, pages as spans. The opinion, the reports and the
Feishu document use it, so one set of places reads the same everywhere.
"""

import re
from collections.abc import Callable, Iterable

# Characters no text may carry (the same set spreadsheet XML refuses).
_CONTROL = re.compile(r"[\000-\010\013\014\016-\037]")
PAGE_KINDS = frozenset({"pdf_page", "pdf_block", "pdf_cell"})


def _clean(value: object) -> str:
    """One line of plain text: no control characters, every whitespace run one space."""
    return re.sub(r"\s+", " ", _CONTROL.sub("", str(value if value is not None else ""))).strip()


def location_label(locator: dict) -> str:
    """A public original location as a sentence, e.g. 工作表「控制计划」B12, 第 2 页, 第 1 个表格第 3 行第 2 列."""
    kind = locator.get("kind")
    if kind == "xlsx_sheet":
        return f"工作表「{locator['sheet']}」"
    if kind == "xlsx_cell":
        return f"工作表「{locator['sheet']}」{locator['cell']}"
    if kind == "xlsx_range":
        return f"工作表「{locator['sheet']}」{locator['start']}:{locator['end']}"
    if kind in PAGE_KINDS:
        return f"第 {locator['page']} 页"
    if kind == "docx_paragraph":
        return f"第 {locator['paragraph']} 段"
    if kind == "docx_cell":
        return f"第 {locator['table']} 个表格第 {locator['row']} 行第 {locator['column']} 列"
    if kind == "file_version":
        if "bytes" in locator:
            return f"文件头（字节 {locator['bytes']}）"
        return "原件正文" if locator.get("part") == "word/document.xml" else "原件"
    raise ValueError("location_unavailable")


def place_label(locator: object) -> str | None:
    """A location people find without technical words: a sheet and cell, a page, or the whole file; None when the
    locator names no place."""
    if not isinstance(locator, dict):
        return None
    kind = locator.get("kind")
    try:
        if kind in PAGE_KINDS:
            return f"第 {int(locator['page'])} 页"
        if kind == "file_version":
            return "整份文件"
        return location_label(locator)
    except (KeyError, TypeError, ValueError):
        return None


def cell_key(reference: object) -> tuple[int, int] | None:
    """(row, column) of a cell reference such as "$AA$12"; columns count as numbers, so B comes before AA."""
    found = re.fullmatch(r"\$?([A-Za-z]+)\$?(\d+)", _clean(reference))
    if not found:
        return None
    column = 0
    for letter in found.group(1).upper():
        column = column * 26 + ord(letter) - 64
    return int(found.group(2)), column


def compact_cells(references: Iterable[str]) -> list[str]:
    """A sheet's cells in reading order (row, then column), each once; a filled block of three or more cells (cells
    down one column, side by side in one row, or both) as one range 「D78:D80」, 「A6:E10」, as a workbook names it. A
    reference that is not a cell (a range) keeps its place by its start."""
    found: dict[str, tuple[int, int] | None] = {}
    for reference in references:
        found.setdefault(reference, cell_key(reference.split(":", 1)[0]))
    cells: dict[tuple[int, int], str] = {}
    for reference, cell in found.items():
        if cell and ":" not in reference:
            cells.setdefault(cell, reference)
    # Rows in a row down each column, then columns side by side with the same rows: blocks (top, bottom, left, right).
    runs: dict[tuple[int, int], list[int]] = {}
    for column in sorted({column for _row, column in cells}):
        rows = sorted(row for row, other in cells if other == column)
        start = 0
        for index, row in enumerate(rows):
            if index + 1 == len(rows) or rows[index + 1] != row + 1:
                runs.setdefault((rows[start], row), []).append(column)
                start = index + 1
    entries: list[tuple[tuple[int, int], str]] = []
    for (top, bottom), columns in runs.items():
        left = 0
        for index, column in enumerate(columns):
            if index + 1 < len(columns) and columns[index + 1] == column + 1:
                continue
            first, last = columns[left], column
            if (bottom - top + 1) * (last - first + 1) >= 3:
                entries.append(((top, first), f"{cells[(top, first)]}:{cells[(bottom, last)]}"))
            else:
                entries += [((row, each), cells[(row, each)]) for row in range(top, bottom + 1) for each in range(first, last + 1)]
            left = index + 1
    entries += [(cell, reference) for reference, cell in found.items() if cell and ":" in reference]
    return [reference for _key, reference in sorted(entries)] + [reference for reference, cell in found.items() if not cell]


def page_span(pages: Iterable[int]) -> str:
    """「第 1、3～5 页」: three or more pages in a row as a span."""
    numbers = sorted(set(pages))
    parts: list[str] = []
    start = 0
    for index, page in enumerate(numbers):
        if index + 1 < len(numbers) and numbers[index + 1] == page + 1:
            continue
        run = numbers[start : index + 1]
        parts += [f"{run[0]}～{run[-1]}"] if len(run) >= 3 else [str(number) for number in run]
        start = index + 1
    return f"第 {'、'.join(parts)} 页"


def file_places(locators: Iterable[dict], label: Callable[[dict], str | None] = place_label) -> str:
    """One file's places with each sheet named once and each place once: 「工作表「CP」C3、D12、工作表「封面」A1」,
    「第 1、3～5 页」. Sheets, the pages and any other place keep the order they first come up in; ``label`` words a
    place that is neither a cell nor a page (``place_label`` says 「整份文件」, ``location_label`` 「原件」)."""
    units: dict[tuple[str, str], list] = {}
    for locator in locators:
        kind = locator.get("kind")
        if kind in {"xlsx_cell", "xlsx_range"}:
            reference = _clean(locator.get("cell")) if kind == "xlsx_cell" else f"{_clean(locator.get('start'))}:{_clean(locator.get('end'))}"
            units.setdefault(("sheet", str(locator.get("sheet"))), []).append(reference)
            continue
        if kind in PAGE_KINDS:
            try:
                page = int(locator["page"])
            except (KeyError, TypeError, ValueError):
                page = None
            if page is not None:
                units.setdefault(("pages", ""), []).append(page)
                continue
        if place := label(locator):
            units.setdefault(("other", place), [])
    parts = []
    for (kind, name), values in units.items():
        if kind == "sheet":
            parts.append(f"工作表「{name}」" + "、".join(compact_cells(values)))
        elif kind == "pages":
            parts.append(page_span(values))
        else:
            parts.append(name)
    return "、".join(parts)
