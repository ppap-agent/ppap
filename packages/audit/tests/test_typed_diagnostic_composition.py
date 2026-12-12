"""Historical Schema v1 counterexample invariants, visual witnesses, and immutable locators."""

from decimal import Decimal

import pytest
from audit.contracts import EvidenceSource, MismatchPoint, OutOfRangePoint
from audit.models import ExcelCell, ExcelSheet, FileSpan, PdfPage, coerce_locator, public_locator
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


def test_whole_sheet_xlsx_field_preserves_worksheet_identity():
    assert coerce_locator({"kind": "xlsx_field", "sheet": "签署页", "cell_range": None}) == ExcelSheet(sheet="签署页")
    assert coerce_locator({"kind": "xlsx_field", "cell_range": None}) == FileSpan()


def test_proof_kernel_guards_percent_scale_incomplete_scope_and_visual_or_boundary_citations(tmp_path):
    from decimal import Decimal

    import fitz
    from audit.checker_core import ProofChecker, freeze_published_finding, proof_text_reader
    from audit.models import EvidenceSource, ExcelRange
    from audit.proofs import ClauseProof, ConflictDefect, InBoundsExpect, Met, NonEmptyExpect, ReadScope, TargetDefect, UnreadGap, Violated
    from openpyxl import Workbook

    # 1. InBoundsExpect "%" uses a single percentage scale: "95%" is 95, never 0.95.
    expect_pct = InBoundsExpect(value=Decimal("95"), unit="%", lower=Decimal("98"))
    assert expect_pct.is_violated_by("95%") is True
    wrong_scale = InBoundsExpect(value=Decimal("0.95"), unit="%", lower=Decimal("98"))
    assert wrong_scale.is_violated_by("95%") is False

    # 2. Incomplete ReadScope cannot derive PASS even when outcomes contain only Met.
    src_a = EvidenceSource(file_version_id="v1", kind="structure", locator=ExcelCell(sheet="S", cell="A1"), excerpt="A12")
    gap = UnreadGap(point_id="p2", scope_label="第2页", reason="扫描模糊", sources=(src_a,))
    incomplete_proof = ClauseProof(outcomes=(Met(witnesses=(src_a,)),), scope=ReadScope(total=2, checked=1, unread=(gap,)))
    assert incomplete_proof.status == "UNABLE"
    assert incomplete_proof.proof_points() == (gap,)

    # 3. Visual locators must exist in the original; leading-zero codes and ExcelRange cell boundaries are respected.
    wb_path = tmp_path / "sample.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "S"
    ws["A1"], ws["B1"], ws["C1"], ws["D1"] = "A12", "B", "00123", "00123"
    wb.save(wb_path)
    wb.close()

    pdf_path = tmp_path / "one.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((36, 72), "零件号：00123")
    doc.save(pdf_path)
    doc.close()

    reader = proof_text_reader({"v1": wb_path, "p1": pdf_path})

    bad_visual_pdf = ClauseProof(outcomes=(Met(witnesses=(EvidenceSource(file_version_id="p1", kind="visual", locator=PdfPage(page=2), excerpt="印章"),)),))
    assert ProofChecker.verify_clause_proof(bad_visual_pdf, target_version="p1", allowed_versions={"p1"}, rule_text="印章", text_reader=reader).errors == ("locator_not_in_original",)

    bad_visual_sheet = ClauseProof(outcomes=(Met(witnesses=(EvidenceSource(file_version_id="v1", kind="visual", locator=ExcelCell(sheet="不存在", cell="A1"), excerpt="印章"),)),))
    assert ProofChecker.verify_clause_proof(bad_visual_sheet, target_version="v1", allowed_versions={"v1"}, rule_text="印章", text_reader=reader).errors == ("locator_not_in_original",)

    cross_cell_concat = ClauseProof(outcomes=(Met(witnesses=(EvidenceSource(file_version_id="v1", kind="structure", locator=ExcelRange(sheet="S", start="A1", end="B1"), excerpt="A12B"),)),))
    assert ProofChecker.verify_clause_proof(cross_cell_concat, target_version="v1", allowed_versions={"v1"}, rule_text="要求", text_reader=reader).errors == ("excerpt_mismatch",)

    leading_zero_conflict = ClauseProof(
        outcomes=(
            Violated(
                defect=ConflictDefect(
                    point_id="code",
                    field="零件号",
                    left_role="左列",
                    right_role="右列",
                    left_value="00123",
                    right_value="123",
                    left_source=EvidenceSource(file_version_id="v1", kind="structure", locator=ExcelCell(sheet="S", cell="C1"), excerpt="00123"),
                    right_source=EvidenceSource(file_version_id="v1", kind="structure", locator=ExcelCell(sheet="S", cell="D1"), excerpt="123"),
                )
            ),
        )
    )
    assert ProofChecker.verify_clause_proof(leading_zero_conflict, target_version="v1", allowed_versions={"v1"}, rule_text="零件号一致", text_reader=reader).errors == ("excerpt_mismatch",)

    # 4. freeze_published_finding preserves Schema v2 when public sources had source_sha256 stripped after digest validation.
    sha = "a" * 64
    signed_src = EvidenceSource(file_version_id="v1", kind="structure", locator=ExcelCell(sheet="S", cell="A2"), excerpt="", source_sha256=sha)
    v2_proof = ClauseProof(outcomes=(Violated(defect=TargetDefect(point_id="blank", field="工序", source=signed_src, actual="", expect=NonEmptyExpect(), rule_quote="工序必须填写")),))
    finding = {
        "status": "NG",
        "suggestions": v2_proof.derive_reason(),
        "locator": {
            "file_version_id": "v1",
            "rule_item_id": "R1",
            "semantic": {
                "rule_version_id": "rev-1",
                "clause_id": "R1",
                "diagnostic_schema_version": "2",
                "sources": [{"file_version_id": "v1", "filename": "sample.xlsx", "role": "target", "kind": "structure", "locator": {"kind": "xlsx_cell", "sheet": "S", "cell": "A2"}, "excerpt": ""}],
                "clause_proof": v2_proof.model_dump(mode="json"),
            },
        },
    }
    frozen = freeze_published_finding(finding, references=["v1"], frozen_rules={"v1": ("rev-1", {"R1": "工序必须填写"})})
    assert frozen["locator"]["semantic"]["diagnostic_schema_version"] == "2"
    assert [p["point_id"] for p in frozen["locator"]["semantic"]["proof_points"]] == ["blank"]
