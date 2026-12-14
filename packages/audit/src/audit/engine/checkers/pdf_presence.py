"""Whole-document existence over independently established page facts."""

from __future__ import annotations

from typing import TYPE_CHECKING

import fitz

if TYPE_CHECKING:
    from audit.tools.visual import OpticalReads

from audit.contracts import AuditInput


def read_pdf_presence(audit: AuditInput, *, field: str, description: str, witness=None, cache: dict, operation: str, optical: OpticalReads | None = None) -> bool | None:
    """Stop at a known witness; absence needs every original page to be false.

    Unknown page facts do not prove absence and do not defeat a later witness.
    Technical failures propagate. The reader owns paired observations and caches
    completed, unknown and failed requests; this loop never retries a page.
    """
    from audit.engine.checkers.visual_facts import read_original_pdf_visual_facts
    from audit.models import PdfPage
    from audit.tools.audit_ir import Read
    from audit.tools.read import evidence_source

    def observe(page: PdfPage) -> bool | None:
        if optical is None:
            return read_original_pdf_visual_facts(audit, {field: description}, witness, operation=operation, cache=cache, source_pages=[page.page]).get(field)
        observed = None
        if optical.supplied is None:
            located = []

            def record(raw, excerpt, *, visual=False):
                if visual and raw.get("fact") == field and raw.get("coverage") in {"complete", "unreadable"}:
                    located.append(Read(raw["observed_value"], evidence_source(audit.audit_id, raw, excerpt, visual=True)))

            facts = read_original_pdf_visual_facts(audit, {field: description}, record, operation=operation, cache=cache, source_pages=[page.page])
            observed = next((item for item in located if item.raw is facts.get(field) and item.source.locator == page), None)
        item = optical.bind(field, lambda loc: loc == page, observed)
        return item.raw if isinstance(item, Read) else None

    with fitz.open(audit.file_url) as document:
        if not len(document):
            return None
        unknown = False
        for page in document:
            page.set_rotation(0)
            value = observe(PdfPage(page=page.number + 1, region=tuple(page.rect)))
            if value is True:
                return True
            unknown |= value is not False
    return None if unknown else False
