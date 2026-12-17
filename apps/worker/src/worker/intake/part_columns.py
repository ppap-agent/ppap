"""Read paired, labelled part columns from the native cover, in physical row order."""

import re
import unicodedata
from dataclasses import dataclass, field

import fitz
from documents.files.printed import printed_table, printed_text
from documents.read_limits import ReadLimits

_NUMBER = re.compile(r"(?:(?:零件号|零件编号|产品件号|零件代号|件号)(?:\s*part\s*(?:no\.?|number))?|part\s*(?:no\.?|number))", re.I)
_NAME = re.compile(r"(?:(?:零件名称|产品名称|零件名)(?:\s*part\s*name)?|part\s*name)", re.I)
_NAME_HEADER = re.compile(r"[\u4e00-\u9fff]*" + _NAME.pattern, re.I)
_CODE = re.compile(r"(?=.*[A-Za-z])(?=.*[0-9])[A-Za-z0-9._-]+")


@dataclass
class PartColumns:
    numbers: list[str] = field(default_factory=list)
    names: list[str] = field(default_factory=list)
    uncertain: bool = False


def _codes(cell: str, parts: PartColumns) -> list[str]:
    lines = [text.strip() for text in cell.splitlines() if text.strip()]
    if len(lines) < 2:
        return lines
    # Two independent codes on separate lines are two values. A slash-separated
    # entry is one written value and can wrap mid-code in a narrow cell.
    if all(_CODE.fullmatch(line) for line in lines):
        return lines
    joined = "".join(lines)
    if "/" in joined and all(_CODE.fullmatch(item) for item in joined.split("/")):
        return [joined]
    # A numeric second line could be a standalone part or the tail of a code.
    # Keep both lines and ask for confirmation rather than inventing a code.
    parts.uncertain = True
    return [cell]


def _read_table(rows: list[list[str | None]], parts: PartColumns) -> None:
    columns = None
    for row in rows:
        cells = [unicodedata.normalize("NFKC", v or "").strip() for v in row]
        numbers = [i for i, v in enumerate(cells) if _NUMBER.fullmatch(v)]
        names = [i for i, v in enumerate(cells) if _NAME_HEADER.fullmatch(v)]
        if numbers and names:
            if len(numbers) != 1 or len(names) != 1 or numbers == names:
                parts.uncertain = True
                columns = None
            else:
                columns = numbers[0], names[0]
            continue
        if columns is None:
            continue
        number, name = (row[i] for i in columns)
        if number is None or name is None:
            # A merged footer no longer has the two independent physical cells.
            columns = None
            continue
        if not number.strip() and not name.strip():
            continue
        if not number.strip() or re.search(r"[:：]", number):
            parts.uncertain = True
            continue
        parts.numbers.extend(_codes(number.strip(), parts))
        if name.strip():
            parts.names.append("".join(line.strip() for line in name.splitlines()))
        else:
            parts.uncertain = True


def native_part_columns(content: bytes, excerpt: str) -> PartColumns:
    parts = PartColumns()
    if not (_NUMBER.search(excerpt) and _NAME.search(excerpt)):
        return parts
    limits = ReadLimits()
    remaining = len(excerpt)
    with fitz.open(stream=content, filetype="pdf") as doc:
        for page in doc:
            if remaining <= 0:
                break
            text = printed_text(page)
            remaining -= len(text) + 1
            if not (_NUMBER.search(text) and _NAME.search(text)):
                continue
            paths = page.get_drawings()
            if sum(len(p["items"]) for p in paths) > limits.page_lines:
                parts.uncertain = True
                continue
            for table in page.find_tables(paths=paths).tables:
                if table.row_count * table.col_count > limits.cells:
                    parts.uncertain = True
                    continue
                covered: list[fitz.Rect] = []
                _read_table(printed_table(page, table, obscured=covered), parts)
                if covered:
                    parts.uncertain = True
    return parts
