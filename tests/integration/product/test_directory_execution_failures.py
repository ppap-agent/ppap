"""U08 admission and execution use the selected frozen bytes.

Real API, PostgreSQL, Silo, Worker, Controller and guest process. The existing
core_system fixture substitutes only RPC transport; no model grant is issued.
"""

import ast
import io
import json
from dataclasses import replace

import pytest
from api import create_app
from audit.checker_core import checker_digest
from audit.standard_suites import predefined_directory_suites
from fastapi.testclient import TestClient
from openpyxl import Workbook
from product import build_product_store
from product.identity import SESSION_COOKIE
from product.seed_standard_suites import install_official_sources
from product.settings import Settings
from product.store.suites import SuiteStore
from worker import process_claimed


@pytest.mark.parametrize("fault", ["native", "uninstalled", "no-reader", "corrupt-source"])
def test_u08_api_worker_keeps_selected_source_under_failures(auth_store_factory, core_system, v4_objects, monkeypatch, audit_round, fault):
    settings = Settings(usage_charge_enabled=False, feishu_notifications_enabled=False, feishu_app_id="u08-source-boundary", git_sha="a" * 40, platform_operators="u08-source-boundary:operator")
    admin = auth_store_factory(settings, objects=v4_objects)
    principal = admin.upsert_feishu_identity("u08-source-boundary", "operator")
    suites = SuiteStore(settings, v4_objects, role="migrator")
    available = {suite.suite_key: suite for suite in predefined_directory_suites()}
    selected_source = available["UAES:U08"]
    assert selected_source.source_path == "uaes/U08"
    order = []

    def include(key):
        if key in order:
            return
        for related in available[key].related_suite_keys:
            include(related)
        order.append(key)

    include("UAES:U08")
    if fault == "no-reader":
        # The release still binds the clause, but has no reader for this carrier.
        program = ast.parse(selected_source.files["checker.py"])
        (annotation,) = (
            decorator
            for function in program.body
            if isinstance(function, ast.FunctionDef)
            for decorator in function.decorator_list
            if isinstance(decorator, ast.Call) and any(isinstance(arg, ast.Constant) and arg.value == "CP:6" for arg in decorator.args)
        )
        formats = next(keyword for keyword in annotation.keywords if keyword.arg == "formats")
        formats.value = ast.parse("frozenset()", mode="eval").body
        selected_source = replace(selected_source, files={**selected_source.files, "checker.py": (ast.unparse(program) + "\n").encode()})
        available["UAES:U08"] = selected_source
        monkeypatch.setattr("product.store.suites.repository_leaves", lambda: available)
    install_keys = [key for key in order if not (key == "UAES:U08" and fault == "uninstalled")]
    installed = install_official_sources(suites, [available[key] for key in install_keys])
    revisions = {row["suite_key"]: row["revision_id"] for row in installed}
    core_system.install(admin, guest_process=True)
    worker = build_product_store(settings, objects=v4_objects, role="worker")
    captured = []
    original_run = core_system.run

    def observe(job, inputs, work, deadline, cancelled, **live):
        manifest = json.loads((inputs / "manifest.json").read_text())
        if job.operation == "execute-audit":
            assert manifest["spec"]["allow_model_calls"] is False
            programs = {digest: {name: (inputs / path).read_bytes() for name, path in paths.items()} for digest, paths in manifest["program_paths"].items()}
            captured.append((manifest["snapshot"], programs))
        return original_run(job, inputs, work, deadline, cancelled, **live)

    monkeypatch.setattr(core_system, "run", observe)
    with TestClient(create_app(settings, auth_store=build_product_store(settings, objects=v4_objects, role="api"))) as client:
        client.cookies.set(SESSION_COOKIE, admin.create_session(principal))
        rule_id = next(rule["id"] for rule in admin.audit_rule_choices(principal.tenant_id) if rule["customers"] == ["UAES"] and rule["type"] == selected_source.document_type)
        book = Workbook()
        book.active.title = "控制计划"
        book.active.append(["控制计划"])
        # Headers as UAES control plans write them (776/A40): the plan table needs its evaluation column.
        book.active.append(["工序名称/操作描述", "设备/工装", "特殊特性", "评价/测量技术"])
        book.active.append(["装配", "压机", "CC", "目视"])
        stream = io.BytesIO()
        book.save(stream)
        book.close()
        raw = stream.getvalue()
        staged = admin.create_staging(principal, "控制计划.xlsx", "application/octet-stream", len(raw))
        uploaded = admin.finalize_version(admin.put_blob(staged, raw))
        api = build_product_store(settings, objects=v4_objects, role="api")
        if fault == "uninstalled":
            # This image has no matching installed artifact: the task offers nothing to confirm.
            task = audit_round(api, principal, {uploaded.id: rule_id}, customer="UAES", confirm=False)
            assert task["confirmation_basis_digest"] is None
            assert "checker_suite_unavailable" in task["files"][0]["match"]["gaps"]
            assert not captured and worker.claim_job("u08-boundary") is None
            return
        selected = revisions["UAES:U08"]
        resolved = suites.resolve_suite(selected, principal.tenant_id)
        assert dict(resolved.files) == selected_source.files
        program = {name: body for name, body in resolved.files.items() if name in {"checker.py", "resources.py"}}
        round_id = audit_round(api, principal, {uploaded.id: rule_id}, customer="UAES")["id"]
        frozen = suites.read_snapshot(round_id, principal.tenant_id)
        target = frozen.targets[0]
        assert target.suite_revision_id == selected
        assert target.suite_digest == resolved.revision.resolved_digest
        assert target.binding.checker_digest == checker_digest(program)
        job = worker.claim_job("u08-boundary")
        assert job.kind == "audit"
        damaged_key = None
        if fault == "corrupt-source":
            with admin._conn() as conn:
                damaged_key = conn.execute("SELECT object_key FROM product.suite_objects WHERE owner_scope='official' AND digest=%s", (resolved.object_digests["checker.py"],)).fetchone()[0]
            original = v4_objects.get(damaged_key)
            v4_objects.delete(damaged_key)
            v4_objects.put_exclusive(damaged_key, b"damaged selected source", "application/octet-stream")
        try:
            process_claimed(worker, job, "u08-boundary")
        finally:
            if damaged_key:
                v4_objects.delete(damaged_key)
                v4_objects.put_exclusive(damaged_key, original, "application/octet-stream")
        loaded = client.get(f"/rounds/{round_id}")
        assert loaded.status_code == 200, loaded.text
        round = loaded.json()
        assert suites.read_snapshot(round_id, principal.tenant_id).to_dict() == frozen.to_dict()
        findings = {row["locator"]["rule_item_id"]: row for row in round["findings"]}
        assert all(row["locator"]["suite_revision_id"] == selected and row["locator"]["checker_digest"] == target.binding.checker_digest for row in round["findings"])
        if fault == "corrupt-source":
            assert round["execution"] == "failed" and not captured
            assert not any(row["status"] == "PASS" for row in round["findings"])
        else:
            assert round["execution"] == "completed", round
            assert len(captured) == 1
            snapshot, programs = captured[0]
            assert snapshot == frozen.to_dict() and programs == {checker_digest(program): program}
            if fault == "native":
                assert findings["CP:1"]["status"] == findings["CP:4"]["status"] == "PASS", {cid: (findings[cid]["status"], findings[cid].get("suggestions")) for cid in ("CP:1", "CP:4")}
            else:
                assert findings["CP:6"]["status"] == "UNABLE"
