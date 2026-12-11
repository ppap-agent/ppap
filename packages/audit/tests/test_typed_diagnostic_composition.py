"""Historical Schema v1 counterexample invariants, visual witnesses, and immutable locators."""

from decimal import Decimal

import pytest
from audit.contracts import EvidenceSource, MismatchPoint, OutOfRangePoint
from audit.models import ExcelCell, FileSpan, PdfPage, coerce_locator, public_locator
from pydantic import ValidationError


def source(cell):
    return EvidenceSource(file_version_id="current", kind="structure", locator=ExcelCell(sheet="签署", cell=cell))


def test_invalid_counterexamples_cannot_be_interchanged_with_observations():
    args = dict(point_id="strength", field="强度", value=Decimal("1.33"), lower=Decimal("1.33"), rule_quote="强度须大于1.33", unit="无量纲", sources=(source("A1"),))
    with pytest.raises(ValidationError):
        OutOfRangePoint(**args)
    assert OutOfRangePoint(**args, lower_inclusive=False).value == Decimal("1.33")
    a, b = source("B2"), source("C2")
    values = dict(point_id="pair", field="尺寸", expected_role="图纸", actual_role="实测", expected="1 mm", actual="2 mm")
    for sources in [(a,), (a, a)]:
        with pytest.raises(ValidationError):
            MismatchPoint(**values, sources=sources)
    with pytest.raises(ValidationError):
        MismatchPoint(**{**values, "actual": "1 mm"}, sources=(a, b))
    same_cell_other_file = a.model_copy(update={"file_version_id": "reference"})
    assert MismatchPoint(**values, sources=(a, same_cell_other_file)).sources == (a, same_cell_other_file)


def test_visual_witness_needs_the_exact_field_and_typed_observation():
    from audit.tools.audit_diagnostics import visual_witnesses
    from audit.tools.visual import VisualObservation

    def observed(**changes):
        facts = dict(field="signature", coverage="complete", observed_value=False) | changes
        location = EvidenceSource(file_version_id="original", kind="visual", locator=PdfPage(page=2))
        return VisualObservation(**facts, source=location)

    exact = observed()
    evidence = (observed(field="seal"), observed(observed_value=0), observed(coverage="incomplete"), exact)
    assert visual_witnesses(evidence, "signature", False) == (exact.source,)
    assert visual_witnesses(evidence, "signature", True) == ()


def test_locator_keeps_immutable_coordinates_and_omits_unspecified_fields():
    page = PdfPage.model_validate({"page": 1, "region": [None, 2, None, 4]})
    assert page.region == (None, 2, None, 4)
    assert {page} == {PdfPage(page=1, region=(None, 2, None, 4))}
    assert coerce_locator(page) is page
    assert public_locator(page) == {"kind": "pdf_page", "page": 1, "region": [None, 2, None, 4]}
    assert public_locator(PdfPage(page=1)) == {"kind": "pdf_page", "page": 1}
    assert public_locator(FileSpan()) == {"kind": "file_version"}
    with pytest.raises(ValidationError):
        page.page = 2
    with pytest.raises(ValidationError):
        FileSpan(bytes="0-9", part="word/document.xml")


@pytest.mark.parametrize("region", [[False, 1, 2, 3], [0, 1, 2, float("inf")], [0, 1, 2]])
def test_pdf_page_rejects_malformed_coordinates(region):
    assert public_locator({"kind": "pdf_page", "page": 1, "region": region}) is None
