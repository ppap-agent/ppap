"""Live configuration in the back office (/ops/config, #390): import, reading, changing, reverting, the switch gate,
the operator list and hot reload. Secrets never come back in a response or a log line."""

from __future__ import annotations

import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from api import create_app
from api.ops_config import OpsConfig as ConfigRoutes
from api.web_contract import OpsConfig, OpsConfigHistory
from fastapi.testclient import TestClient
from product import runtime_config as rc
from product.db import connect
from product.feishu import UserTokens
from product.fixtures import APP_ID
from product.identity import SESSION_COOKIE
from product.settings import Settings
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
PLAINTEXT = (TEXT_KEY, VISION_KEY, PLUGIN_SECRET)
REAL_MODEL_CHECK = ConfigRoutes._model_check


@pytest.fixture
def ops(auth_store_factory, caplog):
    env = {key: value for key, value in os.environ.items() if not key.startswith(("PPAP_", "FEISHU_"))}
    env.update(DEPLOYED, FEISHU_APP_ID=APP_ID, FEISHU_APP_SECRET="secret", PPAP_PLATFORM_OPERATORS="isolated-dev-a:ou_alice")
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

        with patch("api.ops_config.OpsConfig._model_check", return_value=[]):
            yield client, sign_in, put, store, settings, runtime


def _no_plaintext(*texts: str) -> None:
    for text in texts:
        for secret in PLAINTEXT:
            assert secret not in text


def test_every_config_route_is_for_an_operators_own_web_sign_in(ops):
    client, sign_in, _, _, _, _ = ops
    reads = ("/ops/config", "/ops/config/revisions", "/ops/operators", "/ops/operators/candidates?q=a")
    writes = (("PUT", "/ops/config", {"base_revision": 1}), ("POST", "/ops/config/revert", {"base_revision": 1, "target_revision": 1}))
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
    assert marked == {"/ops/config", "/ops/config/revert"}


def test_the_first_revision_is_the_deployment_by_container_names_and_shows_no_secret(ops, caplog):
    client, sign_in, _, _, _, runtime = ops
    sign_in("alice")
    body = TypeAdapter(OpsConfig).validate_python(client.get("/ops/config").json())
    assert body["revision"] and body["revision"]["id"] == 1 and body["revision"]["imported"] and body["revision"]["author"] == "导入"
    items = {item["name"]: item for item in body["items"]}
    assert set(items) == {item.name for item in rc.ITEMS}
    assert items["PPAP_MODEL_TEXT_MODEL"]["value"] == "text-model" and items["FEISHU_TRIAL_QUOTA_OVERRIDES"]["value"] == '{"isolated-dev-a": 20000}'
    assert items["PPAP_MODEL_TEXT_API_KEY"] == {**items["PPAP_MODEL_TEXT_API_KEY"], "set": True, "value": None, "fingerprint": rc.fingerprint(TEXT_KEY)}
    assert items["PPAP_MEEGO_PLUGIN_ID"]["set"] is False and items["PPAP_MEEGO_PLUGIN_ID"]["fingerprint"] is None
    assert items["PPAP_FEISHU_NOTIFICATIONS_ENABLED"]["set"] is False
    # Release names stay in the deployment; bootstrap names are listed with their place, never a value.
    assert "PPAP_MCP_ENABLED" not in items and "PPAP_DEEP_REVIEW_SECONDS" not in items
    assert {row["name"] for row in body["bootstrap"]} == {name for name, _ in rc.BOOTSTRAP} and all(set(row) == {"name", "location"} for row in body["bootstrap"])
    assert body["intake"] == {"paused": False, "unfinished": 0}
    _no_plaintext(client.get("/ops/config").text, client.get("/ops/config/revisions").text, caplog.text)
    assert runtime.loaded == 1


def test_a_change_needs_a_recent_sign_in_the_current_revision_and_a_confirmed_secret(ops, caplog):
    client, sign_in, put, _, _, _ = ops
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
    assert new_key not in client.get("/ops/config").text + client.get("/ops/config/revisions").text + caplog.text
    _no_plaintext(caplog.text)


def test_revert_restores_an_earlier_revision_as_a_new_one(ops):
    client, sign_in, put, _, _, _ = ops
    sign_in("alice")
    put({"FEISHU_TRIAL_QUOTA_OVERRIDES": '{"isolated-dev-a": 20001}'})
    reverted = client.post("/ops/config/revert", json={"base_revision": 2, "target_revision": 1}).json()["revision"]
    assert reverted["id"] == 3 and reverted["reverted_to"] == 1
    assert reverted["changes"] == [{"name": "FEISHU_TRIAL_QUOTA_OVERRIDES", "secret": False, "before": '{"isolated-dev-a": 20001}', "after": '{"isolated-dev-a": 20000}'}]
    history = TypeAdapter(OpsConfigHistory).validate_python(client.get("/ops/config/revisions").json())
    assert [row["id"] for row in history["revisions"]] == [3, 2, 1]
    assert client.post("/ops/config/revert", json={"base_revision": 2, "target_revision": 1}).json()["error"] == "config_revision_conflict"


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
    sign_in("alice")
    reviewers = "isolated-dev-a:ou_bob"
    put(secrets={"PPAP_CLAUSE_REVIEWERS": reviewers}, confirm=["PPAP_CLAUSE_REVIEWERS"])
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


def test_a_failed_model_check_saves_nothing(ops, caplog):
    client, sign_in, put, _, _, _ = ops
    sign_in("alice")
    new_key = "sk-broken-" + "w" * 24  # pragma: allowlist secret
    calls = []

    def probe(candidate):
        calls.append({purpose: (access.base_url, access.model) for purpose, access in candidate.accesses.items()})
        return ["text", "structured", "vision"]

    with patch("api.ops_config.OpsConfig._model_check", REAL_MODEL_CHECK), patch("product.tenant_models.check_capabilities", probe):
        refused = put(secrets={"PPAP_MODEL_VISION_API_KEY": new_key}, confirm=["PPAP_MODEL_VISION_API_KEY"])
    assert (refused.status_code, refused.json()) == (422, {"error": "model_check_failed", "models": ["text", "vision"]})
    # The check ran on the new configuration, and nothing was stored.
    assert calls and calls[0]["vision"] == ("https://models.example.com/v1", "vision-model")
    assert client.get("/ops/config").json()["revision"]["id"] == 1
    assert new_key not in caplog.text and new_key not in refused.text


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
    classified = {item.name for item in rc.ITEMS} | {name for name, _ in rc.BOOTSTRAP} | rc.RELEASE | rc.DEPRECATED
    assert names - classified == set()
