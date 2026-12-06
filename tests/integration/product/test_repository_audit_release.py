"""New admission reads exact repository bytes, even with conflicting old heads."""

import json
from dataclasses import replace
from uuid import uuid4

import pytest
from audit.checker_core import checker_digest, rule_digest
from audit.presets import preset_rule_body
from product.seed_standard_suites import install_official_sources, publish_repository_defaults, readback_repository_release, seed_standard_suites
from product.settings import Settings
from product.store.suite_releases import SuiteReleaseStore, current_selection
from product.store.suites import SuiteStore, freeze_selected_targets, repository_leaves
from psycopg.types.json import Jsonb


def test_new_audit_uses_repository_rule_program_and_dependencies_not_old_heads(auth_store_factory):
    store = auth_store_factory(Settings(feishu_app_id="repository-release-tests", usage_charge_enabled=False))
    principal = store.upsert_feishu_identity("release-tenant", "owner")
    suites = SuiteStore(store.settings, store.objects, role="migrator")
    releases = SuiteReleaseStore(store.settings, store.objects, role="migrator")
    leaf = repository_leaves()["UAES:U08"]
    dependency = repository_leaves()[leaf.related_suite_keys[0]]
    old_rules = json.loads(leaf.files["rules.json"])
    old_rules["rules"][0]["rule_to_check"] += "（旧版）"
    old_leaf = replace(leaf, files={**leaf.files, "rules.json": json.dumps(old_rules).encode(), "checker.py": leaf.files["checker.py"] + b"\n# before release\n"})
    old_dependency = replace(dependency, files={**dependency.files, "checker.py": dependency.files["checker.py"] + b"\n# before release\n"})
    before = [old_leaf if key == leaf.suite_key else old_dependency if key == dependency.suite_key else source for key, source in repository_leaves().items()]
    previous = {row["suite_key"]: row for row in install_official_sources(suites, before)}
    publish_repository_defaults(releases, list(previous.values()))
    tenant = SuiteReleaseStore(store.settings, store.objects, role="api")
    tenant.publish(principal, leaf.suite_key, previous[leaf.suite_key]["revision_id"], 0, str(uuid4()), force_unverified=True)
    api = SuiteStore(store.settings, store.objects, role="api")
    prepared = [{"role": "target", "file_version_id": str(uuid4()), "rule_body": preset_rule_body("UAES", "U08")}]

    with api._conn() as conn, pytest.raises(ValueError, match="repository_checker_not_installed"):
        freeze_selected_targets(api, conn, prepared)

    installed = {row["suite_key"]: row for row in seed_standard_suites(suites)}
    receipt = {row["suite_key"]: row for row in readback_repository_release(api)}
    with api._conn() as conn:
        old_selection = current_selection(conn, principal.tenant_id, leaf.suite_key)
        assert old_selection["revision_id"] == previous[leaf.suite_key]["revision_id"]
        (target,) = freeze_selected_targets(api, conn, prepared)
        old = api.resolve_suite(old_selection["revision_id"], principal.tenant_id, conn=conn)

    assert old.files == old_leaf.files
    assert target.rules["rules"][0]["rule_to_check"] != old_rules["rules"][0]["rule_to_check"]
    assert target.suite_revision_id == installed[leaf.suite_key]["revision_id"]
    assert target.suite_digest == leaf.revision_digest
    assert target.related_suite_digests[dependency.suite_key] == dependency.revision_digest
    assert target.binding.checker_digest == checker_digest(leaf.program_files) == receipt[leaf.suite_key]["checker_digest"]
    assert dict(target.binding.entrypoints) == leaf.entrypoints == receipt[leaf.suite_key]["binding"]
    assert rule_digest(target.rules, target.appendix) == receipt[leaf.suite_key]["rule_digest"]
    assert set(receipt) == set(repository_leaves())


def test_matching_ignores_newer_non_release_rows_and_never_uses_an_old_rule_body(auth_store_factory):
    store = auth_store_factory(Settings(feishu_app_id="repository-release-tests", usage_charge_enabled=False))
    tenant = store.upsert_feishu_identity("preset-tenant", "owner").tenant_id
    body = preset_rule_body("UAES", "U08")
    with store._conn() as conn, conn.transaction():
        current = next(rule for rule in store._repository_audit_rules(conn, tenant, "UAES") if rule["type"] == body["type"])
        wrong = {**body, "rules": []}
        wrong_id = str(uuid4())
        conn.execute(
            """INSERT INTO product.rule_versions (id,tenant_id,title,body,case_context,created_at)
               VALUES (%s,%s,'另一发布的同名规则',%s,%s,now()+interval '1 second')""",
            (wrong_id, tenant, Jsonb(wrong), Jsonb({"origin": "product_preset"})),
        )
        choices = store._repository_audit_rules(conn, tenant, "UAES")
        assert next(row for row in choices if row["type"] == body["type"])["id"] == current["id"]
        assert wrong_id not in {row["id"] for row in choices}


def test_task_acceptance_and_reaudit_freeze_new_release_without_rewriting_history(auth_store_factory, audit_round, core_system, monkeypatch):
    from io import BytesIO

    from openpyxl import Workbook
    from product import build_product_store

    settings = Settings(feishu_app_id="release-reaudit-test", usage_charge_enabled=False, git_sha="a" * 40)
    store = auth_store_factory(settings)
    core_system.install(store)
    principal = store.upsert_feishu_identity("release-reaudit", "owner")
    suites = SuiteStore(settings, store.objects, role="migrator")
    leaf = repository_leaves()["理想:L08"]
    old_leaf = replace(leaf, files={**leaf.files, "checker.py": leaf.files["checker.py"] + b"\n# before current rollout\n"})
    old = install_official_sources(suites, [old_leaf])[0]
    api = build_product_store(settings, objects=store.objects, role="api")
    book = Workbook()
    book.active.append(["控制计划", "零件号", "P-TEST"])
    output = BytesIO()
    book.save(output)
    book.close()
    raw = output.getvalue()
    staged = store.create_staging(principal, "控制计划.xlsx", "application/octet-stream", len(raw))
    source = store.finalize_version(store.put_blob(staged, raw))
    rule_id = next(rule["id"] for rule in api.audit_rule_choices(principal.tenant_id) if rule["customers"] == ["理想"] and rule["type"] == leaf.document_type)
    release = dict(repository_leaves())
    with monkeypatch.context() as previous_build:
        previous_build.setattr("product.store.suites.repository_leaves", lambda: {**release, leaf.suite_key: old_leaf})
        original = audit_round(api, principal, {source.id: rule_id})
    frozen_before = suites.read_snapshot(original["id"], principal.tenant_id)
    assert frozen_before.targets[0].suite_revision_id == old["revision_id"]

    # Finish the old round before preparing a new one; its immutable receipt survives.
    from worker import process_claimed

    worker = build_product_store(settings, objects=store.objects, role="worker")
    process_claimed(worker, worker.claim_job("repository-reaudit"), "repository-reaudit")
    old_after = store.get_round(original["id"])
    assert old_after["execution"] in {"completed", "failed"}

    installed = install_official_sources(suites, [leaf])[0]
    prepared = api.reaudit_inputs(principal, original["id"])
    assert "preferred_rule_version_id" not in prepared["files"][0]
    second = audit_round(api, principal, {source.id: rule_id}, predecessor_id=original["id"])
    frozen_after = suites.read_snapshot(second["id"], principal.tenant_id)
    assert frozen_after.targets[0].suite_revision_id == installed["revision_id"]
    assert suites.read_snapshot(original["id"], principal.tenant_id).to_dict() == frozen_before.to_dict()
