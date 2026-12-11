"""Bind a typed counterexample to its rule operands at evaluation time, without selecting an edit target."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from decimal import Decimal
from typing import Literal, Protocol, runtime_checkable

from audit.clauses import Verdict
from audit.contracts import ConditionFailedPoint, DiagnosticPoint, EvidenceSource, MismatchPoint, MissingDocumentPoint, OutOfRangePoint, WrongDocumentPoint
from audit.tools.quantity_ir import Quantity, QuantityKey, format_amount
from audit.tools.visual import VisualObservation


@runtime_checkable
class VisualWitnessReader(Protocol):
    def witnesses(self, field: str, value: object) -> tuple[EvidenceSource, ...]: ...


LocatedComponents = dict[QuantityKey, tuple[EvidenceSource, ...]]


def minimum_violation(
    *,
    field: str,
    point_id: str,
    value: Decimal | None,
    minimum: Decimal,
    rule_quote: str,
    unit: str,
    source: EvidenceSource | None,
    merge_scope: Literal["clause", "file", "batch"] = "clause",
) -> OutOfRangePoint | None:
    """Only a known, exact, original-anchored observation is an actionable numerical point."""
    if source is None or value is None or value >= minimum:
        return None
    return OutOfRangePoint(point_id=point_id, merge_scope=merge_scope, sources=(source,), field=field, value=value, unit=unit, lower=minimum, rule_quote=rule_quote)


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
    merge_scope: Literal["clause", "file", "batch"] = "clause",
) -> MismatchPoint | None:
    if expected == actual or not expected_sources or not actual_sources:
        return None
    expected_source, actual_source = expected_sources[0], actual_sources[0]
    if (expected_source.file_version_id, expected_source.locator) == (actual_source.file_version_id, actual_source.locator):
        return None
    # The two role locations always retain their slots; additional cells bind units to their original.
    sources = (expected_sources[0], actual_sources[0], *_unique((*expected_sources[1:], *actual_sources[1:])))
    return MismatchPoint(
        point_id=point_id,
        merge_scope=merge_scope,
        field=field,
        expected_role=expected_role,
        actual_role=actual_role,
        expected=format_amount(expected),
        actual=format_amount(actual),
        sources=sources,
    )


def diagnosed(result: Verdict, *points: DiagnosticPoint | None, complete: bool | None = None) -> Verdict:
    """Attach counterexamples without re-evaluating the rule or promoting missing evidence."""
    combined = tuple(point for point in points if point is not None)
    unique = []
    for point in (*result.diagnostic_points, *combined):
        if point not in unique:
            unique.append(point)
    all_anchored = all(point is not None for point in points)
    covers_result = complete and all_anchored and (bool(unique) or result.status in {"PASS", "NA"})
    return replace(result, diagnostic_points=tuple(unique), diagnostic_complete=bool(covers_result) or (complete is None and result.diagnostic_complete and not points))


def condition_failure(
    *,
    point_id: str,
    requirement: str,
    observation: str,
    sources: tuple[EvidenceSource, ...],
    merge_scope: Literal["clause", "file", "batch"] = "clause",
) -> ConditionFailedPoint | None:
    """Record a proved predicate failure; no source means no claim of a located finding."""
    if not sources:
        return None
    return ConditionFailedPoint(point_id=point_id, merge_scope=merge_scope, requirement=requirement, observation=observation, sources=_unique(sources))


def visual_witnesses(reading: VisualWitnessReader | Iterable[VisualObservation], field: str, value: object) -> tuple[EvidenceSource, ...]:
    """Return original locations that establish the exact, completely observed value."""
    if isinstance(reading, VisualWitnessReader):
        return reading.witnesses(field, value)
    return _unique(item.source for item in reading if item.matches(field, value))


def missing_document(document: str, *, part_number: str | None = None, merge_scope: Literal["clause", "file", "batch"] = "clause") -> MissingDocumentPoint:
    return MissingDocumentPoint(merge_scope=merge_scope, point_id=f"document:{document}:{part_number or ''}", document=document, part_number=part_number)


def wrong_document(
    document: str,
    *,
    part_number: str,
    found: str,
    source: EvidenceSource,
    expected: EvidenceSource | None = None,
    merge_scope: Literal["clause", "file", "batch"] = "clause",
) -> WrongDocumentPoint:
    return WrongDocumentPoint(
        point_id=f"wrong-document:{document}:{part_number}:{source.file_version_id}:{source.locator.model_dump_json()}",
        merge_scope=merge_scope,
        document=document,
        part_number=part_number,
        found_part_number=found,
        sources=(expected, source) if expected is not None and expected != source else (source,),
    )
