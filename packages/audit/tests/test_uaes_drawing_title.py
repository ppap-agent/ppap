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
    with read_plan(Original("plan", cp), batch) as (read, _):
        facts = read._drawing_pdf(item)
        assert facts["part"] == ({part} if part else set())
        assert facts["name"] == {"机加工壳体"}
        (evidence,) = read.facts.reads.sources
        assert evidence.file_version_id == "drawing" and evidence.locator.page == 1
        assert evidence.locator.kind == "pdf_page" and evidence.locator.region is not None
    assert len(seen) == 1
