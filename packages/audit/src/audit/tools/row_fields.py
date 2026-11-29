"""Locate table headings by declared column roles, independently of sheet title or index."""

from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from itertools import groupby

from audit.tools.compare import compact


def header_roles(
    cells: Mapping[tuple[int, int], str],
    aliases: Mapping[str, Sequence[str]],
    *,
    exact: Collection[str] = (),
    exclude: Mapping[str, Sequence[str]] | None = None,
    normalize: Callable[[str], str] = compact,
) -> Iterator[tuple[int, dict[int, tuple[str, ...]]]]:
    """Expose every matching role, preserving its actual column and declaration order."""
    for row, positions in groupby(sorted(cells), key=lambda at: at[0]):
        found = {}
        for position in positions:
            text = normalize(cells[position])
            roles = tuple(
                field
                for field, synonyms in aliases.items()
                if not any(word in text for word in (exclude or {}).get(field, ())) and (text in synonyms if field in exact else any(term in text for term in synonyms))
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
