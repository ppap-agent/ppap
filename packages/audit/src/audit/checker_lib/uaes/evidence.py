"""Located original evidence used by UAES clauses."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, cast

from documents.original import Original

from audit.contracts import AuditEvidence, EvidenceDiagnostic, EvidenceSource
from audit.models import Locator
from audit.proofs import PointOutcome, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated
from audit.tools.read import evidence_source, retain_source
from audit.tools.visual import VisualObservation, VisualReading


def original_evidence(source_format: str, sources: Sequence[EvidenceSource], *, prepared_format: str | None = None) -> AuditEvidence:
    kinds = {item.kind for item in sources}
    return AuditEvidence(
        required="structure_or_visual",
        used="both" if len(kinds) > 1 else sources[0].kind if sources else "none",
        source_format=cast(Any, source_format),
        prepared_format=cast(Any, prepared_format or ("docx" if source_format == "doc" else source_format)),
        sources=tuple(sources),
        diagnostics=(EvidenceDiagnostic(code="uaes_source_fact", stage="evaluation", severity="info", message="客户原始条款的实际执行结果；未知事实未转为通过。"),),
    )


def add_sources(evidence: AuditEvidence, observed: Sequence[EvidenceSource]) -> AuditEvidence:
    """Attach newly read locations to the evidence."""
    if not observed:
        return evidence
    sources = list(evidence.sources)
    for item in observed:
        if item not in sources:
            sources.append(item)
    kinds = {item.kind for item in sources}
    return evidence.model_copy(update={"sources": tuple(sources), "used": "both" if len(kinds) > 1 else sources[0].kind})


class OriginalReads:
    """Located facts for one check, including any cited reference files."""

    def __init__(self, doc: Original):
        self.doc = doc
        self.sources: list[EvidenceSource] = []
        self.visual_observations: list[VisualObservation] = []

    def record(self, locator: Locator | Mapping[str, Any], value: object, version: str | None = None, *, visual: bool = False) -> EvidenceSource:
        source = evidence_source(version or self.doc.file_version_id, locator, value, visual=visual)
        retain_source(self.sources, source)
        return source

    def include(self, sources: Sequence[EvidenceSource]) -> None:
        for source in sources:
            retain_source(self.sources, source)

    def include_visual(self, reading: VisualReading) -> None:
        self.include(reading.sources)
        self.visual_observations.extend(reading.observations)

    def witnesses(self, field: str, value: object) -> tuple[EvidenceSource, ...]:
        return tuple(dict.fromkeys(item.source for item in self.visual_observations if item.source in self.sources and item.matches(field, value)))

    @property
    def evidence(self) -> AuditEvidence:
        return original_evidence(self.doc.path.suffix.lower()[1:], self.sources)


class Place(str):
    """A place written into a basis ("第12行") that remembers the cell it names, so the basis can cite it."""

    cell: tuple[Any, int, int] | None = None
    # A place outside any converted cell (text above a PDF table) carries its own located source instead.
    source: EvidenceSource | None = None

    @classmethod
    def of(cls, text: str, sheet: Any, row: int, column: int) -> "Place":
        place = cls(text)
        place.cell = (sheet, row, column)
        return place

    @classmethod
    def at(cls, text: str, source: EvidenceSource) -> "Place":
        place = cls(text)
        place.source = source
        return place


def pending_outcomes(outcomes: Iterable[PointOutcome]) -> tuple[PointOutcome, ...]:
    items = tuple(outcomes)
    return tuple(item for item in items if isinstance(item, (Violated, Undetermined))) or items


def unread_point(point_id: str, label: str, reason: str, sources: tuple[EvidenceSource, ...] = ()) -> Undetermined:
    return Undetermined(gap=UnreadGap(point_id=point_id, scope_label=label, reason=reason, sources=sources))


def observed_defect(point_id: str, requirement: str, observation: str, quote: str, sources: tuple[EvidenceSource, ...], read: tuple[EvidenceSource, ...] = ()) -> Violated | Undetermined:
    sources = sources or read
    if not sources:
        return unread_point(point_id, requirement, observation + "，缺少可定位的原件依据")
    scope = ReadScope(total=len(sources), checked=len(sources), searched_sources=sources)
    return Violated(defect=ScopeDefect(point_id=point_id, requirement=requirement, observation=observation, rule_quote=quote, scope=scope, sources=sources))
