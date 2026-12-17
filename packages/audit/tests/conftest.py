"""Pytest-native fixtures for audit-owned directory checker tests."""

from __future__ import annotations

import itertools
import json
from dataclasses import replace
from typing import Any

import fitz
import pytest
from documents.contracts import ConversionArtifact
from documents.table.address import ref


@pytest.fixture
def frozen_uaes_proofs(monkeypatch):
    """Every proof a clause here returns passes the host's checks against the frozen rule text, whatever the test asserts."""
    from pathlib import Path

    from audit.checker_core import ProofChecker, proof_text_reader
    from audit.clauses import Clause
    from audit.contracts import GroupContextInput
    from audit.presets import preset_clause_text
    from documents.original import Original

    produce = Clause.__call__

    def verified(self, source, batch=None, **kwargs):
        group = batch or GroupContextInput()
        item = produce(self, source, group, **kwargs)
        if item.proof is None:
            assert item.status == "ERR"
            return item
        doc = Original(source.name, source) if isinstance(source, Path) else source
        paths = {key: Path(value.file_url) for key, value in group.by_audit_id.items()}
        paths[doc.file_version_id] = doc.path
        if group.rules_by_id:
            text = next(row["rule_to_check"] for row in group.rules_by_id[doc.file_version_id].rules if row["id"] == self.identifier)
        else:
            text = preset_clause_text("UAES", self.identifier)
        checked = ProofChecker.verify_clause_proof(
            item.proof,
            target_version=doc.file_version_id,
            allowed_versions=set(paths) | set(group.unavailable_files),
            rule_text=text,
            text_reader=proof_text_reader(paths, group=group),
            field_criteria=self.criteria_at(group.audit_at),
        )
        assert checked.ok, (self.identifier, checked.errors)
        assert item.status == item.proof.status
        return item

    monkeypatch.setattr(Clause, "__call__", verified)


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


@pytest.fixture
def psw_rules(leaf):
    from audit.contracts import RuleInput
    from audit.customer_leaves import leaf_rules

    customer, entry = leaf.split("/")
    published = leaf_rules({"li": "理想", "nio": "蔚来"}[customer], entry)
    return RuleInput(rule_id="confirmed-psw-rules", type=published["type"], rules=published["rules"])


@pytest.fixture
def run_checks():
    """Run a leaf's declared @clause functions over the given rules."""
    import importlib
    import tempfile
    from pathlib import Path
    from urllib.parse import unquote, urlparse

    from audit.contracts import AuditResultItem, GroupContextInput
    from audit.standard_suites import predefined_directory_suites
    from documents.files import download_file_sync, get_file_extension_from_url
    from documents.original import Original

    def run(audit, rule, group_context=None, *, leaf, count=None):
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
                clause_fn = replace(getattr(checker_module, fn_name), identifier=raw_id)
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


@pytest.fixture
def native_table_pdf():
    """Write a ruled original PDF and return the converted cells' page bounds."""

    def write(path, rows, *, continuation=None):
        with fitz.open() as pdf:
            rows = list(rows)
            bottom = 50 + 30 * len(rows)
            right = 50 + 90 * max(len(row) for row in rows)
            page = pdf.new_page(width=max(right + 50, 595), height=max(bottom + 50, 842))
            for x in range(50, right + 1, 90):
                page.draw_line((x, 50), (x, bottom))
            for y in range(50, bottom + 1, 30):
                page.draw_line((50, y), (right, y))
            regions = {}
            for r, row in enumerate(rows):
                for c, value in enumerate(row):
                    x, y = 50 + 90 * c, 50 + 30 * r
                    if value is not None and str(value):
                        text = str(value)
                        page.insert_text((x + 5, y + 15), text, fontname="helv" if text.isascii() else "china-s", fontsize=min(10, 75 / len(text)))
                    regions[ref(r + 1, c + 1)] = (1, (x, y, x + 90, y + 30))
            if continuation:
                pdf.new_page().insert_text((25, 50), continuation)
            pdf.save(path)
        return regions

    return write


@pytest.fixture
def psw_facts():
    """Give each synthetic warrant field a distinct original location."""
    from audit.models import EvidenceSource, ExcelCell
    from audit.tools.audit_ir import Read, Unread

    def located(**values):
        facts = {}
        for row, (field, value) in enumerate(values.items(), 1):
            source = EvidenceSource(file_version_id="warrant", kind="visual", locator=ExcelCell(sheet="PSW", cell=f"B{row}"))
            facts[field] = Unread(f"未能读清{field}", source) if value is None else Read(value, source)
        return facts

    return located


@pytest.fixture
def converted(monkeypatch, tmp_path):
    """Make the PDF conversion hand back a workbook, as a recognised table would."""
    holder: dict[str, Any] = {}
    counter = itertools.count()

    def convert(file_ref, *, enable_cache=True, doc_type=None):
        target = holder.get("error")
        if target is not None:
            return ConversionArtifact(success=False, diagnostics={"error_code": target})
        out = tmp_path / f"converted-{next(counter)}.xlsx"
        holder["workbook"]().save(out)
        return ConversionArtifact(success=True, xlsx_path=str(out), strategy_used="mock_pdf", cell_regions=holder.get("cell_regions", {}), temp_files=[str(out)])

    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", convert)
    return holder
