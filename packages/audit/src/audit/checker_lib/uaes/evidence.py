"""Located original evidence used by UAES clauses."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

from audit.clause_scope import ClauseScope
from audit.contracts import AuditEvidence, EvidenceDiagnostic, EvidenceSource
from audit.document_tools import Original
from audit.tools.read import evidence_source, retain_source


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


def add_sources(evidence: AuditEvidence, observed: Sequence[EvidenceSource], *, scope: ClauseScope | None = None) -> AuditEvidence:
    """Attach the newly read locations and count the reads in an explicitly tracked scope."""
    if not observed:
        return evidence
    sources = list(evidence.sources)
    for item in observed:
        if scope is not None:
            scope.record_execution()
        if item not in sources:
            sources.append(item)
    kinds = {item.kind for item in sources}
    return evidence.model_copy(update={"sources": tuple(sources), "used": "both" if len(kinds) > 1 else sources[0].kind})


class OriginalReads:
    """Located facts for one check, including any cited reference files."""

    def __init__(self, doc: Original):
        self.doc = doc
        self.sources: list[EvidenceSource] = []

    def record(self, locator: dict, value: object, version: str | None = None, *, visual: bool = False) -> None:
        retain_source(self.sources, evidence_source(version or self.doc.file_version_id, locator, value, visual=visual))

    def include(self, sources: Sequence[EvidenceSource]) -> None:
        for source in sources:
            retain_source(self.sources, source)
