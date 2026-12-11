"""Shared PSW original-page PDF evidence helpers."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import fitz

from audit.contracts import AuditInput, EvidenceDiagnostic, EvidenceSource
from audit.models import PdfPage


def _original_pdf_sources(
    audit: AuditInput,
    observations: Sequence[tuple[dict[str, Any], str, bool]],
) -> tuple[tuple[EvidenceSource, ...], tuple[EvidenceDiagnostic, ...]]:
    """Bind observations to original pages before creating evidence sources."""
    if not observations:
        return (), ()
    from documents.pdf.observations import valid_pdf_bbox

    original = Path(audit.file_url).read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    expected = (audit.file_metadata or {}).get("source_sha256") or (audit.file_metadata or {}).get("sha256")
    if expected and expected != digest:
        raise ValueError("Frozen PDF identity changed")
    located = []
    with fitz.open(stream=original, filetype="pdf") as document:
        for raw, excerpt, visual in observations:
            page = raw.get("page")
            if (
                raw.get("kind") != "pdf_region"
                or raw.get("file_version_id") != audit.audit_id
                or raw.get("source_sha256") != digest
                or raw.get("coordinate_system") != "pdf_points_unrotated"
                or type(page) is not int
                or not 1 <= page <= len(document)
            ):
                continue
            original_page = document[page - 1]
            original_page.set_rotation(0)
            region = raw.get("bbox")
            if isinstance(region, list) and valid_pdf_bbox(region, original_page.rect.width, original_page.rect.height):
                location = PdfPage(page=page, region=(region[0], region[1], region[2], region[3]))
                # Native layout observations can describe a field without quoting it.
                if not visual and excerpt and "".join(excerpt.split()) not in "".join(original_page.get_text(clip=fitz.Rect(region)).split()):
                    excerpt = ""
                located.append(EvidenceSource(file_version_id=audit.audit_id, kind="visual" if visual else "structure", locator=location, excerpt=excerpt[:500], source_sha256=digest))
    diagnostics: tuple[EvidenceDiagnostic, ...] = ()
    if len(located) != len(observations):
        diagnostics = (EvidenceDiagnostic(code="unlocated_pdf_observation", stage="structure", severity="error", message="PDF 读取未能定位到原件位置。", blocks_pass=True),)
    return tuple(located), diagnostics
