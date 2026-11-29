"""Locate table headings by declared column roles, independently of sheet title or index."""

from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from itertools import groupby

from audit.tools.compare import compact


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
    for row, positions in groupby(sorted(cells), key=lambda at: at[0]):
        found: dict[str, int] = {}
        for position in positions:
            text = normalize(cells[position])
            for field, synonyms in aliases.items():
                if field in found or any(word in text for word in (exclude or {}).get(field, ())):
                    continue
                if text in synonyms if field in exact else any(term in text for term in synonyms):
                    found[field] = position[1]
                    break
        if all(role in found for role in require):
            yield row, found
