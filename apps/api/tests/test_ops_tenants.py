"""Enterprises in the back office (#430): admission and its two protections, closing an enterprise, refused sign-ins,
clause reviewers as people, plugins by their ID, an enterprise's entrances, Feishu Project spaces registered and
disabled from the enterprise page, and one timeline of changes. Feishu Project and Feishu are fake; PostgreSQL is real."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from api import _start_feishu_session, create_app
from api.web_contract import OpsChanges, OpsConfig, OpsOperators, OpsSpaceCandidates, OpsSpaces, OpsTenantEntries, OpsTenantSettings, OpsUsageOverview
from fastapi.testclient import TestClient
from product import meego_spaces
from product import runtime_config as rc
from product.db import connect
from product.feishu import UserTokens
from product.fixtures import APP_ID
from product.identity import SESSION_COOKIE
from product.meego import MeegoClient
from product.settings import MeegoConfigurationInstallation, Settings
from product.store.meego import MeegoStore
from pydantic import TypeAdapter

PLUGIN = "MII_TEST"
PLUGIN_SECRET = "plugin-secret-" + "z" * 16  # pragma: allowlist secret
EVENT_TOKEN = "event-token-" + "e" * 16  # pragma: allowlist secret
MEEGO_TENANT = "saas_b"
ADMIN = "u_admin"
DEPLOYED = {
    "PPAP_MODEL_TEXT_BASE_URL": "https://models.example.com/v1",
    "PPAP_MODEL_TEXT_MODEL": "text-model",
    "PPAP_MODEL_TEXT_API_KEY": "sk-text-" + "x" * 24,  # pragma: allowlist secret
    "PPAP_MODEL_VISION_BASE_URL": "https://models.example.com/v1",
    "PPAP_MODEL_VISION_MODEL": "vision-model",
    "PPAP_MODEL_VISION_API_KEY": "sk-vision-" + "y" * 24,  # pragma: allowlist secret
    "PPAP_TENANT_MODEL_ALLOWED_BASE_URLS": "https://models.example.com/v1",
    "FEISHU_AI_ITEM_ID": "ai-item-1",
    "FEISHU_FREE_TRIAL_QUOTA_POINTS": "10000",
    "FEISHU_TRIAL_QUOTA_OVERRIDES": '{"isolated-dev-a": 20000}',
    "PPAP_CURRENT_TENANT_ALLOWLIST": "isolated-dev-a,isolated-dev-b",
    "PPAP_MEEGO_PLUGIN_ID": PLUGIN,
    "PPAP_MEEGO_PLUGIN_SECRET": PLUGIN_SECRET,
    "PPAP_MEEGO_EVENT_TOKENS": json.dumps({PLUGIN: EVENT_TOKEN}),
}


class FeishuProject:
    """The plugin's view of one Feishu Project tenant that belongs to enterprise isolated-dev-b."""

    def __init__(self):
        self.installed = ["A", "B"]
        self.administrators = {"A": [ADMIN], "B": []}
        self.names = {"A": "乙方空间A", "B": "乙方空间B"}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content or b"{}") if request.method == "POST" else {}
        if path == "/open_api/authen/plugin_token":
            assert body == {"plugin_id": PLUGIN, "plugin_secret": PLUGIN_SECRET, "type": 0}
            return httpx.Response(200, json={"data": {"token": "p-token", "expire_time": 7200}, "error": {"code": 0}})
        if not path.startswith("/open_api/"):
            return httpx.Response(404, json={"code": 1})
        assert request.headers["X-Plugin-Token"] == "p-token"
        if path == "/open_api/commercial/tenant":
            assert request.url.params["tenant_key"] == MEEGO_TENANT
            return httpx.Response(200, json={"data": {"tenant": {"tenant_key": MEEGO_TENANT, "tenant_key_lark": "isolated-dev-b", "tenant_name": "乙方项目"}}})
        if path == "/open_api/tenant/projects/install/list":
            return httpx.Response(200, json={"data": {"tenant_key": MEEGO_TENANT, "project_key_list": self.installed}})
        assert request.headers["X-User-Key"] == ADMIN and request.headers["x-auth-mode"] == "1"
        if path == "/open_api/projects/detail":
            project = body["project_keys"][0]
            return httpx.Response(200, json={"data": {project: {"project_key": project, "name": self.names[project], "administrators": self.administrators[project]}}})
        if path == "/open_api/user/query":
            return httpx.Response(200, json={"data": [{"user_key": ADMIN, "name_cn": "空间管理员", "status": "activated"}]})
        if path == "/open_api/A/work_item/all-types":
            return httpx.Response(200, json={"data": [{"type_key": "story", "name": "需求", "is_disable": 2}, {"type_key": "issue", "name": "缺陷", "is_disable": 2}]})
        return httpx.Response(404, json={"err_code": 1})


@pytest.fixture
def ops(auth_store_factory):
    env = {key: value for key, value in os.environ.items() if not key.startswith(("PPAP_", "FEISHU_"))}
    env.update(
        DEPLOYED,
        FEISHU_APP_ID=APP_ID,
        FEISHU_APP_SECRET="secret",
        PPAP_PLATFORM_OPERATORS="isolated-dev-a:ou_alice",
        PPAP_MODEL_CREDENTIAL_ENCRYPTION_KEY=base64.urlsafe_b64encode(hashlib.sha256(b"ops-tenant-tests").digest()).decode("ascii"),
    )
    MeegoClient._tokens.clear()
    with patch.dict(os.environ, env, clear=True):
        settings = Settings()
        store = auth_store_factory(settings)
        store.seed_isolated_dev()
        os.environ.update(
            PPAP_PG_HOST=settings.pg_host,
            PPAP_PG_PORT=str(settings.pg_port),
            PPAP_PG_DATABASE=settings.pg_database,
            PPAP_PG_MIGRATOR_USER=settings.pg_migrator_user,
            PPAP_PG_MIGRATOR_PASSWORD=settings.pg_migrator_password,
        )
        runtime = rc.Runtime(service="api", role="api", environ=dict(os.environ), connect=lambda role: connect(settings, role))
        runtime.prime()
        runtime.attach(settings)
        project = FeishuProject()
        http = httpx.Client(transport=httpx.MockTransport(project))
        client = TestClient(create_app(settings, lambda _s: {"state": "ok"}, lambda _s: {"state": "ok"}, store, http))

        def sign_in(subject: str, channel: str = "web") -> str:
            client.cookies.clear()
            now = datetime.now(timezone.utc)
            raw = store.create_session(store.principal_for_fixture(subject), UserTokens("user-access", "user-refresh", now + timedelta(hours=1), now + timedelta(days=7)), channel=channel)
            if channel == "web":
                client.cookies.set(SESSION_COOKIE, raw)
            return raw

        def put(values=None, secrets=None, confirm=(), revert_to: int | None = None) -> httpx.Response:
            """A change saved, or a revert to `revert_to`, then loaded by the running process as its next check does."""
            base = client.get("/ops/config").json()["revision"]["id"]
            if revert_to is not None:
                saved = client.post("/ops/config/revert", json={"base_revision": base, "target_revision": revert_to})
            else:
                saved = client.put("/ops/config", json={"base_revision": base, "values": values or {}, "secrets": secrets or {}, "confirm_secrets": list(confirm)})
            runtime.poll()
            return saved

        yield client, sign_in, put, store, settings, project
        http.close()
    MeegoClient._tokens.clear()


def _revision(settings) -> rc.Revision:
    with connect(settings, "migrator") as conn:
        found = rc.current(conn)
    assert found is not None
    return found


def test_admission_is_never_emptied_nor_closed_to_an_operators_enterprise(ops):
    client, sign_in, put, store, settings, _ = ops
    sign_in("alice")
    assert put({rc.ALLOWLIST: ""}).json() == {"error": "admission_protected", "reason": "empty"}
    assert put({rc.ALLOWLIST: None}).json() == {"error": "admission_protected", "reason": "empty"}
    assert put({rc.ALLOWLIST: "isolated-dev-b"}).json() == {"error": "admission_protected", "reason": "operators_enterprise"}
    assert put({rc.ALLOWLIST: "isolated-dev-a"}).status_code == 200
    # An operator from a closed enterprise is refused too, until it is opened; the search says so beforehand.
    carol = store.principal_for_fixture("carol")
    found = client.get("/ops/operators/candidates", params={"q": "car"}).json()["people"]
    assert [(row["name"], row["admitted"]) for row in found] == [("carol", False)]
    assert put({rc.OPERATORS: f"{carol.tenant_key}:{carol.subject}"}).json() == {"error": "admission_protected", "reason": "operators_enterprise"}
    assert put({rc.ALLOWLIST: "isolated-dev-a,isolated-dev-b", rc.OPERATORS: f"{carol.tenant_key}:{carol.subject}"}).status_code == 200
    # A revert to a revision without the list would drop it: refused.
    with connect(settings, "migrator") as conn:
        found = rc.current(conn)
        assert found is not None
        dropped = rc.write(conn, found, {name: value for name, value in found.values.items() if name != rc.ALLOWLIST}, found.secrets, author=("alice", "isolated-dev-a", "ou_alice"))
    put({rc.ALLOWLIST: "isolated-dev-a,isolated-dev-b"})
    base = client.get("/ops/config").json()["revision"]["id"]
    refused = client.post("/ops/config/revert", json={"base_revision": base, "target_revision": dropped.id})
    assert refused.json() == {"error": "admission_protected", "reason": "empty"}


def test_closing_an_enterprise_ends_its_sessions_and_its_refused_sign_ins_wait_for_an_operator(ops):
    client, sign_in, put, store, settings, _ = ops
    carol_web = sign_in("carol")
    carol_docs = sign_in("carol", channel="docs")
    client.cookies.set(SESSION_COOKIE, carol_web)
    assert client.get("/me").status_code == 200
    assert client.get("/me", headers={"Authorization": "Bearer " + carol_docs}).status_code == 200
    sign_in("alice")
    tenant = TypeAdapter(OpsTenantSettings).validate_python(client.get("/ops/tenants/isolated-dev-b").json())
    assert (tenant["admitted"], tenant["operators_enterprise"]) == (True, False)
    assert client.get("/ops/tenants/isolated-dev-a").json()["operators_enterprise"] is True
    assert put({rc.ALLOWLIST: "isolated-dev-a"}).status_code == 200
    # Closed: the enterprise's web and Docs add-on sessions end at once, not when they expire.
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE, carol_web)
    assert client.get("/me").status_code == 401
    client.cookies.clear()
    assert client.get("/me", headers={"Authorization": "Bearer " + carol_docs}).status_code == 401
    with connect(settings, "migrator") as conn:
        open_sessions = conn.execute(
            "SELECT count(*) FROM product.sessions s JOIN product.tenants t ON t.id = s.tenant_id WHERE t.external_key = 'isolated-dev-b' AND s.revoked_at IS NULL"
        ).fetchone()[0]
    assert open_sessions == 0
    # A refused Feishu sign-in is kept by enterprise, never who, until the enterprise is admitted.
    now = datetime.now(timezone.utc)
    tokens = UserTokens("a", "r", now + timedelta(hours=1), now + timedelta(days=1))
    for _ in range(2):
        assert _start_feishu_session(store, settings, {"tenant_key": "isolated-dev-b", "subject": "ou_new", "display_name": "新人"}, tokens) is None
    sign_in("alice")
    overview = TypeAdapter(OpsUsageOverview).validate_python(client.get("/ops/usage").json())
    assert [(row["tenant_key"], row["attempts"]) for row in overview["access_requests"]] == [("isolated-dev-b", 2)]
    # A closed enterprise with nothing used and nothing set is listed only there.
    rows = {row["tenant_key"]: row["settings"] for row in overview["tenants"]}
    assert "isolated-dev-b" not in rows and rows["isolated-dev-a"] == {"admitted": True, "quota_points": 20000, "own_model": False, "spaces": 0}
    assert put({rc.ALLOWLIST: "isolated-dev-a,isolated-dev-b"}).status_code == 200
    assert client.get("/ops/usage").json()["access_requests"] == []


def _submission(conn, principal, state: str, work_item: str) -> None:
    """A Feishu Project submission of the enterprise, being prepared or waiting for approval with its task."""
    draft = None
    if state != "preparing":
        draft = str(uuid.uuid4())
        conn.execute("INSERT INTO product.resources (id, tenant_id, kind) VALUES (%s, %s, 'audit_draft')", (draft, principal.tenant_id))
        conn.execute(
            """INSERT INTO product.audit_drafts (id, tenant_id, created_by, status, task_fingerprint, task_day, task_sequence, customer_preference)
               VALUES (%s, %s, %s, 'accepted', %s, current_date, %s, 'UAES')""",
            (draft, principal.tenant_id, principal.user_id, draft, 900 + int(work_item.rsplit("/", 1)[1])),
        )
    conn.execute(
        """INSERT INTO product.meego_submissions (id, tenant_id, draft_id, submitted_by, plugin_id, meego_tenant_key, user_key, object_ref,
             input_revision, confirmation_basis_digest, target_count, state)
           VALUES (%s, %s, %s, %s, %s, 't_b', 'member', %s, %s, %s, %s, %s)""",
        (str(uuid.uuid4()), principal.tenant_id, draft, principal.user_id, PLUGIN, work_item, draft and 1, draft and "digest", draft and 1, state),
    )


def _job(conn, principal, kind: str, status: str) -> None:
    conn.execute("INSERT INTO engine.jobs (id, tenant_id, kind, payload, status) VALUES (%s, %s, %s, '{}', %s)", (str(uuid.uuid4()), principal.tenant_id, kind, status))


def test_before_closing_an_enterprise_its_page_counts_the_work_closing_would_end(ops):
    """O11: the enterprise page lists what closing would end, counted for that enterprise alone: its accepted work not
    finished, its Feishu Project submissions being prepared or waiting for approval, writebacks and notices still to go."""
    client, sign_in, _, store, settings, _ = ops
    alice, carol = store.principal_for_fixture("alice"), store.principal_for_fixture("carol")
    with connect(settings, "migrator") as conn:
        running = str(uuid.uuid4())
        conn.execute("INSERT INTO product.resources (id, tenant_id, kind) VALUES (%s, %s, 'audit_round')", (running, carol.tenant_id))
        conn.execute(
            """INSERT INTO product.audit_rounds (id, tenant_id, created_by, idempotency_key, request_fingerprint, execution)
               VALUES (%s, %s, %s, %s, 'ops-unfinished', 'running')""",
            (running, carol.tenant_id, carol.user_id, running),
        )
        _submission(conn, carol, "preparing", "A/story/1")
        _submission(conn, carol, "waiting", "A/story/2")
        _job(conn, carol, "meego_writeback", "queued")
        _job(conn, carol, "feishu_notification", "queued")
        # What has ended is not counted.
        _job(conn, carol, "meego_writeback", "succeeded")
        _job(conn, carol, "feishu_notification", "succeeded")
        # Another enterprise's work is its own.
        _submission(conn, alice, "waiting", "A/story/3")
        _job(conn, alice, "feishu_notification", "queued")
    sign_in("alice")
    found = {key: TypeAdapter(OpsTenantSettings).validate_python(client.get(f"/ops/tenants/{key}").json())["unfinished"] for key in ("isolated-dev-a", "isolated-dev-b")}
    assert found == {
        "isolated-dev-b": {"work": 1, "submissions": 2, "writebacks": 1, "notifications": 1},
        "isolated-dev-a": {"work": 0, "submissions": 1, "writebacks": 0, "notifications": 1},
    }


def test_a_revert_keeps_what_only_a_rollback_reads(ops):
    client, sign_in, put, _, settings, _ = ops
    static = json.dumps({PLUGIN: [{"meego_tenant_key": MEEGO_TENANT, "project_key": "A", "ppap_tenant_key": "isolated-dev-b"}]})
    with connect(settings, "migrator") as conn:
        found = rc.current(conn)
        assert found is not None
        rc.write(
            conn, found, {**found.values, "FEISHU_FREE_TRIAL_QUOTA_POINTS": "11000", "PPAP_MEEGO_CONFIGURATION_INSTALLATIONS": static}, found.secrets, author=("alice", "isolated-dev-a", "ou_alice")
        )
    sign_in("alice")
    assert put({"FEISHU_FREE_TRIAL_QUOTA_POINTS": "12000"}).status_code == 200
    assert _revision(settings).values["PPAP_MEEGO_CONFIGURATION_INSTALLATIONS"] == static
    reverted = client.post("/ops/config/revert", json={"base_revision": _revision(settings).id, "target_revision": 1}).json()["revision"]
    # Revision 1 has no static registration; the one kept for a rollback stays, and the change does not list it.
    assert [change["name"] for change in reverted["changes"]] == ["FEISHU_FREE_TRIAL_QUOTA_POINTS"]
    assert _revision(settings).values["PPAP_MEEGO_CONFIGURATION_INSTALLATIONS"] == static
    assert "PPAP_MEEGO_CONFIGURATION_INSTALLATIONS" not in {item["name"] for item in client.get("/ops/config").json()["items"]}


def _as_the_previous_version_reads(settings) -> dict:
    """The current revision read the way the version before #430 reads it: each value, and each sealed secret as one whole
    value from either column, with the static registration and the plugin maps parsed as that version parses them."""
    found = _revision(settings)
    key = rc.encryption_key(os.environ)
    env = {**found.values, **{name: rc.unseal(key, name, sealed) for name, sealed in found.secrets.items()}}
    static = {
        plugin: sorted((space.project_key, space.meego_tenant_key, space.ppap_tenant_key, sorted(space.work_item_type_keys)) for space in spaces)
        for plugin, spaces in TypeAdapter(dict[str, list[MeegoConfigurationInstallation]]).validate_json(env.get("PPAP_MEEGO_CONFIGURATION_INSTALLATIONS") or "{}").items()
    }
    return {
        "static": static,
        "plugin_id": env.get("PPAP_MEEGO_PLUGIN_ID"),
        "plugin_secret": env.get("PPAP_MEEGO_PLUGIN_SECRET"),
        "plugins": json.loads(env.get("PPAP_MEEGO_PLUGINS") or "{}"),
        "event_tokens": json.loads(env.get("PPAP_MEEGO_EVENT_TOKENS") or "{}"),
        "reviewers": env.get(rc.CLAUSE_REVIEWERS),
    }


def test_writes_keep_what_the_previous_version_reads(ops):
    """O12: after this version changes plugin secrets (each plugin's, the default one's among them), event tokens, adds and
    removes clause reviewers, changes a value and reverts, the version before #430 reads the static registration as
    migrated and the plugin credentials and reviewers as now current."""
    client, sign_in, put, store, settings, _ = ops
    static = json.dumps({PLUGIN: [{"meego_tenant_key": MEEGO_TENANT, "project_key": "A", "ppap_tenant_key": "isolated-dev-b"}]})
    with connect(settings, "migrator") as conn:
        found = rc.current(conn)
        assert found is not None
        rc.write(
            conn, found, {**found.values, "FEISHU_FREE_TRIAL_QUOTA_POINTS": "11000", "PPAP_MEEGO_CONFIGURATION_INSTALLATIONS": static}, found.secrets, author=("alice", "isolated-dev-a", "ou_alice")
        )
    migrated = _as_the_previous_version_reads(settings)["static"]
    sign_in("alice")
    # The static registration stays in the revision for a rollback; this version serves only the new table's spaces.
    assert meego_spaces.registrations(store, PLUGIN) == [] and client.get("/ops/meego-spaces").json()["spaces"] == []
    bob = store.principal_for_fixture("bob")
    other_secret, other_token = "plugin-secret-" + "q" * 16, "event-token-" + "r" * 16  # pragma: allowlist secret
    body = {"base_revision": _revision(settings).id, "plugin_id": "MII_OTHER", "secret": other_secret, "event_token": other_token}
    assert client.post("/ops/config/plugins", json={**body, "confirm_secrets": ["PPAP_MEEGO_PLUGINS", "PPAP_MEEGO_EVENT_TOKENS"]}).status_code == 200
    carol = store.principal_for_fixture("carol")
    assert put(secrets={rc.CLAUSE_REVIEWERS: f"{bob.tenant_key}:{bob.subject},{carol.tenant_key}:{carol.subject}"}).status_code == 200
    assert put({"FEISHU_FREE_TRIAL_QUOTA_POINTS": "12000"}).status_code == 200
    base = _revision(settings).id
    assert client.post("/ops/config/revert", json={"base_revision": base, "target_revision": base - 1}).status_code == 200
    # One plugin at a time, as the back office changes them: the default plugin's own secret.
    new_default = "plugin-secret-new-" + "n" * 12  # pragma: allowlist secret
    body = {"base_revision": _revision(settings).id, "plugin_id": PLUGIN, "secret": new_default}
    asked = client.post("/ops/config/plugins", json=body).json()
    assert asked["error"] == "secret_confirmation_required"
    # Confirmed per plugin, the way the change log reads it.
    assert [(part["plugin_id"], part["part"], part["after"]) for part in asked["plugins"]] == [(PLUGIN, "secret", rc.fingerprint(new_default))]
    assert client.post("/ops/config/plugins", json={**body, "confirm_secrets": asked["names"]}).status_code == 200
    assert put(secrets={rc.CLAUSE_REVIEWERS: f"{carol.tenant_key}:{carol.subject}"}).status_code == 200
    read = _as_the_previous_version_reads(settings)
    assert read == {
        "static": migrated,
        "plugin_id": PLUGIN,
        "plugin_secret": new_default,
        "plugins": {"MII_OTHER": other_secret},
        "event_tokens": {PLUGIN: EVENT_TOKEN, "MII_OTHER": other_token},
        "reviewers": f"{carol.tenant_key}:{carol.subject}",
    }
    # The two sealed columns keep each item where the previous version looks for it.
    with connect(settings, "migrator") as conn:
        shared, api_only = conn.execute("SELECT config_secrets, api_secrets FROM product.config_revisions ORDER BY id DESC LIMIT 1").fetchone()
    assert {"PPAP_MEEGO_PLUGINS", "PPAP_MEEGO_EVENT_TOKENS", rc.CLAUSE_REVIEWERS} <= set(api_only) and not {"PPAP_MEEGO_PLUGINS", rc.CLAUSE_REVIEWERS} & set(shared)


def test_clause_reviewers_are_people_kept_in_the_back_office_and_plugins_show_by_their_id(ops):
    client, sign_in, put, store, settings, _ = ops
    sign_in("alice")
    bob = store.principal_for_fixture("bob")
    found = TypeAdapter(OpsConfig).validate_python(client.get("/ops/config").json())
    assert found["plugins"] == [{"plugin_id": PLUGIN, "default": True, "secret_fingerprint": rc.fingerprint(PLUGIN_SECRET), "event_token_fingerprint": rc.fingerprint(EVENT_TOKEN)}]
    candidates = client.get("/ops/operators/candidates", params={"q": "bo", "list": "reviewers"}).json()["people"]
    assert [row["identity"] for row in candidates] == [f"{bob.tenant_key}:{bob.subject}"]
    # A list of people needs no second confirmation, and only someone who signed in to PPAP may be added.
    assert put(secrets={rc.CLAUSE_REVIEWERS: "isolated-dev-b:ou_nobody"}).json() == {"error": "config_invalid", "names": [rc.CLAUSE_REVIEWERS]}
    saved = put(secrets={rc.CLAUSE_REVIEWERS: f"{bob.tenant_key}:{bob.subject}"})
    assert saved.status_code == 200, saved.text
    listed = TypeAdapter(OpsOperators).validate_python(client.get("/ops/operators").json())
    assert [(row["name"], row["fallback"]) for row in listed["reviewers"]] == [("bob", False)]
    assert client.get("/ops/operators/candidates", params={"q": "bo", "list": "reviewers"}).json()["people"] == []
    # Stored as versions before #430 read it: sealed, and only where the API reads.
    with connect(settings, "migrator") as conn:
        shared, api_only = conn.execute("SELECT config_secrets, api_secrets FROM product.config_revisions ORDER BY id DESC LIMIT 1").fetchone()
    assert rc.CLAUSE_REVIEWERS not in shared and rc.CLAUSE_REVIEWERS in api_only
    assert settings.clause_reviewers == f"{bob.tenant_key}:{bob.subject}"
    # The timeline names who was added, never an identity alone.
    timeline = TypeAdapter(OpsChanges).validate_python(client.get("/ops/changes").json())
    added = next(item for entry in timeline["entries"] if entry["kind"] == "config" for item in entry["items"] if item["type"] == "people")
    assert added == {"type": "people", "list": "reviewers", "added": [f"{bob.tenant_key}:{bob.subject}"], "removed": []}
    assert timeline["people"][f"{bob.tenant_key}:{bob.subject}"]["name"] == "bob"


def test_each_plugin_is_changed_alone_and_one_serving_spaces_is_kept(ops):
    client, sign_in, _, store, settings, project = ops
    sign_in("alice")

    def change(**body) -> httpx.Response:
        base = client.get("/ops/config").json()["revision"]["id"]
        sent = client.post("/ops/config/plugins", json={"base_revision": base, **body})
        if sent.json().get("error") == "secret_confirmation_required":
            sent = client.post("/ops/config/plugins", json={"base_revision": base, **body, "confirm_secrets": sent.json()["names"]})
        return sent

    other, other_secret, other_token = "MII_OTHER", "other-secret-" + "o" * 12, "other-token-" + "t" * 12  # pragma: allowlist secret
    assert change(plugin_id=other).json() == {"error": "plugin_secret_required"}
    assert change(plugin_id=other, secret=other_secret).status_code == 200
    assert change(plugin_id=other, event_token=other_token).status_code == 200
    # The default plugin's secret and event token stay what they were through both changes.
    plugins = {row["plugin_id"]: row for row in TypeAdapter(OpsConfig).validate_python(client.get("/ops/config").json())["plugins"]}
    assert plugins[PLUGIN] == {"plugin_id": PLUGIN, "default": True, "secret_fingerprint": rc.fingerprint(PLUGIN_SECRET), "event_token_fingerprint": rc.fingerprint(EVENT_TOKEN)}
    assert plugins[other] == {"plugin_id": other, "default": False, "secret_fingerprint": rc.fingerprint(other_secret), "event_token_fingerprint": rc.fingerprint(other_token)}
    # The timeline says which plugin's secret or event token changed, never the stored maps.
    changed = [item for entry in client.get("/ops/changes").json()["entries"] if entry["kind"] == "config" for item in entry["items"]]
    assert {"type": "plugin", "plugin_id": other, "part": "event_token", "before": None, "after": rc.fingerprint(other_token)} in changed
    assert {"type": "plugin", "plugin_id": other, "part": "secret", "before": None, "after": rc.fingerprint(other_secret)} in changed
    assert not [item for item in changed if item.get("name") in ("PPAP_MEEGO_PLUGINS", "PPAP_MEEGO_EVENT_TOKENS")]
    new_default = "plugin-secret-new-" + "n" * 12  # pragma: allowlist secret
    assert change(plugin_id=PLUGIN, secret=new_default).status_code == 200
    assert _as_the_previous_version_reads(settings)["plugin_secret"] == new_default
    assert change(plugin_id=PLUGIN, remove=True).json() == {"error": "plugin_default_kept"}
    # Another plugin made the default: each keeps its own secret and event token (so no secret to confirm), and the
    # plugin items change only here.
    base = client.get("/ops/config").json()["revision"]["id"]
    assert client.post("/ops/config/plugins", json={"base_revision": base, "plugin_id": other, "make_default": True}).status_code == 200
    plugins = {row["plugin_id"]: row for row in client.get("/ops/config").json()["plugins"]}
    assert plugins[other] == {"plugin_id": other, "default": True, "secret_fingerprint": rc.fingerprint(other_secret), "event_token_fingerprint": rc.fingerprint(other_token)}
    assert plugins[PLUGIN] == {"plugin_id": PLUGIN, "default": False, "secret_fingerprint": rc.fingerprint(new_default), "event_token_fingerprint": rc.fingerprint(EVENT_TOKEN)}
    moved = _as_the_previous_version_reads(settings)
    assert (moved["plugin_id"], moved["plugin_secret"], moved["plugins"]) == (other, other_secret, {PLUGIN: new_default})
    # Reverting past both: the plugin whose secret changes back is confirmed, the default moving back is no secret.
    base = client.get("/ops/config").json()["revision"]["id"]
    asked = client.post("/ops/config/revert", json={"base_revision": base, "target_revision": base - 2}).json()
    assert asked["error"] == "secret_confirmation_required" and [(part["plugin_id"], part["part"]) for part in asked["plugins"]] == [(PLUGIN, "secret")]
    base = client.get("/ops/config").json()["revision"]["id"]
    assert client.put("/ops/config", json={"base_revision": base, "secrets": {"PPAP_MEEGO_PLUGIN_ID": PLUGIN}}).json() == {"error": "config_name_unknown", "names": ["PPAP_MEEGO_PLUGIN_ID"]}
    assert change(plugin_id="MII_TYPO", make_default=True).json() == {"error": "not_found"}
    assert change(plugin_id=PLUGIN, make_default=True).status_code == 200
    with connect(settings, "migrator") as conn:
        conn.execute(
            "INSERT INTO product.meego_spaces (plugin_id, project_key, meego_tenant_key, ppap_tenant_key, enabled_at) VALUES (%s, 'X', 't_x', 'isolated-dev-b', now())",
            (other,),
        )
    assert change(plugin_id=other, remove=True).json() == {"error": "plugin_serving_spaces"}
    with connect(settings, "migrator") as conn:
        conn.execute("UPDATE product.meego_spaces SET disabled_at = now(), disabled_by = 'operator' WHERE plugin_id = %s", (other,))
    assert change(plugin_id=other, remove=True).status_code == 200
    previous = _as_the_previous_version_reads(settings)
    assert previous["plugins"] == {} and previous["event_tokens"] == {PLUGIN: EVENT_TOKEN}
    assert other_secret not in client.get("/ops/changes").text


def test_an_enterprise_without_a_name_is_told_apart_and_shows_what_it_used(ops):
    client, sign_in, _, _, _, _ = ops
    sign_in("carol")
    sign_in("alice")
    found = client.get("/ops/tenants/isolated-dev-b").json()
    assert found["free_used"] is None or found["free_used"] >= 0
    # No Feishu name is read in tests: the enterprise is told apart by who signed in.
    rows = {row["tenant_key"]: row for row in client.get("/ops/usage").json()["tenants"]}
    assert rows["isolated-dev-b"]["name"] is None and rows["isolated-dev-b"]["hint"] == "carol 登录过"
    # The overviews tell it apart the same way.
    assert client.get("/ops/tenant-models").json()["hints"]["isolated-dev-b"] == "carol 登录过"


def test_entries_show_who_signs_in_by_channel(ops):
    client, sign_in, _, _, _, _ = ops
    sign_in("carol")
    sign_in("carol", channel="docs")
    sign_in("alice")
    entries = TypeAdapter(OpsTenantEntries).validate_python(client.get("/ops/tenants/isolated-dev-b/entries").json())
    carol = next(row for row in entries["feishu"] if row["name"] == "carol")
    assert sorted(carol["channels"]) == ["docs", "web"] and carol["first_at"] and carol["last_at"]
    assert entries["spaces"] == [] and entries["members"] == []
    assert client.get("/ops/tenants/not a key/entries").status_code == 404


def test_entries_list_only_this_enterprise_with_its_members_and_first_sign_in(ops):
    client, sign_in, _, store, settings, _ = ops
    sign_in("carol")
    sign_in("alice")
    own, other = store.principal_for_fixture("alice").tenant_key, store.principal_for_fixture("carol").tenant_key
    member, gone = store.upsert_meego_member(own, PLUGIN, "member-a", "王工"), store.upsert_meego_member(own, PLUGIN, "member-gone", "李工")
    with connect(settings, "migrator") as conn:
        conn.execute("INSERT INTO product.meego_spaces (plugin_id, project_key, meego_tenant_key, ppap_tenant_key, enabled_at) VALUES (%s, 'PA', 't_a', %s, now())", (PLUGIN, own))
        for principal, key, revoked in ((member, "member-a", None), (gone, "member-gone", datetime.now(timezone.utc))):
            conn.execute(
                "INSERT INTO product.meego_bindings (plugin_id, meego_tenant_key, user_key, meego_name, user_id, tenant_id, revoked_at) VALUES (%s, 't_a', %s, %s, %s, %s, %s)",
                (PLUGIN, key, principal.display_name or key, principal.user_id, principal.tenant_id, revoked),
            )
        # A sign-in kept from before carol's identity was made: it is her first.
        carol = store.principal_for_fixture("carol")
        conn.execute("UPDATE product.sessions SET created_at = created_at - interval '2 days' WHERE user_id = %s", (carol.user_id,))
        earliest = conn.execute("SELECT min(created_at) FROM product.sessions WHERE user_id = %s", (carol.user_id,)).fetchone()[0]
    # A later sign-in on another channel: the first is still the earliest, not the identity's making or the latest.
    sign_in("carol", channel="docs")
    sign_in("alice")
    theirs = TypeAdapter(OpsTenantEntries).validate_python(client.get(f"/ops/tenants/{other}/entries").json())
    assert theirs["spaces"] == [] and theirs["members"] == [] and [row["name"] for row in theirs["feishu"]] == ["carol"]
    assert datetime.fromisoformat(theirs["feishu"][0]["first_at"]) == earliest
    ours = TypeAdapter(OpsTenantEntries).validate_python(client.get(f"/ops/tenants/{own}/entries").json())
    # Members are the enterprise's Feishu Project bindings still in force, never its Feishu app sign-ins.
    assert client.get("/ops/meego-spaces").json()["hints"] == {own: "alice 登录过"}
    assert [space["project_key"] for space in ours["spaces"]] == ["PA"] and [row["name"] for row in ours["members"]] == [member.display_name or "member-a"]
    assert "carol" not in [row["name"] for row in ours["feishu"]]


def test_an_operator_registers_a_space_found_through_whoever_opened_the_plugin_and_disables_it(ops):
    client, sign_in, put, store, settings, project = ops
    sign_in("alice")
    empty = TypeAdapter(OpsSpaceCandidates).validate_python(client.get("/ops/tenants/isolated-dev-b/meego-candidates").json())
    # Nobody of this enterprise has opened the plugin yet: none of its Feishu Project tenants is known.
    assert empty == {"spaces": [], "unreadable_tenants": 0}
    MeegoStore(store).record_entry_attempt(PLUGIN, MEEGO_TENANT, ADMIN)
    found = TypeAdapter(OpsSpaceCandidates).validate_python(client.get("/ops/tenants/isolated-dev-b/meego-candidates").json())
    by_key = {space["project_key"]: space for space in found["spaces"]}
    assert by_key["A"] == {
        "plugin_id": PLUGIN,
        "project_key": "A",
        "project_name": "乙方空间A",
        "meego_tenant_key": MEEGO_TENANT,
        "meego_tenant_name": "乙方项目",
        "admin_found": True,
        "types": [{"key": "story", "name": "需求"}, {"key": "issue", "name": "缺陷"}],
        "prior_approvals": False,
    }
    assert by_key["B"]["admin_found"] is False and by_key["B"]["project_name"] == "乙方空间B"
    # Another enterprise's page never lists this tenant's spaces.
    assert client.get("/ops/tenants/isolated-dev-a/meego-candidates").json()["spaces"] == []

    register = {"tenant_key": "isolated-dev-b", "plugin_id": PLUGIN, "project_key": "A"}
    assert client.post("/ops/meego-spaces", json={**register, "project_key": "B"}).json() == {"error": "space_admin_not_found"}
    assert client.post("/ops/meego-spaces", json={**register, "tenant_key": "isolated-dev-a"}).json() == {"error": "space_not_found"}
    assert client.post("/ops/meego-spaces", json={**register, "work_item_type_keys": ["epic"]}).json() == {"error": "invalid_work_item_type"}
    saved = client.post("/ops/meego-spaces", json={**register, "work_item_type_keys": ["story"]})
    assert saved.json() == {"registered": True}
    assert [(row["action"], row["subject"]) for row in client.get("/receipts").json()["receipts"]][:1] == [("登记飞书项目空间", "运营后台")]
    listed = TypeAdapter(OpsSpaces).validate_python(client.get("/ops/meego-spaces").json())["spaces"]
    assert [(row["tenant_key"], row["project_name"], row["meego_tenant_name"], row["work_item_type_keys"], row["state"]) for row in listed] == [
        ("isolated-dev-b", "乙方空间A", "乙方项目", ["story"], "active")
    ]
    # Types read by the names Feishu Project gave them; the space and its tenant by key for checking with a customer.
    assert (listed[0]["work_item_type_names"], listed[0]["project_key"], listed[0]["meego_tenant_key"]) == ({"story": "需求"}, "A", MEEGO_TENANT)
    assert listed[0]["enabled_at"] is not None
    assert [space["project_key"] for space in client.get("/ops/tenants/isolated-dev-b/meego-candidates").json()["spaces"]] == ["B"]
    assert client.get("/ops/tenants/isolated-dev-b").json()["spaces"] == 1

    assert client.post("/ops/meego-spaces/disable", json={"plugin_id": PLUGIN, "project_key": "B"}).json() == {"error": "space_not_registered"}
    assert client.post("/ops/meego-spaces/disable", json={"plugin_id": PLUGIN, "project_key": "A"}).json() == {"disabled": True}
    assert TypeAdapter(OpsSpaces).validate_python(client.get("/ops/meego-spaces").json())["spaces"][0]["state"] == "disabled"
    timeline = TypeAdapter(OpsChanges).validate_python(client.get("/ops/changes", params={"tenant": "isolated-dev-b"}).json())
    spaces = [(entry["action"], entry["author"], entry["project_name"], entry["work_item_type_names"]) for entry in timeline["entries"] if entry["kind"] == "space"]
    assert spaces == [("disabled", "alice", "乙方空间A", None), ("registered", "alice", "乙方空间A", {"story": "需求"})]
    # A disabled space is offered for registration again.
    offered = {space["project_key"]: space for space in client.get("/ops/tenants/isolated-dev-b/meego-candidates").json()["spaces"]}
    assert (offered["A"]["admin_found"], offered["A"]["prior_approvals"]) == (True, False)

    # A closed enterprise cannot be given a space.
    assert put({rc.ALLOWLIST: "isolated-dev-a"}).status_code == 200
    assert client.post("/ops/meego-spaces", json=register).json() == {"error": "enterprise_not_allowed"}
    # Opened again, the space is registered without choosing a type: any type, chosen in the plugin.
    assert put({rc.ALLOWLIST: "isolated-dev-a,isolated-dev-b"}).status_code == 200
    assert client.post("/ops/meego-spaces", json=register).json() == {"registered": True}
    listed = TypeAdapter(OpsSpaces).validate_python(client.get("/ops/meego-spaces").json())["spaces"]
    assert [(row["project_key"], row["state"], row["work_item_type_keys"]) for row in listed] == [("A", "active", [])]


def test_a_carried_over_space_ends_when_uninstalled_and_a_late_removal_spares_its_new_registration(ops):
    """O12: the release carries a registration over without a start. Feishu Project's removal ends it as any other; once
    registered again in the back office it starts then, and the removal of the carried-over one, seen late, spares it."""
    client, sign_in, _, store, settings, _ = ops
    with connect(settings, "migrator") as conn:
        conn.execute(
            "INSERT INTO product.meego_spaces (plugin_id, project_key, meego_tenant_key, ppap_tenant_key) VALUES (%s, 'A', %s, 'isolated-dev-b')",
            (PLUGIN, MEEGO_TENANT),
        )
    carried = meego_spaces.Registration(project_key="A", meego_tenant_key=MEEGO_TENANT, ppap_tenant_key="isolated-dev-b")
    meego_spaces.record_removal(store, PLUGIN, carried)
    sign_in("alice")
    listed = TypeAdapter(OpsSpaces).validate_python(client.get("/ops/meego-spaces").json())["spaces"]
    assert [(row["project_key"], row["state"], row["enabled_at"]) for row in listed] == [("A", "uninstalled", None)]
    MeegoStore(store).record_entry_attempt(PLUGIN, MEEGO_TENANT, ADMIN)
    assert client.post("/ops/meego-spaces", json={"tenant_key": "isolated-dev-b", "plugin_id": PLUGIN, "project_key": "A"}).json() == {"registered": True}
    meego_spaces.record_removal(store, PLUGIN, carried)
    again = TypeAdapter(OpsSpaces).validate_python(client.get("/ops/meego-spaces").json())["spaces"]
    assert [(row["project_key"], row["state"]) for row in again] == [("A", "active")] and again[0]["enabled_at"] is not None


def test_the_timeline_of_one_enterprise_shows_only_what_changed_for_it(ops):
    client, sign_in, put, _, _, _ = ops
    sign_in("alice")
    assert put({rc.OVERRIDES: '{"isolated-dev-a": 20000, "isolated-dev-b": 30000}'}).status_code == 200
    assert put({"FEISHU_FREE_TRIAL_QUOTA_POINTS": "12000"}).status_code == 200
    mine = TypeAdapter(OpsChanges).validate_python(client.get("/ops/changes", params={"tenant": "isolated-dev-b"}).json())
    assert [entry["items"] for entry in mine["entries"] if entry["kind"] == "config"] == [[{"type": "quota", "tenant_key": "isolated-dev-b", "before": None, "after": 30000}]]
    everything = client.get("/ops/changes").json()["entries"]
    assert [item["type"] for entry in everything if entry["kind"] == "config" for item in entry["items"]][:2] == ["value", "quota"]
    assert client.get("/ops/changes", params={"tenant": "not a key"}).status_code == 404


def test_closing_and_opening_admission_each_leave_a_record_of_that_enterprise(ops):
    """O11: each change of admission is one record by its author naming the enterprise closed or opened, on that
    enterprise's timeline and not on another's."""
    client, sign_in, put, _, _, _ = ops
    sign_in("carol")
    sign_in("alice")
    assert put({rc.ALLOWLIST: "isolated-dev-a"}).status_code == 200
    assert put({rc.ALLOWLIST: "isolated-dev-a,isolated-dev-b"}).status_code == 200
    mine = TypeAdapter(OpsChanges).validate_python(client.get("/ops/changes", params={"tenant": "isolated-dev-b"}).json())
    assert [(entry["author"], entry["items"]) for entry in mine["entries"] if entry["kind"] == "config"] == [
        ("alice", [{"type": "admission", "opened": ["isolated-dev-b"], "closed": []}]),
        ("alice", [{"type": "admission", "opened": [], "closed": ["isolated-dev-b"]}]),
    ]
    # Named as the enterprise is told apart elsewhere: without a Feishu name in tests, by who signed in from it.
    assert "isolated-dev-b" in mine["tenants"] and mine["hints"]["isolated-dev-b"] == "carol 登录过"
    theirs = client.get("/ops/changes", params={"tenant": "isolated-dev-a"}).json()["entries"]
    assert [item for entry in theirs if entry["kind"] == "config" for item in entry["items"] if item["type"] == "admission"] == []


def test_an_enterprises_own_free_points_are_loaded_in_place_and_reverted_the_same_way(ops, seed_usage_event_factory):
    """O4: an enterprise's own free points changed from T to T+1 are loaded by the running process in place: its usage
    page and its settings read T+1, every other enterprise's stay, nothing else in the configuration changes and the
    instance is the same one reporting the new revision. Reverting to the previous revision brings T back the same way.
    Neither charges anything: what the enterprise used and its usage records stay as they were."""
    client, sign_in, put, store, settings, _ = ops
    seed_usage_event_factory(store, store.principal_for_fixture("alice"), "ai-item-1", 500, True, "none")

    def free_totals() -> tuple[int, int]:
        """Each enterprise's free points as its own usage page states them: isolated-dev-a's, then isolated-dev-b's."""
        found = []
        for subject in ("alice", "carol"):
            sign_in(subject)
            found.append(client.get("/audit-usage").json()["summary"]["free_total"]["value"])
        sign_in("alice")
        return found[0], found[1]

    def spent() -> tuple:
        """What isolated-dev-a used: its free points used as the back office reads them, and its usage records."""
        with connect(settings, "migrator") as conn:
            records = conn.execute(
                "SELECT count(*), coalesce(sum(u.consumed_points), 0) FROM product.usage_events u JOIN product.tenants t ON t.id = u.tenant_id WHERE t.external_key = 'isolated-dev-a'"
            ).fetchone()
        return client.get("/ops/tenants/isolated-dev-a").json()["free_used"], tuple(records)

    def own_points() -> dict:
        """Each enterprise's own and shared free points as its page in the back office reads them."""
        found = {key: client.get(f"/ops/tenants/{key}").json() for key in ("isolated-dev-a", "isolated-dev-b")}
        return {key: (row["quota_points"], row["shared_quota_points"]) for key, row in found.items()}

    def listed() -> dict:
        """The free points of every enterprise the back office lists."""
        return {row["tenant_key"]: row["settings"]["quota_points"] for row in client.get("/ops/usage").json()["tenants"]}

    def instances() -> dict:
        return {(row["pod"], row["container"], row["started_at"]): row["revision"] for row in client.get("/ops/config").json()["instances"]}

    start = _revision(settings)
    assert free_totals() == (20000, 10000)
    assert own_points() == {"isolated-dev-a": (20000, 10000), "isolated-dev-b": (None, 10000)}
    others = listed()
    assert others.pop("isolated-dev-a") == 20000
    used = spent()
    assert used == (500, (1, 500))

    assert put({rc.OVERRIDES: '{"isolated-dev-a": 20001}'}).status_code == 200
    changed = _revision(settings)
    assert {name: value for name, value in changed.values.items() if name != rc.OVERRIDES} == {name: value for name, value in start.values.items() if name != rc.OVERRIDES}
    assert free_totals() == (20001, 10000)
    assert own_points() == {"isolated-dev-a": (20001, 10000), "isolated-dev-b": (None, 10000)}
    assert listed() == {**others, "isolated-dev-a": 20001}
    assert spent() == used
    running = instances()
    assert running and set(running.values()) == {changed.id}
    record = client.get("/ops/changes", params={"tenant": "isolated-dev-a"}).json()["entries"][0]
    assert (record["author"], record["items"]) == ("alice", [{"type": "quota", "tenant_key": "isolated-dev-a", "before": 20000, "after": 20001}])

    assert put(revert_to=start.id).status_code == 200
    back = _revision(settings)
    assert back.values == start.values and back.id > changed.id
    assert free_totals() == (20000, 10000)
    assert own_points() == {"isolated-dev-a": (20000, 10000), "isolated-dev-b": (None, 10000)}
    assert listed() == {**others, "isolated-dev-a": 20000}
    assert spent() == used
    assert instances() == dict.fromkeys(running, back.id)
    record = client.get("/ops/changes", params={"tenant": "isolated-dev-a"}).json()["entries"][0]
    assert (record["author"], record["reverted_to"], record["items"]) == ("alice", start.id, [{"type": "quota", "tenant_key": "isolated-dev-a", "before": 20001, "after": 20000}])
