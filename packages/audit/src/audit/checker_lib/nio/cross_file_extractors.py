"""Pure part-number and operation-key normalization helpers for NIO cross-file checks."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable

from openpyxl.worksheet.worksheet import Worksheet

_PART_LABEL = re.compile(r"^\s*(?:(?:零件号(?:/最新更改水平)?|零件编号|part\s*(?:number|no\.?))\s*[:：]?\s*)+", re.I)
_IDENTITY_STOP = re.compile(r"零件名称|工序|序号|特性|组织|日期|供应商|公司|核心|多功能|结构分析|功能分析|失效分析|风险分析|part\s*name|operation|process|revision|date|company|team", re.I)


def normalize_text(value: object) -> str:
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value))
    text = text.replace("\r", " ").replace("\n", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def normalize_key(value: object) -> str:
    text = normalize_text(value).lower()
    return re.sub(r"[\s\-_/,.，。:：;；()（）\[\]{}]+", "", text)


def part_number_keys(value: object, *, includes_change_level: bool = False) -> list[str]:
    """Keep whole identifiers, including suffixes; whitespace is formatting."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    if includes_change_level:
        text = text.split("/", 1)[0]
    tokens = re.split(r"[,;，；/、|\r\n]+|\s+(?=[A-Za-z]+\s*\d)", text)
    if "/" in text and any(not re.search(r"\d", token) for token in tokens if token.strip()):
        tokens = [text]
    return list(dict.fromkeys(re.sub(r"\s+", "", token).casefold() for token in tokens if token.strip()))


def part_numbers_compatible(left: list[str], right: list[str]) -> bool:
    return bool(set(left).intersection(right))


def read_part_number_keys(
    ws: Worksheet,
    note_cell: Callable[[str, int, int], None] | None = None,
    note_change_level: Callable[[str, str], None] | None = None,
    *,
    header_end: int | None = None,
) -> list[str]:
    """Read the value belonging to a part-number label, without diagonal scans."""
    values = []
    last = ws.max_row if header_end is None else min(ws.max_row, header_end)
    for row in ws.iter_rows(max_row=min(last, 15) if header_end is None else last, max_col=min(ws.max_column, 40)):
        for cell in row:
            if cell.value is None:
                continue
            text = unicodedata.normalize("NFKC", str(cell.value))
            label = _PART_LABEL.match(text)
            if label is None:
                continue
            inline = text[label.end() :].strip()
            candidates = []
            if inline:
                candidates.append((cell.row, cell.column, inline))
            else:
                merged = next((area for area in ws.merged_cells.ranges if cell.coordinate in area), None)
                right = merged.max_col + 1 if merged else cell.column + 1
                below = merged.max_row + 1 if merged else cell.row + 1
                directions = (
                    ((cell.row, col) for col in range(right, min(ws.max_column, right + 9) + 1)),
                    ((number, cell.column) for number in range(below, min(last, below + 2) + 1)),
                )
                for positions in directions:
                    for number, column in positions:
                        source = ws.cell(number, column)
                        if source.value is None:
                            continue
                        value = str(source.value).strip()
                        if source.data_type != "e" and not _IDENTITY_STOP.search(value) and re.search(r"\d", value):
                            candidates.append((number, column, value))
                        break
                    if candidates:
                        break
            for number, column, value in candidates:
                if _IDENTITY_STOP.search(value) or not re.search(r"\d", value):
                    continue
                includes_change_level = "最新更改水平" in text
                values.extend(part_number_keys(value, includes_change_level=includes_change_level))
                if includes_change_level and note_change_level is not None and "/" in value:
                    part, level = value.split("/", 1)
                    if part.strip() and level.strip():
                        note_change_level(re.sub(r"\s+", "", part).casefold(), re.sub(r"\s+", "", level).casefold())
                if note_cell is not None:
                    note_cell(ws.title, number, column)
    return list(dict.fromkeys(values))


def operation_number_key(value: object) -> str:
    text = re.sub(r"\s+", "", normalize_text(value)).casefold()
    return re.sub(r"^(?:op|工序|序号)[:：]?", "", text)
