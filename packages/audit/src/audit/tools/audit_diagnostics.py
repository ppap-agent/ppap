"""Located operand source and visual witness helpers."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Literal, Protocol, runtime_checkable

from audit.contracts import ConditionFailedPoint, EvidenceSource, MissingDocumentPoint, WrongDocumentPoint
from audit.proofs import Met, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated
from audit.tools.quantity_ir import Quantity, QuantityKey
from audit.tools.visual import VisualObservation


@runtime_checkable
class VisualWitnessReader(Protocol):
    def witnesses(self, field: str, value: object) -> tuple[EvidenceSource, ...]: ...


LocatedComponents = dict[QuantityKey, tuple[EvidenceSource, ...]]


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


def visual_field_defect(
    *,
    point_id: str,
    requirement: str,
    observation: str,
    rule_quote: str,
    witnesses: tuple[EvidenceSource, ...],
    fallback: tuple[EvidenceSource, ...] = (),
) -> Violated | Undetermined:
    """Emit a ScopeDefect only when field-specific witnesses exist; otherwise keep an UnreadGap."""
    unique = _unique(witnesses)
    if not unique:
        return Undetermined(gap=UnreadGap(point_id=point_id, scope_label=requirement, reason=observation + "，但缺少可定位的原件依据，需人工复核", sources=_unique(fallback)))
    scope = ReadScope(total=len(unique), checked=len(unique), searched_sources=unique)
    return Violated(defect=ScopeDefect(point_id=point_id, requirement=requirement, observation=observation, rule_quote=rule_quote, scope=scope, sources=unique))


def visual_field_met(
    *,
    point_id: str,
    scope_label: str,
    summary: str,
    witnesses: tuple[EvidenceSource, ...],
    fallback: tuple[EvidenceSource, ...] = (),
) -> Met | Undetermined:
    """Emit Met only when field-specific witnesses exist; otherwise keep an UnreadGap."""
    unique = _unique(witnesses)
    if not unique:
        return Undetermined(gap=UnreadGap(point_id=point_id, scope_label=scope_label, reason=summary + "，但缺少可定位的原件依据，需人工复核", sources=_unique(fallback)))
    return Met(witnesses=unique, summary=summary)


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
