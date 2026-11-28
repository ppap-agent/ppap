"""A failed model request while reading a controlled stamp stays a technical error, never an unreadable stamp."""

import fitz
import pytest
from audit.checker_lib.uaes.native import UaesSourceAgent
from audit.checker_lib.uaes.process_flow import UaesProcessFlow
from audit.contracts import AuditInput, RuleInput
from audit.engine.rule_engine import GuardStop
from audit.presets import preset_rule_body


def test_a_failed_model_request_is_not_an_unreadable_stamp(tmp_path, monkeypatch):
    from documents.model_access import ModelUnavailable

    path = tmp_path / "flow.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((40, 40), "Process Flow")
        document.save(path)

    def visual_pdf(self, fields, **options):
        raise ModelUnavailable("model_request_failed")

    monkeypatch.setattr(UaesSourceAgent, "visual_pdf", visual_pdf)
    body = preset_rule_body("UAES", "U16")
    agent = UaesProcessFlow(AuditInput(audit_id="flow", file_url=str(path)), RuleInput.of(body, rule_id="u16"))
    with pytest.raises(GuardStop) as stop:
        agent.stamp()
    assert stop.value.status == "ERR"
