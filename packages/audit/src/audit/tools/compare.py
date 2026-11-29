"""Compare text and combine predicates whose truth may still be unknown."""

import unicodedata
from collections.abc import Iterable


def compact(value: object) -> str:
    """Comparable text: width-folded, spaces removed, case-folded, trailing colon dropped."""
    return "".join(unicodedata.normalize("NFKC", "" if value is None else str(value)).split()).casefold().rstrip(":：")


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
