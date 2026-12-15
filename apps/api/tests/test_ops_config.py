"""Live configuration in the back office (/ops/config, #390): import, reading, changing, reverting, the switch gate,
the operator list and hot reload, the accepted work the switch waits for (/ops/running, #420), and enterprises' own
models (/ops/tenant-models, #421). Secrets never come back in a response or a log line."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from api import create_app
from api import ops as ops_routes
from api.web_contract import OpsChanges, OpsConfig, OpsModelCheck, OpsRunning, OpsTenantModels
from fastapi.testclient import TestClient
from product import model_check
from product import runtime_config as rc
from product.db import connect
from product.feishu import UserTokens
from product.fixtures import APP_ID
from product.identity import SESSION_COOKIE
from product.settings import Settings
from psycopg.types.json import Jsonb
from pydantic import TypeAdapter

TEXT_KEY = "sk-text-" + "x" * 24  # pragma: allowlist secret
VISION_KEY = "sk-vision-" + "y" * 24  # pragma: allowlist secret
PLUGIN_SECRET = "plugin-secret-" + "z" * 16  # pragma: allowlist secret
DEPLOYED = {
    "PPAP_MODEL_TEXT_BASE_URL": "https://models.example.com/v1",
    "PPAP_MODEL_TEXT_MODEL": "text-model",
    "PPAP_MODEL_TEXT_API_KEY": TEXT_KEY,
    "PPAP_MODEL_VISION_BASE_URL": "https://models.example.com/v1",
    "PPAP_MODEL_VISION_MODEL": "vision-model",
    "PPAP_MODEL_VISION_API_KEY": VISION_KEY,
    "PPAP_TENANT_MODEL_ALLOWED_BASE_URLS": "https://models.example.com/v1,https://other.example.com/v1",
    "FEISHU_AI_ITEM_ID": "ai-item-1",
    "FEISHU_FREE_TRIAL_QUOTA_POINTS": "10000",
    "FEISHU_TRIAL_QUOTA_OVERRIDES": '{"isolated-dev-a": 20000}',
    "PPAP_MEEGO_PLUGIN_SECRET": PLUGIN_SECRET,
    # Release and bootstrap names: never imported.
    "PPAP_MCP_ENABLED": "false",
    "PPAP_DEEP_REVIEW_SECONDS": "700",
}
TENANT_KEY = "sk-tenant-" + "t" * 24  # pragma: allowlist secret
OTHER_PLUGIN_SECRET = "other-plugin-secret-" + "o" * 16  # pragma: allowlist secret
EVENT_TOKEN = "event-token-" + "e" * 20  # pragma: allowlist secret
# Bootstrap values from the deployment's Secret.
APP_SECRET = "feishu-app-secret-" + "f" * 16  # pragma: allowlist secret
ENCRYPTION_KEY = base64.urlsafe_b64encode(hashlib.sha256(b"ops-tests").digest()).decode("ascii")
# The rest of the deployment Secret's bootstrap values, but the database passwords the tests connect with; no word
# in them that a page shows anyway.
BOOTSTRAP_SECRETS = {
    "PPAP_S3_ACCESS_KEY": "s3a-" + "a" * 24,  # pragma: allowlist secret
    "PPAP_S3_SECRET_KEY": "s3s-" + "b" * 24,  # pragma: allowlist secret
    "FEISHU_VERIFICATION_TOKEN": "fvt-" + "v" * 24,  # pragma: allowlist secret
    "PPAP_FEISHU_USAGE_SEARCH_SIGNING_KEY": "usk-" + "u" * 24,  # pragma: allowlist secret
    "PPAP_ONLYOFFICE_SECRET": "oos-" + "w" * 24,  # pragma: allowlist secret
}
PLAINTEXT = (TEXT_KEY, VISION_KEY, PLUGIN_SECRET, TENANT_KEY, OTHER_PLUGIN_SECRET, EVENT_TOKEN, APP_SECRET, ENCRYPTION_KEY, *BOOTSTRAP_SECRETS.values())
REAL_CHECK = model_check.check


def _no_model_call(accesses):
    raise AssertionError("saving called a model: checking is its own action")


@pytest.fixture
def ops(auth_store_factory, caplog):
    env = {key: value for key, value in os.environ.items() if not key.startswith(("PPAP_", "FEISHU_"))}
    env.update(
        DEPLOYED,
        FEISHU_APP_ID=APP_ID,
        FEISHU_APP_SECRET=APP_SECRET,
        PPAP_PLATFORM_OPERATORS="isolated-dev-a:ou_alice",
        PPAP_MODEL_CREDENTIAL_ENCRYPTION_KEY=ENCRYPTION_KEY,
        **BOOTSTRAP_SECRETS,
    )
    with patch.dict(os.environ, env, clear=True):
        settings = Settings()
        store = auth_store_factory(settings)
        store.seed_isolated_dev()
        # The private test database as the environment names it, so a reload keeps it.
        os.environ.update(
            PPAP_PG_HOST=settings.pg_host,
            PPAP_PG_PORT=str(settings.pg_port),
            PPAP_PG_DATABASE=settings.pg_database,
            PPAP_PG_MIGRATOR_USER=settings.pg_migrator_user,
            PPAP_PG_MIGRATOR_PASSWORD=settings.pg_migrator_password,
        )
        caplog.set_level(logging.DEBUG)
        runtime = rc.Runtime(service="api", role="api", environ=dict(os.environ), connect=lambda role: connect(settings, role))
        runtime.prime()
        client = TestClient(create_app(settings, lambda _s: {"state": "ok"}, lambda _s: {"state": "ok"}, store, httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(404)))))

        def sign_in(subject: str, minutes_ago: int = 0) -> None:
            client.cookies.clear()
            now = datetime.now(timezone.utc)
            raw = store.create_session(store.principal_for_fixture(subject), UserTokens("user-access", "user-refresh", now + timedelta(hours=1), now + timedelta(days=7)))
            if minutes_ago:
                with connect(settings, "migrator") as conn:
                    conn.execute("UPDATE product.sessions SET created_at = now() - make_interval(mins => %s)", (minutes_ago,))
            client.cookies.set(SESSION_COOKIE, raw)

        def put(values=None, secrets=None, confirm=(), base=None) -> httpx.Response:
            if base is None:
                base = client.get("/ops/config").json()["revision"]["id"]
            return client.put("/ops/config", json={"base_revision": base, "values": values or {}, "secrets": secrets or {}, "confirm_secrets": list(confirm)})

        with patch("product.model_check.check", _no_model_call):
            yield client, sign_in, put, store, settings, runtime


def _derived(value: str) -> set[str]:
    """What is derived from a secret's value: its digests and Base64 forms. The fingerprint (12 hex characters of the
    SHA-256) is meant to show; any 16 characters in a row of these forms is not."""
    raw = value.encode()
    forms = [hashlib.sha256(raw).hexdigest(), hashlib.sha1(raw).hexdigest(), hashlib.md5(raw).hexdigest()]  # noqa: S324
    forms += [base64.b64encode(raw).decode(), base64.urlsafe_b64encode(raw).decode()]
    return {form[i : i + 16] for form in forms for i in range(len(form) - 15)}


def _no_plaintext(*texts: str, ciphertexts: tuple[str, ...] = ()) -> None:
    """No secret value, no fragment of it (8 characters in a row that are no part of a value meant to show), and nothing
    derived from it (`_derived`, and any 16 characters of its stored ciphertexts) in the texts."""
    # Values meant to show: the deployment's other values and the enterprise model names these tests save.
    shown = " ".join([value for value in DEPLOYED.values() if value not in PLAINTEXT] + ["tenant-text", "tenant-vision"])
    fragments = {secret[i : i + 8] for secret in PLAINTEXT for i in range(len(secret) - 7)}
    fragments = {fragment for fragment in fragments if fragment not in shown}
    derived = set().union(*(_derived(secret) for secret in PLAINTEXT))
    derived |= {sealed[i : i + 16] for sealed in ciphertexts for i in range(len(sealed) - 15)}
    for text in texts:
        assert not [fragment for fragment in fragments if fragment in text]
        assert not [form for form in derived if form in text]


def _ciphertexts(settings) -> tuple[str, ...]:
    """Every sealed secret the store keeps: configuration revisions and enterprises' own model keys."""
    with connect(settings, "migrator") as conn:
        sealed = [
            value["ciphertext"]
            for row in conn.execute("SELECT config_secrets, api_secrets FROM product.config_revisions").fetchall()
            for column in row
            for value in column.values()
            if value.get("ciphertext")
        ]
        sealed += [row[0] for row in conn.execute("SELECT key_ciphertext FROM product.tenant_model_credentials").fetchall()]
    return tuple(sealed)


def _recorded(settings) -> str:
    """What the people's action records kept of the back office's writes."""
    with connect(settings, "migrator") as conn:
        return json.dumps([row[0] for row in conn.execute("SELECT params FROM product.actions WHERE route LIKE '/ops/%'").fetchall()])


def test_no_back_office_read_shows_a_secret(ops, caplog):
    """Every read of the back office, with every kind of secret set (model keys, the default and another plugin's
    secrets and event token, an enterprise's own key, the deployment's bootstrap secrets), shows none of them, no
    fragment and nothing derived from them (`_no_plaintext`)."""
    client, sign_in, _, _, settings, _ = ops
    sign_in("alice")
    body = {"base_revision": client.get("/ops/config").json()["revision"]["id"], "plugin_id": "MII_OTHER", "secret": OTHER_PLUGIN_SECRET, "event_token": EVENT_TOKEN}
    assert client.post("/ops/config/plugins", json={**body, "confirm_secrets": ["PPAP_MEEGO_PLUGINS", "PPAP_MEEGO_EVENT_TOKENS"]}).status_code == 200
    assert _put_model(client, "isolated-dev-b", api_key=TENANT_KEY, confirm_key=True).status_code == 200
    reads = ["/ops/config", "/ops/operators", "/ops/operators/candidates?q=a", "/ops/running", "/ops/tenant-models", "/ops/meego-spaces", "/ops/changes", "/ops/usage"]
    for tenant in ("isolated-dev-a", "isolated-dev-b"):
        reads += [f"/ops/tenants/{tenant}", f"/ops/tenants/{tenant}/entries", f"/ops/tenants/{tenant}/meego-candidates", f"/ops/usage/{tenant}"]
    answers = [client.get(path) for path in reads]
    assert [answer.status_code for answer in answers] == [200] * len(reads)
    _no_plaintext(*(answer.text for answer in answers), caplog.text, _recorded(settings), ciphertexts=_ciphertexts(settings))


def test_every_config_route_is_for_an_operators_own_web_sign_in(ops):
    client, sign_in, _, _, _, _ = ops
    reads = (
        "/ops/config",
        "/ops/operators",
        "/ops/operators/candidates?q=a",
        "/ops/running",
        "/ops/tenant-models",
        "/ops/tenants/isolated-dev-b",
        "/ops/tenants/isolated-dev-b/entries",
        "/ops/tenants/isolated-dev-b/meego-candidates",
        "/ops/meego-spaces",
        "/ops/changes",
    )
    writes = (
        ("PUT", "/ops/config", {"base_revision": 1}),
        ("POST", "/ops/config/revert", {"base_revision": 1, "target_revision": 1}),
        ("POST", "/ops/config/plugins", {"base_revision": 1, "plugin_id": "MII_X", "secret": "s"}),
        ("PUT", "/ops/tenant-models/isolated-dev-b", {"base_url": "https://models.example.com/v1", "text_model": "m"}),
        ("DELETE", "/ops/tenant-models/isolated-dev-b", {"base_revision": "r"}),
        ("POST", "/ops/config/model-check", {}),
        ("POST", "/ops/tenant-models/isolated-dev-b/check", {}),
        ("POST", "/ops/meego-spaces", {"tenant_key": "isolated-dev-b", "plugin_id": "MII_X", "project_key": "A"}),
        ("POST", "/ops/meego-spaces/disable", {"plugin_id": "MII_X", "project_key": "A"}),
    )
    for path in reads:
        assert client.get(path).json() == {"error": "unauthenticated"}
    for subject in ("bob", "carol"):
        sign_in(subject)
        for path in reads:
            assert (client.get(path).status_code, client.get(path).json()) == (403, {"error": "platform_operator_required"})
        for method, path, body in writes:
            assert client.request(method, path, json=body).json() == {"error": "platform_operator_required"}
    sign_in("alice")
    for path in reads:
        assert client.get(path, headers={"Authorization": "Bearer plugin"}).json() == {"error": "web_session_required"}
        assert client.get(path).status_code == 200
    for method, path, body in writes:
        assert client.request(method, path, json=body, headers={"Authorization": "Bearer plugin"}).json() == {"error": "web_session_required"}

    from api.signing import is_signing

    marked = {route.path for route in client.app.routes if getattr(route, "path", "").startswith("/ops") and is_signing(route)}  # type: ignore[attr-defined]
    assert marked == {"/ops/config", "/ops/config/revert", "/ops/config/plugins", "/ops/tenant-models/{tenant_key}", "/ops/meego-spaces", "/ops/meego-spaces/disable"}


def test_the_first_revision_is_the_deployment_by_container_names_and_shows_no_secret(ops, caplog):
    client, sign_in, _, _, settings, runtime = ops
    sign_in("alice")
    body = TypeAdapter(OpsConfig).validate_python(client.get("/ops/config").json())
    assert body["revision"] and body["revision"]["id"] == 1 and body["revision"]["imported"] and body["revision"]["author"] == "导入"
    items = {item["name"]: item for item in body["items"]}
    assert set(items) == {item.name for item in rc.ITEMS}
    assert items["PPAP_MODEL_TEXT_MODEL"]["value"] == "text-model" and items["FEISHU_TRIAL_QUOTA_OVERRIDES"]["value"] == '{"isolated-dev-a": 20000}'
    assert items["PPAP_MODEL_TEXT_API_KEY"] == {**items["PPAP_MODEL_TEXT_API_KEY"], "set": True, "value": None, "fingerprint": rc.fingerprint(TEXT_KEY)}
    assert items["PPAP_MEEGO_PLUGIN_ID"]["set"] is False and items["PPAP_MEEGO_PLUGIN_ID"]["fingerprint"] is None
    assert items["PPAP_FEISHU_NOTIFICATIONS_ENABLED"]["set"] is False and items["PPAP_FEISHU_NOTIFICATIONS_ENABLED"]["default"] == "false"
    # What an unset item means is said with it; a secret has none.
    assert items["PPAP_MODEL_CODING_REASONING_EFFORT"]["default"] == "medium" and items["PPAP_MODEL_TEXT_API_KEY"]["default"] is None
    # Release names stay in the deployment; bootstrap names are listed with their place, never a value.
    assert "PPAP_MCP_ENABLED" not in items and "PPAP_DEEP_REVIEW_SECONDS" not in items
    assert {row["name"] for row in body["bootstrap"]} == {name for name, _ in rc.BOOTSTRAP} and all(set(row) == {"name", "location"} for row in body["bootstrap"])
    assert body["intake"] == {"paused": False, "unfinished": 0}
    _no_plaintext(client.get("/ops/config").text, client.get("/ops/changes").text, caplog.text, ciphertexts=_ciphertexts(settings))
    assert runtime.loaded == 1


def test_a_change_needs_a_recent_sign_in_the_current_revision_and_a_confirmed_secret(ops, caplog):
    client, sign_in, put, _, settings, _ = ops
    sign_in("alice", minutes_ago=31)
    refused = put({"FEISHU_FREE_TRIAL_QUOTA_POINTS": "12000"})
    assert (refused.status_code, refused.json()) == (401, {"error": "reauthentication_required"})
    assert client.get("/ops/config").json()["revision"]["id"] == 1
    sign_in("alice")
    assert put({"FEISHU_FREE_TRIAL_QUOTA_POINTS": "12000"}).json()["revision"]["id"] == 2
    stale = put({"FEISHU_FREE_TRIAL_QUOTA_POINTS": "13000"}, base=1)
    assert (stale.status_code, stale.json()) == (409, {"error": "config_revision_conflict", "revision": 2})
    assert put({"FEISHU_FREE_TRIAL_QUOTA_POINTS": "12000"}).json() == {"error": "config_unchanged"}
    assert put({"FEISHU_FREE_TRIAL_QUOTA_POINTS": "many"}).json() == {"error": "config_invalid", "names": ["FEISHU_FREE_TRIAL_QUOTA_POINTS"]}
    assert put({"PPAP_MODEL_TEXT_API_KEY": "x"}).json() == {"error": "config_name_unknown", "names": ["PPAP_MODEL_TEXT_API_KEY"]}
    new_key = "sk-new-" + "q" * 24  # pragma: allowlist secret
    unconfirmed = put(secrets={"PPAP_MODEL_TEXT_API_KEY": new_key})
    assert unconfirmed.json() == {"error": "secret_confirmation_required", "names": ["PPAP_MODEL_TEXT_API_KEY"]}
    saved = put(secrets={"PPAP_MODEL_TEXT_API_KEY": new_key}, confirm=["PPAP_MODEL_TEXT_API_KEY"]).json()["revision"]
    assert saved["author"] == "alice" and saved["changes"] == [{"name": "PPAP_MODEL_TEXT_API_KEY", "secret": True, "before": rc.fingerprint(TEXT_KEY), "after": rc.fingerprint(new_key)}]
    items = {item["name"]: item for item in client.get("/ops/config").json()["items"]}
    # Only what changed changed: the other secrets and values are kept as they were.
    assert items["PPAP_MODEL_VISION_API_KEY"]["fingerprint"] == rc.fingerprint(VISION_KEY) and items["FEISHU_FREE_TRIAL_QUOTA_POINTS"]["value"] == "12000"
    assert new_key not in client.get("/ops/config").text + client.get("/ops/changes").text + caplog.text
    _no_plaintext(caplog.text)
    # The action record says which key was sent, by its fingerprint only.
    recorded = _recorded(settings)
    assert new_key not in recorded and rc.fingerprint(new_key) in recorded


def test_revert_restores_an_earlier_revision_as_a_new_one(ops):
    client, sign_in, put, _, _, _ = ops
    sign_in("alice")
    put({"FEISHU_TRIAL_QUOTA_OVERRIDES": '{"isolated-dev-a": 20001}'})
    reverted = client.post("/ops/config/revert", json={"base_revision": 2, "target_revision": 1}).json()["revision"]
    assert reverted["id"] == 3 and reverted["reverted_to"] == 1
    assert reverted["changes"] == [{"name": "FEISHU_TRIAL_QUOTA_OVERRIDES", "secret": False, "before": '{"isolated-dev-a": 20001}', "after": '{"isolated-dev-a": 20000}'}]
    history = TypeAdapter(OpsChanges).validate_python(client.get("/ops/changes").json())
    assert [row["revision"] for row in history["entries"] if row["kind"] == "config"] == [3, 2, 1]
    receipts = client.get("/receipts").json()["receipts"]
    assert [(r["action"], r["subject"]) for r in receipts] == [("恢复线上配置", "运营后台"), ("修改线上配置", "运营后台")]
    assert client.post("/ops/config/revert", json={"base_revision": 2, "target_revision": 1}).json()["error"] == "config_revision_conflict"


def test_ops_receipts_do_not_renumber_audits_on_the_same_day(ops):
    from product.store import actions

    client, sign_in, put, store, _, _ = ops
    sign_in("alice")
    assert put({"FEISHU_TRIAL_QUOTA_OVERRIDES": '{"isolated-dev-a": 20001}'}).status_code == 200
    (config,) = client.get("/receipts").json()["receipts"]
    # A receipt downloaded before the ops actions were listed must keep its original number.
    user = store.principal_for_fixture("bob")
    action = actions.start(store, user, channel="web", grant_id=None, intent_id=None, method="POST", route="/audit-report-shares", path="/audit-report-shares", params={})
    actions.finish(store, action, 200)
    sign_in("bob")
    (share,) = client.get("/receipts").json()["receipts"]
    assert share["id"] == action and share["number"].endswith("-0001")
    assert config["number"] != share["number"]


def _file(conn, principal, name: str) -> str:
    file_id, version_id = str(uuid.uuid4()), str(uuid.uuid4())
    conn.execute("INSERT INTO product.resources(id, tenant_id, kind) VALUES (%s, %s, 'file')", (file_id, principal.tenant_id))
    conn.execute("INSERT INTO product.files(id, tenant_id, created_by, original_filename) VALUES (%s, %s, %s, %s)", (file_id, principal.tenant_id, principal.user_id, name))
    conn.execute(
        """INSERT INTO product.file_versions(id, file_id, tenant_id, original_filename, content_type, byte_size, sha256, object_key, status)
        VALUES (%s, %s, %s, %s, 'application/octet-stream', 1, %s, %s, 'ready')""",
        (version_id, file_id, principal.tenant_id, name, "0" * 64, version_id),
    )
    return version_id


def _audit(conn, principal, execution: str, files: tuple[str, ...], *, minutes_ago: int, deep: bool = False, job: str | None = None) -> str:
    round_id, rule_id = str(uuid.uuid4()), str(uuid.uuid4())
    conn.execute("INSERT INTO product.resources(id, tenant_id, kind) VALUES (%s, %s, 'audit_round')", (round_id, principal.tenant_id))
    conn.execute(
        """INSERT INTO product.audit_rounds(id, tenant_id, created_by, idempotency_key, request_fingerprint, execution, deep_mode, created_at)
        VALUES (%s, %s, %s, %s, 'ops-running', %s, %s, now() - make_interval(mins => %s))""",
        (round_id, principal.tenant_id, principal.user_id, round_id, execution, deep, minutes_ago),
    )
    conn.execute("INSERT INTO product.rule_versions(id, tenant_id, title, body) VALUES (%s, %s, '规则', '{}')", (rule_id, principal.tenant_id))
    for name in files:
        conn.execute(
            "INSERT INTO product.round_inputs(round_id, file_version_id, role, rule_version_id, rule_title, rule_body) VALUES (%s, %s, 'target', %s, '规则', '{}')",
            (round_id, _file(conn, principal, name), rule_id),
        )
    if job:
        conn.execute(
            "INSERT INTO engine.jobs(id, tenant_id, audit_round_id, kind, payload, status) VALUES (%s, %s, %s, 'audit', %s, %s)",
            (str(uuid.uuid4()), principal.tenant_id, round_id, Jsonb({"model_identity": {}}), job),
        )
    return round_id


def _model_job(conn, principal, status: str, file: str, *, minutes_ago: int) -> str:
    job_id = str(uuid.uuid4())
    payload = {"model_identity": {}, "initiating_user_id": principal.user_id, "source_file_version_id": _file(conn, principal, file)}
    conn.execute(
        "INSERT INTO engine.jobs(id, tenant_id, kind, payload, status, created_at) VALUES (%s, %s, 'file_validation', %s, %s, now() - make_interval(mins => %s))",
        (job_id, principal.tenant_id, Jsonb(payload), status, minutes_ago),
    )
    return job_id


def test_the_work_a_model_switch_waits_for_is_listed_across_enterprises_and_counted_once(ops):
    client, sign_in, _, store, settings, _ = ops
    alice, carol = store.principal_for_fixture("alice"), store.principal_for_fixture("carol")
    with connect(settings, "migrator") as conn:
        running = _audit(conn, carol, "running", ("控制计划.xlsx", "PFMEA.xlsx"), minutes_ago=30, deep=True, job="leased")
        queued = _audit(conn, alice, "queued", ("尺寸报告.xlsx",), minutes_ago=5, job="queued")
        check = _model_job(conn, carol, "queued", "材料报告.pdf", minutes_ago=1)
        # Ended work, and work that runs on no frozen model, are not waited for.
        _audit(conn, alice, "completed", ("已审完.xlsx",), minutes_ago=60, job="succeeded")
        _audit(conn, alice, "failed", ("没审成.xlsx",), minutes_ago=50)
        _model_job(conn, alice, "succeeded", "已检查.pdf", minutes_ago=40)
        conn.execute("INSERT INTO engine.jobs(id, tenant_id, kind, payload, status) VALUES (%s, %s, 'report_pdf', '{}', 'queued')", (str(uuid.uuid4()), alice.tenant_id))
        # An audit's own model job that outlives it is still listed, as that audit.
        ended = _audit(conn, alice, "completed", ("收尾中.xlsx",), minutes_ago=20, job="leased")
    sign_in("alice")
    body = TypeAdapter(OpsRunning).validate_python(client.get("/ops/running").json())
    rows = [(row["id"], row["kind"], row["tenant_key"], row["state"], row["deep_mode"], row["initiator"], row["channel"], row["files"]) for row in body["items"]]
    assert rows[0] == (running, "audit", "isolated-dev-b", "running", True, "carol", "other", ["PFMEA.xlsx", "控制计划.xlsx"])
    assert rows[1][1:] == ("audit", "isolated-dev-a", "running", False, "alice", "other", ["收尾中.xlsx"]) and rows[1][0] != ended
    assert rows[2] == (queued, "audit", "isolated-dev-a", "queued", False, "alice", "other", ["尺寸报告.xlsx"])
    assert rows[3] == (check, "file_validation", "isolated-dev-b", "queued", False, "carol", None, ["材料报告.pdf"])
    assert len(rows) == 4 and [row["accepted_at"] for row in body["items"]] == sorted(row["accepted_at"] for row in body["items"])
    # The configuration page counts these rows, and nothing else.
    assert client.get("/ops/config").json()["intake"]["unfinished"] == 4
    with connect(settings, "migrator") as conn:
        conn.execute("UPDATE product.audit_rounds SET execution = 'completed' WHERE execution IN ('queued', 'running')")
        conn.execute("UPDATE engine.jobs SET status = 'succeeded' WHERE status IN ('queued', 'leased')")
    assert client.get("/ops/running").json()["items"] == [] and client.get("/ops/config").json()["intake"]["unfinished"] == 0


def _from_meego(conn, principal, round_id: str) -> None:
    """Accept the round as a Feishu Project submission of the space."""
    draft_id, approval_id = str(uuid.uuid4()), str(uuid.uuid4())
    conn.execute("INSERT INTO product.resources (id, tenant_id, kind) VALUES (%s, %s, 'audit_draft')", (draft_id, principal.tenant_id))
    conn.execute(
        """INSERT INTO product.audit_drafts (id, tenant_id, created_by, status, task_fingerprint, task_day, task_sequence, customer_preference)
        VALUES (%s, %s, %s, 'accepted', 'fingerprint', current_date, 901, 'UAES')""",
        (draft_id, principal.tenant_id, principal.user_id),
    )
    conn.execute(
        "INSERT INTO product.meego_approvals (id, tenant_id, plugin_id, meego_tenant_key, project_key, scope, approved_by) VALUES (%s, %s, 'plugin', 'space-tenant', 'space', 'space', %s)",
        (approval_id, principal.tenant_id, principal.user_id),
    )
    conn.execute(
        """INSERT INTO product.meego_submissions (id, tenant_id, draft_id, submitted_by, plugin_id, meego_tenant_key, user_key, object_ref,
            input_revision, confirmation_basis_digest, target_count, state, approval_id, round_id, closed_at)
        VALUES (%s, %s, %s, %s, 'plugin', 'space-tenant', 'member', 'work-item', 1, 'digest', 1, 'accepted', %s, %s, now())""",
        (str(uuid.uuid4()), principal.tenant_id, draft_id, principal.user_id, approval_id, round_id),
    )


def test_feishu_project_work_names_its_member_and_entrance_and_nameless_work_still_shows(ops):
    client, sign_in, _, store, settings, _ = ops
    member = store.upsert_meego_member("isolated-dev-a", "plugin", "member", "王工")
    nameless = store.upsert_meego_member("isolated-dev-a", "plugin", "someone")
    with connect(settings, "migrator") as conn:
        submitted = _audit(conn, member, "running", ("零件提交保证书.pdf",), minutes_ago=3, job="leased")
        _from_meego(conn, member, submitted)
        recognition = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO engine.jobs(id, tenant_id, kind, payload, status) VALUES (%s, %s, 'file_analysis', %s, 'leased')",
            (
                recognition,
                member.tenant_id,
                Jsonb(
                    {
                        "model_identity": {},
                        "task_id": str(uuid.uuid4()),
                        "task_revision": 1,
                        "candidate_rules": [],
                        "initiating_user_id": nameless.user_id,
                        "source_file_version_id": _file(conn, member, "控制计划.xlsx"),
                    }
                ),
            ),
        )
        # A job whose payload names no person or file, of an enterprise this version does not know.
        stray, unknown = str(uuid.uuid4()), str(uuid.uuid4())
        conn.execute(
            "INSERT INTO engine.jobs(id, tenant_id, kind, payload, status) VALUES (%s, %s, 'analysis', %s, 'queued')",
            (stray, unknown, Jsonb({"model_identity": {}, "initiating_user_id": "not-a-uuid"})),
        )
    sign_in("alice")
    items = {row["id"]: row for row in TypeAdapter(OpsRunning).validate_python(client.get("/ops/running").json())["items"]}
    assert (items[submitted]["channel"], items[submitted]["initiator"], items[submitted]["files"]) == ("meego", "王工", ["零件提交保证书.pdf"])
    assert (items[recognition]["kind"], items[recognition]["initiator"], items[recognition]["channel"], items[recognition]["files"]) == ("file_analysis", "发起人信息不可用", None, ["控制计划.xlsx"])
    assert (items[stray]["kind"], items[stray]["tenant_key"], items[stray]["initiator"], items[stray]["files"]) == ("other", unknown, "发起人信息不可用", [])
    assert client.get("/ops/config").json()["intake"]["unfinished"] == len(items) == 3
    # An enterprise without a name is told apart as on its own page, which the row links to; one not on record is
    # listed by its identifier, with no page to link to.
    page = client.get("/ops/tenants/isolated-dev-a").json()
    assert (items[submitted]["known"], items[submitted]["name"], items[submitted]["hint"]) == (True, page["name"], page["hint"]) and page["hint"]
    assert (items[stray]["known"], items[stray]["hint"]) == (False, None)


def test_the_running_list_answers_within_the_name_wait_while_feishu_does_not(ops, monkeypatch):
    """The list waits for Feishu's enterprise names at most `NAME_WAIT_SECONDS` (5 s) and then answers without them:
    an unanswered name read does not hold the page."""
    _, _, _, store, settings, _ = ops
    reached, released = threading.Event(), threading.Event()

    def feishu(_request: httpx.Request) -> httpx.Response:
        reached.set()
        released.wait(60)
        return httpx.Response(504)

    wait = 0.5
    monkeypatch.setattr(ops_routes, "NAME_WAIT_SECONDS", wait)
    store.save_app_ticket(APP_ID, "ticket")
    client = TestClient(create_app(settings, lambda _s: {"state": "ok"}, lambda _s: {"state": "ok"}, store, httpx.Client(transport=httpx.MockTransport(feishu))))
    now = datetime.now(timezone.utc)
    client.cookies.set(SESSION_COOKIE, store.create_session(store.principal_for_fixture("alice"), UserTokens("user-access", "user-refresh", now + timedelta(hours=1), now + timedelta(days=7))))
    with connect(settings, "migrator") as conn:
        running = _audit(conn, store.principal_for_fixture("carol"), "running", ("控制计划.xlsx",), minutes_ago=3, job="leased")
    try:
        started = time.monotonic()
        answer = client.get("/ops/running")
        took = time.monotonic() - started
        assert reached.is_set() and not released.is_set()
        items = {row["id"]: row for row in TypeAdapter(OpsRunning).validate_python(answer.json())["items"]}
        # Without a name, told apart as on the other pages; the page does not wait for Feishu to give up.
        assert items[running]["name"] is None and items[running]["hint"]
        assert took < wait + 5
    finally:
        released.set()


def test_a_model_switch_waits_for_paused_intake_no_open_work_and_current_instances(ops):
    client, sign_in, put, store, settings, runtime = ops
    sign_in("alice")
    switch = {"PPAP_MODEL_TEXT_MODEL": "text-model-2"}
    refused = put(switch).json()
    assert refused == {"error": "execution_switch_not_ready", "paused": False, "unfinished": 0, "behind": 0}
    assert put({"PPAP_INTAKE_PAUSED": "true"}).json()["revision"]["id"] == 2
    with connect(settings, "migrator") as conn:
        # An instance still on revision 1, and an accepted job still queued on its frozen environment.
        rc.report(conn, "api-1", "api", 1, datetime.now(timezone.utc), None)
        conn.execute(
            "INSERT INTO engine.jobs (id, tenant_id, kind, payload, status) VALUES (%s, %s, 'analysis', %s, 'queued')",
            (str(uuid.uuid4()), store.principal_for_fixture("alice").tenant_id, '{"model_identity": {}}'),
        )
    assert put(switch).json() == {"error": "execution_switch_not_ready", "paused": True, "unfinished": 1, "behind": 1}
    with connect(settings, "migrator") as conn:
        conn.execute("UPDATE engine.jobs SET status = 'succeeded' WHERE payload ? 'model_identity'")
        rc.report(conn, "api-1", "api", 2, datetime.now(timezone.utc), None)
    # Pausing and switching in one change is refused too: the switch needs intake already paused.
    assert put({**switch, "PPAP_INTAKE_PAUSED": "false"}).json()["error"] == "execution_switch_not_ready"
    assert put(switch).json()["revision"]["id"] == 3
    # Intake resumes only once every instance runs the switched revision.
    assert put({"PPAP_INTAKE_PAUSED": "false"}).json() == {"error": "instances_not_current", "behind": 1}
    with connect(settings, "migrator") as conn:
        rc.report(conn, "api-1", "api", 3, datetime.now(timezone.utc), None)
    assert put({"PPAP_INTAKE_PAUSED": "false"}).json()["revision"]["id"] == 4


def test_a_release_pauses_and_resumes_intake_from_the_command_line_under_the_back_offices_gate(ops):
    from product import intake

    client, sign_in, put, store, settings, _ = ops
    with connect(settings, "migrator") as conn:
        rc.report(conn, "api-1", "api", 1, datetime.now(timezone.utc), None)
        job = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO engine.jobs (id, tenant_id, kind, payload, status) VALUES (%s, %s, 'analysis', %s, 'queued')",
            (job, store.principal_for_fixture("alice").tenant_id, '{"model_identity": {}}'),
        )
    with connect(settings, "api") as conn:
        # Paused at once; held only once drained: the accepted job and the instance still on revision 1 keep it waiting.
        held, answer = intake.run(conn, "pause", 0)
        assert (held, answer) == (False, {"written": True, "revision": 2, "paused": True, "unfinished": 1, "instances": 1, "behind": 1})
        assert rc.intake_paused(conn)
        assert intake.run(conn, "pause", 0)[1]["written"] is False
    with connect(settings, "migrator") as conn:
        conn.execute("UPDATE engine.jobs SET status = 'succeeded' WHERE id = %s", (job,))
        rc.report(conn, "api-1", "api", 2, datetime.now(timezone.utc), None)
    with connect(settings, "api") as conn:
        assert intake.run(conn, "pause", 1, poll_seconds=0.01) == (True, {"written": False, "revision": 2, "paused": True, "unfinished": 0, "instances": 1, "behind": 0})
    with connect(settings, "migrator") as conn:
        rc.report(conn, "api-1", "api", 1, datetime.now(timezone.utc), None)
    with connect(settings, "api") as conn:
        # Resuming waits for every instance, as in the back office; refused, nothing is written.
        held, answer = intake.run(conn, "resume", 0)
        assert (held, answer["error"], answer["behind"], answer["revision"], answer["paused"]) == (False, "instances_not_current", 1, 2, True)
    with connect(settings, "migrator") as conn:
        rc.report(conn, "api-1", "api", 2, datetime.now(timezone.utc), None)
    with connect(settings, "api") as conn:
        # Open again; the instance loads the resuming revision at its next check.
        assert intake.run(conn, "resume", 0) == (True, {"written": True, "revision": 3, "paused": False, "unfinished": 0, "instances": 1, "behind": 1})
        assert not rc.intake_paused(conn)
    # The change log names the release as the author, apart from the first imported revision.
    sign_in("alice")
    entries = {row["revision"]: row for row in client.get("/ops/changes").json()["entries"] if row["kind"] == "config"}
    assert [(entries[n]["author"], entries[n]["imported"]) for n in (3, 2)] == [(rc.DEPLOYED_BY, False)] * 2
    assert entries[1]["imported"] is True
    # A pause an operator set in the back office is theirs to lift: a release leaves it, and its own pause writes nothing.
    assert put({"PPAP_INTAKE_PAUSED": "true"}).json()["revision"]["id"] == 4
    with connect(settings, "migrator") as conn:
        rc.report(conn, "api-1", "api", 4, datetime.now(timezone.utc), None)
    with connect(settings, "api") as conn:
        assert intake.run(conn, "pause", 0)[1]["written"] is False
        held, answer = intake.run(conn, "resume", 0)
        assert (held, answer["error"], answer["paused_by"], answer["revision"], answer["paused"]) == (False, "paused_by_someone_else", "alice", 4, True)


def test_a_release_stops_waiting_for_the_drain_once_someone_resumes_intake(ops):
    from product import intake

    _, sign_in, put, store, settings, _ = ops
    with connect(settings, "migrator") as conn:
        conn.execute(
            "INSERT INTO engine.jobs (id, tenant_id, kind, payload, status) VALUES (%s, %s, 'analysis', %s, 'queued')",
            (str(uuid.uuid4()), store.principal_for_fixture("alice").tenant_id, '{"model_identity": {}}'),
        )
    sign_in("alice")
    waits = []

    def resumed_meanwhile(_seconds):
        # While the release waits for the queued job, an operator resumes intake in the back office.
        waits.append(put({"PPAP_INTAKE_PAUSED": "false"}).json()["revision"]["id"])

    with connect(settings, "api") as conn, patch("product.intake.time.sleep", resumed_meanwhile):
        held, answer = intake.run(conn, "pause", 600)
    # The release paused in revision 2; the answer is the state it found: the operator's revision 3, intake open.
    assert (held, answer["written"], answer["revision"], answer["paused"], waits) == (False, True, 3, False, [3])


def test_removing_a_whitelisted_endpoint_waits_for_the_switch_gate(ops):
    _, sign_in, put, _, _, _ = ops
    sign_in("alice")
    # Adding an endpoint cuts nothing off.
    assert put({rc.WHITELIST: "https://models.example.com/v1,https://other.example.com/v1,https://third.example.com/v1"}).json()["revision"]["id"] == 2
    # Removing one may cut off an enterprise's own model that accepted rounds use: only with intake paused.
    assert put({rc.WHITELIST: "https://models.example.com/v1"}).json()["error"] == "execution_switch_not_ready"
    put({rc.INTAKE_PAUSED: "true"})
    assert put({rc.WHITELIST: "https://models.example.com/v1"}).json()["revision"]["id"] == 4


def test_the_worker_role_never_reads_secrets_only_the_api_reads(ops):
    _, sign_in, put, store, settings, _ = ops
    sign_in("bob")
    sign_in("alice")
    reviewers = "isolated-dev-a:ou_bob"
    saved = put(secrets={"PPAP_CLAUSE_REVIEWERS": reviewers})
    assert saved.status_code == 200, saved.text
    with connect(settings, "worker") as conn:
        with pytest.raises(Exception, match="permission denied"):
            conn.execute("SELECT api_secrets FROM product.config_revisions").fetchall()
    # As the worker containers are deployed: without the names only the API reads.
    deployed = {name: value for name, value in os.environ.items() if not (name in rc.BY_NAME and rc.BY_NAME[name].api_only)}
    worker = rc.Runtime(service="worker", role="worker", environ=deployed, connect=lambda role: connect(settings, role))
    worker.prime()
    assert worker.loaded == 2 and worker.environ["PPAP_MODEL_TEXT_API_KEY"] == TEXT_KEY
    assert "PPAP_CLAUSE_REVIEWERS" not in worker.environ and "PPAP_MEEGO_PLUGIN_SECRET" not in worker.environ


def test_paused_intake_refuses_new_work_at_acceptance_itself(ops):
    client, sign_in, put, store, _, _ = ops
    sign_in("alice")
    alice = store.principal_for_fixture("alice")
    staged = store.finalize_version(store.put_blob(store.create_staging(alice, "控制计划.xlsx", "application/octet-stream", 5), b"abcde"))
    earlier = {"request_id": str(uuid.uuid4()), "source_file_id": staged.file_id, "source_file_version_id": staged.id}
    assert client.post("/file-validations", json=earlier).status_code == 202
    put({"PPAP_INTAKE_PAUSED": "true"})
    paused = client.post("/file-validations", json={"request_id": str(uuid.uuid4()), "source_file_id": staged.file_id, "source_file_version_id": staged.id})
    assert (paused.status_code, paused.json()) == (409, {"error": "intake_paused"})
    # A check accepted before the pause is still read back by its own request (a Feishu Project submission's next step).
    assert client.post("/file-validations", json=earlier).status_code == 202
    put({"PPAP_INTAKE_PAUSED": "false"})
    accepted = client.post("/file-validations", json={"request_id": str(uuid.uuid4()), "source_file_id": staged.file_id, "source_file_version_id": staged.id})
    assert accepted.status_code == 202


def test_saving_models_calls_no_model(ops, caplog):
    client, sign_in, put, _, _, _ = ops
    sign_in("alice")
    calls = []

    async def run(task, **kwargs):
        calls.append(task)
        raise AssertionError("a model was called")

    new_key = "sk-new-" + "w" * 24  # pragma: allowlist secret
    with patch("product.model_check.run_json_async", run), patch("documents.ai.run_json_async", run):
        paused = put({"PPAP_INTAKE_PAUSED": "true"})
        assert paused.status_code == 200, paused.text
        saved = put({"PPAP_MODEL_VISION_MODEL": "broken-model"}, secrets={"PPAP_MODEL_VISION_API_KEY": new_key}, confirm=["PPAP_MODEL_VISION_API_KEY"])
        assert saved.status_code == 200, saved.text
        own = _put_model(client, "isolated-dev-b", text_model="no-such-model", api_key=TENANT_KEY, confirm_key=True)
        assert own.status_code == 200, own.text
    assert calls == []
    _no_plaintext(caplog.text, saved.text, own.text)


def test_a_model_check_reports_each_use_and_changes_nothing(ops, caplog):
    from documents.ai import AIError, AIResult
    from documents.model_access import current_model_access

    client, sign_in, put, _, _, _ = ops
    # The platform check reads the saved revision, not this process's environment: a model and key saved since differ.
    sign_in("alice")
    new_key = "sk-saved-" + "s" * 24  # pragma: allowlist secret
    assert put({"PPAP_INTAKE_PAUSED": "true"}).status_code == 200
    switched = put({"PPAP_MODEL_TEXT_MODEL": "text-model-2"}, secrets={"PPAP_MODEL_TEXT_API_KEY": new_key}, confirm=["PPAP_MODEL_TEXT_API_KEY"])
    assert switched.status_code == 200, switched.text
    assert os.environ["PPAP_MODEL_TEXT_API_KEY"] == TEXT_KEY
    # Not a signing moment: an operator's own web sign-in of any age may check.
    sign_in("alice", minutes_ago=90)
    seen, timeouts = [], []
    # The four uses run side by side: each waits until all four have started.
    together: list = []
    echoed = TENANT_KEY[:14]  # a key fragment, as a model service's error text might carry one
    answers = {
        "platform": {"text": {"ok": True}, "structured": {"country": "中国"}, "vision": AIError("provider_status", 401), "coding": AIError("timeout")},
        "tenant": {"text": RuntimeError(f"rejected {echoed}"), "structured": {"country": " "}, "vision": {"number": "P-204"}, "coding": {"ok": True}},
    }

    async def run(task, *, purpose="text", schema=None, images=(), **kwargs):
        access = current_model_access(purpose)
        use = "vision" if images else "structured" if schema else purpose
        seen.append((use, access.base_url, access.model, access.reasoning_effort, access.source, access.api_key.get_secret_value()))
        timeouts.append(kwargs.get("timeout"))
        await asyncio.wait_for(together[-1].wait(), 5)
        answer = answers[access.source][use]
        if isinstance(answer, BaseException):
            raise answer
        return AIResult(answer)

    def state() -> tuple:
        return (client.get("/ops/config").json()["revision"]["id"], client.get("/ops/config").json()["intake"]["unfinished"], client.get("/ops/changes").text, client.get("/ops/tenant-models").text)

    with patch("product.model_check.check", REAL_CHECK), patch("product.model_check.run_json_async", run):
        before = state()
        asked = datetime.now(timezone.utc)
        together.append(asyncio.Barrier(4))
        platform = client.post("/ops/config/model-check")
        assert platform.status_code == 200, platform.text
        body = TypeAdapter(OpsModelCheck).validate_python(platform.json())
        # What was checked is the current revision, called each use once at its own effort; Deep falls back to the text model.
        assert (body["revision"], datetime.fromisoformat(body["checked_at"]) >= asked - timedelta(seconds=1)) == (str(before[0]), True)
        assert body["items"] == [
            {"use": "text", "ok": True, "reason": None, "status": None},
            {"use": "structured", "ok": True, "reason": None, "status": None},
            {"use": "vision", "ok": False, "reason": "provider_status", "status": 401},
            {"use": "coding", "ok": False, "reason": "timeout", "status": None},
        ]
        assert sorted(seen) == sorted(
            [
                ("text", "https://models.example.com/v1", "text-model-2", "", "platform", new_key),
                ("structured", "https://models.example.com/v1", "text-model-2", "", "platform", new_key),
                ("vision", "https://models.example.com/v1", "vision-model", "", "platform", VISION_KEY),
                ("coding", "https://models.example.com/v1", "text-model-2", "medium", "platform", new_key),
            ]
        )
        assert state() == before

        # An enterprise is checked on its saved own model; without one, the check says so.
        missing = client.post("/ops/tenant-models/isolated-dev-b/check")
        assert (missing.status_code, missing.json()) == (404, {"error": "tenant_model_missing"})
        assert client.post("/ops/tenant-models/nobody/check").status_code == 404
        sign_in("alice")
        saved = _put_model(client, "isolated-dev-b", vision_model="tenant-vision", efforts={"text": "low", "coding": "high"}, api_key=TENANT_KEY, confirm_key=True).json()["model"]
        before, seen[:] = state(), []
        together.append(asyncio.Barrier(4))
        own = client.post("/ops/tenant-models/isolated-dev-b/check")
        assert own.status_code == 200, own.text
        body = TypeAdapter(OpsModelCheck).validate_python(own.json())
        assert (body["revision"], body["updated_at"]) == (saved["revision"], saved["updated_at"])
        assert body["items"] == [
            {"use": "text", "ok": False, "reason": "request_failed", "status": None},
            {"use": "structured", "ok": False, "reason": "invalid_output", "status": None},
            {"use": "vision", "ok": True, "reason": None, "status": None},
            {"use": "coding", "ok": True, "reason": None, "status": None},
        ]
        assert sorted(seen) == sorted(
            [
                ("text", OTHER, "tenant-text", "low", "tenant", TENANT_KEY),
                ("structured", OTHER, "tenant-text", "low", "tenant", TENANT_KEY),
                ("vision", OTHER, "tenant-vision", "", "tenant", TENANT_KEY),
                ("coding", OTHER, "tenant-text", "high", "tenant", TENANT_KEY),
            ]
        )
        assert state() == before
    # Each use at most a minute, so the whole check answers well within the Story's three minutes.
    assert len(timeouts) == 8 and all(0 < timeout <= 60 for timeout in timeouts)
    for response in (platform, own):
        assert echoed not in response.text
    _no_plaintext(caplog.text, platform.text, own.text)
    assert echoed not in caplog.text and new_key not in caplog.text + platform.text + own.text


def test_a_model_check_reports_a_providers_refusal_by_its_status_only(ops, caplog):
    """The real call path classifies what the model service answered; its text, which may echo a key, goes nowhere."""
    from pydantic_ai.exceptions import ModelConnectionError, ModelHTTPError, UnexpectedModelBehavior

    client, sign_in, _, _, _, _ = ops
    sign_in("alice")
    echoed = TEXT_KEY[:14]

    async def answered(access, *, purpose, images, schema, **kwargs):
        if images:
            raise ModelHTTPError(401, access.model, body={"error": f"invalid key {echoed}"})
        if schema:
            raise ModelConnectionError(access.model, f"cannot reach with {echoed}", phase="connect")
        if purpose == "coding":
            raise TimeoutError(f"slow {echoed}")
        raise UnexpectedModelBehavior(f"not json {echoed}", body=f"raw {echoed}")

    with patch("product.model_check.check", REAL_CHECK), patch("documents.ai._run", answered):
        checked = client.post("/ops/config/model-check")
    assert checked.status_code == 200, checked.text
    assert checked.json()["items"] == [
        {"use": "text", "ok": False, "reason": "invalid_output", "status": None},
        {"use": "structured", "ok": False, "reason": "request_failed", "status": None},
        {"use": "vision", "ok": False, "reason": "provider_status", "status": 401},
        {"use": "coding", "ok": False, "reason": "timeout", "status": None},
    ]
    assert echoed not in checked.text and echoed not in caplog.text
    _no_plaintext(checked.text, caplog.text)


def test_an_added_operator_gets_in_and_a_removed_one_is_refused(ops):
    client, sign_in, put, store, settings, runtime = ops
    runtime.attach(settings)
    carol = store.principal_for_fixture("carol")
    sign_in("carol")
    assert client.get("/ops/usage").json() == {"error": "platform_operator_required"}
    sign_in("alice")
    put({rc.OPERATORS: f"{carol.tenant_key}:{carol.subject}"})
    runtime.poll()
    sign_in("carol")
    assert client.get("/ops/config").status_code == 200 and client.get("/ops/usage").status_code == 200
    sign_in("alice")
    put({rc.OPERATORS: None})
    runtime.poll()
    sign_in("carol")
    assert client.get("/ops/config").json() == {"error": "platform_operator_required"}


def test_operators_are_kept_in_the_back_office_beside_the_fallback(ops):
    client, sign_in, put, store, settings, _ = ops
    sign_in("alice")
    carol = store.principal_for_fixture("carol")
    listed = client.get("/ops/operators").json()
    assert [(row["name"], row["fallback"]) for row in listed["operators"]] == [("alice", True)]
    candidates = client.get("/ops/operators/candidates", params={"q": "car"}).json()["people"]
    assert [row["identity"] for row in candidates] == [f"{carol.tenant_key}:{carol.subject}"]
    assert put({rc.OPERATORS: f"{carol.tenant_key}:{carol.subject}"}).json()["revision"]["id"] == 2
    # Someone who never signed in to PPAP cannot be added: the list holds their identity in its Feishu app.
    assert put({rc.OPERATORS: f"{carol.tenant_key}:{carol.subject},isolated-dev-b:ou_nobody"}).json() == {"error": "config_invalid", "names": [rc.OPERATORS]}
    operators = client.get("/ops/operators").json()["operators"]
    assert [(row["name"], row["fallback"]) for row in operators] == [("alice", True), ("carol", False)]
    # Signed in, but no name kept: shown as such, not as someone who never signed in.
    with connect(settings, "migrator") as conn:
        conn.execute("UPDATE product.identities SET display_name = '' WHERE tenant_key = %s AND subject = %s", (carol.tenant_key, carol.subject))
    assert [row["name"] for row in client.get("/ops/operators").json()["operators"]] == ["alice", "姓名未记录"]
    with connect(settings, "migrator") as conn:
        conn.execute("UPDATE product.identities SET display_name = 'carol' WHERE tenant_key = %s AND subject = %s", (carol.tenant_key, carol.subject))
    # Someone listed is no longer a candidate, and nobody is listed twice.
    assert client.get("/ops/operators/candidates", params={"q": "car"}).json()["people"] == []
    twice = f"{carol.tenant_key}:{carol.subject},{carol.tenant_key}:{carol.subject}"
    assert put({rc.OPERATORS: twice}).json() == {"error": "config_invalid", "names": [rc.OPERATORS]}
    # No fallback and nobody left would lock everyone out: refused.
    settings.platform_operators, settings.ops_operators = "", f"{carol.tenant_key}:{carol.subject}"
    sign_in("carol")
    assert put({rc.OPERATORS: None}).json() == {"error": "config_invalid", "names": [rc.OPERATORS]}


def test_a_running_process_loads_the_new_revision_in_place_without_falling_back(ops, caplog):
    _, sign_in, put, _, settings, runtime = ops
    live = Settings()
    runtime.attach(live)
    sign_in("alice")
    put({"FEISHU_FREE_TRIAL_QUOTA_POINTS": "15000", "FEISHU_AI_ITEM_ID": None})
    runtime.poll()
    assert runtime.loaded == 2 and runtime.environ["FEISHU_FREE_TRIAL_QUOTA_POINTS"] == "15000"
    # A name the revision does not hold is unset, never taken from the deployment.
    assert "FEISHU_AI_ITEM_ID" not in runtime.environ and live.feishu_free_trial_quota_points == 15000 and live.feishu_ai_item_id == ""
    assert runtime.environ["PPAP_MODEL_TEXT_API_KEY"] == TEXT_KEY and live.model_text_api_key == TEXT_KEY
    with connect(settings, "migrator") as conn:
        row = conn.execute("SELECT revision, failure FROM product.config_loads WHERE container = 'api'").fetchone()
    assert row == (2, None)
    # A revision the settings refuse keeps the loaded one and says so.
    with connect(settings, "migrator") as conn:
        found = rc.current(conn)
        assert found is not None
        rc.write(conn, found, {**found.values, "FEISHU_FREE_TRIAL_QUOTA_POINTS": "many"}, found.secrets, author=("Alice", "isolated-dev-a", "ou_alice"))
    runtime.poll()
    assert runtime.loaded == 2 and runtime.failure == "config_revision_invalid" and live.feishu_free_trial_quota_points == 15000
    _no_plaintext(caplog.text)


def test_every_injected_name_is_classified():
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[3]
    docs = [doc for doc in yaml.safe_load_all((root / "deploy/tke/current.yaml").read_text()) if doc]
    data = next(doc for doc in docs if doc["kind"] == "ConfigMap" and doc["metadata"]["name"] == "ppap-current")["data"]
    names = set()
    for doc in docs:
        if doc["kind"] == "Deployment" and doc["metadata"]["name"] in {"ppap-current-api", "ppap-current-worker"}:
            for container in doc["spec"]["template"]["spec"]["containers"]:
                names |= {entry["name"] for entry in container.get("env", [])}
                names |= set(data) if any("configMapRef" in source for source in container.get("envFrom", [])) else set()
    classified = {item.name for item in rc.ITEMS} | {name for name, _ in rc.BOOTSTRAP} | rc.RELEASE
    assert names - classified == set()


OTHER = "https://other.example.com/v1"


@pytest.fixture
def stored():
    """Each enterprise setting as saving stored it, read back; `meanwhile` runs after the setting was read and built,
    right before the write's own transaction."""
    from product.store.model_credentials import TenantModelStore

    seen: list[dict] = []
    meanwhile: list = []
    save = TenantModelStore.save

    def saving(self, tenant_id, *args, **kwargs):
        while meanwhile:
            meanwhile.pop(0)()
        result = save(self, tenant_id, *args, **kwargs)
        _, accesses = self.saved(tenant_id)
        seen.append({purpose: (access.base_url, access.model, access.reasoning_effort, access.source, access.api_key.get_secret_value()) for purpose, access in accesses.items()})
        return result

    with patch.object(TenantModelStore, "save", saving):
        yield seen, meanwhile


def _put_model(client, tenant_key: str, **body) -> httpx.Response:
    return client.put(f"/ops/tenant-models/{tenant_key}", json={"base_revision": None, "base_url": OTHER, "text_model": "tenant-text"} | body)


def test_an_enterprise_model_is_set_used_changed_and_removed_with_a_record_of_each(ops, stored, caplog):
    client, sign_in, _, store, settings, _ = ops
    seen, _ = stored
    alice, carol = store.principal_for_fixture("alice"), store.principal_for_fixture("carol")
    sign_in("alice")
    # A new key is confirmed once more; until then nothing is stored.
    asked = _put_model(client, "isolated-dev-b", efforts={"coding": "high"}, api_key=TENANT_KEY)
    assert (asked.status_code, asked.json()) == (409, {"error": "secret_confirmation_required"})
    assert client.get("/ops/tenant-models").json()["models"] == []
    created = _put_model(client, "isolated-dev-b", efforts={"coding": "high"}, api_key=TENANT_KEY, confirm_key=True)
    assert created.status_code == 200, created.text
    model = created.json()["model"]
    assert (model["tenant_key"], model["base_url"], model["models"], model["efforts"], model["fingerprint"], model["updated_by"]) == (
        "isolated-dev-b",
        OTHER,
        {"text": "tenant-text", "vision": "tenant-text", "coding": "tenant-text"},
        {"text": "", "vision": "", "coding": "high"},
        rc.fingerprint(TENANT_KEY),
        "alice",
    )
    # It is stored as entered, on the enterprise's own key.
    assert seen[-1]["coding"] == (OTHER, "tenant-text", "high", "tenant", TENANT_KEY) and seen[-1]["text"][2] == ""
    # That enterprise's work now freezes its own model and Deep runs at its effort; the other enterprise keeps the platform's.
    identity = store.model_identity(carol.tenant_id)
    assert (identity["source"], identity["model"], identity["coding_effort"]) == ("tenant", "tenant-text", "high")
    assert settings.model_copy(update={"git_sha": "a" * 40}).deep_execution_policy(identity).reasoning_effort == "high"
    assert store.model_identity(alice.tenant_id)["source"] == "platform"

    # Another model on the same endpoint keeps the key; a stale base, no change, or a new endpoint without a key are refused.
    changed = _put_model(client, "isolated-dev-b", base_revision=model["revision"], text_model="tenant-text-2", vision_model="tenant-vision", efforts={"text": "low", "coding": "high"})
    assert changed.status_code == 200, changed.text
    after = changed.json()["model"]
    assert (after["fingerprint"], after["models"]["vision"], after["efforts"]["text"]) == (model["fingerprint"], "tenant-vision", "low")
    assert seen[-1]["text"] == (OTHER, "tenant-text-2", "low", "tenant", TENANT_KEY)
    assert store.model_identity(carol.tenant_id)["revision"] != identity["revision"]
    stale = _put_model(client, "isolated-dev-b", base_revision=model["revision"], text_model="other")
    assert (stale.status_code, stale.json()) == (409, {"error": "tenant_model_conflict", "revision": after["revision"]})
    same = _put_model(client, "isolated-dev-b", base_revision=after["revision"], text_model="tenant-text-2", vision_model="tenant-vision", efforts={"text": "low", "coding": "high"})
    assert (same.status_code, same.json()) == (409, {"error": "tenant_model_unchanged"})
    moved = _put_model(client, "isolated-dev-b", base_revision=after["revision"], base_url="https://models.example.com/v1")
    assert (moved.status_code, moved.json()) == (422, {"error": "tenant_model_key_required", "fields": ["api_key"]})
    outside = _put_model(client, "isolated-dev-b", base_revision=after["revision"], base_url="https://elsewhere.example.com/v1", api_key=TENANT_KEY, confirm_key=True)
    assert (outside.status_code, outside.json()) == (422, {"error": "model_endpoint_not_allowed", "fields": ["base_url"]})
    bad = _put_model(client, "isolated-dev-b", base_revision=after["revision"], efforts={"coding": "none"})
    assert (bad.status_code, bad.json()) == (422, {"error": "invalid_reasoning_effort", "fields": ["coding_effort"]})
    assert _put_model(client, "nobody", api_key=TENANT_KEY, confirm_key=True).status_code == 404
    # Setting one anew when another person set it first is refused the same way.
    first = _put_model(client, "isolated-dev-b", api_key=TENANT_KEY, confirm_key=True)
    assert (first.status_code, first.json()) == (409, {"error": "tenant_model_conflict", "revision": after["revision"]})

    view = TypeAdapter(OpsTenantModels).validate_python(client.get("/ops/tenant-models").json())
    assert [row["tenant_key"] for row in view["models"]] == ["isolated-dev-b"] and view["models"][0]["revision"] == after["revision"]
    assert {"isolated-dev-a", "isolated-dev-b"} <= {row["tenant_key"] for row in view["tenants"]}

    stale_delete = client.request("DELETE", "/ops/tenant-models/isolated-dev-b", json={"base_revision": model["revision"]})
    assert (stale_delete.status_code, stale_delete.json()["error"]) == (409, "tenant_model_conflict")
    deleted = client.request("DELETE", "/ops/tenant-models/isolated-dev-b", json={"base_revision": after["revision"]})
    assert (deleted.status_code, deleted.json()) == (200, {"model": None})
    assert store.model_identity(carol.tenant_id)["source"] == "platform"
    history = client.get("/ops/tenant-models").json()
    assert history["models"] == []
    changes = [(row["tenant_key"], row["action"], row["author"]) for row in history["changes"]]
    assert changes == [("isolated-dev-b", "deleted", "alice"), ("isolated-dev-b", "changed", "alice"), ("isolated-dev-b", "created", "alice")]
    recorded = {"base_url": OTHER, "models": after["models"], "efforts": after["efforts"], "fingerprint": rc.fingerprint(TENANT_KEY)}
    assert (history["changes"][0]["before"], history["changes"][0]["after"]) == (recorded, None)
    assert history["changes"][2]["before"] is None and history["changes"][1]["after"] == recorded
    _no_plaintext(caplog.text, created.text, changed.text, deleted.text, client.get("/ops/tenant-models").text, _recorded(settings), ciphertexts=_ciphertexts(settings))
    assert rc.fingerprint(TENANT_KEY) in _recorded(settings)
    response = client.get("/receipts")
    _no_plaintext(response.text)
    receipts = {r["id"]: r for r in response.json()["receipts"]}
    for request, action, state in (
        (asked, "设置企业自带模型", "failed"),
        (created, "设置企业自带模型", "succeeded"),
        (changed, "设置企业自带模型", "succeeded"),
        (stale_delete, "删除企业自带模型", "failed"),
        (deleted, "删除企业自带模型", "succeeded"),
    ):
        receipt = receipts[request.headers["x-ppap-action"]]
        assert (receipt["subject"], receipt["action"], receipt["outcome"]["state"]) == ("运营后台", action, state)


def test_an_enterprise_model_waits_for_that_enterprises_accepted_work_only(ops, stored, caplog):
    client, sign_in, _, store, settings, _ = ops
    seen, meanwhile = stored
    alice, carol = store.principal_for_fixture("alice"), store.principal_for_fixture("carol")
    with connect(settings, "migrator") as conn:
        running = _audit(conn, carol, "running", ("控制计划.xlsx",), minutes_ago=3, job="leased")
        _model_job(conn, carol, "queued", "材料报告.pdf", minutes_ago=1)
    sign_in("alice")
    refused = _put_model(client, "isolated-dev-b", api_key=TENANT_KEY, confirm_key=True)
    assert (refused.status_code, refused.json()) == (409, {"error": "tenant_work_unfinished", "unfinished": 2}) and not seen

    # Work accepted after the setting was read still holds the write back: the write checks again under the intake lock.
    def accepted():
        with connect(settings, "migrator") as conn:
            _model_job(conn, alice, "queued", "尺寸报告.pdf", minutes_ago=0)

    meanwhile.append(accepted)
    late = _put_model(client, "isolated-dev-a", api_key=TENANT_KEY, confirm_key=True)
    assert (late.status_code, late.json()) == (409, {"error": "tenant_work_unfinished", "unfinished": 1})
    assert client.get("/ops/tenant-models").json()["changes"] == [] and store.model_identity(alice.tenant_id)["source"] == "platform"
    with connect(settings, "migrator") as conn:
        conn.execute("UPDATE engine.jobs SET status = 'succeeded' WHERE tenant_id = %s", (alice.tenant_id,))

    # An acceptance still committing holds the intake lock: the write waits for it, then sees its work.
    holding, release = threading.Event(), threading.Event()

    def accepting():
        with connect(settings, "migrator") as conn, conn.transaction():
            rc.ensure_intake_open(conn)
            _model_job(conn, alice, "queued", "检验报告.pdf", minutes_ago=0)
            holding.set()
            release.wait(5)

    acceptance = threading.Thread(target=accepting)
    meanwhile.append(lambda: (acceptance.start(), holding.wait(5), threading.Timer(1, release.set).start()))
    waited = _put_model(client, "isolated-dev-a", api_key=TENANT_KEY, confirm_key=True)
    acceptance.join()
    assert (waited.status_code, waited.json()) == (409, {"error": "tenant_work_unfinished", "unfinished": 1})
    with connect(settings, "migrator") as conn:
        conn.execute("UPDATE engine.jobs SET status = 'succeeded' WHERE tenant_id = %s", (alice.tenant_id,))
    own = _put_model(client, "isolated-dev-a", api_key=TENANT_KEY, confirm_key=True)
    assert own.status_code == 200, own.text
    revision = own.json()["model"]["revision"]
    # Removal waits the same way.
    with connect(settings, "migrator") as conn:
        _model_job(conn, alice, "queued", "材料报告.pdf", minutes_ago=0)
    held = client.request("DELETE", "/ops/tenant-models/isolated-dev-a", json={"base_revision": revision})
    assert (held.status_code, held.json()) == (409, {"error": "tenant_work_unfinished", "unfinished": 1})
    assert store.model_identity(alice.tenant_id)["source"] == "tenant"
    with connect(settings, "migrator") as conn:
        conn.execute("UPDATE engine.jobs SET status = 'succeeded' WHERE tenant_id = %s", (alice.tenant_id,))
    assert client.request("DELETE", "/ops/tenant-models/isolated-dev-a", json={"base_revision": revision}).status_code == 200
    with connect(settings, "migrator") as conn:
        conn.execute("UPDATE product.audit_rounds SET execution = 'completed' WHERE id = %s", (running,))
        conn.execute("UPDATE engine.jobs SET status = 'succeeded' WHERE tenant_id = %s", (carol.tenant_id,))
    assert _put_model(client, "isolated-dev-b", api_key=TENANT_KEY, confirm_key=True).status_code == 200
    # A malformed write is refused by field name, never echoing what was sent.
    malformed = client.put("/ops/tenant-models/isolated-dev-b", json={"text_model": "m", "api_key": TENANT_KEY, "confirm_key": True})
    assert malformed.status_code == 422 and TENANT_KEY not in malformed.text and "base_url" in malformed.text
    # Writing is a signing moment: a sign-in older than 30 minutes signs in again first.
    sign_in("alice", minutes_ago=31)
    late = client.request("DELETE", "/ops/tenant-models/isolated-dev-b", json={"base_revision": "any"})
    assert (late.status_code, late.json()) == (401, {"error": "reauthentication_required"})
    _no_plaintext(caplog.text)


def test_a_stored_key_that_no_longer_reads_is_entered_again(ops, stored):
    client, sign_in, _, store, settings, _ = ops
    sign_in("alice")
    created = _put_model(client, "isolated-dev-b", api_key=TENANT_KEY, confirm_key=True)
    assert created.status_code == 200, created.text
    with connect(settings, "migrator") as conn:
        conn.execute("UPDATE product.tenant_model_credentials SET key_ciphertext = 'broken'")
    kept = _put_model(client, "isolated-dev-b", base_revision=created.json()["model"]["revision"], text_model="tenant-text-2")
    assert (kept.status_code, kept.json()) == (422, {"error": "tenant_model_key_required", "fields": ["api_key"]})
