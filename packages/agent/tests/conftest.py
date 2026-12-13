"""Protocol fixtures supply observations without loading a Python program."""

import json
from dataclasses import replace

import pytest


@pytest.fixture
def staged_reads():
    from audit.proofs import ClauseProof, Undetermined, UnreadGap

    def unread(*_):
        return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="gap", scope_label="original", reason="No evidence")),))

    return {b"unread": (unread, unread)}


@pytest.fixture
def stage_reads(staged_reads, controlled_host):
    def stage(first, second=None):
        token = f"fixture-{len(staged_reads)}".encode()
        staged_reads[token] = first, second or first
        return token

    return stage


@pytest.fixture
def controlled_host(monkeypatch, staged_reads):
    from agent.execution import audit_runtime
    from audit import clauses
    from audit.checker_core import ProofChecker
    from audit.proofs import FormColumns
    from audit.standard_suites import predefined_directory_suites

    installed = audit_runtime._installed_clauses
    verify = ProofChecker.verify_clause_proof
    derive = clauses._derive
    readers = {}

    def observe(plan, doc, batch, rule):
        if isinstance(plan, FormColumns) and plan in readers:
            return readers[plan](doc, batch, rule)
        return derive(plan, doc, batch, rule)

    def verify_fixture(proof, *, field_criteria, **arguments):
        if isinstance(field_criteria, FormColumns) and field_criteria in readers:
            return ProofChecker.check_evidence(proof, **arguments)
        return verify(proof, field_criteria=field_criteria, **arguments)

    def resolve(snapshot, programs):
        if len(snapshot.targets) == 1 and (target := snapshot.targets[0]).file_version_id == "file-a" and "checker_binding" in target.rules:
            suite = next(s for s in predefined_directory_suites() if s.suite_key == target.suite_key)
            rules = json.loads(suite.files["rules.json"])
            rules["rules"] = [row for row in rules["rules"] if row["id"] in target.binding.entrypoints]
            rules["checker_binding"] = {row["id"]: suite.entrypoints[row["id"]] for row in rules["rules"]}
            sliced = replace(suite, entrypoints=rules["checker_binding"], files={**suite.files, "rules.json": json.dumps(rules).encode()})
            with monkeypatch.context() as patch:
                patch.setattr("audit.standard_suites.predefined_directory_suites", lambda: (sliced,))
                return installed(snapshot, programs)
        if any("checker_binding" in t.rules or set(t.binding.entrypoints) - {"A", "B", "L02:1"} for t in snapshot.targets):
            return installed(snapshot, programs)
        entries = {}
        for target in snapshot.targets:
            binding = target.binding
            token = programs[binding.checker_digest]["checker.py"] if programs else b"unread"
            rows = entries[target.file_version_id] = {}
            for identifier in binding.entrypoints:
                plan = FormColumns(binding.checker_digest, (identifier,))
                readers[plan] = staged_reads[token][identifier == "B"]
                rows[identifier] = clauses.Clause(identifier, None, None, plan)
        return entries

    monkeypatch.setattr(clauses, "_derive", observe)
    monkeypatch.setattr(ProofChecker, "verify_clause_proof", staticmethod(verify_fixture))
    monkeypatch.setattr(audit_runtime, "_installed_clauses", resolve)
    return audit_runtime._host_criteria
