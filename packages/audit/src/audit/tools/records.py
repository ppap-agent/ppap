"""Predicates over finite records. Field meanings and equivalence are supplied by the caller."""

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from typing import TypeVar

_T = TypeVar("_T")


def missing_fields(observed: Collection[str], alternatives: Mapping[str, Iterable[str]]) -> list[str]:
    """Report requirements for which none of the allowed field names was observed."""
    return [name for name, allowed in alternatives.items() if not any(field in observed for field in allowed)]


def matching_indices(item: _T, candidates: Sequence[_T], *, key: Callable[[_T], tuple[str, ...]], tie_break: Callable[[_T], str]) -> list[int]:
    """Match all components, then break a tie only with a complete, unique secondary observation."""
    primary = key(item)
    if not primary or not all(primary):
        return []
    hits = [i for i, peer in enumerate(candidates) if key(peer) == primary]
    if len(hits) > 1 and (secondary := tie_break(item)):
        other = [tie_break(candidates[i]) for i in hits]
        if all(other) and other.count(secondary) == 1:
            return [hits[other.index(secondary)]]
    return hits


def single(values: Sequence[_T]) -> _T | None:
    """Select only a unique observed record; ambiguity or absence supplies no value."""
    return values[0] if len(values) == 1 else None
