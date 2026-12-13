"""Meego plugin host: registered spaces, space configuration and the Feishu Project boundary."""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, Lock
from typing import Any

import httpx
import pytest
from api import create_app
from audit.models import EvidenceSource, FileSpan
from audit.proofs import ClauseProof, Met, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated
from fastapi.testclient import TestClient
from product.feishu import UserTokens
from product.identity import SESSION_COOKIE
from product.meego import MeegoClient
from product.settings import Settings

PLUGIN = "MII_TEST"
CUSTOMER_PLUGIN = "MII_CUSTOMER"


@pytest.fixture(autouse=True)
def _fresh_plugin_tokens():
    MeegoClient._tokens.clear()
    yield
    MeegoClient._tokens.clear()


def settings_for(**extra) -> Settings:
    configured: dict[str, Any] = {
        "feishu_app_id": "meego-test-app",
        "feishu_app_secret": "meego-test-secret",
        "meego_plugin_id": PLUGIN,
        "meego_plugin_secret": "plugin-secret",
        **extra,
    }
    return Settings(**configured)


# Real Meego attachment uids are ~150 characters of base64url with padding.
FILE_UID = ("bCJAK4e1-x_Q=" * 12)[:152]


class FakeMeego:
    """Only the Meego OpenAPI boundary is fake; PostgreSQL and the Product API are real."""

    def __init__(self, enterprise: str = ""):
        self.tenant = "saas_" + uuid.uuid4().hex
        # The enterprise a registration names for this tenant's space.
        self.enterprise = enterprise
        self.user_key = str(uuid.uuid4().int)[:19]
        self.user_status = "activated"
        self.downloads = 0
        self.files = [{"uid": FILE_UID, "name": "PFMEA.xlsx", "size": "12KB", "type": "application/vnd.ms-excel"}]
        # Which app's token each auth-code exchange used.
        self.code_tokens: list[str | None] = []
        self.deny_work_item = False
        self.plugin_token = "p-token"
        # People of the space other than the one acting now: PPAP may read a work item as them while they are away.
        self.others: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content or b"{}") if request.method == "POST" and "json" in request.headers.get("content-type", "") else {}
        # Acting as a person always asks Feishu Project for strict per-person read checks.
        assert not request.headers.get("X-User-Key") or request.headers.get("x-auth-mode") == "1"
        if path == "/open_api/authen/plugin_token":
            if body.get("plugin_id") == CUSTOMER_PLUGIN and body.get("plugin_secret") != "customer-secret":
                return httpx.Response(200, json={"data": {}, "error": {"code": 10002, "msg": "bad secret"}})
            token = "c-token" if body.get("plugin_id") == CUSTOMER_PLUGIN else "p-token"
            return httpx.Response(200, json={"data": {"token": token, "expire_time": 7200}, "error": {"code": 0}})
        if path == "/open_api/authen/user_plugin_token":
            self.code_tokens.append(request.headers.get("X-Plugin-Token"))
            if body.get("code") != "good-code":
                return httpx.Response(200, json={"data": {}, "error": {"code": 20006, "msg": "bad code"}})
            return httpx.Response(200, json={"data": {"token": "u-token", "user_key": self.user_key, "saas_tenant_key": self.tenant}, "error": {"code": 0}})
        assert request.headers.get("X-Plugin-Token") == self.plugin_token
        if path == "/open_api/user/query":
            return httpx.Response(200, json={"err_code": 0, "data": [{"user_key": self.user_key, "name_cn": "飞书项目用户", "status": self.user_status, "out_id": "on_x"}]})
        if path.endswith("/work_item/story/query"):
            assert request.headers.get("X-User-Key") in {self.user_key, *self.others}
            if self.deny_work_item:
                return httpx.Response(403, json={"err_code": 30005})
            fields = [{"field_key": "field_files", "field_type_key": "multi_file", "field_alias": "", "field_name": "附件", "field_value": self.files}]
            return httpx.Response(200, json={"err_code": 0, "data": [{"id": 42, "name": "PPAP 交付", "fields": fields}]})
        if path.endswith("/field/all"):
            fields = [
                {"field_key": "priority", "field_type_key": "select", "field_name": "优先级", "options": [{"label": "P0", "value": "0"}]},
                {"field_key": "field_files", "field_alias": "", "field_type_key": "multi_file", "field_name": "附件"},
            ]
            return httpx.Response(200, json={"err_code": 0, "data": fields})
        if path.endswith("/file/download"):
            self.downloads += 1
            return httpx.Response(200, content=b"workbook bytes", headers={"Content-Type": "application/octet-stream"})
        return httpx.Response(404, json={"err_code": 404})


def feishu_login(store, tenant_key: str, name: str = "owner"):
    principal = store.upsert_feishu_identity(tenant_key, name + "-" + uuid.uuid4().hex[:6], name)
    now = datetime.now(timezone.utc)
    tokens = UserTokens("user-access-" + name, "user-refresh-" + name, now + timedelta(hours=1), now + timedelta(days=1))
    return principal, store.create_session(principal, tokens)


def test_meego_routes_are_off_without_configuration(auth_store_factory):
    store = auth_store_factory(Settings(feishu_app_id="meego-off"), reset=False, role="api")
    principal, browser = feishu_login(store, "meego-off-" + uuid.uuid4().hex)
    with httpx.Client(transport=httpx.MockTransport(FakeMeego())) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        assert client.post("/integrations/meego/session", json={"code": "good-code"}).json()["error"] == "meego_disabled"
        assert client.get("/audit-tasks", headers={"Authorization": "Bearer anything"}).status_code == 401
        client.cookies.set(SESSION_COOKIE, browser)
        assert client.get("/audit-tasks", headers={"Authorization": "Bearer ignored"}).status_code == 200


@pytest.mark.parametrize("code", [1000052062, 1000052063, 30005])
def test_another_or_unknown_space_reads_as_no_access_not_a_service_fault(code):
    from product.meego import MeegoError, work_item

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/open_api/authen/plugin_token":
            return httpx.Response(200, json={"data": {"token": "p-token", "expire_time": 7200}, "error": {"code": 0}})
        return httpx.Response(400, json={"err_code": code, "err_msg": "no"})

    with httpx.Client(transport=httpx.MockTransport(reply)) as http:
        client = MeegoClient(http, settings_for())
        with pytest.raises(MeegoError) as caught:
            client.work_item_files("u1", work_item("other_space", "story", "42"), {})
    assert caught.value.code == "meego_access_denied"


def test_plugin_settings_list_the_default_plugin_first_and_only_those_with_a_secret():
    settings = settings_for(meego_plugins={CUSTOMER_PLUGIN: "customer-secret", "MII_EMPTY": ""})
    assert settings.meego_plugin_ids() == [PLUGIN, CUSTOMER_PLUGIN]
    assert settings.meego_plugin_secret_for(CUSTOMER_PLUGIN) == "customer-secret"
    assert settings.meego_plugin_secret_for("MII_OTHER") == ""
    assert Settings(meego_plugin_id="", meego_plugin_secret="", meego_plugins={CUSTOMER_PLUGIN: "x"}).meego_enabled()


def test_acceptance_rejects_frozen_files_that_are_not_current_meego_attachments(auth_store_factory, monkeypatch):
    """A work-item round must recheck every file it will freeze, including a reaudit that inherits the previous target.

    Only a submission from the work item checks them: confirming a work item's task anywhere else is refused."""
    store = auth_store_factory(settings_for(usage_charge_enabled=False), role="api")
    principal, _browser = feishu_login(store, "meego-accept-" + uuid.uuid4().hex)
    work_item = {"provider": "meego", "object_kind": "work_item", "object_ref": "proj_1/story/42"}
    attached = store.receive_meego_upload(principal, str(uuid.uuid4()), work_item["object_ref"], FILE_UID, "PFMEA.xlsx", lambda: (b"file", "application/octet-stream"))
    unsourced = str(uuid.uuid4())
    rule_id = str(uuid.uuid4())
    plans: dict[str, list[str]] = {}

    def recognition(_conn, _principal, task_id):
        return {
            "state": "pending_confirm",
            "files": [
                {
                    "file": {"id": file_id},
                    "selection": "selected",
                    "match": {"state": "matched", "metadata": {}, "rule": {"id": rule_id, "body": {}}},
                    "validation": {"state": "valid"},
                }
                for file_id in plans[task_id]
            ],
        }

    monkeypatch.setattr(store, "_recognition_public", recognition)
    monkeypatch.setattr(store, "_repository_audit_rules", lambda *_args, **_kwargs: [{"id": rule_id}])

    def bound(_conn, _principal, items):
        return [
            {
                "file_version_id": item["file_version_id"],
                "role": item["role"],
                "rule_version_id": item["rule_version_id"],
                "rule_title": "件号",
                "rule_body": {},
                "rule_execution": None,
            }
            for item in items
        ]

    monkeypatch.setattr(store, "_bound_audit_items", bound)

    def draft(sequence, files, *, predecessor_id=None, writeback=None):
        task_id = str(uuid.uuid4())
        plans[task_id] = files
        with store._conn() as conn, conn.transaction():
            conn.execute("INSERT INTO product.resources (id, tenant_id, kind) VALUES (%s,%s,'audit_draft')", (task_id, principal.tenant_id))
            conn.execute(
                """INSERT INTO product.audit_drafts
                   (id,tenant_id,created_by,status,task_fingerprint,task_day,task_sequence,customer_preference,predecessor_id)
                   VALUES (%s,%s,%s,'open','fingerprint',current_date,%s,'UAES',%s)""",
                (task_id, principal.tenant_id, principal.user_id, sequence, predecessor_id),
            )
            if writeback:
                store.save_draft_writeback(conn, task_id, writeback)
        return task_id

    def finished_round():
        previous = draft(1, [attached.id], writeback=work_item)
        round_id = str(uuid.uuid4())
        with store._conn() as conn, conn.transaction():
            conn.execute("UPDATE product.audit_drafts SET status='accepted' WHERE id=%s", (previous,))
            conn.execute("INSERT INTO product.resources (id, tenant_id, kind) VALUES (%s,%s,'audit_round')", (round_id, principal.tenant_id))
            conn.execute(
                """INSERT INTO product.audit_rounds
                   (id,tenant_id,created_by,source_draft_id,idempotency_key,request_fingerprint,execution,result_attempt)
                   VALUES (%s,%s,%s,%s,%s,'fingerprint','completed',1)""",
                (round_id, principal.tenant_id, principal.user_id, previous, round_id),
            )
            conn.execute(
                """INSERT INTO product.round_writeback_targets (round_id, provider, object_kind, object_ref)
                   VALUES (%s,'meego','work_item',%s)""",
                (round_id, work_item["object_ref"]),
            )
        return round_id

    seen: list[set[str]] = []

    def allow(_object_ref, refs):
        seen.append(set(refs))

    bound_task = draft(2, [attached.id, unsourced], writeback=work_item)
    with pytest.raises(ValueError, match="^meego_material_changed$"):
        store.confirm_audit_task(principal, bound_task, str(uuid.uuid4()), 0, check_meego_materials=allow)
    assert seen == []

    inherited = finished_round()
    missing_task = draft(3, [unsourced], predecessor_id=inherited)
    with pytest.raises(ValueError, match="^meego_material_changed$"):
        store.confirm_audit_task(principal, missing_task, str(uuid.uuid4()), 0, check_meego_materials=allow)
    assert seen == []

    def live(object_ref, refs):
        seen.append(set(refs))
        if not refs <= {object_ref + "/replacement"}:
            raise ValueError("meego_material_changed")

    stale_task = draft(4, [attached.id], predecessor_id=inherited)
    with pytest.raises(ValueError, match="^meego_material_changed$"):
        store.confirm_audit_task(principal, stale_task, str(uuid.uuid4()), 0, check_meego_materials=live)
    assert seen == [{f"{work_item['object_ref']}/{FILE_UID}"}]

    elsewhere = draft(5, [attached.id], writeback=work_item)
    with pytest.raises(ValueError, match="^meego_submit_in_work_item$"):
        store.confirm_audit_task(principal, elsewhere, str(uuid.uuid4()), 0)
    with store._conn() as conn:
        refused = (bound_task, missing_task, stale_task, elsewhere)
        assert conn.execute("SELECT source_draft_id FROM product.audit_rounds WHERE source_draft_id = ANY(%s::uuid[])", (list(refused),)).fetchall() == []
        assert conn.execute("SELECT count(*) FROM product.usage_events WHERE tenant_id=%s", (principal.tenant_id,)).fetchone() == (0,)


class FieldDefinitionHost(FakeMeego):
    """Feishu's field-definition boundary. It assigns option IDs and enforces per-type alias uniqueness."""

    def __init__(self):
        super().__init__("feishu-config-uat")
        self.space_admin = True
        self.definitions: list[dict] = []
        self.writes: list[dict] = []
        self.lose_ack = False
        self.reject_alias = ""
        self.metadata_only_files = False
        self.scope_reads = []
        self.create_barrier: Barrier | None = None
        self.field_lock = Lock()
        # Work item 42's values of the space's fields, by field key: an option id, Markdown, a date's timestamp or text.
        self.values: dict[str, str | None] = {}
        # What its attachment fields hold, by field key; ``files`` are those of "field_files".
        self.attachments: dict[str, list[dict]] = {}
        # Every write to the work item: who wrote it and what.
        self.item_writes: list[tuple[str, str]] = []
        # People Feishu Project refuses any write to the work item, as it says so: 10001 No Permission.
        self.refuse_writes: set[str] = set()
        # Writes Feishu Project refuses as requests, whoever sends them: what is written (a field key) -> err_code, err_msg.
        self.reject_requests: dict[str, tuple[int, str]] = {}
        # Every write's idempotency key: who sent it, what, and the key.
        self.idempotency: list[tuple[str, str, str | None]] = []
        self.status: dict = {"state_key": "started", "is_archived_state": False}
        self.locked: set[str] = set()
        # Fields of the work item a person does not see the value of, by user key: their reading comes without them.
        self.hidden: dict[str, set[str]] = {}

    def write(self, request: httpx.Request, what: str) -> httpx.Response | None:
        writer = request.headers["X-User-Key"]
        assert writer in {self.user_key, *self.others} and request.headers["X-Plugin-Token"] == self.plugin_token
        self.idempotency.append((writer, what, request.headers.get("X-IDEM-UUID")))
        if writer in self.refuse_writes:
            return httpx.Response(200, json={"err_code": 10001, "err_msg": "No Permission", "err": {}})
        if what in self.reject_requests:
            code, message = self.reject_requests[what]
            return httpx.Response(200, json={"err_code": code, "err_msg": message, "err": {}})
        self.item_writes.append((writer, what))
        return None

    def item_fields(self, markdown: bool) -> list[dict]:
        fields: list[dict] = [{"field_key": "field_files", "field_type_key": "multi_file", "field_alias": "", "field_name": "附件", "field_value": self.files}]
        for definition in self.definitions:
            key, kind = definition["field_key"], definition["field_type_key"]
            if kind == "multi_file" and key != "field_files":
                fields.append({"field_key": key, "field_type_key": kind, "field_value": self.attachments.get(key, [])})
            elif kind == "select" and self.values.get(key):
                value = self.values[key]
                label = next((option["label"] for option in definition.get("options", []) if option["value"] == value), "?")
                fields.append({"field_key": key, "field_type_key": kind, "field_value": {"label": label, "value": value}})
            elif kind == "multi_text" and (text := self.values.get(key)):
                fields.append({"field_key": key, "field_type_key": kind, "field_value": {"doc_text": text.replace("**", "")}, **({"field_value_markdown": {"markdown": text}} if markdown else {})})
        return fields

    def refusal(self, status: int, code: int, outer: str, inner: str) -> httpx.Response:
        """A refusal as Feishu Project words it: its code, and the inner words that name a field."""
        return httpx.Response(status, json={"err_code": code, "err_msg": outer, "err": {"code": code, "msg": inner}})

    def locked_among(self, keys: list[str]) -> httpx.Response | None:
        """One field this person may not edit refuses the whole call."""
        for key in keys:
            if key in self.locked:
                name = next((field["field_name"] for field in self.definitions if field["field_key"] == key), key)
                return self.refusal(403, 10001, "No right to edit", f'Unable to edit "{name}" ({key})')
        return None

    def put(self, update: dict) -> None:
        key = update["field_key"]
        if "field_value_markdown" in update:
            self.values[key] = update["field_value_markdown"]["markdown"]
        else:
            # Feishu Project takes an option as its label and id; null clears the field.
            assert update["field_value"] is None or set(update["field_value"]) == {"label", "value"}
            self.values[key] = update["field_value"] and update["field_value"]["value"]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content or b"{}") if request.method in {"POST", "PUT"} and "json" in request.headers.get("content-type", "") else {}
        assert not request.headers.get("X-User-Key") or request.headers.get("x-auth-mode") == "1"
        if path == "/open_api/A/work_item/story/query" and not self.metadata_only_files:
            assert request.headers.get("X-User-Key") in {self.user_key, *self.others}
            fields = self.item_fields(bool((body.get("expand") or {}).get("need_rich_text_mark_down")))
            unseen = self.hidden.get(request.headers.get("X-User-Key") or "", set())
            fields = [field for field in fields if field["field_key"] not in unseen]
            return httpx.Response(200, json={"err_code": 0, "data": [{"id": 42, "name": "PPAP 交付", "fields": fields, "work_item_status": self.status}]})
        if request.method == "PUT" and path == "/open_api/A/work_item/story/42":
            # One call may write several fields; it lands whole or not at all.
            updates = body["update_fields"]
            assert updates and len({update["field_key"] for update in updates}) == len(updates)
            if refused := self.locked_among([update["field_key"] for update in updates]):
                return refused
            for update in updates:
                if refused := self.write(request, update["field_key"]):
                    return refused
            for update in updates:
                self.put(update)
            return httpx.Response(200, json={"err_code": 0, "err": {}})
        if request.method == "PUT" and path == "/open_api/A/field/story":
            assert request.headers["X-User-Key"] == self.user_key
            definition = next(f for f in self.definitions if f["field_key"] == body["field_key"])
            for change in body["field_value"]:
                assert change["action"] == 0
                definition["options"].append({"label": change["label"], "value": str(701 + len(definition["options"])), "is_disabled": 2, "color": change.get("color")})
            # Only the options: who may change the field stays the space administrator's, never sent.
            assert set(body) == {"field_key", "field_value"}
            self.writes.append({"options": [(change["label"], change.get("color"), change.get("config_order")) for change in body["field_value"]]})
            return httpx.Response(200, json={"err_code": 0, "data": {}})
        if path == "/open_api/projects/detail":
            project = body["project_keys"][0]
            assert body["user_key"] == self.user_key == request.headers["X-User-Key"]
            assert request.headers["X-Plugin-Token"] == self.plugin_token
            return httpx.Response(200, json={"data": {project: {"project_key": project, "name": "测试空间", "administrators": [self.user_key] if project == "A" and self.space_admin else []}}})
        if path == "/open_api/A/work_item/all-types":
            assert request.method == "GET" and request.headers["X-User-Key"] == self.user_key
            types = [{"type_key": k, "name": k, "is_disable": enabled} for k, enabled in (("story", 2), ("issue", 2), ("retired", 1))]
            return httpx.Response(200, json={"data": types})
        if path == "/open_api/A/field/all":
            assert request.headers["X-User-Key"] in {self.user_key, *self.others} and body == {"work_item_type_key": "story"}
            self.scope_reads.append(body)
            return httpx.Response(200, json={"data": self.definitions})
        if path == "/open_api/A/field/story/create":
            assert request.headers["X-Plugin-Token"] == self.plugin_token and request.headers["X-User-Key"] == self.user_key
            self.writes.append(body)
            alias = body["field_alias"]
            if alias == self.reject_alias:
                return httpx.Response(200, json={"err_code": 20006})
            if self.create_barrier and alias == "ppap_conclusion":
                self.create_barrier.wait(timeout=15)
            with self.field_lock:
                if any(f["field_alias"] == alias for f in self.definitions):
                    return httpx.Response(200, json={"err_code": 1000051468})
                key = "field_" + str(len(self.definitions) + 1)
                definition = {"field_key": key, "field_name": body["field_name"], "field_type_key": body["field_type_key"], "field_alias": alias}
                if definition["field_type_key"] == "select":
                    assert body["value_type"] == 0
                    colors = [{"label": "符合", "color": "green-1"}, {"label": "不符合", "color": "red-1"}, {"label": "待审核", "color": "orange-1"}]
                    assert body["field_value"] == colors
                    definition["options"] = [{**o, "value": str(i + 701), "is_disabled": 2} for i, o in enumerate(body["field_value"])]
                self.definitions.append(definition)
            if self.lose_ack:
                raise httpx.ReadTimeout("lost create response", request=request)
            return httpx.Response(200, json={"data": key})
        if path == "/open_api/A/work_item/story/query" and self.metadata_only_files:
            fields = [
                {"field_key": f["field_key"], "field_type_key": "multi_file", "field_name": "企业自定义名", "field_value": [{"name": f["field_alias"] + ".pdf", "uid": f["field_key"]}]}
                for f in self.definitions
                if f["field_type_key"] == "multi_file"
            ]
            return httpx.Response(200, json={"data": [{"id": 42, "fields": fields}]})
        return super().__call__(request)


def registered(host: FakeMeego, plugin: str = PLUGIN, project: str = "A", **extra) -> Settings:
    """Settings with ``plugin`` registered in the host's space ``project``, paid for by the host's enterprise."""
    secrets = {"meego_plugins": {CUSTOMER_PLUGIN: "customer-secret"}} if plugin == CUSTOMER_PLUGIN else {}
    return settings_for(
        meego_configuration_installations={plugin: [{"meego_tenant_key": host.tenant, "project_key": project, "ppap_tenant_key": host.enterprise}]},
        **secrets,
        **extra,
    )


def test_enterprise_plugin_configuration_uses_only_its_registered_installation(auth_store_factory):
    host = FieldDefinitionHost()
    host.plugin_token = "c-token"
    host.user_status = "initialized"
    enterprise = host.enterprise
    installation = host.tenant
    other_installation = "saas_" + uuid.uuid4().hex
    settings = registered(host, CUSTOMER_PLUGIN, current_tenant_allowlist=enterprise)
    registration = {"meego_tenant_key": installation, "project_key": "A", "ppap_tenant_key": enterprise}
    for conflict in ({**registration, "project_key": "C", "ppap_tenant_key": "another-feishu-enterprise"}, registration):
        # A person signs in before a space is known, so one plugin and tenant name one enterprise; a space is listed once.
        with pytest.raises(ValueError):
            settings_for(meego_configuration_installations={CUSTOMER_PLUGIN: [registration, conflict]})
    store = auth_store_factory(settings, reset=False, role="api")
    project_reads = []

    def route(request: httpx.Request) -> httpx.Response:
        # The registration names the enterprise; Feishu Project's installation-enterprise lookup is never asked.
        assert request.url.path != "/open_api/commercial/tenant"
        if request.url.path == "/open_api/projects/detail":
            project_reads.append(json.loads(request.content)["project_keys"])
        return host(request)

    path = "/integrations/meego/configuration"
    body = {"plugin_id": CUSTOMER_PLUGIN, "code": "good-code", "project_key": "A", "work_item_type_key": "story", "apply": True}
    with httpx.Client(transport=httpx.MockTransport(route)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        # Another Feishu Project tenant of the same plugin is not registered, whatever enterprise the request names.
        host.tenant = other_installation
        denied = client.post(path, json={**body, "plugin_id": f" {CUSTOMER_PLUGIN} ", "tenant_key": installation, "feishu_tenant_key": enterprise})
        assert denied.status_code == 403 and denied.json()["error"] == "meego_space_not_registered"
        host.tenant = installation
        settings.current_tenant_allowlist = "another-feishu-enterprise"
        denied = client.post(path, json=body)
        assert denied.status_code == 403 and denied.json()["error"] == "meego_tenant_not_allowed"
        settings.current_tenant_allowlist = enterprise
        assert client.post(path, json={**body, "project_key": "B"}).json()["error"] == "meego_space_not_registered"
        assert client.post(path, json={**body, "code": "bad-code"}).status_code == 401
        for status in ("frozen", "resigned", "", "unknown"):
            host.user_status = status
            refused = client.post(path, json=body)
            assert (refused.status_code, refused.json()["error"]) == (403, "meego_access_denied")
        assert project_reads == [] and host.writes == [] and host.scope_reads == []

        host.user_status = "initialized"
        host.space_admin = False
        refused = client.post(path, json=body)
        assert (refused.status_code, refused.json()["error"]) == (403, "meego_space_admin_required")
        assert project_reads == [["A"]] and host.writes == [] and host.scope_reads == []

        host.space_admin = True
        configured = client.post(path, json=body)
        assert configured.status_code == 200, configured.text
        assert [field["state"] for field in configured.json()["fields"]] == ["created"] * 3
        assert project_reads == [["A"], ["A"]] and len(host.writes) == 3 and set(host.code_tokens) == {"c-token"}


def form_fields(host: FieldDefinitionHost) -> None:
    """The customer's attachment fields, including a reference and an inactive field."""
    host.definitions = [
        {"field_key": "f_plan", "field_alias": "", "field_type_key": "multi_file", "field_name": "5. 控制计划（CP）"},
        {"field_key": "f_material", "field_alias": "", "field_type_key": "multi_file", "field_name": "材料证明"},
        {"field_key": "f_drawing", "field_alias": "", "field_type_key": "multi_file", "field_name": "图纸"},
        {"field_key": "f_other", "field_alias": "", "field_type_key": "multi_file", "field_name": "会议纪要"},
        {"field_key": "f_gone", "field_alias": "", "field_type_key": "multi_file", "field_name": "旧附件", "is_obsoleted": True},
        {"field_key": "f_owner", "field_alias": "", "field_type_key": "user", "field_name": "负责人"},
    ]


def test_meego_request_log_counts_only_its_own_platform_calls(auth_store_factory, monkeypatch):
    from product.logs import REQUEST_ID

    host = FieldDefinitionHost()
    store = auth_store_factory(registered(host), reset=False, role="api")
    together = Barrier(2)
    arrived = []
    reported = {}

    def route(req):
        if req.url.host == "other.invalid":
            return httpx.Response(200)
        arrived.append(REQUEST_ID.get())
        if req.url.path.endswith("/all-types"):
            together.wait(timeout=10)
            http.get("https://other.invalid/open_api/example")
        return host(req)

    def logged(event, **fields):
        if event == "http_request":
            reported[REQUEST_ID.get()] = fields["meego_api_calls"]

    monkeypatch.setattr("api.emit", logged)
    with httpx.Client(transport=httpx.MockTransport(route)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client, ThreadPoolExecutor(max_workers=2) as pool:
        path = "/integrations/meego/configuration"
        body = {"code": "good-code", "project_key": "A"}
        index = pool.submit(client.post, path, json=body, headers={"x-request-id": "test-index-read"})
        selected = pool.submit(client.post, path, json={**body, "work_item_type_key": "story"}, headers={"x-request-id": "test-selected-read"})
        assert index.result().status_code == selected.result().status_code == 200
        assert client.post(path, json={}, headers={"x-request-id": "test-empty-read"}).status_code == 400
    assert reported == {key: arrived.count(key) for key in ("test-index-read", "test-selected-read", "test-empty-read")}
    assert reported["test-selected-read"] > 0 and reported["test-index-read"] > 0 and reported["test-empty-read"] == 0


def test_install_config_is_scoped_to_feishu_admin_and_one_enabled_type(auth_store_factory):
    host = FieldDefinitionHost()
    form_fields(host)
    store = auth_store_factory(registered(host), reset=False, role="api")
    path = "/integrations/meego/configuration"
    auth = {"code": "good-code", "project_key": "A"}
    apply = {**auth, "work_item_type_key": "story", "apply": True}
    with httpx.Client(transport=httpx.MockTransport(host)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        host.user_status = "frozen"
        assert client.post(path, json=apply).status_code == 403 and not host.writes
        host.user_status = "activated"
        assert client.post(path, json={**apply, "code": "bad"}).status_code == 401
        assert client.post(path, json={**apply, "project_key": "B", "user_key": "fake-admin"}).status_code == 403
        assert client.post(path, json={**apply, "plugin_id": "MII_UNKNOWN"}).status_code == 403
        assert client.post(path, json={**auth, "apply": True}).status_code == 400
        assert client.post(path, json={**auth, "settings": {"customer": "uaes", "type_fields": []}}).status_code == 400
        for kind in ("retired", "not-in-A", "../issue"):
            assert client.post(path, json={**apply, "work_item_type_key": kind}).status_code == 400
        index = client.post(path, json=auth).json()
        assert index["work_item_type_key"] is None and [t["key"] for t in index["work_item_types"]] == ["story", "issue"]
        assert index["space"] == {"name": "测试空间"} and index["settings"] is None and index["configured_types"] == [] and "token" not in index
        assert (index["catalog"], host.scope_reads) == ([], [])
        preview = client.post(path, json={**auth, "work_item_type_key": "story"}).json()
        assert [f["state"] for f in preview["fields"]] == ["missing"] * 3 and not host.writes and preview["settings"] is None
        # PPAP adds three fields of its own; where the files go is the customer's own form.
        assert [f["name"] for f in preview["fields"]] == ["PPAP 审核结论", "PPAP 审核意见", "PPAP 核对项"]
        # Saved for one type, the index names it, so the page opens there; another type of the space is not configured by it.
        chosen = {"customer": "uaes", "type_fields": [{"field_key": "f_plan", "type_code": CONTROL_PLAN, "reference": False}]}
        assert client.post(path, json={**auth, "work_item_type_key": "story", "settings": chosen}).status_code == 200
        assert client.post(path, json=auth).json()["configured_types"] == ["story"]
    with store._conn() as conn:
        types = conn.execute("SELECT work_item_type_key FROM product.meego_space_settings WHERE meego_tenant_key = %s", (host.tenant,)).fetchall()
    assert types == [("story",)]


def test_the_configuration_prefills_attachment_bindings_by_name_and_refuses_a_field_bound_twice_naming_it(auth_store_factory):
    host = FieldDefinitionHost()
    form_fields(host)
    store = auth_store_factory(registered(host), reset=False, role="api")
    path = "/integrations/meego/configuration"
    auth = {"code": "good-code", "project_key": "A"}
    with httpx.Client(transport=httpx.MockTransport(host)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        preview = client.post(path, json={**auth, "work_item_type_key": "story"}).json()
        assert set(preview) == {"space", "work_item_types", "work_item_type_key", "fields", "customers", "reference_kinds", "catalog", "suggested", "settings", "configured_types"}
        # The page chooses from the type's own fields in use, eligible for mapping.
        assert [(f["field_key"], f["type"]) for f in preview["catalog"]] == [
            ("f_plan", "attachment"),
            ("f_material", "attachment"),
            ("f_drawing", "attachment"),
            ("f_other", "attachment"),
        ]
        # A customer is named by its code in the register, with the document types of its set.
        customer = next(row for row in preview["customers"] if row["code"] == "uaes")
        assert set(customer) == {"code", "name", "types"} and {CONTROL_PLAN, MATERIAL, PHOTO} <= {row["code"] for row in customer["types"]}
        assert {row["code"] for row in preview["reference_kinds"]} == {"图纸", "E12", "E11A"}
        # What it pre-fills comes from the fields' names alone, per customer, and is only a proposal: nothing is saved.
        proposed = preview["suggested"]
        assert {"field_key": "f_plan", "type_code": CONTROL_PLAN, "reference": False} in proposed["type_fields"]["uaes"]
        assert {"field_key": "f_drawing", "type_code": "图纸", "reference": True} in proposed["type_fields"]["uaes"]
        assert not any(row["field_key"] == "f_other" for row in proposed["type_fields"]["uaes"]) and set(proposed["type_fields"]) == {row["code"] for row in preview["customers"]}
        assert set(proposed) == {"type_fields"}

        story = {**auth, "work_item_type_key": "story"}
        plan = {"field_key": "f_plan", "type_code": CONTROL_PLAN, "reference": False}
        drawing = {"field_key": "f_drawing", "type_code": "图纸", "reference": True}

        def refused(type_fields: list, customer: str = "uaes") -> tuple:
            answer = client.post(path, json={**story, "settings": {"customer": customer, "type_fields": type_fields}})
            assert answer.json()["message"] and not re.search(r"[a-z_]{4,}", answer.json()["message"].replace("f_plan", "")), answer.text
            return answer.status_code, answer.json()["error"]

        # What cannot be saved, each said by its own code (a choice that cannot stand is a conflict), and nothing of it is kept.
        assert refused([plan], customer="nobody") == (409, "customer_not_offered")
        assert refused([{**plan, "type_code": "NOT-A-TYPE"}]) == (409, "type_not_in_customer")
        assert refused([{**plan, "field_key": "f_owner"}]) == (409, "field_not_attachment")
        assert refused([{**plan, "field_key": "f_gone"}]) == (409, "field_not_attachment")
        assert refused([plan, {**drawing, "field_key": "f_plan"}]) == (409, "field_bound_twice")
        twice = client.post(path, json={**story, "settings": {"customer": "uaes", "type_fields": [plan, {**drawing, "field_key": "f_plan"}]}})
        assert twice.json()["message"] == "「5. 控制计划（CP）」被选了不止一次，一个栏只能选一次。"
        assert refused([plan, {**plan, "field_key": "f_material"}]) == (400, "invalid_space_settings")
        for wrong in (
            {"customer": "uaes"},
            {"customer": "uaes", "type_fields": [plan], "review_fields": {}},
            {"customer": "uaes", "type_fields": [plan], "required_types": []},
            {"customer": "uaes", "type_fields": [{"field_key": "f_plan"}]},
        ):
            answer = client.post(path, json={**story, "settings": wrong})
            assert (answer.status_code, answer.json()["error"]) == (400, "invalid_space_settings")
        assert client.post(path, json=story).json()["settings"] is None

        # Saved: the bound fields in the customer's order, those only compared against last; one kind may sit in several fields.
        chosen = {
            "customer": "uaes",
            "type_fields": [drawing, {**drawing, "field_key": "f_other"}, {"field_key": "f_material", "type_code": MATERIAL, "reference": False}, plan],
        }
        saved = client.post(path, json={**story, "settings": chosen}).json()["settings"]
        assert set(saved) == {"customer", "type_fields"} and saved["customer"] == "uaes"
        assert [(row["field_key"], row["reference"]) for row in saved["type_fields"]] == [("f_material", False), ("f_plan", False), ("f_drawing", True), ("f_other", True)]
        assert client.post(path, json=story).json()["settings"] == saved
        # Saving a smaller selection replaces the previous bindings.
        less = client.post(path, json={**story, "settings": {"customer": "uaes", "type_fields": [plan]}}).json()["settings"]
        assert less["type_fields"] == [plan]
        # What is saved does not change what the names suggest: the proposal is always read from the fields as they are.
        assert client.post(path, json=story).json()["suggested"] == proposed


def test_configure_field_reconciles_lost_reply_and_partial_failure_then_real_consumers_use_the_readback(auth_store_factory):
    from product.meego import work_item
    from product.meego_fields import CONCLUSION, OPINION, active_options, option_color
    from product.meego_writeback import conclusion_option

    host = FieldDefinitionHost()
    store = auth_store_factory(registered(host), reset=False, role="api")
    path = "/integrations/meego/configuration"
    command = {"code": "good-code", "project_key": "A", "work_item_type_key": "story", "apply": True}
    with httpx.Client(transport=httpx.MockTransport(host)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        host.lose_ack = True
        host.reject_alias = "ppap_conclusion"
        first = client.post(path, json=command).json()
        assert [f["state"] for f in first["fields"]] == ["failed", "ready", "ready"]
        host.lose_ack, host.reject_alias = False, ""
        second = client.post(path, json=command).json()
        assert [f["state"] for f in second["fields"]] == ["created", "ready", "ready"]
        assert {f["field_alias"] for f in host.definitions} == {"ppap_conclusion", "ppap_opinion", "ppap_checks"}
        assert [f["field_alias"] for f in host.writes] == ["ppap_conclusion", "ppap_opinion", "ppap_checks", "ppap_conclusion"]
        assert all(f["state"] == "ready" for f in client.post(path, json=command).json()["fields"])
        assert len(host.writes) == 4

        # Feed those actual definitions and generated IDs to the ordinary intake/writeback client.
        adapter = MeegoClient(http, store.settings)
        item = work_item("A", "story", "42")
        conclusion = adapter.standard_field(host.user_key, item, CONCLUSION)
        opinion = adapter.standard_field(host.user_key, item, OPINION)["field_key"]
        assert (conclusion["field_key"], opinion) == ("field_3", "field_1")
        assert conclusion_option(active_options(conclusion), "UNKNOWN") == ("待审核", "703")
        # Each conclusion is shown in its option's colour, as the field defines it.
        assert [option_color(conclusion, value) for value in ("701", "702", "703")] == ["green-1", "red-1", "orange-1"]
        # Files are read from the fields the space bound and nowhere else: PPAP's own fields are never among them.
        host.definitions.append({"field_key": "other_field", "field_alias": "invoice_files", "field_name": "其他业务附件", "field_type_key": "multi_file"})
        host.metadata_only_files = True
        package = adapter.work_item_files(host.user_key, item, {"other_field": {"type_code": CONTROL_PLAN, "reference": False}, "field_gone": {"type_code": MATERIAL, "reference": False}})
        assert package["bound_field_keys"] == ["other_field"] and [(f["name"], f["field_key"], f["type_code"]) for f in package["files"]] == [("invoice_files.pdf", "other_field", CONTROL_PLAN)]
        assert adapter.work_item_files(host.user_key, item, {})["files"] == []


def test_configuration_adds_the_missing_standard_option_alongside_existing_options(auth_store_factory):
    host = FieldDefinitionHost()
    legacy = [{"label": label, "value": str(701 + index), "is_disabled": 2} for index, label in enumerate(["符合", "不符合", "尚有未确定项"])]
    host.definitions = [{"field_key": "field_ppap", "field_alias": "ppap_conclusion", "field_type_key": "select", "field_name": "PPAP 审核结论", "options": legacy}]
    store = auth_store_factory(registered(host), reset=False, role="api")
    path = "/integrations/meego/configuration"
    command = {"code": "good-code", "project_key": "A", "work_item_type_key": "story"}
    with httpx.Client(transport=httpx.MockTransport(host)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        preview = client.post(path, json=command).json()["fields"][0]
        assert (preview["state"], preview["detail"]) == ("options_missing", "还缺选项「待审核」。") and not host.writes
        applied = client.post(path, json={**command, "apply": True}).json()["fields"]
        assert (applied[0]["state"], applied[0]["detail"]) == ("ready", "已补齐选项，并已在飞书项目中核实。")
        assert [(o["label"], o["value"]) for o in host.definitions[0]["options"]] == [("符合", "701"), ("不符合", "702"), ("尚有未确定项", "703"), ("待审核", "704")]
        assert {"options": [("待审核", "orange-1", 4)]} in host.writes
        writes = len(host.writes)
        # Nothing is left to add: applying again writes nothing.
        assert [f["state"] for f in client.post(path, json={**command, "apply": True}).json()["fields"]] == ["ready"] * 3 and len(host.writes) == writes


def test_field_setup_leaves_the_customers_fields_alone_and_a_field_of_an_earlier_version_is_no_longer_read(auth_store_factory):
    from product.meego import work_item
    from product.meego_fields import OPINION

    host = FieldDefinitionHost()
    host.definitions = [
        {"field_key": "old", "field_name": "PPAP 资料", "field_alias": "ppap_files", "field_type_key": "multi_file"},
        {"field_key": "customer", "field_name": "PPAP 审核意见", "field_alias": "customer_opinion", "field_type_key": "multi_file"},
        {"field_key": "invoice", "field_name": "财务附件", "field_alias": "invoice_files", "field_type_key": "multi_file"},
    ]
    store = auth_store_factory(registered(host), reset=False, role="api")
    command = {"code": "good-code", "project_key": "A", "work_item_type_key": "story", "apply": True}
    with httpx.Client(transport=httpx.MockTransport(host)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        plan = client.post("/integrations/meego/configuration", json=command).json()
        # A field of the customer's that only shares a PPAP field's name is theirs: nothing is created over it.
        assert [f["state"] for f in plan["fields"]] == ["created", "conflict", "created"]
        assert [w["field_alias"] for w in host.writes] == ["ppap_conclusion", "ppap_checks"]
        # The PPAP output alias excludes the field from attachment choices.
        assert [f["field_key"] for f in plan["catalog"]] == ["invoice"]
        adapter = MeegoClient(http, store.settings)
        item = work_item("A", "story", "42")
        assert adapter.standard_field(host.user_key, item, OPINION) is None
        host.metadata_only_files = True
        listed = adapter.work_item_files(host.user_key, item, {"invoice": {"type_code": CONTROL_PLAN, "reference": False}})
        assert [f["field_key"] for f in listed["files"]] == ["invoice"] and listed["others"] == []


def test_simultaneous_admins_create_one_copy_of_each_field(auth_store_factory):
    host = FieldDefinitionHost()
    host.create_barrier = Barrier(2)
    store = auth_store_factory(registered(host), reset=False, role="api")
    command = {"code": "good-code", "project_key": "A", "work_item_type_key": "story", "apply": True}
    with httpx.Client(transport=httpx.MockTransport(host)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client, ThreadPoolExecutor(max_workers=2) as pool:
        answers = list(pool.map(lambda _: client.post("/integrations/meego/configuration", json=command), range(2)))
        assert all(a.status_code == 200 and all(r["state"] in ("ready", "created") for r in a.json()["fields"]) for a in answers)
        assert len(host.definitions) == 3 and len({r["field_alias"] for r in host.definitions}) == 3


# The native flow: a supplier asks for a pre-audit, the server prepares it, a space administrator approves.

ITEM = "/integrations/meego/work-items/A/story/42"
APPROVALS = "/integrations/meego/spaces/A/approvals"
EVENTS = "/integrations/meego/events"
OBJECT_REF = "A/story/42"
EVENT_TOKEN = "callback-token"
# 联电's type codes: the control plan (the one type whose checkers the tests install), and two bound beside it.
CONTROL_PLAN, MATERIAL, PHOTO = "T11", "T04", "E07"
CONCLUSION_OPTIONS = [
    {"label": label, "value": str(701 + index), "is_disabled": 2, "color": color} for index, (label, color) in enumerate([("符合", "green-1"), ("不符合", "red-1"), ("待审核", "orange-1")])
]


def ppap_fields(host: FieldDefinitionHost) -> None:
    """The three current PPAP fields and two retained historical fields."""
    host.definitions += [
        {"field_key": "field_ppap", "field_alias": "ppap_conclusion", "field_type_key": "select", "field_name": "PPAP 审核结论", "options": CONCLUSION_OPTIONS},
        {"field_key": "field_opinion", "field_alias": "ppap_opinion", "field_type_key": "multi_text", "field_name": "PPAP 审核意见"},
        {"field_key": "field_checks", "field_alias": "ppap_checks", "field_type_key": "multi_text", "field_name": "PPAP 核对项"},
        {"field_key": "field_sheet", "field_alias": "ppap_opinion_sheet", "field_type_key": "multi_file", "field_name": "PPAP 意见表"},
        {"field_key": "field_old", "field_alias": "ppap_files", "field_type_key": "multi_file", "field_name": "PPAP 资料"},
    ]


def signed_event(data: dict, *, at: float | None = None, token: str = EVENT_TOKEN, **more) -> dict:
    """An event as Feishu Project sends it (/b/helpcenter/1p8d7djs/lvojfwht), signed as /b/helpcenter/1p8d7djs/kztn7qno
    says: sha256 of the plugin ID, the request time and the callback token. Every event carries the subscribing plugin."""
    request_time = str(int((time.time() if at is None else at) * 1000))
    return {
        "log_id": "log-" + data["idempotent_key"],
        "request_time": int(request_time),
        "signature": hashlib.sha256((CUSTOMER_PLUGIN + request_time + token).encode()).hexdigest(),
        "source": "normal",
        "source_plugin_id": CUSTOMER_PLUGIN,
        "data": data,
        **more,
    }


def materials_event(key: str, *, project: str = "A", field: str = "field_files", event_type: int = 1009, at: float | None = None, token: str = EVENT_TOKEN, **more) -> dict:
    """A 修改字段 event: which fields of which work item changed. Events name the work item type by its id; the work
    item is found by its space and number."""
    data = {
        "event_type": event_type,
        "idempotent_key": key,
        "project_key": project,
        "tenant_id": "tenant",
        "field_info": [{"field_key": field, "alias": "", "field_type": "multi-file", "before_field_value": [], "after_field_value": []}],
        "user_info": {"user_key": "1"},
        "work_item_info": [{"work_item_id": 42, "work_item_name": "PPAP 交付", "work_item_type_key": "62eb2cff38a66d197ac17d2f"}],
        "work_item_type_key": "62eb2cff38a66d197ac17d2f",
    }
    return signed_event(data, at=at, token=token, **more)


def workbook_bytes(title: str = "控制计划") -> bytes:
    from io import BytesIO

    from openpyxl import Workbook

    workbook = Workbook()
    workbook.active.append([title, "零件号", "P-1"])
    stream = BytesIO()
    workbook.save(stream)
    workbook.close()
    return stream.getvalue()


class NativeSpace:
    """A space registered to an enterprise, with a supplier and a space administrator.

    Feishu Project is fake; PostgreSQL, the API, the server's preparation and the Worker's file checks and recognition
    are real. The server's own loops are off: the test takes each step of a preparation itself.
    """

    # The customer presets whose checkers are installed: the control plan's unless a test needs more.
    SUITES: tuple[str, ...] = ("UAES:U08",)

    def __init__(self, auth_store_factory, monkeypatch, **extra):
        import api.meego_routes as routes
        from product import build_product_store
        from product.rules import install_customer_presets
        from product.seed_standard_suites import install_official_sources
        from product.store.suites import SuiteStore, repository_leaves

        monkeypatch.setattr("api.run_meego_writebacks", lambda *args: None)
        monkeypatch.setattr("api.run_meego_submissions", lambda *args: None)
        # Every log line the Feishu Project routes write, as (event, fields): reads of a work item are counted by them.
        self.logged: list[tuple[str, dict]] = []
        written = routes.emit

        def record(event: str, **fields) -> None:
            self.logged.append((event, fields))
            written(event, **fields)

        monkeypatch.setattr(routes, "emit", record)
        self.host = host = FieldDefinitionHost()
        host.plugin_token = "c-token"
        host.space_admin = False
        host.files[0]["name"] = "控制计划.xlsx"
        # The customer's own attachment field for one document type; the space binds it to that type.
        host.definitions = [{"field_key": "field_files", "field_alias": "", "field_type_key": "multi_file", "field_name": "控制计划"}]
        self.supplier_key, self.admin_key = host.user_key, str(uuid.uuid4().int)[:19]
        host.others = {self.supplier_key, self.admin_key}
        self.feishu_calls: list[str] = []
        # Feishu Project paths that cannot be reached for now: the request is never sent.
        self.unreachable: set[str] = set()
        # Fields whose value on the work item cannot be read for now (the request that asks for one never answers).
        self.unread_fields: set[str] = set()
        # What a file downloads as, by uid (a control plan's workbook unless said), and every uid fetched.
        self.contents: dict[str, bytes] = {}
        self.downloaded: list[str] = []
        settings = registered(host, CUSTOMER_PLUGIN, usage_charge_enabled=True, feishu_ai_item_id="test-item", git_sha="a" * 40, current_tenant_allowlist=host.enterprise, **extra)
        self.seed = auth_store_factory(settings)
        self.api = build_product_store(self.seed.settings, objects=self.seed.objects, role="api")
        self.worker = build_product_store(self.seed.settings, objects=self.seed.objects, role="worker")
        owner, _ = feishu_login(self.api, host.enterprise)
        self.tenant_id = owner.tenant_id
        suites = SuiteStore(self.seed.settings, self.seed.objects, role="migrator")
        leaves = repository_leaves()
        wanted = {key: leaves[key] for name in self.SUITES for key in (name, *leaves[name].related_suite_keys)}
        install_official_sources(suites, list(wanted.values()))
        with self.seed._conn() as conn:
            install_customer_presets(conn, self.tenant_id)

    def route(self, request: httpx.Request) -> httpx.Response:
        if any(request.url.path.endswith(path) for path in self.unreachable):
            raise httpx.ConnectError("unreachable", request=request)
        if self.unread_fields and request.url.path.endswith("/work_item/story/query") and self.unread_fields & set(json.loads(request.content).get("fields") or ()):
            raise httpx.ConnectError("unreachable", request=request)
        if "/partner_ai/" in request.url.path:
            # Feishu AI is never asked about a Feishu Project round: it is paid from PPAP points.
            self.feishu_calls.append(request.url.path)
            return httpx.Response(500)
        if request.url.path.endswith("/file/download"):
            uid = json.loads(request.content)["uuid"]
            self.downloaded.append(uid)
            return httpx.Response(200, content=self.contents.get(uid) or workbook_bytes(), headers={"Content-Type": "application/octet-stream"})
        return self.host(request)

    def __enter__(self):
        self.http = httpx.Client(transport=httpx.MockTransport(self.route))
        self.client = TestClient(create_app(self.api.settings, auth_store=self.api, http=self.http)).__enter__()
        return self

    def __exit__(self, *exc):
        self.client.__exit__(*exc)
        self.http.close()

    def acting(self, user_key: str) -> None:
        self.host.user_key = user_key
        self.host.space_admin = user_key == self.admin_key

    def enter(self, user_key: str) -> dict:
        self.acting(user_key)
        entered = self.client.post("/integrations/meego/session", json={"code": "good-code", "plugin_id": CUSTOMER_PLUGIN})
        assert entered.status_code == 200, entered.text
        return {"Authorization": "Bearer " + entered.json()["token"]}

    def configure(self, type_fields: list[dict] | None = None, *, customer: str = "uaes") -> dict:
        """The space's customer standard and attachment field bindings."""
        self.acting(self.admin_key)
        rows = [{"field_key": "field_files", "type_code": CONTROL_PLAN, "reference": False}] if type_fields is None else type_fields
        settings = {"customer": customer, "type_fields": rows}
        body = {"code": "good-code", "plugin_id": CUSTOMER_PLUGIN, "project_key": "A", "work_item_type_key": "story", "settings": settings}
        configured = self.client.post("/integrations/meego/configuration", json=body)
        assert configured.status_code == 200, configured.text
        return configured.json()["settings"]

    def submit(self, headers: dict, request_id: str | None = None):
        self.acting(self.supplier_key)
        return self.client.post(ITEM + "/submissions", json=self.submit_command(headers, request_id), headers=headers)

    def submit_command(self, headers: dict, request_id: str | None = None) -> dict:
        shown = self.client.get(ITEM + "/summary", headers=headers)
        assert shown.status_code == 200, shown.text
        return {"request_id": request_id or str(uuid.uuid4()), "expected_basis": shown.json()["submission_basis"]}

    def prepare(self, *, rule_ai: Callable | None = None) -> None:
        """Take the preparation up until it ends, doing the Worker's file checks and recognition as they come."""
        from documents.ai import AIResult
        from worker import process_claimed

        def recognize(operation, **_):
            return AIResult({"document_type": "控制计划"} if operation == "document_classification" else {"part_number": "P-1", "customer": "UAES"})

        self.acting(self.supplier_key)
        preparer = self.client.app.state.meego_submissions
        for _ in range(12):
            with self.seed._conn() as conn:
                conn.execute("UPDATE engine.jobs SET lease_until = NULL WHERE kind = 'meego_submission' AND status = 'queued'")
            if not preparer.run_once("test-preparer"):
                return
            while self.preparing_jobs():
                job = self.worker.claim_job("test-worker")
                assert job is not None and job.kind in {"file_validation", "file_analysis"}, job
                process_claimed(self.worker, job, "test-worker", rule_ai=rule_ai or recognize)
        raise AssertionError("the preparation did not end")

    def reads(self) -> list[dict]:
        """The summary reads of work items so far, as the log counts them."""
        return [fields for event, fields in self.logged if event == "meego_item_read"]

    def preparing_jobs(self) -> bool:
        """The Worker has file checks or recognition to do."""
        with self.seed._conn() as conn:
            return bool(conn.execute("SELECT 1 FROM engine.jobs WHERE kind IN ('file_validation', 'file_analysis') AND status = 'queued'").fetchone())

    def submission(self, request_id: str) -> tuple:
        with self.seed._conn() as conn:
            return conn.execute("SELECT state, reason_code, draft_id::text FROM product.meego_submissions WHERE id = %s", (request_id,)).fetchone()

    def charged(self) -> tuple[int, list]:
        with self.seed._conn() as conn:
            rounds = conn.execute("SELECT COUNT(*) FROM product.audit_rounds WHERE tenant_id = %s", (self.tenant_id,)).fetchone()[0]
            usage = conn.execute(
                "SELECT user_id::text, consumed_points, is_free_trial, external_status FROM product.usage_events WHERE tenant_id = %s ORDER BY created_at", (self.tenant_id,)
            ).fetchall()
        return rounds, usage


def test_only_registered_spaces_admit_and_a_moved_registration_rebuilds_the_member_in_the_new_enterprise(auth_store_factory):
    host = FieldDefinitionHost()
    host.plugin_token = "c-token"
    settings = registered(host, CUSTOMER_PLUGIN)
    store = auth_store_factory(settings)
    session = "/integrations/meego/session"
    auth = {"code": "good-code", "plugin_id": CUSTOMER_PLUGIN}
    with httpx.Client(transport=httpx.MockTransport(host)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        # A Feishu Project tenant the plugin is not registered in, and a plugin with no registration at all.
        tenant, host.tenant = host.tenant, "saas_" + uuid.uuid4().hex
        refused = client.post(session, json=auth)
        assert (refused.status_code, refused.json()["error"]) == (403, "meego_space_not_registered")
        host.tenant = tenant
        refused = client.post(session, json={**auth, "plugin_id": PLUGIN})
        assert (refused.status_code, refused.json()["error"]) == (403, "meego_space_not_registered")
        host.user_status = "frozen"
        refused = client.post(session, json=auth)
        assert (refused.status_code, refused.json()["error"]) == (403, "meego_access_denied")
        host.user_status = "activated"

        entered = client.post(session, json=auth)
        assert entered.status_code == 200, entered.text
        assert set(entered.json()) == {"status", "token", "expires_at", "identity", "user"} and entered.json()["identity"] == "meego"
        first = {"Authorization": "Bearer " + entered.json()["token"]}
        assert client.get(ITEM + "/summary", headers=first).status_code == 200
        # Only the registered space of the plugin is open to it.
        refused = client.get(ITEM.replace("/A/", "/B/") + "/summary", headers=first)
        assert (refused.status_code, refused.json()["error"]) == (403, "meego_space_not_registered")

        # The registration moves to another enterprise: the old session ends and the person continues in the new one,
        # which is created on first entry.
        moved = "feishu-moved-" + uuid.uuid4().hex
        settings.meego_configuration_installations[CUSTOMER_PLUGIN][0].ppap_tenant_key = moved
        assert client.get(ITEM + "/summary", headers=first).status_code == 401
        again = client.post(session, json=auth)
        assert again.status_code == 200, again.text
        second = {"Authorization": "Bearer " + again.json()["token"]}
        assert client.get(ITEM + "/summary", headers=second).status_code == 200
    with store._conn() as conn:
        bindings = conn.execute(
            """SELECT t.external_key, b.revoked_at IS NULL FROM product.meego_bindings b JOIN product.tenants t ON t.id = b.tenant_id
               WHERE b.user_key = %s ORDER BY b.created_at""",
            (host.user_key,),
        ).fetchall()
    assert bindings == [(host.enterprise, False), (moved, True)]


def test_a_supplier_submits_the_server_prepares_and_an_administrator_approves_from_ppap_points(auth_store_factory, monkeypatch):
    with NativeSpace(auth_store_factory, monkeypatch, feishu_trial_quota_overrides={FieldDefinitionHost().enterprise: 2000}) as space:
        client = space.client
        supplier = space.enter(space.supplier_key)

        # Until the space is configured nothing is taken.
        summary = client.get(ITEM + "/summary", headers=supplier).json()
        assert (summary["configured"], summary["can_submit"], summary["block"]["code"]) == (False, False, "meego_space_not_configured")
        # No field is bound yet: no file is read.
        assert summary["materials"] == {"count": 0, "references": 0, "changed": False, "submission_changed": False} and summary["submission"] is None and summary["round"] is None
        assert summary["voided"] is None
        assert "required_documents" not in summary
        assert (summary["work_item"], summary.get("writeback"), summary.get("estimate")) == ({"ended": False}, None, None)
        refused = space.submit(supplier)
        assert (refused.status_code, refused.json()["error"]) == (409, "meego_space_not_configured") and refused.json()["message"]
        space.configure()
        admin = space.enter(space.admin_key)

        # The supplier asks; the same request is taken once.
        space.acting(space.supplier_key)
        assert client.get(ITEM + "/summary", headers=supplier).json()["can_submit"] is True
        first = str(uuid.uuid4())
        taken = space.submit(supplier, first)
        assert taken.status_code == 202, taken.text
        assert set(taken.json()["submission"]) == {"request_id", "state", "reason_code", "reason", "submitted_at", "submitted_by"}
        assert (taken.json()["submission"]["request_id"], taken.json()["submission"]["state"]) == (first, "preparing")
        again = space.submit(supplier, first)
        assert (again.status_code, again.json()["submission"]) == (200, taken.json()["submission"])
        summary = client.get(ITEM + "/summary", headers=supplier).json()
        assert (summary["can_submit"], summary["block"]["code"]) == (False, "submission_preparing")

        # The server prepares it as the supplier; with no approval it waits, and nothing is frozen or charged.
        space.prepare()
        assert space.submission(first)[:2] == ("waiting", None)
        assert client.get(ITEM + f"/submissions/{first}", headers=supplier).json()["submission"]["state"] == "waiting"
        assert client.get(ITEM + f"/submissions/{uuid.uuid4()}", headers=supplier).status_code == 404
        assert space.charged() == (0, [])

        # Submitting again replaces what waits, and the task prepared for it.
        second = str(uuid.uuid4())
        assert space.submit(supplier, second).status_code == 202
        replaced_task = space.submission(first)[2]
        assert space.submission(first)[0] == "replaced"
        space.prepare()
        assert space.submission(second)[0] == "waiting"
        with space.seed._conn() as conn:
            closed = conn.execute("SELECT task_completion_reason FROM product.audit_drafts WHERE id = %s", (replaced_task,)).fetchone()
        assert closed == ("replaced",)

        # Who does not administer the space sees nothing to approve.
        refused = client.get(APPROVALS, headers=supplier)
        assert (refused.status_code, refused.json()["error"]) == (403, "meego_space_admin_required")
        assert client.post(APPROVALS, json={"scope": "space"}, headers=supplier).status_code == 403

        space.acting(space.admin_key)
        plan = client.get(APPROVALS, headers=admin).json()
        assert plan["points"] == {"total": 2000, "used": 0, "remaining": 2000} and (plan["points_per_file"], plan["suggested_max_points"]) == (500, 50000)
        assert [row["submission_id"] for row in plan["waiting"]] == [second]
        waiting = plan["waiting"][0]
        assert (waiting["target_count"], waiting["points"], waiting["attempt"], waiting["covered"], waiting["reason"]) == (1, 500, 1, False, None)
        assert "previous_conclusion" not in waiting
        assert waiting["work_item"]["ref"] == OBJECT_REF and waiting["work_item"]["name"] == "PPAP 交付"
        # The host opens the work item by its three keys.
        assert (waiting["work_item"]["project_key"], waiting["work_item"]["work_item_type_key"], waiting["work_item"]["work_item_id"]) == ("A", "story", "42")

        # A limit is a whole number of files' cost, up to 100,000,000 points; the older limit by audits is gone.
        for wrong in ({"max_points": 499}, {"max_points": 750}, {"max_points": 0}, {"max_points": 100_000_500}, {"max_points": "500"}, {"max_audits": 20}):
            refused = client.post(APPROVALS, json={"scope": "work_item", "target": OBJECT_REF, **wrong}, headers=admin)
            assert (refused.status_code, refused.json()["error"]) == (400, "invalid_approval"), wrong
        approved = client.post(APPROVALS, json={"scope": "work_item", "target": OBJECT_REF, "max_points": 10000}, headers=admin)
        assert approved.status_code == 201, approved.text
        assert approved.json()["approval"]["scope"] == "work_item" and approved.json()["waiting"] == []
        # Where what this approval reached ended in this request.
        assert approved.json()["settled"] == {"accepted": 1, "waiting": 0, "not_accepted": 0} and approved.json()["writebacks"] == []
        assert approved.json()["points"] == {"total": 2000, "used": 500, "remaining": 1500}
        assert {key: approved.json()["approval"][key] for key in ("max_points", "used_points", "exhausted")} == {"max_points": 10000, "used_points": 500, "exhausted": False}
        assert space.submission(second)[0] == "accepted"
        # The approver owns the usage, paid from PPAP points alone: nothing for Feishu to settle, Feishu AI never asked.
        with space.seed._conn() as conn:
            admin_id = conn.execute("SELECT user_id::text FROM product.identities WHERE provider = 'meego' AND subject = %s", (space.admin_key,)).fetchone()[0]
        assert space.charged() == (1, [(admin_id, 500, True, "none")]) and space.feishu_calls == []

        # While the round is audited no other submission is taken.
        space.acting(space.supplier_key)
        summary = client.get(ITEM + "/summary", headers=supplier).json()
        assert summary["block"]["code"] == "work_item_audit_in_progress" and summary["submission"]["state"] == "accepted"
        assert (summary["round"]["state"], summary["round"]["outcome"], summary["writeback"]) == ("running", None, None)
        assert summary.get("estimate") is None or set(summary["estimate"]) == {"per_file_seconds"}
        refused = space.submit(supplier)
        assert (refused.status_code, refused.json()["error"]) == (409, "work_item_audit_in_progress")
        # A request already taken is still answered with what became of it.
        assert space.submit(supplier, second).json()["submission"]["state"] == "accepted"

        # The round ends (its reports cannot be made here); the work item shows how it ended and takes the next submission.
        audit = space.worker.claim_job("test-worker")
        assert audit is not None and audit.kind == "audit"
        assert space.worker.complete_job(audit, "test-worker", {"findings": [], "coverage": {}}, "succeeded")
        while (report := space.worker.claim_job("test-worker")) is not None:
            assert space.worker.complete_job(report, "test-worker", {"error": "report_pdf_failed"}, "failed")
        summary = client.get(ITEM + "/summary", headers=supplier).json()
        assert (summary["round"]["state"], summary["round"]["number"], summary["can_submit"]) == ("completed", 1, True), summary
        assert summary["round"]["outcome"] == "complete" and summary["round"]["finished_at"] and "conclusion" not in summary["round"]
        assert summary.get("estimate") is None

        # With the work item's approval withdrawn, the next one waits again.
        space.acting(space.admin_key)
        approval_id = approved.json()["approval"]["id"]
        assert client.delete(APPROVALS + "/" + approval_id, headers=admin).status_code == 204
        assert client.delete(APPROVALS + "/" + str(uuid.uuid4()), headers=admin).status_code == 404
        third = str(uuid.uuid4())
        assert space.submit(supplier, third).status_code == 202
        space.prepare()
        space.acting(space.admin_key)
        waiting = client.get(APPROVALS, headers=admin).json()["waiting"]
        assert [(row["submission_id"], row["attempt"]) for row in waiting] == [(third, 2)]
        approved = client.post(APPROVALS, json={"scope": "submission", "target": third}, headers=admin)
        assert approved.status_code == 201 and space.submission(third)[0] == "accepted"
        # A one-submission approval is spent once used.
        assert [row["scope"] for row in approved.json()["approvals"]] == []
        rounds, usage = space.charged()
        assert rounds == 2 and [row[1:] for row in usage] == [(500, True, "none")] * 2 and space.feishu_calls == []


def test_configuration_reports_only_the_whole_space_allowance_without_changing_it(auth_store_factory, monkeypatch):
    with NativeSpace(auth_store_factory, monkeypatch, feishu_trial_quota_overrides={FieldDefinitionHost().enterprise: 2000}) as space:
        client = space.client
        supplier = space.enter(space.supplier_key)
        space.configure()
        admin = space.enter(space.admin_key)
        query = {"code": "good-code", "plugin_id": CUSTOMER_PLUGIN, "project_key": "A", "work_item_type_key": "story"}

        def allowance():
            space.acting(space.admin_key)
            response = client.post("/integrations/meego/configuration", json=query)
            assert response.status_code == 200, response.text
            return response.json()["space"]["allowance"]

        assert allowance() == "none"
        grant = client.post(APPROVALS, json={"scope": "space", "max_points": 500}, headers=admin)
        assert grant.status_code == 201 and allowance() == "available"
        assert space.charged() == (0, [])
        assert space.submit(supplier).status_code == 202
        space.prepare()
        assert allowance() == "exhausted"
        assert client.post(APPROVALS, json={"scope": "space"}, headers=admin).status_code == 201
        assert allowance() == "available"
        assert client.delete(APPROVALS + "/" + grant.json()["approval"]["id"], headers=admin).status_code == 204
        assert client.post(APPROVALS, json={"scope": "work_item", "target": OBJECT_REF}, headers=admin).status_code == 201
        assert allowance() == "none" and space.charged()[0] == 1


def test_a_submission_the_points_do_not_cover_is_blocked_and_charges_nothing(auth_store_factory, monkeypatch):
    with NativeSpace(auth_store_factory, monkeypatch, feishu_trial_quota_overrides={FieldDefinitionHost().enterprise: 400}) as space:
        client = space.client
        supplier = space.enter(space.supplier_key)
        space.configure()
        admin = space.enter(space.admin_key)
        assert client.get(APPROVALS, headers=admin).json()["points"] == {"total": 400, "used": 0, "remaining": 400}

        # Waiting when approved: the approval stands, the submission it would pay for ends blocked.
        waited = str(uuid.uuid4())
        assert space.submit(supplier, waited).status_code == 202
        space.prepare()
        assert space.submission(waited)[0] == "waiting"
        space.acting(space.admin_key)
        approved = client.post(APPROVALS, json={"scope": "space"}, headers=admin)
        assert approved.status_code == 201 and approved.json()["waiting"] == [] and len(approved.json()["approvals"]) == 1
        assert space.submission(waited)[:2] == ("blocked", "points_insufficient")
        assert approved.json()["settled"] == {"accepted": 0, "waiting": 0, "not_accepted": 1}

        # Submitted under the approval: blocked when prepared.
        request_id = str(uuid.uuid4())
        assert space.submit(supplier, request_id).status_code == 202
        space.prepare()
        assert space.submission(request_id)[:2] == ("blocked", "points_insufficient")
        shown = client.get(ITEM + f"/submissions/{request_id}", headers=supplier).json()["submission"]
        assert shown["reason"] == "企业的 PPAP 点数不足，这次没有开始审核，请联系空间管理员。"
        assert space.charged() == (0, []) and space.feishu_calls == []
        # Blocked is final for that request; the supplier may submit again.
        summary = client.get(ITEM + "/summary", headers=supplier).json()
        assert summary["can_submit"] is True and summary["submission"]["state"] == "blocked"

        # An approval of one submission that ended without being audited can cover nothing again: it is not listed.
        space.acting(space.admin_key)
        assert client.delete(APPROVALS + "/" + approved.json()["approval"]["id"], headers=admin).status_code == 204
        once = str(uuid.uuid4())
        assert space.submit(supplier, once).status_code == 202
        space.prepare()
        assert space.submission(once)[0] == "waiting"
        space.acting(space.admin_key)
        approved = client.post(APPROVALS, json={"scope": "submission", "target": once}, headers=admin)
        assert approved.status_code == 201 and space.submission(once)[:2] == ("blocked", "points_insufficient")
        assert approved.json()["approvals"] == [] and client.get(APPROVALS, headers=admin).json()["approvals"] == []


def test_an_incomplete_attachment_list_stops_a_click_until_feishu_returns_the_whole_list(auth_store_factory, monkeypatch):
    with NativeSpace(auth_store_factory, monkeypatch) as space:
        space.configure()
        supplier = space.enter(space.supplier_key)
        command = space.submit_command(supplier)
        space.host.files.append({"name": "附件未读全.xlsx"})
        for response in (
            space.client.get(ITEM + "/summary", headers=supplier),
            space.client.post(ITEM + "/submissions", json=command, headers=supplier),
        ):
            assert (response.status_code, response.json()) == (502, {"error": "meego_work_item_failed"})
        assert space.submission(command["request_id"]) is None and space.charged() == (0, [])
        space.host.files.pop()
        assert space.client.get(ITEM + "/summary", headers=supplier).json()["can_submit"]
        assert space.client.post(ITEM + "/submissions", json=command, headers=supplier).status_code == 202


@pytest.mark.parametrize("when_missing", ["before_submit", "before_prepare", "before_accept"])
def test_an_unavailable_audited_field_stops_partial_audits_without_charging(auth_store_factory, monkeypatch, when_missing):
    with NativeSpace(auth_store_factory, monkeypatch) as space:
        host, client = space.host, space.client
        empty_field = {"field_key": "field_extra", "field_alias": "", "field_type_key": "multi_file", "field_name": "第二个被审栏"}
        host.definitions.append(empty_field)
        space.configure(
            [
                {"field_key": "field_files", "type_code": CONTROL_PLAN, "reference": False},
                {"field_key": "field_extra", "type_code": MATERIAL, "reference": False},
            ]
        )
        admin = space.enter(space.admin_key)
        supplier = space.enter(space.supplier_key)
        request_id = str(uuid.uuid4())
        summary = client.get(ITEM + "/summary", headers=supplier).json()
        assert summary["can_submit"] and summary["materials"]["count"] == 1
        if when_missing != "before_submit":
            assert space.submit(supplier, request_id).status_code == 202
        if when_missing == "before_accept":
            space.prepare()
            assert space.submission(request_id)[0] == "waiting"

        empty_field["is_obsoleted"] = True
        shown = client.get(ITEM + "/summary", headers=supplier).json()
        assert not shown["can_submit"]
        assert shown["block"]["code"] == "audit_fields_unavailable" and "空间管理员" in shown["block"]["message"]
        assert "第二个被审栏" not in shown["block"]["message"]
        if when_missing == "before_submit":
            refused = space.submit(supplier, request_id)
            assert (refused.status_code, refused.json()["error"]) == (409, "audit_fields_unavailable")
            assert space.submission(request_id) is None
        else:
            if when_missing == "before_prepare":
                space.prepare()
            else:
                space.acting(space.admin_key)
                approved = client.post(APPROVALS, json={"scope": "space"}, headers=admin)
                assert approved.json()["settled"] == {"accepted": 0, "waiting": 0, "not_accepted": 1}
            assert space.submission(request_id)[:2] == ("blocked", "audit_fields_unavailable")
            if when_missing == "before_prepare":
                assert space.submission(request_id)[2] is None
        assert space.charged() == (0, [])
        empty_field["is_obsoleted"] = False
        space.acting(space.supplier_key)
        assert client.get(ITEM + "/summary", headers=supplier).json()["can_submit"]


def test_a_submission_waits_while_the_back_office_pauses_intake_and_goes_on_after(auth_store_factory, monkeypatch):
    from product import runtime_config as rc

    def paused(store, value: str) -> None:
        with store._conn() as conn:
            found = rc.current(conn) or rc.import_environ(conn, {}, rc.encryption_key({}))
            rc.write(conn, found, {**found.values, rc.INTAKE_PAUSED: value}, found.secrets, author=("运营人员", "isolated-dev-a", "ou_alice"))

    with NativeSpace(auth_store_factory, monkeypatch) as space:
        supplier = space.enter(space.supplier_key)
        space.configure()
        paused(space.seed, "true")
        request_id = str(uuid.uuid4())
        assert space.submit(supplier, request_id).status_code == 202
        # While models are switched it is taken up again and again, never ended or counted as a failure.
        with pytest.raises(AssertionError, match="did not end"):
            space.prepare()
        assert space.submission(request_id)[:2] == ("preparing", None)
        paused(space.seed, "false")
        space.prepare()
        assert space.submission(request_id)[0] == "waiting"


def test_a_submission_whose_materials_changed_before_acceptance_is_not_accepted_and_charges_nothing(auth_store_factory, monkeypatch):
    """The round's conclusion speaks for exactly the attachments preparing read: one added (or removed) while the
    submission waits would leave it with no conclusion, so it is not accepted, and the widget says so meanwhile."""
    with NativeSpace(auth_store_factory, monkeypatch, feishu_trial_quota_overrides={FieldDefinitionHost().enterprise: 2000}) as space:
        client, host = space.client, space.host
        supplier = space.enter(space.supplier_key)
        space.configure()
        admin = space.enter(space.admin_key)
        waited = str(uuid.uuid4())
        assert space.submit(supplier, waited).status_code == 202
        space.prepare()
        assert space.submission(waited)[0] == "waiting"

        # The supplier adds a file while it waits: every file it audits is still there, but the set is not the same.
        host.files.append({"uid": "added-file", "name": "PFMEA.xlsx", "size": "1KB", "type": "application/vnd.ms-excel"})
        space.acting(space.supplier_key)
        assert client.get(ITEM + "/summary", headers=supplier).json()["materials"] == {"count": 2, "references": 0, "changed": False, "submission_changed": True}
        space.acting(space.admin_key)
        approved = client.post(APPROVALS, json={"scope": "space"}, headers=admin)
        assert approved.status_code == 201 and approved.json()["settled"] == {"accepted": 0, "waiting": 0, "not_accepted": 1}
        assert space.submission(waited)[:2] == ("blocked", "meego_material_changed") and space.charged() == (0, [])
        space.acting(space.supplier_key)
        shown = client.get(ITEM + f"/submissions/{waited}", headers=supplier).json()["submission"]
        assert shown["reason"] == "提交后文件改过，请重新提交。"

        # Submitted again as the files are now, it is accepted.
        again = str(uuid.uuid4())
        assert space.submit(supplier, again).status_code == 202
        space.prepare()
        assert space.submission(again)[0] == "accepted" and space.charged()[0] == 1
        space.acting(space.supplier_key)
        assert client.get(ITEM + "/summary", headers=supplier).json()["materials"] == {"count": 2, "references": 0, "changed": False, "submission_changed": False}


def test_a_feishu_project_session_opens_only_the_plugin_routes(auth_store_factory, monkeypatch):
    with NativeSpace(auth_store_factory, monkeypatch) as space:
        client = space.client
        supplier = space.enter(space.supplier_key)
        space.configure()
        admin = space.enter(space.admin_key)
        request_id = str(uuid.uuid4())
        assert space.submit(supplier, request_id).status_code == 202
        space.prepare()
        task_id = space.submission(request_id)[2]
        with space.seed._conn() as conn:
            file_id, version_id = conn.execute("SELECT file_id::text, id::text FROM product.file_versions WHERE tenant_id = %s LIMIT 1", (space.tenant_id,)).fetchone()
        space.acting(space.supplier_key)
        assert client.get(ITEM + "/summary", headers=supplier).status_code == 200
        # The enterprise's own pages would show every supplier's tasks, files and results: a work item's session opens none.
        for path in ("/audit-tasks", f"/audit-tasks/{task_id}", f"/files/{file_id}/versions/{version_id}/download", "/audit-archive", "/audit-usage", f"/rounds/{uuid.uuid4()}"):
            for headers in (supplier, admin):
                refused = client.get(path, headers=headers)
                assert refused.status_code == 401, (path, refused.text)


def test_an_approval_keeps_its_usage_when_its_limit_changes_and_waits_out_feishu_project_being_unreachable(auth_store_factory, monkeypatch):
    with NativeSpace(auth_store_factory, monkeypatch, feishu_trial_quota_overrides={FieldDefinitionHost().enterprise: 2000}) as space:
        client = space.client
        supplier = space.enter(space.supplier_key)
        space.configure()
        admin = space.enter(space.admin_key)
        first = str(uuid.uuid4())
        assert space.submit(supplier, first).status_code == 202
        space.prepare()
        space.acting(space.admin_key)
        approved = client.post(APPROVALS, json={"scope": "work_item", "target": OBJECT_REF, "max_points": 500}, headers=admin)
        assert approved.status_code == 201 and space.submission(first)[0] == "accepted"
        approval_id = approved.json()["approval"]["id"]
        audit = space.worker.claim_job("test-worker")
        assert audit is not None and space.worker.complete_job(audit, "test-worker", {"findings": [], "coverage": {}}, "succeeded")
        while (report := space.worker.claim_job("test-worker")) is not None:
            assert space.worker.complete_job(report, "test-worker", {"error": "report_pdf_failed"}, "failed")

        # The limit is used up: the next submission waits, and approving the same limit again is not a fresh allowance.
        second = str(uuid.uuid4())
        assert space.submit(supplier, second).status_code == 202
        space.prepare()
        assert space.submission(second)[0] == "waiting"
        space.acting(space.admin_key)
        again = client.post(APPROVALS, json={"scope": "work_item", "target": OBJECT_REF, "max_points": 500}, headers=admin)
        assert again.status_code == 201 and again.json()["approval"]["id"] == approval_id
        assert again.json()["settled"] == {"accepted": 0, "waiting": 1, "not_accepted": 0}
        assert {key: again.json()["approval"][key] for key in ("max_points", "used_points", "exhausted")} == {"max_points": 500, "used_points": 500, "exhausted": True}
        assert space.submission(second)[0] == "waiting"
        # The plan says why the approval that names it does not cover it.
        [waiting] = again.json()["waiting"]
        assert (waiting["covered"], waiting["reason"]) == (False, "批准的点数上限不够：还剩 0 点，这次需要 500 点。请提高上限，或只批准这一次。")

        # Raised while Feishu Project cannot be reached to check the files: the submission keeps waiting, not ended.
        space.unreachable = {"/work_item/story/query"}
        raised = client.post(APPROVALS, json={"scope": "work_item", "target": OBJECT_REF, "max_points": 1000}, headers=admin)
        assert raised.status_code == 201 and raised.json()["approval"]["id"] == approval_id
        assert space.submission(second)[:2] == ("waiting", None) and space.charged()[0] == 1
        # Once it answers, the submission is accepted under that approval without anyone approving again.
        space.unreachable = set()
        space.prepare()
        assert space.submission(second)[0] == "accepted"
        space.acting(space.admin_key)
        shown = client.get(APPROVALS, headers=admin).json()["approvals"]
        assert [(row["id"], row["used_points"], row["max_points"], row["exhausted"]) for row in shown] == [(approval_id, 1000, 1000, True)]
        assert space.charged()[0] == 2


def test_a_round_is_written_to_its_work_item_as_it_is_accepted_and_as_it_ends_by_whoever_may_write(auth_store_factory, monkeypatch):
    from api.notifications import dispatch_meego_writeback
    from product.store import meego_writebacks

    with NativeSpace(auth_store_factory, monkeypatch, feishu_trial_quota_overrides={FieldDefinitionHost().enterprise: 2000}) as space:
        client, host = space.client, space.host
        options = CONCLUSION_OPTIONS
        ppap_fields(host)
        # Before PPAP the work item read 不符合, and a field an earlier version wrote holds a file it is left with.
        host.values["field_ppap"] = "702"
        host.attachments["field_sheet"] = [{"uid": "mine", "name": "PPAP意见表-第1轮.xlsx"}]
        supplier = space.enter(space.supplier_key)
        space.configure()
        admin = space.enter(space.admin_key)

        def writeback() -> bool:
            return dispatch_meego_writeback(space.api, client.app.state.write_meego_round, "test-writeback")

        def finish_round() -> str:
            audit = space.worker.claim_job("test-worker")
            assert audit is not None and audit.kind == "audit"
            assert space.worker.complete_job(audit, "test-worker", {"findings": [], "coverage": {}}, "succeeded")
            return str(audit.round_id)

        assert space.submit(supplier).status_code == 202
        space.prepare()
        space.acting(space.admin_key)
        approved = client.post(APPROVALS, json={"scope": "work_item", "target": OBJECT_REF, "max_points": 10000}, headers=admin)
        assert approved.status_code == 201, approved.text

        # Accepted: the work item says a round is under way and no longer shows the earlier conclusion, as the approver.
        assert writeback() and not writeback()
        assert host.values["field_ppap"] is None and host.values["field_opinion"] == "**PPAP 第 1 轮审核中**\n"
        assert {writer for writer, _ in host.item_writes} == {space.admin_key} and set(what for _, what in host.item_writes) <= {"field_ppap", "field_opinion", "field_checks"}
        space.acting(space.supplier_key)
        assert client.get(ITEM + "/summary", headers=supplier).json().get("audit_conclusion") is None

        # The fields carry the complete result before report generation finishes.
        first = finish_round()
        assert writeback() and not writeback()
        with space.seed._conn() as conn:
            stored = meego_writebacks.stored_opinion(conn, first)
        label = {"PASS": "符合", "NG": "不符合", "UNKNOWN": "待审核"}[stored["conclusion"]]
        # The fact answers it counted are kept with it, so confirming one later does not change what was written.
        assert (stored["number"], stored["answers"]) == (1, {"round": 0}) and "required_from" not in stored
        assert host.values["field_ppap"] == next(option["value"] for option in options if option["label"] == label)
        assert host.values["field_opinion"].startswith(f"**{stored['summary']}**") and stored["summary"].startswith("PPAP 第 1 轮意见")
        # A field of an earlier version is left as it is.
        assert host.attachments["field_sheet"] == [{"uid": "mine", "name": "PPAP意见表-第1轮.xlsx"}] and not any(what == "field_sheet" for _, what in host.item_writes)
        shown = client.get(ITEM + "/summary", headers=supplier).json()
        assert (shown["round"]["outcome"], shown["writeback"], shown.get("audit_conclusion")) == ("complete", "done", label)

        # The next round. Feishu Project no longer lets the approver write: nothing is written until a space administrator
        # opens the approval plan, and then as them.
        host.files[0] = {**host.files[0], "uid": "another-control-plan", "name": "另一份控制计划.xlsx"}
        space.contents["another-control-plan"] = workbook_bytes("另一零件的控制计划")
        space.acting(space.supplier_key)
        client.get(ITEM + "/summary", headers=supplier)
        assert writeback() and not writeback()
        host.values["field_ppap"] = "701"
        host.refuse_writes = {space.admin_key}
        writes = len(host.item_writes)
        assert space.submit(supplier).status_code == 202
        space.prepare()
        assert writeback() and not writeback()
        assert len(host.item_writes) == writes and host.values["field_ppap"] is not None
        second_admin = str(uuid.uuid4().int)[:19]
        host.others.add(second_admin)
        other = space.enter(second_admin)
        host.space_admin = True
        assert client.get(APPROVALS, headers=other).status_code == 200
        assert writeback()
        assert host.values.get("field_ppap") is None and host.values["field_opinion"] == "**PPAP 第 2 轮审核中**\n"
        assert {writer for writer, _ in host.item_writes[writes:]} == {second_admin}

        # The approver comes first, then the space's other administrators, most recently seen first.
        second = finish_round()
        assert meego_writebacks.plan(space.api, space.tenant_id, second)["writers"] == [space.admin_key, second_admin]
        assert writeback() and not writeback()
        assert host.values["field_opinion"].startswith("**PPAP 第 2 轮意见")
        assert {writer for writer, _ in host.item_writes[writes:]} == {second_admin}


def test_a_writeback_waits_out_feishu_project_being_unreachable_and_leaves_a_conclusion_a_person_set_meanwhile(auth_store_factory, monkeypatch):
    from api.notifications import dispatch_meego_writeback
    from product.store import meego_writebacks

    with NativeSpace(auth_store_factory, monkeypatch, feishu_trial_quota_overrides={FieldDefinitionHost().enterprise: 2000}) as space:
        client, host = space.client, space.host
        host.definitions += [
            {"field_key": "field_ppap", "field_alias": "ppap_conclusion", "field_type_key": "select", "field_name": "PPAP 审核结论", "options": CONCLUSION_OPTIONS},
            {"field_key": "field_opinion", "field_alias": "ppap_opinion", "field_type_key": "multi_text", "field_name": "PPAP 审核意见"},
        ]
        host.values["field_ppap"] = "702"
        supplier = space.enter(space.supplier_key)
        space.configure()
        admin = space.enter(space.admin_key)
        assert space.submit(supplier).status_code == 202
        space.prepare()
        space.acting(space.admin_key)
        assert client.post(APPROVALS, json={"scope": "space"}, headers=admin).status_code == 201
        with space.seed._conn() as conn:
            round_id = conn.execute("SELECT round_id::text FROM product.meego_submissions WHERE tenant_id = %s AND state = 'accepted'", (space.tenant_id,)).fetchone()[0]

        def writeback() -> bool:
            with space.seed._conn() as conn:
                conn.execute("UPDATE engine.jobs SET lease_until = NULL WHERE kind = 'meego_writeback' AND status = 'queued' AND lease_until <> 'infinity'")
            return dispatch_meego_writeback(space.api, client.app.state.write_meego_round, "test-writeback")

        def job(phase: str) -> tuple:
            with space.seed._conn() as conn:
                return conn.execute("SELECT status, attempt, lease_until = 'infinity', result->>'state' FROM engine.jobs WHERE id = %s", (meego_writebacks.job_id(round_id, phase),)).fetchone()

        # Feishu Project cannot be reached: that says nothing about anyone's rights, so it is tried again for as long as
        # it takes, never parked for an administrator.
        space.unreachable = {"/work_item/story/42"}
        for _ in range(meego_writebacks.RETRIES + 3):
            assert writeback()
        assert job(meego_writebacks.OPEN) == ("queued", meego_writebacks.RETRIES + 3, False, "unavailable")
        assert host.values["field_ppap"] == "702" and host.item_writes == []

        # Meanwhile a person sets 符合 for this round: PPAP no longer clears it, and the round's result leaves it too.
        host.values["field_ppap"] = "701"
        space.unreachable = set()
        assert writeback()
        assert job(meego_writebacks.OPEN)[0] == "succeeded" and host.values["field_ppap"] == "701"
        assert host.values["field_opinion"] == "**PPAP 第 1 轮审核中**\n"

        # Its result is queued as the round ends, and again as its reports end, should the round's end not have (a round
        # a previous release finished).
        audit = space.worker.claim_job("test-worker")
        assert audit is not None and space.worker.complete_job(audit, "test-worker", {"findings": [], "coverage": {}}, "succeeded")
        assert job(meego_writebacks.RESULT)[0] == "queued"
        with space.seed._conn() as conn:
            conn.execute("DELETE FROM engine.jobs WHERE id = %s", (meego_writebacks.job_id(round_id, meego_writebacks.RESULT),))
            task_id = str(conn.execute("SELECT source_draft_id FROM product.audit_rounds WHERE id = %s", (round_id,)).fetchone()[0])
        with space.worker._conn() as conn, conn.transaction():
            space.worker._queue_finished_notification(conn, task_id, round_id)
        assert writeback() and job(meego_writebacks.RESULT)[0] == "succeeded"
        assert host.values["field_ppap"] == "701" and host.values["field_opinion"].startswith("**PPAP 第 1 轮意见")


class WrittenSpace(NativeSpace):
    """A native space with every PPAP field, and the steps a test takes to have its rounds written."""

    def __init__(self, auth_store_factory, monkeypatch, **extra):
        super().__init__(auth_store_factory, monkeypatch, feishu_trial_quota_overrides={FieldDefinitionHost().enterprise: 4000}, meego_event_tokens={CUSTOMER_PLUGIN: EVENT_TOKEN}, **extra)
        ppap_fields(self.host)

    def __enter__(self):
        super().__enter__()
        self.supplier = self.enter(self.supplier_key)
        self.configure()
        self.admin = self.enter(self.admin_key)
        return self

    def writeback(self) -> bool:
        from api.notifications import dispatch_meego_writeback

        with self.seed._conn() as conn:
            conn.execute("UPDATE engine.jobs SET lease_until = NULL WHERE kind = 'meego_writeback' AND status = 'queued' AND lease_until <> 'infinity'")
        return dispatch_meego_writeback(self.api, self.client.app.state.write_meego_round, "test-writeback")

    def write_all(self) -> None:
        for _ in range(20):
            if not self.writeback():
                return
        raise AssertionError("writebacks did not end")

    def submit_round(self) -> None:
        taken = self.submit(self.supplier)
        assert taken.status_code == 202, taken.text
        self.prepare()

    def approve(self) -> None:
        """A space administrator approves every submission of the space from PPAP points."""
        self.acting(self.admin_key)
        approved = self.client.post(APPROVALS, json={"scope": "space"}, headers=self.admin)
        assert approved.status_code == 201, approved.text

    def finish_round(self, *, ng: int = 0, unable: int = 0, passed: bool = False) -> str:
        """The Worker ends the round under way. Told nothing, it leaves every clause undecided; otherwise each audited
        file's first ``ng`` clauses are not met, its next ``unable`` could not be decided, and the rest are met."""
        audit = self.worker.claim_job("test-worker")
        assert audit is not None and audit.kind == "audit"
        round_id = str(audit.round_id)
        result: dict = {"findings": [], "coverage": {}}
        if ng or unable or passed:
            coverage, findings = [], []
            for item in self.api.get_round(round_id)["inputs"]:
                if item["role"] != "target" or not item.get("rule"):
                    continue
                fid, rule = item["file_version_id"], item["rule"]
                for index, clause in enumerate(rule["body"]["rules"]):
                    status = "NG" if index < ng else "UNABLE" if index < ng + unable else "PASS"
                    cid, key = clause["id"], f"{fid}:rule:{clause['id']}"
                    coverage.append({"file_version_id": fid, "id": cid, "coverage": "executed", "item_key": key})
                    rule_text = clause["rule_to_check"]
                    source = EvidenceSource(file_version_id=fid, kind="structure", locator=FileSpan(), excerpt="")
                    if status == "NG":
                        outcome: Met | Violated | Undetermined = Violated(
                            defect=ScopeDefect(
                                point_id=cid,
                                requirement=rule_text,
                                observation="没有写检验频次",
                                rule_quote=rule_text,
                                scope=ReadScope(total=1, checked=1),
                                sources=(source,),
                            )
                        )
                    elif status == "UNABLE":
                        outcome = Undetermined(gap=UnreadGap(point_id=cid, scope_label="签字", reason="需要核对签字是否齐全"))
                    else:
                        outcome = Met(witnesses=(source,), summary="本项符合要求")
                    proof = ClauseProof(outcomes=(outcome,))
                    semantic = {
                        "rule_version_id": rule["id"],
                        "clause_id": cid,
                        "rule_text": rule_text,
                        "sources": [anchor.model_dump(mode="json") for anchor in proof.cited_sources()],
                        "diagnostic_schema_version": "2",
                        "clause_proof": proof.model_dump(mode="json"),
                    }
                    findings.append(
                        {
                            "item_key": key,
                            "item": clause.get("rule_to_check", ""),
                            "status": status,
                            "suggestions": proof.derive_reason(),
                            "review": None,
                            "locator": {"file_version_id": fid, "rule_item_id": cid, "semantic": semantic},
                        }
                    )
            result = {"findings": findings, "coverage": {"rule_items": coverage}}
        assert self.worker.complete_job(audit, "test-worker", result, "succeeded")
        # Its report files cannot be made here, and nothing written to the work item waits for them.
        while (report := self.worker.claim_job("test-worker")) is not None:
            assert report.kind == "report_pdf" and self.worker.complete_job(report, "test-worker", {"error": "report_pdf_failed"}, "failed")
        return round_id

    def written_round(self, **ended) -> str:
        """One round from the supplier's click to its result on the work item."""
        self.submit_round()
        self.write_all()
        round_id = self.finish_round(**ended)
        self.write_all()
        return round_id

    def summary(self, *, who: str | None = None, headers: dict | None = None) -> dict:
        self.acting(who or self.supplier_key)
        shown = self.client.get(ITEM + "/summary", headers=headers or self.supplier)
        assert shown.status_code == 200 and shown.headers["Cache-Control"] == "private, no-store", shown.text
        return shown.json()

    def items(self) -> dict:
        self.acting(self.supplier_key)
        shown = self.client.get(ITEM + "/items", headers=self.supplier)
        assert shown.status_code == 200 and shown.headers["Cache-Control"] == "private, no-store", shown.text
        return shown.json()

    def plan(self, headers: dict | None = None) -> dict:
        self.acting(self.admin_key)
        shown = self.client.get(APPROVALS, headers=headers or self.admin)
        assert shown.status_code == 200, shown.text
        return shown.json()

    def job(self, round_id: str, phase: str) -> tuple | None:
        from product.store import meego_writebacks

        with self.seed._conn() as conn:
            return conn.execute("SELECT status, payload, result FROM engine.jobs WHERE id = %s", (meego_writebacks.job_id(round_id, phase),)).fetchone()

    def accepted(self) -> dict | None:
        from product.store import meego_submissions

        with self.seed._conn() as conn:
            return meego_submissions.accepted_materials(conn, self.tenant_id, OBJECT_REF)


class ApprovedSpace(WrittenSpace):
    def __enter__(self):
        super().__enter__()
        self.approve()
        return self


def test_a_declared_file_can_be_resubmitted_after_recognition_fails_without_charging(auth_store_factory, monkeypatch):
    def unavailable_model(*args, **kwargs):
        request = httpx.Request("POST", "https://model.example.test")
        response = httpx.Response(402, request=request)
        raise httpx.HTTPStatusError("Model account unavailable", request=request, response=response)

    with ApprovedSpace(auth_store_factory, monkeypatch) as space:
        request_id = str(uuid.uuid4())
        assert space.submit(space.supplier, request_id).status_code == 202
        space.prepare(rule_ai=unavailable_model)

        receipt_path = f"{ITEM}/submissions/{request_id}"
        refused = space.client.get(receipt_path, headers=space.supplier).json()["submission"]
        assert (refused["state"], refused["reason_code"]) == ("blocked", "recognition_failed")
        assert space.charged() == (0, [])
        assert space.summary()["can_submit"]

        # Resubmit the same attachment after the model becomes available.
        next_request = str(uuid.uuid4())
        assert space.submit(space.supplier, next_request).status_code == 202
        space.prepare()
        accepted = space.client.get(f"{ITEM}/submissions/{next_request}", headers=space.supplier).json()["submission"]
        assert accepted["state"] == "accepted"
        rounds, usage = space.charged()
        assert rounds == 1 and [points for _, points, _, _ in usage] == [500]
        assert space.client.get(receipt_path, headers=space.supplier).json()["submission"]["reason_code"] == "recognition_failed"


def test_a_batch_delivers_checks_once_and_refuses_a_second_charge_for_the_same_basis(auth_store_factory, monkeypatch):
    with ApprovedSpace(auth_store_factory, monkeypatch) as space:
        assert space.summary()["can_submit"]
        round_id = space.written_round(unable=2)
        shown = space.summary()
        assert shown["audit_conclusion"] == "待审核"
        assert shown["pending"] == 2 and shown["checks"] == space.host.values["field_checks"].replace("**", "")
        assert shown["audited_count"] == 1 and shown["reference_count"] == 0
        assert shown["items_round"] == round_id and shown["writeback"] == "done"
        assert not shown["can_submit"] and shown["block"]["code"] == "audit_current"
        assert space.submit(space.supplier).status_code == 409
        assert space.charged()[0] == 1
        space.host.files.append({**space.host.files[0], "uid": "new-file", "name": "new.xlsx"})
        changed = space.summary()
        assert changed["can_submit"] and not changed.get("audit_conclusion") and not changed.get("checks")


def test_material_selection_is_kept_from_display_through_preparation(auth_store_factory, monkeypatch):
    with NativeSpace(auth_store_factory, monkeypatch) as space:
        supplier = space.enter(space.supplier_key)
        space.configure()
        space.acting(space.supplier_key)
        audit = space.submit_command(supplier)
        space.host.files[0]["uid"] = "second-file"
        response = space.client.post(ITEM + "/submissions", json=audit, headers=supplier)
        assert (response.status_code, response.json()["error"]) == (409, "submission_changed")
        assert space.submission(audit["request_id"]) is None
        current = space.submit_command(supplier)
        assert current["expected_basis"] != audit["expected_basis"]
        assert space.client.post(ITEM + "/submissions", json=current, headers=supplier).status_code == 202
        known = space.client.post(ITEM + "/submissions", json=current, headers=supplier)
        assert known.status_code == 200 and known.json()["submission"]["request_id"] == current["request_id"]
        for wrong in (
            {"request_id": str(uuid.uuid4())},
            {**current, "request_id": str(uuid.uuid4()), "intent": "complete_node", "node_id": "node_handin"},
            {**current, "request_id": str(uuid.uuid4()), "expected_basis": None},
        ):
            refused = space.client.post(ITEM + "/submissions", json=wrong, headers=supplier)
            assert (refused.status_code, refused.json()["error"]) == (400, "invalid_submission_request")
            assert space.submission(wrong["request_id"]) is None
        space.host.files[0]["uid"] = "third-file"
        space.prepare()
        assert space.submission(current["request_id"])[:2] == ("blocked", "meego_material_changed")
        assert space.charged() == (0, [])


def test_a_click_that_finds_the_work_item_being_written_is_told_to_try_again(auth_store_factory, monkeypatch):
    with ApprovedSpace(auth_store_factory, monkeypatch) as space:
        monkeypatch.setattr("api.meego_routes.CLICK_WAIT_SECONDS", 0.0)
        space.acting(space.supplier_key)
        command = space.submit_command(space.supplier)
        with space.seed._conn() as holder:
            assert holder.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", ("meego-writeback:" + OBJECT_REF,)).fetchone() == (True,)
            busy = space.client.post(ITEM + "/submissions", json=command, headers=space.supplier)
            assert (busy.status_code, busy.json()["error"]) == (409, "work_item_busy")
            holder.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", ("meego-writeback:" + OBJECT_REF,))
        assert space.submission(command["request_id"]) is None and space.charged() == (0, [])
        assert space.client.post(ITEM + "/submissions", json=command, headers=space.supplier).status_code == 202


def test_bound_field_events_recheck_the_full_basis_and_never_charge(auth_store_factory, monkeypatch):
    from product.meego_writeback import void_text
    from product.store import meego_writebacks

    with ApprovedSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        host.definitions.append({"field_key": "field_drawing", "field_alias": "", "field_type_key": "multi_file", "field_name": "图纸"})
        plan = {"field_key": "field_files", "type_code": CONTROL_PLAN, "reference": False}
        space.configure([plan, {"field_key": "field_drawing", "type_code": "图纸", "reference": True}])
        round_id = space.written_round(passed=True)
        assert space.summary()["audit_conclusion"] == "符合"
        charged = space.charged()
        reads, writes = len(space.reads()), len(host.item_writes)

        unsigned = [{**materials_event("old"), "signature": signature} for signature in ("", "签名")]
        for wrong in (materials_event("old", token="another-token"), materials_event("old", at=time.time() - 3600), *unsigned):
            refused = client.post(EVENTS, json=wrong)
            assert (refused.status_code, refused.json()["error"]) == (401, "invalid_signature")
        for ignored in (
            materials_event("output", field="field_ppap"),
            materials_event("sheet", field="field_sheet"),
            materials_event("other-space", project="B"),
            materials_event("other-type", event_type=1001),
        ):
            assert client.post(EVENTS, json=ignored).status_code == 200
        assert space.job(round_id, meego_writebacks.MATERIALS) is None

        # A bound-field event alone is insufficient to withdraw a result.
        assert client.post(EVENTS, json=materials_event("no-change")).status_code == 200
        space.write_all()
        assert space.job(round_id, meego_writebacks.MATERIALS)[2]["reason"] == "materials_unchanged"
        assert len(host.item_writes) == writes

        # Adding a reference changes the basis even though the audit target stayed the same.
        host.attachments["field_drawing"] = [{"uid": "drawing-1", "name": "图纸.pdf", "size": "1KB", "type": "application/pdf"}]
        changed = materials_event("drawing", field="field_drawing")
        assert client.post(EVENTS, json=changed).status_code == 200
        space.write_all()
        assert space.job(round_id, meego_writebacks.MATERIALS)[0] == "succeeded"
        assert host.values["field_ppap"] is None
        assert all(host.values[field].splitlines()[0] == f"**{void_text(1)}**" for field in ("field_opinion", "field_checks"))
        assert {what for _, what in host.item_writes[writes:]} == {"field_ppap", "field_opinion", "field_checks"}
        assert len(space.reads()) == reads and space.charged() == charged
        assert client.post(EVENTS, json=changed).status_code == 200
        assert not space.writeback()

        shown = space.summary()
        assert shown["voided"] == {"cause": "materials"} and shown["materials"]["changed"]
        assert shown["can_submit"] and shown.get("audit_conclusion") is None
        host.values["field_ppap"] = "701"
        assert client.post(EVENTS, json=materials_event("same-basis")).status_code == 200
        space.write_all()
        assert host.values["field_ppap"] == "701"

        # An event that arrives during its check is picked up once that check ends.
        assert client.post(EVENTS, json=materials_event("before-lease")).status_code == 200
        busy = meego_writebacks.claim(space.api, "busy-writer")
        assert busy is not None and busy["phase"] == meego_writebacks.MATERIALS
        host.attachments["field_drawing"][0]["uid"] = "drawing-2"
        assert client.post(EVENTS, json=materials_event("during-lease", field="field_drawing")).status_code == 200
        meego_writebacks.finish(space.api, busy, {"state": "written"})
        assert space.job(round_id, meego_writebacks.MATERIALS)[0] == "queued"
        space.write_all()
        assert host.values["field_ppap"] is None and space.charged() == charged


def test_changing_the_standard_invalidates_the_result_without_charging(auth_store_factory, monkeypatch):
    with ApprovedSpace(auth_store_factory, monkeypatch) as space:
        space.written_round(passed=True)
        assert space.summary()["audit_conclusion"] == "符合"
        before = space.charged()
        command = space.submit_command(space.supplier)
        space.configure(customer="li")
        space.write_all()

        shown = space.summary()
        assert shown["voided"] == {"cause": "materials"} and shown["materials"]["changed"]
        assert shown["can_submit"] and shown.get("audit_conclusion") is None
        assert space.host.values["field_ppap"] is None
        refused = space.client.post(ITEM + "/submissions", json=command, headers=space.supplier)
        assert (refused.status_code, refused.json()["error"]) == (409, "submission_changed")
        assert space.submission(command["request_id"]) is None and space.charged() == before


def test_files_found_changed_by_a_read_are_checked_by_the_server_which_voids_the_conclusion_without_any_event(auth_store_factory, monkeypatch):
    """Where no event comes, whoever opens the control sets the check off; the server reads the work item as the
    round's writers, voids the round and clears the conclusion. The reader's own reading decides nothing."""
    from product.store import meego_writebacks

    with WrittenSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        space.submit_round()
        space.approve()
        space.write_all()
        round_id = space.finish_round(passed=True)
        space.write_all()
        assert host.values["field_ppap"] == "701" and space.summary()["voided"] is None
        host.files[0] = {**host.files[0], "uid": "replaced-file"}
        shown = space.summary()
        # The reader observes the replacement. The writer confirms it before making the round void.
        assert shown["evidence_limited"] and shown["checking_materials"] and shown["round"] is None
        assert (shown["voided"], shown["materials"]["changed"], shown.get("audit_conclusion"), shown["can_submit"]) == (None, None, None, False)
        status, payload, _ = space.job(round_id, meego_writebacks.MATERIALS)
        assert status == "queued" and payload["asked"]
        # Read again before the check ran: the same check, not another.
        space.summary()
        assert space.job(round_id, meego_writebacks.MATERIALS)[1] == payload
        space.write_all()
        assert host.values["field_ppap"] is None and "需要重新提交" in host.values["field_opinion"]
        shown = space.summary()
        assert shown["evidence_limited"] and not shown["checking_materials"] and shown["can_submit"] and shown.get("audit_conclusion") is None
        assert space.job(round_id, meego_writebacks.MATERIALS)[0] == "succeeded"
        # Read again and again, nothing more is queued or said.
        space.summary()
        space.write_all()
        assert host.values["field_ppap"] is None


def test_same_named_attachments_in_one_field_are_distinguishable_in_both_records_and_the_control(auth_store_factory, monkeypatch):
    with ApprovedSpace(auth_store_factory, monkeypatch) as space:
        original = space.host.files[0]
        space.host.files.append({**original, "uid": "second"})
        space.contents["second"] = workbook_bytes("第二份控制计划")
        space.written_round(ng=1, unable=1)
        labels = {group["file"] for group in space.items()["groups"]}
        assert len(labels) == 2
        checks = space.summary()["checks"]
        for label in labels:
            assert original["name"] in label and label in space.host.values["field_opinion"]
            assert label in space.host.values["field_checks"] and label in checks


def test_same_named_target_and_reference_point_to_the_audited_original_only_while_both_are_visible(auth_store_factory, monkeypatch):
    with FormSpace(auth_store_factory, monkeypatch) as space:
        filename = space.host.files[0]["name"]
        space.host.attachments["field_drawing"][0]["name"] = filename
        space.written_round(ng=1, unable=1)
        [group] = [group for group in space.items()["groups"] if filename in (group["file"] or "")]
        label = group["file"]
        assert label != filename and group["field_name"] == "控制计划"
        assert label in space.host.values["field_opinion"] and label in space.host.values["field_checks"]
        assert label in space.summary()["checks"]
        space.host.hidden[space.supplier_key] = {"field_drawing"}
        assert space.items() == {"state": "unavailable", "round": None, "groups": []}


def test_a_hidden_reference_withholds_the_round_even_when_its_audited_files_are_visible(auth_store_factory, monkeypatch):
    with FormSpace(auth_store_factory, monkeypatch) as space:
        round_id = space.written_round(unable=1)
        shown = space.items()
        assert shown["state"] == "shown" and space.summary()["pending"] > 0
        before = space.charged()
        for user, headers in ((space.supplier_key, space.supplier), (space.admin_key, space.admin)):
            space.host.hidden[user] = {"field_drawing"}
            summary = space.summary(who=user, headers=headers)
            assert summary["evidence_limited"] and summary["materials"]["count"] == 2
            assert summary["round"] is None and summary["items_round"] is None
            assert summary.get("audit_conclusion") is None and summary.get("checks") is None
            assert not summary["can_submit"]
            details = space.client.get(ITEM + "/items", headers=headers)
            assert details.json() == {"state": "unavailable", "round": None, "groups": []}
            del space.host.hidden[user]
        assert space.items() == shown and space.accepted()["round_id"] == round_id
        space.write_all()
        assert space.summary()["pending"] > 0 and space.charged() == before


def test_a_round_submitted_before_its_attachments_were_kept_is_never_taken_for_changed(auth_store_factory, monkeypatch):
    """Such a round kept no record of the files it read from the work item: whether they changed since is not known,
    so nothing says so and nothing is cleared."""
    from product.store import meego_writebacks

    with WrittenSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        space.submit_round()
        space.acting(space.admin_key)
        assert client.post(APPROVALS, json={"scope": "space"}, headers=space.admin).status_code == 201
        space.write_all()
        round_id = space.finish_round()
        space.write_all()
        with space.seed._conn() as conn:
            conn.execute("UPDATE product.meego_submissions SET materials = NULL WHERE round_id = %s", (round_id,))
        # An attachment the round did not audit, and a conclusion someone set.
        host.files.append({"uid": "never-audited", "name": "说明.txt", "size": "1KB", "type": "text/plain"})
        host.values["field_ppap"] = "701"
        shown = space.summary()
        assert shown["evidence_limited"] and shown["items_round"] is None
        assert shown["materials"]["changed"] is None and shown.get("audit_conclusion") is None and shown["voided"] is None
        assert host.values["field_ppap"] == "701"
        assert client.post(EVENTS, json=materials_event("old-round")).status_code == 200
        space.write_all()
        assert space.job(round_id, meego_writebacks.MATERIALS)[2]["reason"] == "materials_unchanged" and host.values["field_ppap"] == "701"
        assert space.summary()["voided"] is None


def test_resubmission_charges_only_the_current_files_and_keeps_each_rounds_inputs(auth_store_factory, monkeypatch):
    with WrittenSpace(auth_store_factory, monkeypatch) as space:
        space.submit_round()
        space.approve()
        space.write_all()
        first = space.finish_round(ng=1)
        space.write_all()
        original = dict(space.host.files[0])
        extra = {**original, "uid": "another-control-plan", "name": "另一份控制计划.xlsx"}
        space.contents[extra["uid"]] = workbook_bytes("另一零件的控制计划")
        rounds = [(first, {original["uid"]})]
        total_files = 1
        for files in ([original, extra], [extra]):
            space.host.files[:] = files
            space.summary()
            space.write_all()
            assert space.summary()["can_submit"]
            current = space.written_round(ng=1)
            rounds.append((current, {file["uid"] for file in files}))
            total_files += len(files)
            count, usage = space.charged()
            assert count == len(rounds) and sorted(row[1] for row in usage) == [500] * total_files
            listed = space.items()
            assert listed["round"] == {"id": current, "number": count}
            assert {(group["file"], group["field_name"]) for group in listed["groups"]} == {(file["name"], "控制计划") for file in files}
        assert space.submit(space.supplier).json()["error"] == "audit_current"
        assert space.charged()[0] == len(rounds)
        with space.seed._conn() as conn:
            kept = conn.execute("SELECT round_id, materials FROM product.meego_submissions WHERE state = 'accepted'").fetchall()
        assert {str(rid): {file["uid"] for file in materials} for rid, materials in kept} == dict(rounds)


def test_a_round_whose_materials_changed_meanwhile_writes_no_conclusion_and_says_why(auth_store_factory, monkeypatch):
    from product.meego_writeback import void_text
    from product.store import meego_writebacks

    with WrittenSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        host.values["field_ppap"] = "702"
        space.submit_round()
        space.acting(space.admin_key)
        assert client.post(APPROVALS, json={"scope": "space"}, headers=space.admin).status_code == 201
        space.write_all()
        assert host.values["field_ppap"] is None

        # The supplier replaces a file while the round is audited.
        host.files[0] = {**host.files[0], "uid": "replaced-file"}
        round_id = space.finish_round(ng=1)
        space.write_all()
        opinion = host.values["field_opinion"]
        assert host.values["field_ppap"] is None and opinion.splitlines() == [f"**{void_text(1)}**"]
        assert host.attachments.get("field_sheet", []) == []
        assert space.job(round_id, meego_writebacks.RESULT)[1]["steps"]["conclusion"]["state"] == "withheld"
        shown = space.summary()
        assert shown["evidence_limited"] and shown["round"] is None and shown["can_submit"]
        # Read back the stored invalidation independently of this viewer's redacted summary.
        with space.seed._conn() as conn:
            assert conn.execute("SELECT void_cause FROM product.meego_submissions WHERE round_id=%s", (round_id,)).fetchone() == ("materials",)
        assert client.post(EVENTS, json=materials_event("late")).status_code == 200
        space.write_all()
        assert host.values["field_ppap"] is None
        # After the server verifies the replacement, the supplier can submit the same filename again.
        current = space.written_round(unable=1)
        listed = space.items()
        assert listed["round"] == {"id": current, "number": 2}
        shown = space.summary()
        assert shown["items_round"] == current and shown["round"]["check_items"] == 1
        assert listed["groups"] == []
        assert "没有写检验频次" not in host.values["field_opinion"]


def test_the_approval_plan_lists_writebacks_that_wait_or_were_refused_and_a_refused_request_is_sent_as_nobody_else(auth_store_factory, monkeypatch):
    with WrittenSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        host.values["field_ppap"] = "702"
        space.submit_round()
        space.acting(space.admin_key)
        assert client.post(APPROVALS, json={"scope": "space"}, headers=space.admin).status_code == 201

        # Feishu Project says the approver may not write: the round waits for someone who may, and the plan says so.
        host.refuse_writes = {space.admin_key}
        space.write_all()
        [waiting] = space.plan()["writebacks"]
        assert waiting["work_item"]["name"] == "PPAP 交付" and waiting["work_item"]["url"].endswith("/A/story/detail/42")
        assert (waiting["round_number"], waiting["state"]) == (1, "waiting") and waiting["reason"] and not re.search(r"\d", waiting["reason"])

        # Another space administrator opens the plan; the round is written as them, under keys of their own.
        second_admin = str(uuid.uuid4().int)[:19]
        host.others.add(second_admin)
        other = space.enter(second_admin)
        host.space_admin = True
        assert client.get(APPROVALS, headers=other).status_code == 200
        space.write_all()
        assert host.values["field_ppap"] is None and host.values["field_opinion"] == "**PPAP 第 1 轮审核中**\n"
        keys = {writer: {key for who, what, key in host.idempotency if who == writer and what == "field_ppap"} for writer in (space.admin_key, second_admin)}
        assert len(keys[space.admin_key]) == len(keys[second_admin]) == 1 and keys[space.admin_key] != keys[second_admin]
        assert space.plan()["writebacks"] == []

        # Feishu Project refuses the opinion itself as too long: tried once, by one writer, and the plan says why.
        host.refuse_writes = set()
        host.reject_requests = {"field_opinion": (50006, "WorkItemValue Limit Exceeded")}
        tried = len(host.idempotency)
        round_id = space.finish_round()
        space.write_all()
        assert [who for who, what, _ in host.idempotency[tried:] if what == "field_opinion"] == [space.admin_key]
        assert space.job(round_id, "result")[0] == "failed"
        [failed] = space.plan()["writebacks"]
        reason = "写入「PPAP 审核意见」时，内容超过了飞书项目的长度上限，打开本页时会再试一次。"
        assert (failed["round_number"], failed["state"], failed["reason"]) == (1, "failed", reason)
        assert (failed["work_item"]["project_key"], failed["work_item"]["work_item_type_key"], failed["work_item"]["work_item_id"]) == ("A", "story", "42")
        shown = space.summary()
        assert (shown["round"]["settled"], shown["writeback"]) == (True, "failed")

        # A field of an earlier PPAP version is not one the space bound; and a check of the bound ones that wrote
        # nothing does not stand for the refused writeback, which stays listed.
        assert client.post(EVENTS, json=materials_event("sheet", field="field_sheet")).status_code == 200
        assert space.job(round_id, "materials") is None
        assert client.post(EVENTS, json=materials_event("files")).status_code == 200
        space.write_all()
        assert space.job(round_id, "materials")[2]["reason"] == "materials_unchanged" and space.job(round_id, "result")[0] == "failed"
        assert [(row["round_number"], row["state"], row["reason"]) for row in space.plan()["writebacks"]] == [(1, "failed", reason)]

        # Put right, it is tried again from where it stopped as the plan is opened, and is no longer listed once written.
        host.reject_requests = {}
        assert space.plan()["writebacks"] == [failed]
        space.write_all()
        assert space.job(round_id, "result")[0] == "succeeded" and host.values["field_opinion"].startswith("**PPAP 第 1 轮意见")
        assert space.plan()["writebacks"] == []


def test_a_round_that_did_not_run_to_its_end_writes_no_conclusion_and_asks_for_a_new_submission(auth_store_factory, monkeypatch):
    with WrittenSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        host.values["field_ppap"] = "702"
        space.submit_round()
        space.acting(space.admin_key)
        assert client.post(APPROVALS, json={"scope": "space"}, headers=space.admin).status_code == 201
        space.write_all()
        audit = space.worker.claim_job("test-worker")
        assert audit is not None and space.worker.complete_job(audit, "test-worker", {"error": "checker_crashed"}, "failed")
        space.write_all()
        assert host.values["field_ppap"] is None
        assert host.values["field_opinion"] == "**PPAP 第 1 轮没有审完，请重新提交**\n\n没有审完的文件：控制计划.xlsx。\n"
        assert host.values["field_checks"] == "**PPAP 第 1 轮没有审完，请重新提交**\n"
        shown = space.summary()
        assert (shown["round"]["state"], shown["round"]["outcome"], shown["writeback"], shown.get("audit_conclusion"), shown["can_submit"]) == ("failed", "incomplete", "done", None, True)
        # A failed round has no reviewable checks.
        assert shown["round"]["check_items"] == 0
        # Such a round lists no items: none are kept, and the control lists none.
        assert shown["items_round"] is None and space.items() == {"state": "none", "round": None, "groups": []}
        with space.seed._conn() as conn:
            assert conn.execute("SELECT payload ? 'sheet' FROM engine.jobs WHERE kind = 'meego_writeback' AND payload->>'phase' = 'result'").fetchone() == (False,)


def test_a_round_whose_opinion_cannot_be_built_is_written_and_read_as_not_run_to_its_end(auth_store_factory, monkeypatch):
    from product.store import meego_writebacks

    def unbuildable(*args, **kwargs):
        raise RuntimeError("opinion")

    with WrittenSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        host.values["field_ppap"] = "702"
        space.submit_round()
        space.acting(space.admin_key)
        assert client.post(APPROVALS, json={"scope": "space"}, headers=space.admin).status_code == 201
        space.write_all()
        round_id = space.finish_round()
        monkeypatch.setattr(meego_writebacks, "round_opinion", unbuildable)
        space.write_all()
        # Kept as such, so a later attempt writes the same and the control reads the same.
        assert space.job(round_id, "result")[1]["opinion"]["conclusion"] == "INCOMPLETE" and "sheet" not in space.job(round_id, "result")[1]
        assert space.items()["state"] == "none" and host.values["field_checks"] == "**PPAP 第 1 轮没有审完，请重新提交**\n"
        assert host.values["field_ppap"] is None and host.values["field_opinion"].startswith("**PPAP 第 1 轮没有审完，请重新提交**")
        shown = space.summary()
        assert (shown["round"]["state"], shown["round"]["outcome"], shown["writeback"], shown["can_submit"]) == ("completed", "incomplete", "done", True)


def test_a_round_whose_facts_were_kept_before_its_items_keeps_them_as_it_is_written(auth_store_factory, monkeypatch):
    from product.store import meego_writebacks

    with WrittenSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        space.submit_round()
        space.acting(space.admin_key)
        assert client.post(APPROVALS, json={"scope": "space"}, headers=space.admin).status_code == 201
        space.write_all()
        round_id = space.finish_round(ng=1, unable=1)
        space.write_all()
        written, listed = dict(host.values), space.items()
        assert listed["state"] == "shown"
        # An earlier release kept the round's facts but not its items, and its result is still to be written.
        host.values["field_opinion"] = host.values["field_checks"] = None
        with space.seed._conn() as conn:
            conn.execute(
                "UPDATE engine.jobs SET status = 'queued', payload = payload - 'steps' - 'sheet', lease_until = NULL WHERE id = %s",
                (meego_writebacks.job_id(round_id, meego_writebacks.RESULT),),
            )
        assert space.summary()["items_round"] is None
        space.write_all()
        status, payload, _ = space.job(round_id, meego_writebacks.RESULT)
        assert status == "succeeded" and "sheet" in payload
        assert (host.values["field_opinion"], host.values["field_checks"]) == (written["field_opinion"], written["field_checks"])
        assert space.summary()["items_round"] == round_id and space.items() == listed


def test_a_waiting_submission_of_a_work_item_that_ended_meanwhile_is_not_accepted_and_charges_nothing(auth_store_factory, monkeypatch):
    with NativeSpace(auth_store_factory, monkeypatch, feishu_trial_quota_overrides={FieldDefinitionHost().enterprise: 2000}) as space:
        client, host = space.client, space.host
        supplier = space.enter(space.supplier_key)
        space.configure()
        admin = space.enter(space.admin_key)
        waited = str(uuid.uuid4())
        assert space.submit(supplier, waited).status_code == 202
        space.prepare()
        assert space.submission(waited)[0] == "waiting"
        host.status = {"state_key": "closed", "is_archived_state": False}
        space.acting(space.admin_key)
        approved = client.post(APPROVALS, json={"scope": "space"}, headers=admin)
        assert approved.status_code == 201 and approved.json()["settled"] == {"accepted": 0, "waiting": 0, "not_accepted": 1}
        assert space.submission(waited)[:2] == ("blocked", "work_item_ended") and space.charged() == (0, [])


def test_native_feedback_follows_the_original_upload_and_is_cleared_on_resubmission(auth_store_factory, monkeypatch):
    with ApprovedSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        host.definitions.append({"field_key": "feedback", "field_alias": "ppap_fix_field_files", "field_type_key": "multi_text", "field_name": "整改意见"})
        space.written_round(ng=1, unable=1)
        group = space.items()["groups"][0]
        note = host.values["feedback"]
        assert group["file"] in note
        for row in group["rows"]:
            for key in ("number", "location", "problem", "fix", "basis"):
                assert row[key] in note
        assert "需要核对签字是否齐全" not in note
        host.files[0]["uid"] = "new-control-plan"
        space.summary()
        space.write_all()
        space.submit_round()
        space.write_all()
        assert not host.values["feedback"]


def test_the_control_lists_the_items_of_the_latest_round_as_its_records_were_written_from_them(auth_store_factory, monkeypatch):
    from product.opinion_sheet import render, render_checks, sheet_from_json
    from product.store import meego_writebacks

    with WrittenSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        none = {"state": "none", "round": None, "groups": []}
        shown = space.summary()
        assert (shown["round"], shown["items_round"], space.items()) == (None, None, none)

        # Only someone who may read the work item reads its items, as for the summary.
        assert client.get(ITEM + "/items").status_code == 401
        assert client.get(ITEM.replace("/A/", "/B/") + "/items", headers=space.supplier).status_code == 403
        assert client.get(ITEM.replace("/42", "/43") + "/items", headers=space.supplier).status_code == 404

        space.submit_round()
        space.acting(space.admin_key)
        approved = client.post(APPROVALS, json={"scope": "work_item", "target": OBJECT_REF}, headers=space.admin)
        assert approved.status_code == 201, approved.text
        space.write_all()
        assert host.values["field_checks"] == "**PPAP 第 1 轮审核中**\n" and space.items() == none
        round_id = space.finish_round(ng=1, unable=2)
        # Ended, its result not yet written: nothing to list yet.
        shown = space.summary()
        assert (shown["writeback"], shown["items_round"], space.items()) == ("pending", None, none)

        space.write_all()
        status, payload, _ = space.job(round_id, meego_writebacks.RESULT)
        sheet = sheet_from_json(payload["sheet"])
        listed = space.items()
        assert listed == {"state": "shown", "round": {"id": round_id, "number": 1}, "groups": [group | {"field_name": "控制计划"} for group in payload["sheet"]["groups"]]}
        attachment_field = next(field for field in host.definitions if field["field_key"] == "field_files")
        attachment_field["field_name"] = "7. 控制计划"
        assert space.items()["groups"][0] == {**listed["groups"][0], "field_name": "7. 控制计划"}
        attachment_field["field_name"] = "控制计划"
        # The control and both records come from the same kept items: same numbers, same counts.
        assert host.values["field_opinion"] == render(sheet, payload["opinion"]["summary"]) and host.values["field_checks"] == render_checks(1, sheet)
        # Only the submitted file contributes items.
        [group] = listed["groups"]
        assert (group["kind"], group["document"], group["file"], group["count"]) == ("file", "控制计划", "控制计划.xlsx", 1)
        assert {key: group["rows"][0][key] for key in ("kind", "number", "problem")} == {"kind": "item", "number": "1-1", "problem": "没有写检验频次"}
        assert "1-1）" in host.values["field_opinion"] and "没有写检验频次 →" in host.values["field_opinion"]
        assert "本次没有提交" not in json.dumps(listed, ensure_ascii=False)
        counts = payload["opinion"]["counts"]
        shown = space.summary()
        assert (shown["items_round"], shown["round"]["check_items"]) == (round_id, counts["customer"] + counts["technical"])
        # Nothing to fetch a file by, and nothing polled reads the items.
        assert not re.search(r'"(uid|url|file_version_id)"', json.dumps(listed)) and host.files[0]["uid"] not in json.dumps(listed)
        with space.seed._conn() as conn:
            assert "sheet" not in meego_writebacks.jobs_of(conn, round_id)[meego_writebacks.RESULT]["payload"]
            assert "sheet" not in meego_writebacks.stored_opinion(conn, round_id)

        # Listing reads what was kept: nothing is computed again, nothing more is asked of Feishu Project.
        def never(*args, **kwargs):
            raise AssertionError("computed again")

        monkeypatch.setattr("product.store.task_view.round_file_audits", never)
        monkeypatch.setattr(meego_writebacks, "round_opinion", never)
        reads = len(host.scope_reads)
        assert space.items() == listed and len(host.scope_reads) == reads + 1
        # Written again (a release later, or after a lost reply), the records come from the kept items too.
        written = dict(host.values)
        host.values["field_opinion"] = host.values["field_checks"] = None
        with space.seed._conn() as conn:
            conn.execute(
                "UPDATE engine.jobs SET status = 'queued', payload = payload - 'steps', lease_until = NULL WHERE id = %s",
                (meego_writebacks.job_id(round_id, meego_writebacks.RESULT),),
            )
        space.write_all()
        assert (host.values["field_opinion"], host.values["field_checks"]) == (written["field_opinion"], written["field_checks"])

        # A work item without 「PPAP 核对项」 (「补齐字段」 adds it): nothing goes there, the writeback still ends, and
        # 「PPAP 审核意见」 stays the supplier's record.
        assert sheet.checks
        host.definitions = [field for field in host.definitions if field["field_alias"] != "ppap_checks"]
        host.values["field_opinion"] = host.values["field_checks"] = None
        with space.seed._conn() as conn:
            conn.execute(
                "UPDATE engine.jobs SET status = 'queued', payload = payload - 'steps', lease_until = NULL WHERE id = %s",
                (meego_writebacks.job_id(round_id, meego_writebacks.RESULT),),
            )
        space.write_all()
        status, job_payload, result = space.job(round_id, meego_writebacks.RESULT)
        assert (status, result["state"], job_payload["steps"]["checks"]["state"]) == ("succeeded", "written", "not_configured")
        assert host.values["field_opinion"] == written["field_opinion"] and host.values["field_checks"] is None

        # Replacing the original makes the old items unavailable before the next submission is accepted.
        space.acting(space.admin_key)
        assert client.delete(APPROVALS + "/" + approved.json()["approval"]["id"], headers=space.admin).status_code == 204
        host.files[0]["uid"] = "new-control-plan"
        space.summary()
        space.write_all()
        space.submit_round()
        assert space.summary()["submission"]["state"] == "waiting" and not space.items()["groups"]


class FormSpace(ApprovedSpace):
    """A space whose form has a field per kind of file: the control plan, sample photos, drawings only
    compared against, and two nobody bound (one of them 「PPAP 资料」, which an earlier version read from)."""

    SUITES = ("UAES:U08", "UAES:U13")

    def __init__(self, auth_store_factory, monkeypatch, **extra):
        from io import BytesIO

        from PIL import Image

        super().__init__(auth_store_factory, monkeypatch, **extra)
        host = self.host
        host.definitions += [
            {"field_key": "field_photo", "field_alias": "", "field_type_key": "multi_file", "field_name": "样品照片"},
            {"field_key": "field_drawing", "field_alias": "", "field_type_key": "multi_file", "field_name": "图纸"},
            {"field_key": "field_other", "field_alias": "", "field_type_key": "multi_file", "field_name": "会议纪要"},
        ]
        # Nothing in a file's name says what it is: the field it sits in does.
        host.files[0]["name"] = "供应商资料-终版.xlsx"
        host.attachments.update(
            field_photo=[{"uid": "photo-1", "name": "IMG_0001.png", "size": "1KB", "type": "image/png"}],
            field_drawing=[{"uid": "drawing-1", "name": "A-100.xlsx", "size": "1KB", "type": "application/vnd.ms-excel"}],
            field_other=[
                {"uid": "other-1", "name": "会议纪要.xlsx", "size": "1KB", "type": "application/vnd.ms-excel"},
                {"uid": "other-2", "name": "签到表.xlsx", "size": "1KB", "type": "application/vnd.ms-excel"},
            ],
            field_old=[{"uid": "old-1", "name": "控制计划-旧.xlsx", "size": "1KB", "type": "application/vnd.ms-excel"}],
        )
        picture = BytesIO()
        Image.new("RGB", (40, 30), "white").save(picture, format="PNG")
        self.contents.update({"photo-1": picture.getvalue(), "drawing-1": workbook_bytes("图纸"), "other-1": workbook_bytes("会议纪要"), "old-1": workbook_bytes("旧控制计划")})

    def __enter__(self):
        super().__enter__()
        rows = [
            {"field_key": "field_files", "type_code": CONTROL_PLAN, "reference": False},
            {"field_key": "field_photo", "type_code": PHOTO, "reference": False},
            {"field_key": "field_drawing", "type_code": "图纸", "reference": True},
        ]
        self.configure(rows)
        return self


def test_each_file_is_audited_as_the_type_of_the_field_it_sits_in_and_unbound_fields_are_not_read_or_charged(auth_store_factory, monkeypatch):
    """S1: the space said which field holds what. A file is audited as its field's type whatever it is called, a file
    only compared against joins the batch without a charge or items of its own, and fields nobody bound are left alone."""
    with FormSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        # The older PPAP opinion sheet is outside the bound attachment fields.
        host.attachments["field_sheet"] = [{"uid": "sheet-0", "name": "PPAP意见表-第0轮.xlsx"}]
        shown = space.summary()
        # Counted: what is audited, and what is only compared against. Nothing else on the work item.
        assert (shown["materials"], shown["block"]) == ({"count": 2, "references": 1, "changed": False, "submission_changed": False}, None)

        space.submit_round()
        # Only the bound fields' files were fetched.
        assert sorted(space.downloaded) == sorted([FILE_UID, "photo-1", "drawing-1"])
        with space.seed._conn() as conn:
            scopes = [row[0]["scope"] for row in conn.execute("SELECT payload FROM engine.jobs WHERE kind = 'file_validation'").fetchall()]
            [(kept,)] = conn.execute("SELECT materials FROM product.meego_submissions WHERE state = 'accepted'").fetchall()
        # Each file is checked as what its field declares; a picture in the sample photos' field is checked as a photo.
        photo_check = {"customer_preference": "UAES", "preset_key": "U13"}
        assert len(scopes) == 3 and all(scope in scopes for scope in ({"declared_type": CONTROL_PLAN}, {"declared_type": "图纸"}, photo_check))
        assert [(file["field_key"], file["field_name"], file["name"], file["type_code"], file["reference"]) for file in kept] == [
            ("field_files", "控制计划", "供应商资料-终版.xlsx", CONTROL_PLAN, False),
            ("field_photo", "样品照片", "IMG_0001.png", PHOTO, False),
            ("field_drawing", "图纸", "A-100.xlsx", "图纸", True),
        ]
        # Charged per audited file: the drawing is free.
        rounds, usage = space.charged()
        assert rounds == 1 and [points for _, points, _, _ in usage] == [500, 500]

        space.write_all()
        round_id = space.finish_round(unable=1)
        space.write_all()
        # In the round: each audited file under the rule of its field's type, the drawing beside them as a reference.
        inputs = {item["original_filename"]: (item["role"], ((item.get("rule") or {}).get("body") or {}).get("type")) for item in space.api.get_round(round_id)["inputs"]}
        assert inputs == {"供应商资料-终版.xlsx": ("target", "控制计划"), "IMG_0001.png": ("target", PHOTO), "A-100.xlsx": ("reference", None)}
        assert host.values["field_ppap"] == "703"
        shown = space.summary()
        assert shown["pending"] == 2 and "A-100.xlsx" not in host.values["field_opinion"] + shown["checks"]
        assert sorted(space.downloaded) == sorted([FILE_UID, "photo-1", "drawing-1"])

        charged = space.charged()
        host.attachments["field_other"].append({"uid": "other-3", "name": "补充纪要.xlsx", "size": "1KB", "type": "application/vnd.ms-excel"})
        assert space.client.post(EVENTS, json=materials_event("unbound-changed", field="field_other")).status_code == 200
        space.write_all()
        assert space.summary()["audit_conclusion"] == "待审核"
        host.attachments["field_drawing"][0]["uid"] = "drawing-2"
        assert space.client.post(EVENTS, json=materials_event("drawing-changed", field="field_drawing")).status_code == 200
        space.write_all()
        changed = space.summary()
        assert changed["evidence_limited"] and changed["voided"] == {"cause": "materials"}
        assert changed.get("audit_conclusion") is None and changed.get("checks") is None
        assert space.charged() == charged and host.values["field_ppap"] is None


def test_a_file_to_audit_that_cannot_be_read_or_sits_in_two_fields_ends_the_submission_naming_it(auth_store_factory, monkeypatch):
    """The round's conclusion speaks for every file handed in to be audited. One of them nobody can read, or the same
    file in two fields: the submission ends before any round, uncharged, and the control is told which file."""
    with FormSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host

        def ended(code: str) -> str:
            request_id = str(uuid.uuid4())
            assert space.submit(space.supplier, request_id).status_code == 202
            space.prepare()
            assert space.submission(request_id)[:2] == ("blocked", code) and space.charged() == (0, [])
            space.acting(space.supplier_key)
            shown = client.get(ITEM + f"/submissions/{request_id}", headers=space.supplier).json()["submission"]
            summary = space.summary()
            # Nothing is under way, the files can be put right and submitted again, and the summary says the same.
            assert (shown["state"], summary["round"], summary["can_submit"], summary["submission"]["reason"]) == ("blocked", None, True, shown["reason"])
            assert shown["reason_code"] == code
            host.hidden[space.supplier_key] = {"field_files"}
            hidden = client.get(ITEM + f"/submissions/{request_id}", headers=space.supplier).json()["submission"]
            assert hidden["state"] == "blocked" and hidden["reason_code"] != code
            assert "未计点" in hidden["reason"] and "意见" not in hidden["reason"]
            assert space.summary()["submission"] == hidden and "xlsx" not in hidden["reason"]
            del host.hidden[space.supplier_key]
            assert client.get(ITEM + f"/submissions/{request_id}", headers=space.supplier).json()["submission"] == shown
            return shown["reason"]

        # The control plan cannot be opened; the photo and the drawing are fine. Nothing is audited without it.
        good = workbook_bytes()
        space.contents[FILE_UID] = b"not a workbook at all"
        said = ended("file_not_auditable")
        assert said.startswith("「控制计划」里的《供应商资料-终版.xlsx》不能审核：") and said.endswith("这次没有开始审核，也没有计点，请换一份能打开的文件后重新提交。")

        # A drawing that cannot be opened is only compared against: left out, and the rest is audited (checked below).
        space.contents[FILE_UID] = good
        # The same content where the drawings go and where the control plan goes: which field is right is not PPAP's to say.
        space.contents["drawing-1"] = good
        said = ended("file_in_two_fields")
        assert said == "同一份文件放进了两个栏：「控制计划」里的《供应商资料-终版.xlsx》和「图纸」里的《A-100.xlsx》。这次没有开始审核，也没有计点，请只在对的那个栏里留一份后重新提交。"
        # The very same attachment listed in two fields to audit: the same.
        space.contents["drawing-1"] = b"not a workbook at all"
        host.attachments["field_photo"].append(dict(host.files[0]))
        said = ended("file_in_two_fields")
        assert said.startswith("同一份文件放进了两个栏：「控制计划」里的《供应商资料-终版.xlsx》和「样品照片」里的《供应商资料-终版.xlsx》。")
        host.attachments["field_photo"].pop()

        # The same content twice in one field is one file to audit: audited and charged once, and counted once for the
        # result. The drawing nobody can open is left out and holds nothing up.
        host.files.append({"uid": "plan-copy", "name": "供应商资料-副本.xlsx", "size": "1KB", "type": "application/vnd.ms-excel"})
        space.contents["plan-copy"] = good
        space.submit_round()
        rounds, usage = space.charged()
        assert rounds == 1 and [points for _, points, _, _ in usage] == [500, 500]
        space.write_all()
        round_id = space.finish_round(unable=1)
        space.write_all()
        inputs = {item["original_filename"]: item["role"] for item in space.api.get_round(round_id)["inputs"]}
        assert inputs == {"供应商资料-终版.xlsx": "target", "IMG_0001.png": "target"}
        assert space.summary()["pending"] == 2
