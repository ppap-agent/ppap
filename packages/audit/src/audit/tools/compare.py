"""Compare text and combine predicates whose truth may still be unknown."""

import re
import unicodedata
from collections.abc import Callable, Collection, Hashable, Iterable, Iterator
from typing import TypeVar

from openpyxl.utils.cell import coordinate_to_tuple

from audit.models import Artifact, ExcelRange, Locator, _Text

_ASCII_WIDTH = str.maketrans({c: c - 0xFEE0 for c in range(0xFF01, 0xFF5F)})


def split_tokens(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    text = str(value).strip()
    if not text:
        return ()
    return tuple(token for token in re.split(r"[/,，;；\s]+", text) if token)


def fold_ascii_width(value: str) -> str:
    """Read full-width ASCII glyphs as their half-width counterparts, preserving case and other symbols."""
    return value.translate(_ASCII_WIDTH)


def compact(value: object) -> str:
    """Comparable text: width-folded, spaces removed, case-folded, trailing colon dropped."""
    return "".join(unicodedata.normalize("NFKC", "" if value is None else str(value)).split()).casefold().rstrip(":：")


def normalized_text_key(value: object) -> str:
    """Ignore width, case, whitespace and punctuation; keep measurement symbols such as ±."""
    return "".join(ch for ch in compact(value) if not unicodedata.category(ch).startswith("P"))


def contains_match(left: str, right: str) -> bool | None:
    first, second = normalized_text_key(left), normalized_text_key(right)
    return (first in second or second in first) if first and second else None


class FollowingLine(Artifact):
    """The field value occupies the next line after this label in the same original location."""

    after_label: _Text


FieldLabel = _Text | FollowingLine


def inline_field_value(text: str, label: FieldLabel) -> str | None:
    """Read the selected value from its own label in a cell or paragraph."""
    next_line = isinstance(label, FollowingLine)
    name = label.after_label if isinstance(label, FollowingLine) else label
    lines = text.splitlines()
    values = set()
    for index, line in enumerate(lines):
        pair = re.split(r"[:：=]", line, maxsplit=1)
        if pair[0].strip().casefold() != name.strip().casefold():
            continue
        suffix = pair[1].strip() if len(pair) == 2 else ""
        if next_line:
            if suffix:
                return None
            values.add(lines[index + 1].strip() if index + 1 < len(lines) else "")
        else:
            values.add(suffix)
    return values.pop() if len(values) == 1 else None


_PART_AND_LEVEL = re.compile(r"^零件号\s*[/／]\s*最新更改水平[:：\s]+")
_PART_FIELD = re.compile(
    r"^(?:(?:图纸件号|客户零件号|产品件号|零件号|零件编号|件号|物料编号|图号|图纸编号)\s*(?:[/／]\s*)?)?"
    r"(?:(?:(?:customer|cust\.?)\s+)?(?:part|dwg|drawing)\s*(?:no\.?|number))?[:：\s]+",
    re.IGNORECASE,
)


def split_part_level(value: str) -> tuple[str, str] | None:
    """Use only for a field explicitly labelled as part number and change level."""
    fields = [field.strip() for field in re.split(r"[/／]", value)]
    return (fields[0], fields[1]) if len(fields) == 2 and all(fields) else None


def part_number_field(locator: Locator, original: str) -> str:
    """Only a named compound field can join several physical cells into one part identity."""
    if not isinstance(locator, ExcelRange):
        return original
    cells = [text.strip() for text in original.split("\0") if text.strip()]
    if len(cells) <= 1:
        return "".join(cells)
    r1, c1 = coordinate_to_tuple(locator.start)
    r2, c2 = coordinate_to_tuple(locator.end)
    heading = compact(cells[0])
    if heading == "零件号/最新更改水平" and len(cells) == 2 and (r1 == r2 or c1 == c2):
        return " ".join(cells)
    if r1 == r2 and heading.startswith("客户零件号") and _PART_FIELD.fullmatch(cells[0] + " "):
        return " ".join(cells)
    return ""


def part_number_in_excerpt(part_number: str | None, excerpt: str) -> bool:
    """Compare whole part fields. Only a combined heading authorizes a separate change level."""
    if not part_number:
        return False
    wanted = "".join(part_number.split())
    field = excerpt.strip()
    if match := _PART_AND_LEVEL.match(field):
        value = field[match.end() :]
        if "/" in value or "／" in value:
            pair = split_part_level(value)
            return pair is not None and wanted == "".join(pair[0].split())
        return wanted == "".join(value.split())
    return wanted == "".join(_PART_FIELD.sub("", field).split())


def label_key(value: object) -> str:
    """Comparable column label. A false or zero cell carries no label text."""
    return compact(value or "")


def all_of(values: Iterable[bool | None]) -> bool | None:
    """A counterexample settles a conjunction. An empty or incomplete observation cannot prove it."""
    observed = set(values)
    if False in observed:
        return False
    return True if observed == {True} else None


def any_of(values: Iterable[bool | None]) -> bool | None:
    """A witness settles a disjunction. Only a fully observed, nonempty set of negatives disproves it."""
    observed = set(values)
    if True in observed:
        return True
    return False if observed == {False} else None


_T = TypeVar("_T")
_K = TypeVar("_K", bound=Hashable)


def missing(required: Iterable[_T], observed: Collection[_T]) -> list[_T]:
    """Absent members, in requirement order (also usable for ordered diagnostic messages)."""
    return [value for value in required if value not in observed]


def same_unique(left: Iterable[_T], right: Iterable[_T], *, key: Callable[[_T], _K]) -> bool | None:
    """Compare two uniquely identified values. No values, or multiple different keys, leave identity open."""
    a, b = {key(value) for value in left}, {key(value) for value in right}
    return a == b if len(a) == len(b) == 1 else None


def match_by_keys(left: Iterable[_T], right: Iterable[_T], *, keys: Callable[[_T], Iterable[_K]]) -> Iterator[tuple[_T, _T | None]]:
    """Existence join: keep each left record and one matching witness (or None).

    The caller supplies keys in preference order. Equal right keys retain the last witness in source order.
    This tests overlap; never use it where a unique identity or a count of matches is required.
    """
    index = {key: record for record in right for key in keys(record)}
    for record in left:
        yield record, next((index[key] for key in keys(record) if key in index), None)
