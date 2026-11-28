"""A UAES flow chart original whose controlled stamp is an EMF picture on the sheet."""

from pathlib import Path

import pytest
from audit.presets import preset_rule_body


def test_an_emf_stamp_placed_on_the_sheet_is_the_controlled_stamp(monkeypatch, request):
    if request.config.getoption("--ftype", default=None) not in (None, "excel"):
        pytest.skip("Original workbook regression")
    from audit.checker_lib.uaes.native import UaesSourceAgent
    from audit.checker_lib.uaes.process_flow import UaesProcessFlow
    from audit.contracts import AuditInput, RuleInput

    path = next((Path(__file__).parents[3] / "assets/uaes/samples").glob("F01R10Y776*/**/流程图776.xlsx"))
    monkeypatch.setattr(UaesSourceAgent, "visual_pdf", lambda *args, **kwargs: pytest.fail("no image is needed"))
    body = preset_rule_body("UAES", "U16")
    agent = UaesProcessFlow(AuditInput(audit_id="version", file_url=str(path)), RuleInput.of(body, rule_id="source-rules"))
    assert agent.check([name for name, _ in agent.declared_rules()].index("rule_3")).status == "PASS"
