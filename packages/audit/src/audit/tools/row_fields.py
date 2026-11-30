"""Locate table headings by declared column roles, independently of sheet title or index."""

import re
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
) -> Iterator[tuple[int, dict[int, tuple[str, ...]]]]:
    """Expose every matching role, preserving its actual column and declaration order."""
    for row, positions in groupby(sorted(cells), key=lambda at: at[0]):
        found = {}
        for position in positions:
            text = normalize(cells[position])
            plain_label = normalize(split_unit_header(cells[position])[0]) if unit_roles else text
            roles = tuple(
                field
                for field, synonyms in aliases.items()
                if not any(word in text for word in (exclude or {}).get(field, ()))
                and ((text in synonyms or field in unit_roles and plain_label in synonyms) if field in exact else any(term in text for term in synonyms))
            )
            if roles:
                found[position[1]] = roles
        yield row, found


def header_rows(
    cells: Mapping[tuple[int, int], str],
    aliases: Mapping[str, Sequence[str]],
    *,
    require: Collection[str],
    exact: Collection[str] = (),
    exclude: Mapping[str, Sequence[str]] | None = None,
    normalize: Callable[[str], str] = compact,
) -> Iterator[tuple[int, dict[str, int]]]:
    """Match columns on the same physical row. Each cell can acquire at most one new role."""
    for row, hit_columns in header_roles(cells, aliases, exact=exact, exclude=exclude, normalize=normalize):
        found: dict[str, int] = {}
        for column, roles in hit_columns.items():
            if (role := next((field for field in roles if field not in found), None)) is not None:
                found[role] = column
        if all(role in found for role in require):
            yield row, found
