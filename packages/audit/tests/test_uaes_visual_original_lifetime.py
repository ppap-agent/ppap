"""Clause-local observations are independent; only the original PDF's pixels can be shared."""

from unittest.mock import Mock

import fitz
import pytest
from audit.clauses import clause
from audit.proofs import ClauseProof, Met
from audit.tools.visual import observe, original_region_pixels, rendering_original
from documents.original import Original


def test_sibling_clauses_observe_again_but_render_the_same_pdf_region_once(tmp_path, monkeypatch):
    path = tmp_path / "source.pdf"
    with fitz.open() as pdf:
        pdf.new_page(width=200, height=200).insert_text((30, 30), "signature and seal")
        pdf.save(path)
    original = Original("version", path)
    observations = []
    rendered = []
    get_pixmap = fitz.Page.get_pixmap

    def render(page, **options):
        rendered.append(options["clip"])
        return get_pixmap(page, **options)

    def transcribe(images, fields, witness, **_):
        field = next(iter(fields))
        observations.append(field)
        witness(images[0].locator, field, visual=True)
        return {field: True}

    monkeypatch.setattr(fitz.Page, "get_pixmap", render)
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.observe_ocr_images", transcribe)

    def check(identifier, field):
        from audit.checker_lib.uaes.evidence import OriginalReads

        @clause(identifier)
        def accept(doc, batch):
            reads = OriginalReads(doc)
            marks = observe(batch.by_audit_id[doc.file_version_id], {field: "present"}, operation="test")
            reads.include(marks.sources)
            return ClauseProof(outcomes=(Met(witnesses=tuple(reads.evidence.sources), summary=field),))

        return accept(original)

    one = check("X:1", "signature")
    two = check("X:2", "seal")
    assert one.status == two.status == "PASS"
    assert observations == ["signature", "seal"]
    assert len(rendered) == 1
    for result, excerpt in ((one, "signature"), (two, "seal")):
        source = result.evidence.sources[0]
        assert source.excerpt == excerpt and source.file_version_id == "version"

    # Same bytes, name, and version in a different audit boundary are not a shared cache.
    original = Original("version", path)
    assert check("X:3", "signature").status == "PASS"
    assert len(rendered) == 2


def test_renderer_scope_unwinds_after_error_and_excludes_other_originals(tmp_path):
    doc = Original("one", tmp_path / "a.pdf")
    other = tmp_path / "b.pdf"
    paint = Mock(return_value=(b"png", 1, 1))
    with pytest.raises(RuntimeError, match="read aborted"), rendering_original(doc):
        for _ in range(2):
            original_region_pixels(doc.path, ("a",), paint)
            original_region_pixels(other, ("a",), paint)
        raise RuntimeError("read aborted")
    original_region_pixels(doc.path, ("a",), paint)
    assert paint.call_count == 4
