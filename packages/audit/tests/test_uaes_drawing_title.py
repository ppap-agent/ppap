"""An image transcription writes only its own title-block fields and original page region."""

import fitz
import pytest
from audit.checker_lib.uaes.control_plan import read_plan
from audit.contracts import AuditInput, GroupContextInput
from documents.original import Original
from openpyxl import Workbook


@pytest.mark.parametrize("part", ["F 01R 10Y 776", None])
def test_the_material_number_is_transcribed_only_from_its_own_field(tmp_path, monkeypatch, part):
    path = tmp_path / "drawing.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((40, 40), "GENERAL TOLERANCES")
        document.save(path)
    cp = tmp_path / "plan.xlsx"
    Workbook().save(cp)
    batch = GroupContextInput(by_audit_id={"plan": AuditInput(audit_id="plan", file_url=str(cp))})
    item = AuditInput(audit_id="drawing", file_url=str(path))
    seen = []

    def transcribe(*, images, response_schema, **_):
        seen.extend(images)
        return {**dict.fromkeys(response_schema["schema"]["required"]), "part": part, "name": "机加工壳体", "version": "01"}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", transcribe)
    with read_plan(Original("plan", cp), batch) as read:
        facts = read._drawing_pdf(item)
        assert facts["part"] == ({part} if part else set())
        assert facts["name"] == {"机加工壳体"}
        (evidence,) = read.facts.reads.sources
        assert evidence.file_version_id == "drawing" and evidence.locator.page == 1
        assert evidence.locator.kind == "pdf_page" and evidence.locator.region is not None
    assert len(seen) == 1


@pytest.mark.parametrize(("second", "expected"), [("P-101", "P-101"), ("P-102", None), ("", None)])
def test_a_printed_but_unresolved_part_number_never_inherits_the_drawing_number(monkeypatch, second, expected):
    from audit.checker_lib.uaes.materials import drawing_part, title_block
    from audit.checker_lib.uaes.visual import transcribe_field

    def title(part):
        return dict(
            kind="drawing",
            number=dict(label="图号", value="D-222", bbox=[130, 110, 340, 250]),
            part_number=dict(label="零件号", value=part, bbox=[130, 350, 340, 460]),
            name=None,
            project=None,
            status=None,
        )

    malformed = title("P-900")
    malformed["part_number"]["bbox"] = [125, 350, 125, 460]
    observations = iter((malformed, title("P-101"), title(second)))
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **_: next(observations))
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((360, 770), "D-222 P-101")
        record = title_block(transcribe_field, page, "第一页", [], "drawing")
    assert drawing_part(record)[0] == expected
