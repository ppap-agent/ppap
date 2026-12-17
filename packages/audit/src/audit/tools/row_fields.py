"""Locate table headings by declared column roles, independently of sheet title or index."""

import re
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from itertools import groupby

from audit.tools.compare import compact, normalized_text_key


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
    readings: Mapping[tuple[int, int], tuple[str, ...]],
    aliases: Mapping[str, Sequence[str]],
    *,
    exact: Collection[str] = (),
    shared: Collection[str] = (),
    normalize: Callable[[str], str] = compact,
    exclude: Mapping[str, Sequence[str]] | None = None,
) -> Iterator[tuple[int, int, tuple[str, ...]]]:
    """Only declared co-located roles may agree independently within one heading."""

    def fragment_of(partial: str, whole: str, roles: tuple[str, ...]) -> bool:
        # Missing strokes can neither supply a role nor defeat two intact readings
        # when all visible spans occur in the same order in this very heading.
        pieces = compact(partial).split("...")
        if "..." in compact(whole):
            return False
        if len(pieces) == 1:
            # A cut between a declared abbreviation and its expansion is
            # compatible with that abbreviation, never an additional witness.
            short, prefix = normalized_text_key(whole), normalized_text_key(partial)
            return any(role in exact and short in aliases[role] and prefix.startswith(short) and any(word.startswith(prefix) for word in aliases[role]) for role in roles)
        rest = normalized_text_key(whole)
        for piece in pieces:
            if word := normalized_text_key(piece):
                _, found, rest = rest.partition(word)
                if not found:
                    return False
        return True

    for (row, column), values in readings.items():
        if len(values) < 2:
            continue
        cells = {(row, i): text for i, text in enumerate(values)}
        for _, views in header_roles(cells, aliases, exact=exact, normalize=normalize, exclude=exclude):
            if len(views) < 2 or any(i not in views and not any(fragment_of(text, values[j], roles) for j, roles in views.items()) for i, text in enumerate(values)):
                continue
            counts = Counter(role for roles in views.values() for role in roles)
            if len(counts) > 1 and not counts.keys() <= set(shared):
                continue
            # A co-located role can be clear while the qualifier of another
            # role contradicts it. Keep the former without voting away the latter.
            if supported := tuple(role for role in aliases if counts[role] >= 2 and not any(word in normalize(v) for word in (exclude or {}).get(role, ()) for v in values)):
                yield row, column, supported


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
