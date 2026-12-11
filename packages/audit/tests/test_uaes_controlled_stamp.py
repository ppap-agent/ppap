"""A failed model request while reading a controlled stamp stays a technical error, never an unreadable stamp."""

import fitz
from audit.checkers.uaes.U16.checker import require_imprint


def test_a_failed_model_request_is_not_an_unreadable_stamp(tmp_path, monkeypatch):
    from documents.model_access import ModelUnavailable

    path = tmp_path / "flow.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((40, 40), "Process Flow")
        document.save(path)

    def fail(*args, **kwargs):
        raise ModelUnavailable("model_request_failed")

    monkeypatch.setattr("audit.checker_lib.uaes.process_flow.Chart.transcribe", staticmethod(fail))
    result = require_imprint(path)
    assert result.status == "ERR" and result.proof is None


def test_a_located_and_legible_imprint_on_a_form_without_tables_is_positive(tmp_path, monkeypatch):
    path = tmp_path / "free-form.pdf"
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((50, 60), "Process diagram with an imprint")
        page.insert_text((80, 100), "controlled")
        document.save(path)
    # Only substitute transcription, not PDF page rendering, locator construction, or public result finalization.
    readings = iter(({"seal_present": True, "controlled_stamp": True, "bbox": [80, 70, 370, 220]}, {"seal_present": True, "legible": True, "text": "controlled"}))
    monkeypatch.setattr("audit.checker_lib.uaes.process_flow.Chart.transcribe", staticmethod(lambda *_: next(readings)))
    result = require_imprint(path)
    assert result.status == result.proof.status == "PASS", result.suggestions
    original = result.evidence.sources[0]
    assert original in result.proof.outcomes[0].witnesses
    assert original.excerpt == "controlled"
    assert original.locator.page == 1
