"""A PDF drawing whose title block is lettered with strokes is identified from its transcribed drawing number."""

import fitz
import pytest
from audit.checker_lib.uaes.control_plan import UaesControlPlan
from audit.contracts import AuditInput, RuleInput
from audit.presets import preset_rule_body


@pytest.mark.parametrize("number", ["F 01R 10Y 776", None])
def test_the_drawing_number_comes_from_the_title_block_image(tmp_path, monkeypatch, number):
    path = tmp_path / "drawing.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((40, 40), "GENERAL TOLERANCES")
        document.save(path)
    asked = []

    def transcribe(self, image, prompt, schema, subject):
        asked.append(subject)
        return {"drawing_number": number, "designation": "机加工壳体", "version": "01"}

    monkeypatch.setattr(UaesControlPlan, "transcribe", transcribe)
    agent = UaesControlPlan(AuditInput(audit_id="plan", file_url=str(path)), RuleInput.of(preset_rule_body("UAES", "U08"), rule_id="u08"))
    drawing = AuditInput(audit_id="drawing", file_url=str(path))
    for _ in range(2):
        found = agent.drawing_title(drawing).get("drawing_number")
        assert found == number
    assert len(asked) == 1
