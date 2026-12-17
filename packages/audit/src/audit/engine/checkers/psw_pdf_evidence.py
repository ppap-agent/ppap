"""Shared PSW original-page PDF evidence helpers."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import fitz
from documents.files.printed import PrintedPage

from audit.contracts import AuditInput, EvidenceSource
from audit.models import PdfPage


def located_pdf_observations(
    audit: AuditInput,
    digest: str,
    observations: Sequence[tuple[dict[str, Any], str, bool]],
) -> list[tuple[dict[str, Any], EvidenceSource]]:
    """Bind observations to original pages before creating evidence sources."""
    if not observations:
        return []
    from documents.pdf.observations import valid_pdf_bbox

    located = []
    with fitz.open(audit.file_url) as document:
        views: dict[int, PrintedPage] = {}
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
                if not visual and excerpt:
                    if page not in views:
                        views[page] = PrintedPage(original_page)
                    if "".join(excerpt.split()) not in "".join(views[page].text(fitz.Rect(region)).split()):
                        excerpt = ""
                source = EvidenceSource(file_version_id=audit.audit_id, kind="visual" if visual else "structure", locator=location, excerpt=excerpt[:500], source_sha256=digest)
                located.append((raw, source))
    return located
