"""An incomplete Suite binding never turns an unbound clause into PASS."""

import hashlib
import json
from dataclasses import replace

import pytest
from agent.execution.audit_runtime import AuditRunError, run_audit, run_audit_process
from audit.checker_core import ExecutionSnapshot, FrozenInput, FrozenTarget, RuleBinding, checker_digest
from audit.standard_suites import StandardSuite, predefined_directory_suites
from openpyxl import Workbook


def _request(suite: StandardSuite, raw: bytes, filename: str):
    program = suite.program_files
    digest = checker_digest(program)
    binding = RuleBinding(suite.suite_key, digest, suite.entrypoints)
    source = FrozenInput("target", hashlib.sha256(raw).hexdigest(), "target", filename)
    target = FrozenTarget("target", "revision", suite.suite_key, suite.revision_digest, json.loads(suite.files["rules.json"]), binding)
    snapshot = ExecutionSnapshot("tenant", "initiator", (source,), (target,), "runtime", "library", {})
    return snapshot, {"target": raw}, {digest: program}


def test_u08_bytes_do_not_pass_unbound_clauses_or_unsupported_formats(tmp_path, monkeypatch):
    suite = next(item for item in predefined_directory_suites() if item.source_path == "uaes/U08")
    rules = json.loads(suite.files["rules.json"])
    rules["checker_binding"].pop("CP:2")
    partial = replace(suite, entrypoints=rules["checker_binding"], files={**suite.files, "rules.json": json.dumps(rules).encode()})
    book = Workbook()
    book.active.title = "控制计划"
    path = tmp_path / "control-plan.xlsx"
    book.save(path)
    book.close()
    excel = _request(partial, path.read_bytes(), path.name)
    with pytest.raises(AuditRunError, match="checker_clause_binding_mismatch"):
        run_audit(*excel)

    # A partial binding is legitimate only when the installed and frozen revisions agree.
    monkeypatch.setattr("audit.standard_suites.predefined_directory_suites", lambda: (partial,))
    unsupported = run_audit(*_request(partial, b"Unsupported carrier", "control-plan.txt"))
    assert {row["status"] for row in unsupported["findings"]} == {"UNABLE"}
    for result in (run_audit(*excel), unsupported):
        coverage = {row["clause_id"]: row["coverage"] for row in result["coverage"]}
        assert coverage == {row["id"]: "unsupported" if row["id"] == "CP:2" else "mapped" for row in rules["rules"]}
        assert {row["clause_id"] for row in result["findings"]} == set(partial.entrypoints)


def test_installed_u08_rejects_unsupported_format_in_guest():
    suite = next(item for item in predefined_directory_suites() if item.source_path == "uaes/U08")
    result = run_audit_process(*_request(suite, b"Unsupported carrier", "control-plan.txt"))
    assert {row["clause_id"] for row in result["findings"]} == set(suite.entrypoints)
    assert {row["status"] for row in result["findings"]} == {"UNABLE"}
