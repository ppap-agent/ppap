"""Located original evidence used by UAES clauses."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from documents.original import Original

from audit.contracts import AuditEvidence, EvidenceSource
from audit.models import Locator
from audit.tools.read import evidence_source, original_evidence
from audit.tools.visual import VisualObservation, VisualReading


class OriginalReads:
    """Located facts for one check, including any cited reference files."""

    def __init__(self, doc: Original):
        self.doc = doc
        self._sources: dict[EvidenceSource, None] = {}
        self.visual_observations: list[VisualObservation] = []

    @property
    def sources(self) -> tuple[EvidenceSource, ...]:
        """All cited locations in reading order. A presentation limit cannot shorten a proof."""
        return tuple(self._sources)

    def record(self, locator: Locator | Mapping[str, Any], value: object, version: str | None = None, *, visual: bool = False) -> EvidenceSource:
        source = evidence_source(version or self.doc.file_version_id, locator, value, visual=visual)
        self._sources[source] = None
        return source

    def include(self, sources: Sequence[EvidenceSource]) -> None:
        self._sources.update(dict.fromkeys(sources))

    def replace(self, source: EvidenceSource, verified: Sequence[EvidenceSource]) -> None:
        self._sources.pop(source, None)
        self.include(verified)

    def include_visual(self, reading: VisualReading) -> None:
        self.include(reading.sources)
        self.visual_observations.extend(reading.observations)

    def witnesses(self, field: str, value: object) -> tuple[EvidenceSource, ...]:
        return tuple(dict.fromkeys(item.source for item in self.visual_observations if item.source in self._sources and item.matches(field, value)))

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
