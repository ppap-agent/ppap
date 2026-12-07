"""Bind a typed counterexample to its rule operands at evaluation time, without selecting an edit target."""

from collections.abc import Iterable
from decimal import Decimal

from audit.contracts import EvidenceSource, MismatchPoint, OutOfRangePoint
from audit.tools.quantity_ir import Quantity, QuantityKey, format_amount

LocatedComponents = dict[QuantityKey, tuple[EvidenceSource, ...]]


def minimum_violation(*, field: str, point_id: str, value: Decimal | None, minimum: Decimal, rule_quote: str, unit: str, source: EvidenceSource | None) -> OutOfRangePoint | None:
    """Only a known, exact, original-anchored observation is an actionable numerical point."""
    if source is None or value is None or value >= minimum:
        return None
    return OutOfRangePoint(point_id=point_id, sources=(source,), field=field, value=value, unit=unit, lower=minimum, rule_quote=rule_quote)


def operand_sources(quantity: Quantity) -> tuple[EvidenceSource, ...]:
    """The measured cell precedes its unit declarations. An unlocated operand cannot be projected."""
    if not isinstance(quantity.value_source.where, EvidenceSource):
        return ()
    return _unique((quantity.value_source.where, *(unit.where for unit in quantity.unit_sources if isinstance(unit.where, EvidenceSource))))


def _unique(sources: Iterable[EvidenceSource]) -> tuple[EvidenceSource, ...]:
    result = []
    for source in sources:
        if source not in result:
            result.append(source)
    return tuple(result)


def quantity_mismatch(
    *,
    point_id: str,
    field: str,
    expected_role: str,
    actual_role: str,
    expected: QuantityKey,
    actual: QuantityKey,
    expected_sources: tuple[EvidenceSource, ...],
    actual_sources: tuple[EvidenceSource, ...],
) -> MismatchPoint | None:
    if expected == actual or not expected_sources or not actual_sources or expected_sources[0].locator == actual_sources[0].locator:
        return None
    # The two role locations always retain their slots; additional cells bind units to their original.
    sources = (expected_sources[0], actual_sources[0], *_unique((*expected_sources[1:], *actual_sources[1:])))
    return MismatchPoint(point_id=point_id, field=field, expected_role=expected_role, actual_role=actual_role, expected=format_amount(expected), actual=format_amount(actual), sources=sources)
