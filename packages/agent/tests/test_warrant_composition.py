"""Exercise two different PSW clauses through the runtime, on one frozen original and one observed form region."""

import hashlib
import json

import fitz
import pytest
from agent.execution.audit_runtime import run_audit
from audit.checker_core import ExecutionSnapshot, FrozenInput, FrozenTarget, RuleBinding, checker_digest
from audit.standard_suites import predefined_directory_suites
from audit.tools.visual import VisualFactsUnavailable


@pytest.mark.parametrize("can_read", [True, False])
def test_shared_transcription_never_shares_clause_evidence(monkeypatch, can_read):
    # A title is real native PDF text; party declarations (PSW:2) and signer contact/endorsement (PSW:3) share one form region.
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 55), "Part Submission Warrant")
        data = pdf.tobytes()
    shared_fields = {"substances_of_concern_reported", "supplier_authorized_signature"}
    calls = []

    def observe(*, images, prompt, response_schema):
        fields = response_schema["schema"]["properties"]
        if shared_fields.isdisjoint(fields):
            raise VisualFactsUnavailable("本测试只提供供方/买方与签署共用区域的转写。")
        calls.append((images, fields))
        top = [100, 100, 500, 200]
        bottom = [100, 300, 500, 400]

        def text(value):
            return value if can_read else None

        return {
            "organization_area": {"present": True, "bbox": top},
            "supplier_name": {"present": True, "bbox": top, "value": text("ACME Corp")},
            "customer_area": {"present": True, "bbox": top},
            "customer_name_division": {"present": True, "bbox": top, "value": text("UAES")},
            "buyer_code": {"present": True, "bbox": top, "value": text("B01")},
            "application": {"present": True, "bbox": top, "value": text("Engine")},
            "substances_of_concern_reported": {"present": True, "bbox": top, "options": [{"label": "Yes", "checked": True if can_read else None}]},
            "imds_submission": {"present": True, "bbox": top, "value": text("IMDS 123456")},
            "supplier_authorized_signature": {"present": False if can_read else None, "bbox": None, "field_box": None},
            "print_name": {"present": True, "bbox": bottom, "value": text("Zhang San")},
            "title": {"present": True, "bbox": bottom, "value": text("Quality Manager"), "role_as_written": text("Quality Manager")},
            "phone": {"present": True, "bbox": bottom, "value": text("021-12345678")},
            "email": {"present": True, "bbox": bottom, "value": text("zs@example.com")},
            "signed_date": {"present": True, "bbox": bottom, "value": text("2026-05-01")},
        }

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", observe)
    suite = next(s for s in predefined_directory_suites() if s.source_path == "uaes/U17")
    digest = checker_digest(suite.program_files)
    rules = json.loads(suite.files["rules.json"])
    keys = {"PSW:2", "PSW:3"}
    binding = RuleBinding(suite.suite_key, digest, suite.entrypoints)
    source = FrozenInput("original", hashlib.sha256(data).hexdigest(), "target", "W.pdf", document_type=suite.document_type, customer=suite.customer)
    target = FrozenTarget("original", suite.revision_digest, suite.suite_key, suite.revision_digest, rules, binding)
    spec = ExecutionSnapshot("tenant", "initiator", (source,), (target,), "runtime", "library", {})
    findings = run_audit(spec, {"original": data}, {digest: suite.program_files})["findings"]
    rows = {row["clause_id"]: row for row in findings if row["clause_id"] in keys}
    assert len(calls) == 1
    images, fields = calls[0]
    assert len(images) == 1 and images[0].startswith(b"\x89PNG")
    assert shared_fields <= fields.keys()
    assert {key: row["status"] for key, row in rows.items()} == ({"PSW:2": "PASS", "PSW:3": "NG"} if can_read else dict.fromkeys(keys, "UNABLE"))
    if can_read:
        # Published by page and region: each clause cites its own form fields, never the other's.
        def located(key):
            return {tuple(s["locator"]["region"]) for s in rows[key]["evidence"]["sources"] if s["locator"].get("region")}

        own, other = located("PSW:2") - located("PSW:3"), located("PSW:3") - located("PSW:2")
        assert len(own) == 1 and len(other) == 1
        assert next(iter(own))[1] < next(iter(other))[1]
