"""A UAES flow chart original whose controlled stamp is an EMF picture on the sheet."""

from pathlib import Path

import pytest


def test_an_emf_stamp_placed_on_the_sheet_is_the_controlled_stamp(monkeypatch, request):
    if request.config.getoption("--ftype", default=None) not in (None, "excel"):
        pytest.skip("Original workbook regression")
    from audit.checkers.uaes.U16.checker import require_imprint

    path = next((Path(__file__).parents[3] / "assets/uaes/samples").glob("F01R10Y776*/**/流程图776.xlsx"))
    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", lambda *args, **kwargs: pytest.fail("no image is needed"))
    result = require_imprint(path)
    assert result.status == result.proof.status == "PASS"
    assert any(source.kind == "visual" and "受控" in "".join(source.excerpt.split()) for source in result.proof.cited_sources())
