"""Exercise two different PSW clauses through the runtime, on one frozen original and one observed form region."""

import hashlib
import json

import fitz
import pytest
from agent.execution.audit_runtime import run_audit
from audit.checker_core import ExecutionSnapshot, FrozenInput, FrozenTarget, RuleBinding, checker_digest
from audit.engine.rule_engine.context import unable
from audit.standard_suites import predefined_directory_suites


@pytest.mark.parametrize("can_read", [True, False])
def test_shared_transcription_never_shares_clause_evidence(monkeypatch, can_read):
    # A title is real native PDF text; the two checkbox groups live in the same visual transcription region.
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 55), "Part Submission Warrant")
        data = pdf.tobytes()
    calls = []

    def observe(*, images, prompt, response_schema):
        (image,) = images
        schema = response_schema["schema"]
        calls.append(image)
        assert image.startswith(b"\x89PNG")
        assert {"reason_for_submission", "requested_submission_level"} <= set(schema["properties"])
        if not can_read:
            raise unable("原件勾选区域看不清。")
        return {
            "reason_other_text": {"present": False, "bbox": None, "value": None},
            "results_area": {"present": False, "bbox": None},
            "meets_requirements": {"present": False, "bbox": None, "options": []},
            **{name: {"present": False, "bbox": None, "checked": None, "value": None} for name in ("dimensional", "material", "appearance", "statistical")},
            "reason_for_submission": {"present": True, "bbox": [100, 100, 500, 200], "options": [{"label": "Initial submission", "checked": True}]},
            "requested_submission_level": {"present": True, "bbox": [100, 300, 500, 400], "options": [{"label": "Level 2", "checked": False}]},
        }

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", observe)
    suite = next(s for s in predefined_directory_suites() if s.source_path == "uaes/U17")
    digest = checker_digest(suite.program_files)
    rules = json.loads(suite.files["rules.json"])
    keys = {"PSW:4", "PSW:5"}
    rules["rules"] = [r for r in rules["rules"] if r["id"] in keys]
    binding = RuleBinding(suite.suite_key, digest, {key: suite.entrypoints[key] for key in keys})
    source = FrozenInput("original", hashlib.sha256(data).hexdigest(), "target", "W.pdf", document_type=suite.document_type, customer="UAES")
    target = FrozenTarget("original", suite.revision_digest, suite.suite_key, suite.revision_digest, rules, binding)
    spec = ExecutionSnapshot("tenant", "initiator", (source,), (target,), "runtime", "library", {})
    findings = run_audit(spec, {"original": data}, {digest: suite.program_files})["findings"]
    rows = {row["clause_id"]: row for row in findings}
    assert len(calls) == 1
    assert {key: row["status"] for key, row in rows.items()} == ({"PSW:4": "PASS", "PSW:5": "NG"} if can_read else dict.fromkeys(keys, "UNABLE"))
    if can_read:
        # Published by page and region: each clause cites its own checkbox group, never the other's.
        def located(key):
            return {tuple(s["locator"]["region"]) for s in rows[key]["evidence"]["sources"]}

        own, other = located("PSW:4") - located("PSW:5"), located("PSW:5") - located("PSW:4")
        assert len(own) == 1 and len(other) == 1
        assert next(iter(own))[1] < next(iter(other))[1]
