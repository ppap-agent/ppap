"""Relate source records without merging values from different records."""

from collections.abc import Callable, Iterable
from typing import TypeVar

_Row = TypeVar("_Row")
_Key = TypeVar("_Key")


def matching_rows(rows: Iterable[_Row], first: tuple[_Key, Callable[[_Row], Iterable[_Key]]], *rest: tuple[_Key, Callable[[_Row], Iterable[_Key]]]) -> list[_Row]:
    """All required keys must be witnessed on the same row. Each projection selects its own eligible field(s)."""
    return [row for row in rows if all(expected in projection(row) for expected, projection in (first, *rest))]
