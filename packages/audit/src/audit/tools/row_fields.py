"""Locate table headings by declared column roles, independently of sheet title or index."""

import re
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from itertools import groupby

from audit.tools.compare import compact


def split_unit_header(text: str) -> tuple[str, str | None]:
    """A whole, final parenthesized suffix. Its case matters: MPa is not mPa.

    Only use this on a declared quantity column; the quantity reader decides
    whether the written unit is supported. Never infer units from other text.
    """
    match = re.fullmatch(r"(.+?)\s*(?:\(([^()（）]+)\)|（([^()（）]+)）)\s*", text, re.DOTALL)
    if match is None:
        return text, None
    return match[1], (match[2] or match[3]).strip() or None


def header_roles(
    cells: Mapping[tuple[int, int], str],
    aliases: Mapping[str, Sequence[str]],
    *,
    exact: Collection[str] = (),
    unit_roles: Collection[str] = (),
    exclude: Mapping[str, Sequence[str]] | None = None,
    normalize: Callable[[str], str] = compact,
    alternatives: Callable[[int], Mapping[int, tuple[str, str]]] | None = None,
) -> Iterator[tuple[int, dict[int, tuple[str, ...]]]]:
    """Expose every matching role, preserving its actual column and declaration order."""

    def match(label: str) -> tuple[str, ...]:
        text = normalize(label)
        plain_label = normalize(split_unit_header(label)[0]) if unit_roles else text
        return tuple(
            field
            for field, synonyms in aliases.items()
            if not any(word in text for word in (exclude or {}).get(field, ()))
            and ((text in synonyms or field in unit_roles and plain_label in synonyms) if field in exact else any(term in text for term in synonyms))
        )

    for row, positions in groupby(sorted(cells), key=lambda at: at[0]):
        found = {pos[1]: roles for pos in positions if (roles := match(cells[pos]))}
        if alternatives:
            # Agree on the column's declared role, without accepting either disputed transcription as data.
            extra: dict[int, str] = {}
            for column, pair in alternatives(row).items():
                left, right = map(match, pair)
                if column not in found and left == right and len(left) == 1:
                    extra[column] = left[0]
            occupied = {role for roles in found.values() for role in roles}
            counts = Counter(extra.values())
            for column, role in extra.items():
                if role not in occupied and counts[role] == 1:
                    found[column] = (role,)
        yield row, found


def agreed_header_roles(
    readings: Mapping[tuple[int, int], tuple[str, str]],
    aliases: Mapping[str, Sequence[str]],
    *,
    normalize: Callable[[str], str] = compact,
    exclude: Mapping[str, Sequence[str]] | None = None,
) -> Iterator[tuple[int, int, tuple[str, ...]]]:
    """Two readings of one physical slot may agree on its role without agreeing on its wording."""

    def inventory(index: int) -> dict[tuple[int, int], tuple[str, ...]]:
        cells = {position: pair[index] for position, pair in readings.items()}
        matches = header_roles(cells, aliases, normalize=normalize, exclude=exclude)
        return {(row, col): roles for row, columns in matches for col, roles in columns.items()}

    left, right = inventory(0), inventory(1)
    for (row, column), roles in left.items():
        if roles == right.get((row, column)):
            yield row, column, roles


def header_rows(
    cells: Mapping[tuple[int, int], str],
    aliases: Mapping[str, Sequence[str]],
    *,
    require: Collection[str],
    exact: Collection[str] = (),
    exclude: Mapping[str, Sequence[str]] | None = None,
    normalize: Callable[[str], str] = compact,
    alternatives: Callable[[int], Mapping[int, tuple[str, str]]] | None = None,
) -> Iterator[tuple[int, dict[str, int]]]:
    """Match columns on the same physical row. Each cell can acquire at most one new role."""
    for row, hit_columns in header_roles(cells, aliases, exact=exact, exclude=exclude, normalize=normalize, alternatives=alternatives):
        found: dict[str, int] = {}
        for column, roles in hit_columns.items():
            if (role := next((field for field in roles if field not in found), None)) is not None:
                found[role] = column
        if all(role in found for role in require):
            yield row, found
