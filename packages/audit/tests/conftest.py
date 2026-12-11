"""Pytest-native fixtures for audit-owned directory checker tests."""

from __future__ import annotations

import json

import pytest


@pytest.fixture
def text_model(monkeypatch):
    """Answer direct text model calls with a stub that reads the request and returns JSON text."""

    def install(stub):
        from documents.ai import AIResult

        def run(task, *, prompt, instructions="", max_tokens=1000, timeout=900, **kwargs):
            raw = stub(operation=task, system_prompt=instructions, user_prompt=prompt, max_tokens=max_tokens, request_timeout=timeout, **kwargs)
            return AIResult(json.loads(raw) if isinstance(raw, str) else raw)

        monkeypatch.setattr("documents.ai.run_json", run)

    return install


def read_leaf_resource(source_path: str, root=None) -> dict:
    """The ``RESOURCE`` literal of a leaf such as ``nio/N03`` (installed unless ``root`` names an archive), read without importing the leaf."""
    import ast

    from audit.standard_suites import _CHECKERS_ROOT

    source = ((root or _CHECKERS_ROOT) / source_path / "resources.py").read_text(encoding="utf-8")
    (resource,) = [
        ast.literal_eval(node.value) for node in ast.parse(source).body if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "RESOURCE" for target in node.targets)
    ]
    return resource


@pytest.fixture
def leaf_resource():
    return read_leaf_resource


@pytest.fixture
def run_checks():
    """Run a leaf's declared @clause functions (or legacy carrier class while migrating) over the given rules."""
    import importlib
    import tempfile
    from pathlib import Path
    from urllib.parse import unquote, urlparse

    from audit.clauses import rebind_clause
    from audit.contracts import AuditResultItem, GroupContextInput
    from audit.standard_suites import _CHECKERS_ROOT, predefined_directory_suites
    from documents.files import download_file_sync, get_file_extension_from_url
    from documents.original import Original

    def run(audit, rule, group_context=None, *, leaf, count=None):
        if (_CHECKERS_ROOT / leaf / "resources.py").is_file():
            module, name = read_leaf_resource(leaf)["carriers"][get_file_extension_from_url(audit.file_url).lower()].split(":", 1)
            agent = getattr(importlib.import_module(module), name)(audit, rule, group_context=group_context)
            try:
                return [agent.check(index) for index in range(len(rule.rules) if count is None else count)]
            finally:
                close = getattr(agent, "close", None)
                if callable(close):
                    close()

        suite = next(item for item in predefined_directory_suites() if item.source_path == leaf)
        checker_module = importlib.import_module("audit.checkers." + leaf.replace("/", ".") + ".checker")
        rows = list(rule.rules[: len(rule.rules) if count is None else count])
        ext = get_file_extension_from_url(audit.file_url).lower() or ".bin"
        parsed = urlparse(str(audit.file_url or ""))

        with tempfile.TemporaryDirectory(prefix="ppap-run-checks-") as scratch:
            if parsed.scheme in {"http", "https"}:
                try:
                    raw_bytes, _ = download_file_sync(str(audit.file_url), max_file_size=100 * 1024 * 1024)
                except Exception as exc:
                    return [
                        AuditResultItem(
                            clause_id=str(row.get("id") or ""),
                            classification=str(row.get("category") or rule.type or "规则审核"),
                            item=str(row.get("id") or ""),
                            priority=str(row.get("priority") or "P0"),
                            status="ERR",
                            suggestions=str(exc),
                            checks_performed=None,
                        )
                        for row in rows
                    ]
                local_path = Path(scratch) / f"remote{ext}"
                local_path.write_bytes(raw_bytes)
                local_audit = audit.model_copy(update={"file_url": str(local_path)})
            else:
                raw_local = parsed.path if parsed.scheme == "file" else str(audit.file_url)
                local_path = Path(unquote(raw_local))
                local_audit = audit

            doc = Original(local_audit.audit_id, local_path)
            batch = group_context or GroupContextInput()
            batch = batch.model_copy(
                update={
                    "by_audit_id": {**batch.by_audit_id, local_audit.audit_id: local_audit},
                    "rules_by_id": {**batch.rules_by_id, local_audit.audit_id: rule},
                }
            )
            results = []
            for index, row in enumerate(rows, 1):
                raw_id = str(row.get("id") or index)
                source_id = raw_id if raw_id in suite.entrypoints else f"{suite.source_entry}:{raw_id}"
                if source_id not in suite.entrypoints and index <= len(suite.entrypoints):
                    source_id = list(suite.entrypoints)[index - 1]
                fn_name = suite.entrypoints[source_id].split(":", 1)[1]
                clause_fn = rebind_clause(getattr(checker_module, fn_name), raw_id)
                results.append(
                    clause_fn(
                        doc,
                        batch,
                        category=str(row.get("category") or rule.type or "规则审核"),
                        priority=str(row.get("priority") or "P0"),
                    )
                )
            return results

    return run
