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
    return Settings(
        feishu_app_id="meego-test-app",
        feishu_app_secret="meego-test-secret",
        meego_plugin_id=PLUGIN,
        meego_plugin_secret="plugin-secret",
        **extra,
    )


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
            token = {CUSTOMER_PLUGIN: "c-token"}.get(body.get("plugin_id"), "p-token")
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
        self.values: dict[str, object] = {}
        # What its attachment fields hold, by field key; ``files`` are those of "field_files".
        self.attachments: dict[str, list[dict]] = {}
        self.comments: list[str] = []
        # Every write to the work item: who wrote it and what.
        self.item_writes: list[tuple[str, str]] = []
        # People Feishu Project refuses any write to the work item, as it says so: 10001 No Permission.
        self.refuse_writes: set[str] = set()
        # Writes Feishu Project refuses as requests, whoever sends them: what is written (a field key, "comment") -> err_code, err_msg.
        self.reject_requests: dict[str, tuple[int, str]] = {}
        # Every write's idempotency key: who sent it, what, and the key.
        self.idempotency: list[tuple[str, str, str | None]] = []
        self.lose_comment_ack = False
        # Work item 42's status (获取工作项详情 work_item_status) and its node flow (获取工作流详情 workflow_nodes).
        self.status: dict = {"state_key": "started", "is_archived_state": False}
        self.template = {"template_id": 700, "version": 1}
        self.required: dict[str, dict] = {}
        self.nodes: list[dict] = [{"id": "node_ppap", "state_key": "ppap_review", "status": 2}]
        # How its nodes connect; None when the answer carries no connections.
        self.connections: list[dict] | None = []
        self.workflow_reads: list[str] = []
        # Run once right after the next workflow read is answered: what changed while that answer was on its way.
        self.after_workflow_read: Callable[[], None] | None = None
        # Every node operation asked for: who, the node's state key and the request's body.
        self.node_calls: list[tuple[str, str, dict]] = []
        # Node operations Feishu Project refuses, as it answers them: (state key, action) -> HTTP status, err_code, outer and inner words.
        self.node_refusals: dict[tuple[str, str], tuple[int, int, str, str]] = {}
        self.lose_node_ack = False
        # Fields nobody may edit now, as a node's form locks them (10001, naming the field).
        self.locked: set[str] = set()
        # Every file put into an attachment field: who, the field, its name and bytes.
        self.uploads: list[tuple[str, str, str, bytes]] = []
        # Node operations answered for (200) that leave the node where it was, by (state key, action).
        self.inert_nodes: set[tuple[str, str]] = set()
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
        fields = [{"field_key": "field_files", "field_type_key": "multi_file", "field_alias": "", "field_name": "附件", "field_value": self.files}]
        for definition in self.definitions:
            key, kind = definition["field_key"], definition["field_type_key"]
            if kind == "multi_file" and key != "field_files":
                fields.append({"field_key": key, "field_type_key": kind, "field_value": self.attachments.get(key, [])})
            elif kind == "select" and self.values.get(key):
                fields.append({"field_key": key, "field_type_key": kind, "field_value": {"label": "?", "value": self.values[key]}})
            elif kind == "multi_text" and self.values.get(key):
                text = self.values[key]
                fields.append({"field_key": key, "field_type_key": kind, "field_value": {"doc_text": text.replace("**", "")}, **({"field_value_markdown": {"markdown": text}} if markdown else {})})
            elif kind in {"date", "text"} and self.values.get(key) is not None:
                fields.append({"field_key": key, "field_type_key": kind, "field_value": self.values[key]})
        return fields

    def node(self, key: str) -> dict:
        return next(row for row in self.nodes if row["state_key"] == key)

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
        kind = next((field["field_type_key"] for field in self.definitions if field["field_key"] == key), None)
        if "field_value_markdown" in update:
            self.values[key] = update["field_value_markdown"]["markdown"]
        elif kind == "multi_file":
            # An attachment field is emptied with null; files come in by upload alone.
            assert update["field_value"] is None
            self.attachments[key] = []
        elif kind in {"date", "text"}:
            assert update["field_value"] is None or isinstance(update["field_value"], int if kind == "date" else str)
            self.values[key] = update["field_value"]
        else:
            # Feishu Project takes an option as its label and id; null clears the field.
            assert update["field_value"] is None or set(update["field_value"]) == {"label", "value"}
            self.values[key] = update["field_value"] and update["field_value"]["value"]

    def operate(self, request: httpx.Request, key: str, body: dict) -> httpx.Response:
        """节点完成/回滚 as the demo space answered it (2026-12-11): the fields that ride with it are written first, a
        completion starts the nodes that follow, a rollback takes them back to not started."""
        writer, action = request.headers["X-User-Key"], body["action"]
        assert writer in {self.user_key, *self.others} and request.headers["X-Plugin-Token"] == self.plugin_token and set(body) <= {"action", "rollback_reason", "fields"}
        self.idempotency.append((writer, f"node:{key}:{action}", request.headers.get("X-IDEM-UUID")))
        self.node_calls.append((writer, key, body))
        if (key, action) in self.node_refusals:
            status, code, outer, inner = self.node_refusals[(key, action)]
            # Without Feishu Project's own code (a gateway's 5xx) nothing says whether the node moved.
            return self.refusal(status, code, outer, inner) if code else httpx.Response(status, json={})
        if refused := self.locked_among([pair["field_key"] for pair in body.get("fields", [])]):
            return refused
        if (key, action) in self.inert_nodes:
            return httpx.Response(200, json={"err_code": 0, "err_msg": "", "err": {}, "data": {}})
        node, now = self.node(key), datetime.now(timezone.utc).isoformat()
        followers = [self.node(link["target_state_key"]) for link in self.connections or [] if link["source_state_key"] == key]
        if action == "confirm":
            if node["status"] != 2:
                return self.refusal(
                    400, 20016 if node["status"] == 1 else 20017, "Node state", "Node Is Not Arrived, Could Not Be operated" if node["status"] == 1 else "Node Is Completed, Could Not Be Completed"
                )
            node.update(status=3, actual_finish_time=now)
            for follower in followers:
                if follower["status"] == 1:
                    follower.update(status=2, actual_begin_time=now, actual_finish_time="")
        else:
            assert body["rollback_reason"].strip() and len(body["rollback_reason"]) <= 300
            if node["status"] != 3:
                return self.refusal(400, 20037, "Node Is not completed", "Node Is not completed, Could Not Be Rollback")
            node.update(status=2, actual_begin_time=now, actual_finish_time="")
            for follower in followers:
                follower.update(status=1, actual_begin_time="", actual_finish_time="")
        for pair in body.get("fields", []):
            self.put(pair)
        if self.lose_node_ack:
            raise httpx.ReadTimeout("lost reply", request=request)
        return httpx.Response(200, json={"err_code": 0, "err_msg": "", "err": {}, "data": {}})

    def upload(self, request: httpx.Request) -> httpx.Response:
        """One file appended to an attachment field (multipart ``file`` and ``field_key``); no idempotency key is taken."""
        writer = request.headers["X-User-Key"]
        assert writer in {self.user_key, *self.others} and request.headers["X-Plugin-Token"] == self.plugin_token and "X-IDEM-UUID" not in request.headers
        boundary = request.headers["content-type"].split("boundary=")[1].encode()
        parts = [part.partition(b"\r\n\r\n") for part in request.content.split(b"--" + boundary) if b"\r\n\r\n" in part]
        field_key = next(data[:-2].decode() for head, _, data in parts if b'name="field_key"' in head)
        head, data = next((head, data[:-2]) for head, _, data in parts if b"filename=" in head)
        name = re.search(rb'filename="([^"]*)"', head).group(1).decode()
        if writer in self.refuse_writes:
            return httpx.Response(200, json={"err_code": 10001, "err_msg": "No Permission", "err": {}})
        if refused := self.locked_among([field_key]):
            return refused
        self.item_writes.append((writer, field_key))
        self.uploads.append((writer, field_key, name, data))
        self.attachments.setdefault(field_key, []).append(
            {"uid": "uploaded-" + uuid.uuid4().hex, "name": name, "size": f"{len(data)}B", "type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}
        )
        return httpx.Response(200, json={"err_code": 0, "data": {}})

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
        if path == "/open_api/work_item/transition_required_info/get":
            assert request.headers["X-User-Key"] in {self.user_key, *self.others}
            assert (body["project_key"], body["work_item_type_key"], body["work_item_id"]) == ("A", "story", 42)
            return httpx.Response(200, json={"err_code": 0, "data": self.required.get(body["state_key"], {})})
        if path == "/open_api/A/work_item/story/42/workflow/query":
            # Read as the person, for node flows (/b/helpcenter/1p8d7djs/5hcmcl04).
            assert request.headers["X-User-Key"] in {self.user_key, *self.others} and body == {"flow_type": 0}
            self.workflow_reads.append(request.headers["X-User-Key"])
            answer = httpx.Response(200, json={"err_code": 0, "data": {**self.template, "workflow_nodes": self.nodes, **({} if self.connections is None else {"connections": self.connections})}})
            if hook := self.after_workflow_read:
                self.after_workflow_read = None
                hook()
            return answer
        if request.method == "POST" and (operated := re.fullmatch(r"/open_api/A/workflow/story/42/node/([^/]+)/operate", path)):
            return self.operate(request, operated.group(1), body)
        if request.method == "POST" and path == "/open_api/A/work_item/story/42/file/upload":
            return self.upload(request)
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
        if path == "/open_api/comment/query":
            assert body["need_rich_text_mark_down"] is True
            rows = [{"status": "NORMAL", "content": {"rich_text": {"doc_text": text, "markdown_content": {"markdown": text}}}} for text in reversed(self.comments)]
            return httpx.Response(200, json={"err_code": 0, "data": {"comments": rows, "next_cursor": ""}})
        if path == "/open_api/comment/create":
            assert body["object"] == {"type": "WORKITEM", "work_item_type_key": "story", "work_item_id": "42"} and body["content"]["type"] == "RICHTEXT"
            if refused := self.write(request, "comment"):
                return refused
            self.comments.append(body["content"]["markdown"])
            if self.lose_comment_ack:
                raise httpx.ReadTimeout("lost reply", request=request)
            return httpx.Response(200, json={"err_code": 0, "data": {"comment_id": "c1"}})
        if request.method == "PUT" and path == "/open_api/A/field/story":
            assert request.headers["X-User-Key"] == self.user_key
            definition = next(f for f in self.definitions if f["field_key"] == body["field_key"])
            for change in body["field_value"]:
                if change["action"] == 1:
                    next(o for o in definition["options"] if o["value"] == change["value"])["label"] = change["label"]
                else:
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
                    colors = [{"label": "符合", "color": "green-1"}, {"label": "不符合", "color": "red-1"}, {"label": "待审核", "color": "orange-1"}, {"label": "人工放行", "color": "blue-1"}]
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
        meego_configuration_installations={plugin: [{"review_paths": extra.pop("review_paths", []), "meego_tenant_key": host.tenant, "project_key": project, "ppap_tenant_key": host.enterprise}]},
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
    """The customer's own form: a numbered field per document type, one for drawings, the review's, and others never offered."""
    host.definitions = [
        {"field_key": "f_plan", "field_alias": "", "field_type_key": "multi_file", "field_name": "5. 控制计划（CP）"},
        {"field_key": "f_material", "field_alias": "", "field_type_key": "multi_file", "field_name": "材料证明"},
        {"field_key": "f_drawing", "field_alias": "", "field_type_key": "multi_file", "field_name": "图纸"},
        {"field_key": "f_other", "field_alias": "", "field_type_key": "multi_file", "field_name": "会议纪要"},
        {"field_key": "f_gone", "field_alias": "", "field_type_key": "multi_file", "field_name": "旧附件", "is_obsoleted": True},
        {"field_key": "f_owner", "field_alias": "", "field_type_key": "user", "field_name": "负责人"},
    ]
    review_fields(host)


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
        assert client.post(path, json={**auth, "settings": {"customer": "uaes", "type_fields": [], "review_fields": {}}}).status_code == 400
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
        chosen = {"customer": "uaes", "type_fields": [{"field_key": "f_plan", "type_code": CONTROL_PLAN, "reference": False}], "review_fields": {}}
        assert client.post(path, json={**auth, "work_item_type_key": "story", "settings": chosen}).status_code == 200
        assert client.post(path, json=auth).json()["configured_types"] == ["story"]
    with store._conn() as conn:
        types = conn.execute("SELECT work_item_type_key FROM product.meego_space_settings WHERE meego_tenant_key = %s", (host.tenant,)).fetchall()
    assert types == [("story",)]


def test_the_configuration_prefills_both_tables_by_name_and_refuses_a_field_bound_twice_naming_it(auth_store_factory):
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
            ("field_approval", "select"),
            ("field_category", "text"),
            ("field_deadline", "date"),
            ("field_list", "attachment"),
        ]
        assert preview["catalog"][4]["options"] == [{"label": label, "value": str(801 + index)} for index, label in enumerate(["完全认可", "条件认可", "不认可"])]
        # A customer is named by its code in the register, with the document types of its set.
        customer = next(row for row in preview["customers"] if row["code"] == "uaes")
        assert set(customer) == {"code", "name", "types"} and {CONTROL_PLAN, MATERIAL, PHOTO} <= {row["code"] for row in customer["types"]}
        assert {row["code"] for row in preview["reference_kinds"]} == {"图纸", "E12", "E11A"}
        # What it pre-fills comes from the fields' names alone, per customer, and is only a proposal: nothing is saved.
        proposed = preview["suggested"]
        assert {"field_key": "f_plan", "type_code": CONTROL_PLAN, "reference": False} in proposed["type_fields"]["uaes"]
        assert {"field_key": "f_drawing", "type_code": "图纸", "reference": True} in proposed["type_fields"]["uaes"]
        assert not any(row["field_key"] == "f_other" for row in proposed["type_fields"]["uaes"]) and set(proposed["type_fields"]) == {row["code"] for row in preview["customers"]}
        assert proposed["review_fields"] == REVIEW_FIELDS

        story = {**auth, "work_item_type_key": "story"}
        plan = {"field_key": "f_plan", "type_code": CONTROL_PLAN, "reference": False}
        drawing = {"field_key": "f_drawing", "type_code": "图纸", "reference": True}

        def refused(type_fields: list, review: dict | None = None, customer: str = "uaes") -> tuple:
            answer = client.post(path, json={**story, "settings": {"customer": customer, "type_fields": type_fields, "review_fields": review or {}}})
            assert answer.json()["message"] and not re.search(r"[a-z_]{4,}", answer.json()["message"].replace("f_plan", "")), answer.text
            return answer.status_code, answer.json()["error"]

        # What cannot be saved, each said by its own code (a choice that cannot stand is a conflict), and nothing of it is kept.
        assert refused([plan], customer="nobody") == (409, "customer_not_offered")
        assert refused([{**plan, "type_code": "NOT-A-TYPE"}]) == (409, "type_not_in_customer")
        assert refused([{**plan, "field_key": "field_approval"}]) == (409, "field_not_attachment")
        assert refused([{**plan, "field_key": "f_gone"}]) == (409, "field_not_attachment")
        assert refused([plan, {**drawing, "field_key": "f_plan"}]) == (409, "field_bound_twice")
        twice = client.post(path, json={**story, "settings": {"customer": "uaes", "type_fields": [plan, {**drawing, "field_key": "f_plan"}], "review_fields": {}}})
        assert twice.json()["message"] == "「5. 控制计划（CP）」被选了不止一次，一个栏只能选一次。"
        assert refused([plan], {"list_field_key": "f_plan"}) == (409, "field_bound_twice")
        assert refused([plan], {"deadline_field_key": "field_category"}) == (409, "field_type_mismatch")
        assert refused([plan], {"approval_field_key": "field_approval", "approved_option": "801", "conditional_option": "801"}) == (409, "approval_options_invalid")
        assert refused([plan], {"approved_option": "801"}) == (409, "approval_options_invalid")
        assert refused([plan, {**plan, "field_key": "f_material"}]) == (400, "invalid_space_settings")
        for wrong in (
            {"customer": "uaes"},
            {"customer": "uaes", "type_fields": [plan], "review_fields": {}, "required_types": []},
            {"customer": "uaes", "type_fields": [{"field_key": "f_plan"}], "review_fields": {}},
        ):
            answer = client.post(path, json={**story, "settings": wrong})
            assert (answer.status_code, answer.json()["error"]) == (400, "invalid_space_settings")
        assert client.post(path, json=story).json()["settings"] is None

        # Saved: the bound fields in the customer's order, those only compared against last; one kind may sit in several fields.
        chosen = {
            "customer": "uaes",
            "type_fields": [drawing, {**drawing, "field_key": "f_other"}, {"field_key": "f_material", "type_code": MATERIAL, "reference": False}, plan],
            "review_fields": REVIEW_FIELDS,
        }
        saved = client.post(path, json={**story, "settings": chosen}).json()["settings"]
        assert set(saved) == {"customer", "type_fields", "review_fields", "updated_by", "updated_at"} and saved["updated_at"]
        assert (saved["customer"], saved["review_fields"]) == ("uaes", REVIEW_FIELDS)
        assert [(row["field_key"], row["reference"]) for row in saved["type_fields"]] == [("f_material", False), ("f_plan", False), ("f_drawing", True), ("f_other", True)]
        assert client.post(path, json=story).json()["settings"] == saved
        # Saved again it replaces what was chosen; a review's outcome may go nowhere at all.
        less = client.post(path, json={**story, "settings": {"customer": "uaes", "type_fields": [plan], "review_fields": {}}}).json()["settings"]
        assert less["type_fields"] == [plan] and set(less["review_fields"].values()) == {None}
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
        assert [option_color(conclusion, value) for value in ("701", "702", "703", "704")] == ["green-1", "red-1", "orange-1", "blue-1"]
        # Files are read from the fields the space bound and nowhere else: PPAP's own fields are never among them.
        host.definitions.append({"field_key": "other_field", "field_alias": "invoice_files", "field_name": "其他业务附件", "field_type_key": "multi_file"})
        host.metadata_only_files = True
        package = adapter.work_item_files(host.user_key, item, {"other_field": {"type_code": CONTROL_PLAN, "reference": False}, "field_gone": {"type_code": MATERIAL, "reference": False}})
        assert package["bound_field_keys"] == ["other_field"] and [(f["name"], f["field_key"], f["type_code"]) for f in package["files"]] == [("invoice_files.pdf", "other_field", CONTROL_PLAN)]
        assert adapter.work_item_files(host.user_key, item, {})["files"] == []


def test_an_older_conclusion_field_gets_its_missing_options_keeping_the_one_it_renames(auth_store_factory):
    host = FieldDefinitionHost()
    legacy = [{"label": label, "value": str(701 + index), "is_disabled": 2} for index, label in enumerate(["符合", "不符合", "尚有未确定项"])]
    host.definitions = [{"field_key": "field_ppap", "field_alias": "ppap_conclusion", "field_type_key": "select", "field_name": "PPAP 审核结论", "options": legacy}]
    store = auth_store_factory(registered(host), reset=False, role="api")
    path = "/integrations/meego/configuration"
    command = {"code": "good-code", "project_key": "A", "work_item_type_key": "story"}
    with httpx.Client(transport=httpx.MockTransport(host)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        preview = client.post(path, json=command).json()["fields"][0]
        assert (preview["state"], preview["detail"]) == ("options_missing", "还缺选项「待审核」「人工放行」。") and not host.writes
        applied = client.post(path, json={**command, "apply": True}).json()["fields"]
        assert (applied[0]["state"], applied[0]["detail"]) == ("ready", "已补齐选项，并已在飞书项目中核实。")
        # 尚有未确定项 became 待审核 under its own id, so work items that hold it now read 待审核.
        assert [(o["label"], o["value"]) for o in host.definitions[0]["options"]] == [("符合", "701"), ("不符合", "702"), ("待审核", "703"), ("人工放行", "704")]
        # The renamed option keeps its colour and place; the added one is given its own colour and goes last.
        assert {"options": [("待审核", None, None), ("人工放行", "blue-1", 4)]} in host.writes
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
        # 「PPAP 资料」, which an earlier version created, is an attachment field like any other now: bound or left.
        assert [f["field_key"] for f in plan["catalog"]] == ["old", "invoice"]
        adapter = MeegoClient(http, store.settings)
        item = work_item("A", "story", "42")
        assert adapter.standard_field(host.user_key, item, OPINION) is None
        # Left unbound its files are not read: they are only counted among the fields nobody audited. PPAP's own are not.
        host.metadata_only_files = True
        listed = adapter.work_item_files(host.user_key, item, {"invoice": {"type_code": CONTROL_PLAN, "reference": False}})
        assert [f["field_key"] for f in listed["files"]] == ["invoice"] and listed["others"] == [{"field_key": "old", "name": "PPAP 资料", "count": 1}]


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
    {"label": label, "value": str(701 + index), "is_disabled": 2, "color": color}
    for index, (label, color) in enumerate([("符合", "green-1"), ("不符合", "red-1"), ("待审核", "orange-1"), ("人工放行", "blue-1")])
]


def ppap_fields(host: FieldDefinitionHost) -> None:
    """The space's PPAP fields, as configuring would create them, and two an earlier version created."""
    host.definitions += [
        {"field_key": "field_ppap", "field_alias": "ppap_conclusion", "field_type_key": "select", "field_name": "PPAP 审核结论", "options": CONCLUSION_OPTIONS},
        {"field_key": "field_opinion", "field_alias": "ppap_opinion", "field_type_key": "multi_text", "field_name": "PPAP 审核意见"},
        {"field_key": "field_checks", "field_alias": "ppap_checks", "field_type_key": "multi_text", "field_name": "PPAP 核对项"},
        {"field_key": "field_sheet", "field_alias": "ppap_opinion_sheet", "field_type_key": "multi_file", "field_name": "PPAP 意见表"},
        {"field_key": "field_old", "field_alias": "ppap_files", "field_type_key": "multi_file", "field_name": "PPAP 资料"},
    ]


APPROVAL_OPTIONS = [{"label": label, "value": str(801 + index), "is_disabled": 2} for index, label in enumerate(["完全认可", "条件认可", "不认可"])]
REVIEW_FIELDS = {
    "approval_field_key": "field_approval",
    "approved_option": "801",
    "conditional_option": "802",
    "rejected_option": "803",
    "category_field_key": "field_category",
    "deadline_field_key": "field_deadline",
    "list_field_key": "field_list",
}


def review_fields(host: FieldDefinitionHost) -> None:
    """The customer's own fields a review's outcome goes to, named as 联电's form names them."""
    host.definitions += [
        {"field_key": "field_approval", "field_alias": "", "field_type_key": "select", "field_name": "认可状态", "options": APPROVAL_OPTIONS},
        {"field_key": "field_category", "field_alias": "", "field_type_key": "text", "field_name": "条件认可分类"},
        {"field_key": "field_deadline", "field_alias": "", "field_type_key": "date", "field_name": "条件认可截止日期"},
        {"field_key": "field_list", "field_alias": "", "field_type_key": "multi_file", "field_name": "条件认可清单"},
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


def rollback_event(key: str, node: str = "node_ppap", *, project: str = "A", one_item: bool = False, **more) -> dict:
    """A 节点回滚 event: the nodes a rollback took back to under way. Its work item comes as a list (the documented
    shape) or, with ``one_item``, as the one object."""
    item = {"work_item_id": 42, "work_item_name": "PPAP 交付", "work_item_type_key": "62eb2cff38a66d197ac17d2f"}
    data = {
        "event_type": 2004,
        "idempotent_key": key,
        "project_key": project,
        "tenant_id": "tenant",
        "node_info": {"update_nodes": [node]},
        "reason": "退回",
        "user_info": {"user_key": "1"},
        "work_item_info": item if one_item else [item],
        "work_item_type_key": "62eb2cff38a66d197ac17d2f",
    }
    return signed_event(data, **more)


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

    def configure(self, type_fields: list[dict] | None = None, review_fields: dict | None = None) -> dict:
        """The space's mappings: which attachment field holds which type (the control plan's field unless told),
        and where a review's outcome is written (nowhere unless told)."""
        self.acting(self.admin_key)
        rows = [{"field_key": "field_files", "type_code": CONTROL_PLAN, "reference": False}] if type_fields is None else type_fields
        settings = {"customer": "uaes", "type_fields": rows, "review_fields": review_fields or {}}
        body = {"code": "good-code", "plugin_id": CUSTOMER_PLUGIN, "project_key": "A", "work_item_type_key": "story", "settings": settings}
        configured = self.client.post("/integrations/meego/configuration", json=body)
        assert configured.status_code == 200, configured.text
        return configured.json()["settings"]

    def submit(self, headers: dict, request_id: str | None = None, node_id: str | None = None):
        self.acting(self.supplier_key)
        body = self.submit_command(headers, request_id, node_id)
        return self.client.post(ITEM + "/submissions", json=body, headers=headers)

    def submit_command(self, headers: dict, request_id: str | None = None, node_id: str | None = None) -> dict:
        node = {"node_id": node_id} if node_id else {}
        shown = self.client.get(ITEM + "/summary", params=node, headers=headers).json()
        return {"request_id": request_id or str(uuid.uuid4()), **node, "intent": "complete_node" if shown.get("can_complete") else "audit", "expected_basis": shown.get("submission_basis")}

    def prepare(self) -> None:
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
                process_claimed(self.worker, job, "test-worker", rule_ai=recognize)
        raise AssertionError("the preparation did not end")

    def reads(self) -> list[dict]:
        """The summary and review reads of work items so far, as the log counts them."""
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
        assert (summary["mode"], summary["can_complete"], summary["can_release"], summary["handin"], summary["voided"], summary["returned"], summary["review"]) == (
            "submit",
            False,
            False,
            None,
            None,
            None,
            None,
        )
        assert "required_documents" not in summary
        assert summary["field_stale"] is False and (summary["node"], summary["work_item"], summary["writeback"], summary["estimate"]) == (None, {"ended": False}, None, None)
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
        assert summary["estimate"] is None or set(summary["estimate"]) == {"per_file_seconds"}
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
        assert summary["estimate"] is None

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
        assert not shown["can_submit"] and not shown["can_complete"]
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
        assert {writer for writer, _ in host.item_writes} == {space.admin_key} and host.comments == []
        space.acting(space.supplier_key)
        assert client.get(ITEM + "/summary", headers=supplier).json()["field_conclusion"] is None

        # Ended: its opinion, its conclusion, then one comment telling the submitter. Report files are not waited for.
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
        [comment] = host.comments
        assert comment.startswith("@飞书项目用户<!-- mention:") and f'"id": "{space.supplier_key}"' in comment and "\n" not in comment
        fixes = stored["counts"]["supplier"]
        assert comment.endswith(f" 第 1 轮：需修改 {fixes} 处，详见「PPAP 审核意见」" if fixes else " 第 1 轮：无需修改，详见「PPAP 审核意见」")
        shown = client.get(ITEM + "/summary", headers=supplier).json()
        assert (shown["round"]["outcome"], shown["writeback"], shown["field_conclusion"]) == ("complete", "done", label)
        assert shown["field_conclusion_color"] == next(option["color"] for option in options if option["label"] == label)

        # The next round. Feishu Project no longer lets the approver write: nothing is written until a space administrator
        # opens the approval plan, and then as them.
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
        assert len(host.comments) == 2 and " 第 2 轮：" in host.comments[1] and host.values["field_opinion"].startswith("**PPAP 第 2 轮意见")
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

        # Meanwhile a person sets 人工放行 for this round: PPAP no longer clears it, and the round's result leaves it too.
        host.values["field_ppap"] = "704"
        space.unreachable = set()
        assert writeback()
        assert job(meego_writebacks.OPEN)[0] == "succeeded" and host.values["field_ppap"] == "704"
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
        assert host.values["field_ppap"] == "704" and host.values["field_opinion"].startswith("**PPAP 第 1 轮意见")
        [comment] = host.comments
        assert " 第 1 轮：" in comment and "\n" not in comment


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

    def submit_round(self, node_id: str | None = None) -> None:
        taken = self.submit(self.supplier, node_id=node_id)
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
                        outcome = Violated(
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

    def written_round(self, node_id: str | None = None, **ended) -> str:
        """One round from the supplier's click to its result on the work item."""
        self.submit_round(node_id)
        self.write_all()
        round_id = self.finish_round(**ended)
        self.write_all()
        return round_id

    def summary(self, node_id: str | None = None, *, who: str | None = None, headers: dict | None = None) -> dict:
        self.acting(who or self.supplier_key)
        shown = self.client.get(ITEM + "/summary", params={"node_id": node_id} if node_id else None, headers=headers or self.supplier)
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


class HandoverSpace(WrittenSpace):
    """A written space whose work item hands its files in from the supplier's node to the SQE's review node, the
    customer's own fields for a review's outcome chosen, and every submission approved from PPAP points."""

    def __init__(self, auth_store_factory, monkeypatch, **extra):
        extra.setdefault("review_paths", [{"work_item_type_key": "story", "template_id": 700, "versions": [1], "handin": "handin", "review": "sqe_review"}])
        super().__init__(auth_store_factory, monkeypatch, **extra)
        host = self.host
        self.sqe_key = str(uuid.uuid4().int)[:19]
        host.others.add(self.sqe_key)
        began = datetime.now(timezone.utc).isoformat()
        host.nodes = [
            {"id": "node_handin", "state_key": "handin", "name": "递交 PPAP 资料", "status": 2, "owners": [self.supplier_key], "actual_begin_time": began, "actual_finish_time": ""},
            {"id": "node_review", "state_key": "sqe_review", "name": "SQE 评审", "status": 1, "owners": [self.sqe_key], "actual_begin_time": "", "actual_finish_time": ""},
        ]
        host.connections = [{"source_state_key": "handin", "target_state_key": "sqe_review"}]
        review_fields(host)

    def __enter__(self):
        super().__enter__()
        self.configure(review_fields=REVIEW_FIELDS)
        self.sqe = self.enter(self.sqe_key)
        self.approve()
        return self

    def handed_round(self, **ended) -> str:
        """A round submitted from the hand-in node, to its result on the work item."""
        return self.written_round("node_handin", **ended)

    def review(self, node_id: str = "node_review", *, who: str | None = None, headers: dict | None = None):
        self.acting(who or self.sqe_key)
        return self.client.get(ITEM + "/review", params={"node_id": node_id}, headers=headers or self.sqe)

    def confirm(self, request_id: str | None = None, **body):
        """The SQE confirms from the review node's control."""
        self.acting(self.sqe_key)
        payload = {"request_id": request_id or str(uuid.uuid4()), "node_id": "node_review", "expected_round_id": (self.handed() or {}).get("round_id")}
        payload["expected_node_began_at"] = self.host.node("sqe_review")["actual_begin_time"]
        if body.keys() & {"items", "added", "note"} and "expected_review_scope" not in body:
            payload["expected_review_scope"] = self.review().json().get("review_scope")
        return self.client.post(ITEM + "/review", json={**payload, **body}, headers=self.sqe)

    def release(self, headers: dict, who: str, **body):
        shown = self.summary("node_handin", who=who, headers=headers)
        payload = {"request_id": str(uuid.uuid4()), "node_id": "node_handin", "expected_round_id": (self.handed() or {}).get("round_id"), "expected_basis": shown["submission_basis"]}
        return self.client.post(ITEM + "/release", json={**payload, **body}, headers=headers)

    def stored_review(self, round_id: str) -> dict | None:
        from product.store import meego_reviews

        with self.seed._conn() as conn:
            return meego_reviews.read(conn, self.tenant_id, round_id)

    def handed(self) -> dict | None:
        from product.store import meego_submissions

        with self.seed._conn() as conn:
            return meego_submissions.handoff(conn, self.tenant_id, OBJECT_REF)

    def again(self, round_id: str, phase: str = "result") -> None:
        """Take a writeback of the round up once more from its start, as after a lost reply or a later release."""
        from product.store import meego_writebacks

        with self.seed._conn() as conn:
            conn.execute("UPDATE engine.jobs SET status = 'queued', payload = payload - 'steps', lease_until = NULL WHERE id = %s", (meego_writebacks.job_id(round_id, phase),))
        self.write_all()


HANDIN_NODE = {"key": "handin", "name": "递交 PPAP 资料"}


def test_a_passing_round_completes_its_node_as_the_submitter_and_tells_the_reviewers(auth_store_factory, monkeypatch):
    """S2: the round passed, so the server completes the node it was submitted from, as the supplier and nobody else."""
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        shown = space.summary("node_handin")
        assert (shown["mode"], shown["can_submit"], shown["handin"], shown["review"]) == ("submit", True, None, None)
        space.submit_round("node_handin")
        space.write_all()
        # Nothing moves while the round is audited.
        assert host.node_calls == [] and space.summary("node_handin")["handin"] is None
        round_id = space.finish_round(unable=2)
        space.write_all()

        # 待审核 lets the files through: the hand-in node is completed once, as the submitter, and the review node starts.
        assert host.values["field_ppap"] == "703"
        assert host.node_calls == [(space.supplier_key, "handin", {"action": "confirm"})]
        assert (host.node("handin")["status"], host.node("sqe_review")["status"]) == (3, 2)
        # When it was handed in is Feishu Project's own time for the node.
        handed = space.handed()
        assert (handed["handin"], handed["handin_by"], handed["node_key"]) == ("done", space.supplier_key, "handin")
        assert handed["handed_at"] == datetime.fromisoformat(host.node("handin")["actual_finish_time"])
        # The submitter is told how the round ended; then the owners of the node that follows, how much waits for them.
        result, told = host.comments
        assert f'"id": "{space.supplier_key}"' in result and result.endswith(" 第 1 轮：无需修改，详见「PPAP 审核意见」")
        assert f'"id": "{space.sqe_key}"' in told and space.supplier_key not in told
        assert told.endswith(" 第 1 轮资料已递交，有 2 项待 SQE 判断，请在评审节点的「PPAP 预审」控件里确认")
        status, payload, _ = space.job(round_id, "result")
        assert status == "succeeded" and payload["steps"]["handin"]["state"] == "written" and payload["steps"]["handin"]["by"] == space.supplier_key

        shown = space.summary("node_handin")
        assert shown["handin"] == {"state": "done", "reason": None, "node": HANDIN_NODE}
        assert (shown["mode"], shown["can_submit"], shown["can_complete"], shown["can_release"], shown["voided"], shown["returned"]) == ("submit", False, False, False, None, None)
        assert shown["block"]["code"] == "node_done" and shown["node"] == {"id": "node_handin", "state": "done"}
        # Anyone who may read the work item sees how many items wait for the SQE, and only that.
        assert shown["review"] == {"pending": 2, "decision": None, "state": None}

        # Written again (a lost reply, a release later): the node is found done and nothing is asked or said twice.
        space.again(round_id)
        assert len(host.node_calls) == 1 and len(host.comments) == 2


def test_a_refused_completion_is_not_retried_and_submitting_again_only_completes_the_node_without_a_charge(auth_store_factory, monkeypatch):
    """S2: the round passed but the node's form has a required field left empty. Nothing is tried again by itself;
    the supplier fills it and clicks 提交, which only completes the node."""
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        host.node_refusals[("handin", "confirm")] = (400, 20038, "Param missing", "测试必填(field_7zllh1) required")
        round_id = space.handed_round(passed=True)
        assert host.values["field_ppap"] == "701" and host.node("handin")["status"] == 2 and len(host.node_calls) == 1
        result, held = host.comments
        assert result.endswith(" 第 1 轮：无需修改，详见「PPAP 审核意见」")
        # The submitter is told which field is empty, and what to do once it is filled.
        assert f'"id": "{space.supplier_key}"' in held and space.sqe_key not in held
        assert held.endswith(" 第 1 轮预审已通过，节点还没完成：必填栏「测试必填」还没填。处理好后可完成递交，不会重新审核")
        assert space.job(round_id, "result")[0] == "succeeded"
        # A refusal is an answer: taken up again, the writeback asks nothing more of the node.
        space.again(round_id)
        assert len(host.node_calls) == 1 and len(host.comments) == 2

        refused = {"state": "refused", "reason": {"code": "required", "message": "必填栏「测试必填」还没填。"}, "node": HANDIN_NODE}
        shown = space.summary("node_handin")
        assert (shown["handin"], shown["can_complete"], shown["mode"], shown["field_conclusion"]) == (refused, True, "submit", "符合")
        # Only in the hand-in node, and only while it is under way.
        assert space.summary("node_review")["can_complete"] is False and space.summary()["can_complete"] is False
        charged = space.charged()

        # Still empty: 提交 asks the node again as the person clicking, and answers why it did not complete.
        first = str(uuid.uuid4())
        again = space.submit(space.supplier, first, node_id="node_handin")
        assert (again.status_code, again.json()) == (200, {"handin": refused})
        assert host.node_calls[-1] == (space.supplier_key, "handin", {"action": "confirm"}) and len(host.node_calls) == 2
        # No submission is made of it and nothing is charged.
        assert space.submission(first) is None and space.charged() == charged and len(host.comments) == 2

        # Filled: the same click completes the node, and the owners of the node that follows are told.
        del host.node_refusals[("handin", "confirm")]
        second = str(uuid.uuid4())
        done = space.submit(space.supplier, second, node_id="node_handin")
        assert (done.status_code, done.json()) == (200, {"handin": {"state": "done", "reason": None, "node": HANDIN_NODE}})
        assert (host.node("handin")["status"], host.node("sqe_review")["status"]) == (3, 2)
        assert space.submission(second) is None and space.charged() == charged
        assert len(host.comments) == 3 and f'"id": "{space.sqe_key}"' in host.comments[2]
        assert host.comments[2].endswith(" 第 1 轮资料已递交，没有待 SQE 判断的项，请在评审节点的「PPAP 预审」控件里确认")
        shown = space.summary("node_handin")
        assert (shown["handin"]["state"], shown["can_complete"], shown["can_submit"]) == ("done", False, False)
        # Each click was its own request to Feishu Project: the refused one is not taken for the one that followed.
        keys = [key for who, what, key in host.idempotency if what == "node:handin:confirm"]
        assert len(keys) == 3 and len(set(keys)) == 3


def test_a_node_refusal_answered_with_http_500_is_a_refusal_not_an_unknown_outcome(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        # Transition conditions not met: HTTP 500 with Feishu Project's own code. The node did not move, and that is known.
        host.node_refusals[("handin", "confirm")] = (500, 50006, "RPC Call Error", "Cannot complete the node as transition conditions are not met.")
        round_id = space.handed_round(passed=True)
        status, payload, result = space.job(round_id, "result")
        assert (status, result["state"], payload["steps"]["handin"]["state"], payload["steps"]["handin"]["reason"]) == ("succeeded", "written", "refused", "conditions")
        assert len(host.node_calls) == 1 and host.comments[1].endswith(" 第 1 轮预审已通过，节点还没完成：节点的流转条件还没满足。处理好后可完成递交，不会重新审核")
        shown = space.summary("node_handin")
        assert shown["handin"] == {"state": "refused", "reason": {"code": "conditions", "message": "节点的流转条件还没满足。"}, "node": HANDIN_NODE} and shown["can_complete"] is True

        # The submitter may not complete the node at all: said so, and the node's owner is asked to.
        host.node_refusals[("handin", "confirm")] = (401, 10301, "Check Token Perm Failed", "Check Token Perm Failed")
        again = space.submit(space.supplier, node_id="node_handin")
        assert again.json()["handin"]["reason"] == {"code": "permission", "message": "没有完成这个节点的权限。"}
        # The owner completes it in Feishu Project itself while the conclusion stands: whoever reads next finds it handed in.
        del host.node_refusals[("handin", "confirm")]
        finished = datetime.now(timezone.utc).isoformat()
        host.node("handin").update(status=3, actual_finish_time=finished)
        host.node("sqe_review").update(status=2, actual_begin_time=finished)
        shown = space.summary("node_handin")
        assert (shown["handin"], shown["can_complete"], shown["voided"]) == ({"state": "done", "reason": None, "node": HANDIN_NODE}, False, None)
        assert space.handed()["handed_at"] == datetime.fromisoformat(finished)
        assert space.summary("node_review", who=space.sqe_key, headers=space.sqe)["mode"] == "confirm"


def test_a_completion_nobody_answered_for_is_read_back_before_it_is_asked_again(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        # A gateway's 502 without Feishu Project's own code: nothing tells whether the node moved, and it has not.
        host.node_refusals[("handin", "confirm")] = (502, 0, "", "")
        space.submit_round("node_handin")
        space.write_all()
        round_id = space.finish_round(passed=True)
        assert space.writeback()
        status, payload, result = space.job(round_id, "result")
        assert (status, result["state"], result["step"], payload["steps"]["handin"]["state"]) == ("queued", "unknown", "handin", "unknown")
        # The conclusion is written; the comments wait for the node to be settled.
        assert host.values["field_ppap"] == "701" and host.comments == [] and len(host.node_calls) == 1
        shown = space.summary("node_handin")
        assert shown["handin"] == {"state": "unknown", "reason": None, "node": HANDIN_NODE}

        # Taken up again it reads the workflow first; the node still under way, the same request goes out under the same key.
        del host.node_refusals[("handin", "confirm")]
        space.write_all()
        assert space.job(round_id, "result")[0] == "succeeded" and host.node("handin")["status"] == 3
        keys = [key for who, what, key in host.idempotency if what == "node:handin:confirm"]
        assert len(keys) == 2 and len(set(keys)) == 1
        assert len(host.comments) == 2 and space.summary("node_handin")["handin"]["state"] == "done"


def test_stale_submission_keeps_its_intent_round_and_attachment_selection(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        space.acting(space.supplier_key)

        def post(body):
            return space.client.post(ITEM + "/submissions", json=body, headers=space.supplier)

        audit = space.submit_command(space.supplier, node_id="node_handin")
        assert audit["intent"] == "audit"
        space.host.node_refusals[("handin", "confirm")] = (400, 20038, "Param missing", "测试必填(field_7zllh1) required")
        space.handed_round(passed=True)
        space.acting(space.supplier_key)
        completion = space.submit_command(space.supplier, node_id="node_handin")
        assert completion["intent"] == "complete_node"
        assert audit["expected_basis"] != completion["expected_basis"]
        charged, calls = space.charged(), list(space.host.node_calls)
        for stale in (audit, {**completion, "intent": "audit"}, {**completion, "expected_basis": audit["expected_basis"]}):
            response = post(stale)
            assert (response.status_code, response.json()["error"]) == (409, "submission_changed")
        response = post({"request_id": str(uuid.uuid4()), "node_id": "node_handin"})
        assert (response.status_code, response.json()["error"]) == (409, "submission_intent_required")
        # Replacing a file with another of the same name and count invalidates the original free completion.
        space.host.files[0]["uid"] = "replacement"
        response = post(completion)
        assert (response.status_code, response.json()["error"]) == (409, "submission_changed")
        assert space.charged() == charged and space.host.node_calls == calls
        assert space.submission(audit["request_id"]) is None and space.submission(completion["request_id"]) is None


def test_reopened_handin_invalidates_old_audit_and_free_completion(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        node = host.node("handin")
        for intent in ("audit", "complete_node"):
            if intent == "complete_node":
                host.node_refusals[("handin", "confirm")] = (400, 20038, "Param missing", "测试必填(field_7zllh1) required")
                space.handed_round(passed=True)
                host.node_refusals.clear()
            space.acting(space.supplier_key)
            old = space.submit_command(space.supplier, node_id="node_handin")
            assert old["intent"] == intent
            charged, calls = space.charged(), list(host.node_calls)
            node["actual_begin_time"] = datetime.now(timezone.utc).isoformat()
            refused = space.client.post(ITEM + "/submissions", json=old, headers=space.supplier)
            assert (refused.status_code, refused.json()["error"]) == (409, "submission_changed")
            assert space.submission(old["request_id"]) is None and space.charged() == charged and host.node_calls == calls
            assert space.submit_command(space.supplier, node_id="node_handin")["intent"] == intent
        node["actual_begin_time"] = ""
        shown = space.summary("node_handin")
        assert not shown["can_complete"] and not shown["can_submit"] and shown["block"]["code"] == "meego_unreadable"


def test_reopened_handin_invalidates_old_release_even_for_the_same_round(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        space.handed_round(ng=1)
        old = space.summary("node_handin", who=space.sqe_key, headers=space.sqe)
        assert old["can_release"]
        writes, calls = list(host.item_writes), list(host.node_calls)
        host.node("handin")["actual_begin_time"] = datetime.now(timezone.utc).isoformat()
        for stale in (old["submission_basis"], None, space.summary("node_handin")["submission_basis"]):
            refused = space.release(space.sqe, space.sqe_key, expected_basis=stale)
            assert (refused.status_code, refused.json()["error"]) == (409, "release_changed")
        host.node("handin")["actual_begin_time"] = ""
        assert not space.summary("node_handin", who=space.sqe_key, headers=space.sqe)["can_release"]
        assert space.release(space.sqe, space.sqe_key).status_code == 409
        assert host.item_writes == writes and host.node_calls == calls and host.values["field_ppap"] == "702"


@pytest.mark.parametrize("change", ["owner", "connection"])
def test_release_follows_the_same_path_even_if_the_reviewer_changes(auth_store_factory, monkeypatch, change):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        space.handed_round(ng=1)
        write = host.write

        def change_path(request, what):
            result = write(request, what)
            if change == "owner":
                host.node("sqe_review")["owners"] = [space.admin_key]
            else:
                host.connections = []
            return result

        monkeypatch.setattr(host, "write", change_path)
        result = space.release(space.sqe, space.sqe_key)
        if change == "owner":
            assert result.status_code == 200 and result.json()["handin"]["state"] == "done"
            assert host.node_calls == [(space.sqe_key, "handin", {"action": "confirm"})]
            return
        assert result.status_code == 409
        assert not host.node_calls and not space.summary("node_handin")["can_complete"]
        assert not any("资料已递交" in c for c in host.comments)


def test_reopening_handin_during_release_stops_the_completion(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        space.handed_round(ng=1)
        calls, write = list(host.node_calls), host.write

        def reopen(request, what):
            result = write(request, what)
            host.node("handin")["actual_begin_time"] = datetime.now(timezone.utc).isoformat()
            return result

        monkeypatch.setattr(host, "write", reopen)
        result = space.release(space.sqe, space.sqe_key)
        assert (result.status_code, result.json()["error"]) == (409, "handin_reopened")
        assert host.node_calls == calls and host.node("handin")["status"] == 2
        assert space.handed()["voided"] == "reopened" and not space.summary("node_handin")["can_complete"]
        space.write_all()
        assert host.values["field_ppap"] is None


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
        known = space.client.post(ITEM + "/submissions", json={"request_id": current["request_id"]}, headers=supplier)
        assert known.status_code == 200 and known.json()["submission"]["request_id"] == current["request_id"]
        different = space.client.post(ITEM + "/submissions", json={**current, "intent": "complete_node"}, headers=supplier)
        assert (different.status_code, different.json()["error"]) == (409, "submission_changed")
        space.host.files[0]["uid"] = "third-file"
        space.prepare()
        assert space.submission(current["request_id"])[:2] == ("blocked", "meego_material_changed")
        assert space.charged() == (0, [])


def test_a_click_that_may_only_complete_the_node_never_becomes_a_new_round_because_feishu_project_did_not_answer(auth_store_factory, monkeypatch):
    """The round passed and its node is not handed in: 提交 only completes the node. While what decides that cannot be
    read (the conclusion field, the workflow), the click is asked again later; it is never taken for a new submission."""
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        host.node_refusals[("handin", "confirm")] = (400, 20038, "Param missing", "测试必填(field_7zllh1) required")
        space.handed_round(passed=True)
        del host.node_refusals[("handin", "confirm")]
        assert space.summary("node_handin")["can_complete"] is True

        def submissions_made() -> int:
            with space.seed._conn() as conn:
                return conn.execute("SELECT COUNT(*) FROM product.meego_submissions").fetchone()[0]

        charged, made, calls = space.charged(), submissions_made(), len(host.node_calls)
        unread = {"code": "meego_unreadable", "message": "暂时读不到飞书项目，请稍后再点。"}

        def held_up() -> None:
            shown = space.summary("node_handin")
            # Not shown as something to submit anew, nor as a conclusion that is empty.
            assert (shown["can_complete"], shown["can_submit"], shown["block"]) == (False, False, unread)
            later = space.submit(space.supplier, node_id="node_handin")
            assert (later.status_code, later.json()) == (502, {"error": unread["code"], "message": unread["message"]})
            assert (space.charged(), submissions_made(), len(host.node_calls)) == (charged, made, calls)

        # 「PPAP 审核结论」 cannot be read just now: read as empty it would make the click a new, charged round.
        space.unread_fields = {"field_ppap"}
        held_up()
        space.unread_fields = set()
        # The workflow cannot be read just now: whether this is the hand-in node, and under way, is not known.
        space.unreachable.add("/workflow/query")
        held_up()
        space.unreachable.clear()

        # Readable again, the same click completes the node, and still nothing is submitted or charged.
        done = space.submit(space.supplier, node_id="node_handin")
        assert (done.status_code, done.json()["handin"]["state"]) == (200, "done")
        assert (space.charged(), submissions_made()) == (charged, made)


def test_a_node_operation_answered_for_that_did_not_move_the_node_is_not_taken_for_done(auth_store_factory, monkeypatch):
    """Feishu Project answers 200 for a completion and the workflow, read back, still shows the node under way: the
    outcome is not known. The round is not recorded as handed in, nor a review as done."""
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        host.inert_nodes.add(("handin", "confirm"))
        space.submit_round("node_handin")
        space.write_all()
        round_id = space.finish_round(unable=1)
        # Whatever waits is tried at once here, so a writeback that stays unanswered is taken up one time at a time.
        assert space.writeback()
        assert space.handed()["handin"] == "unknown" and host.node("handin")["status"] == 2
        status, _payload, result = space.job(round_id, "result")
        assert (status, result["state"], result["step"]) == ("queued", "unknown", "handin")
        # Nobody is told the files were handed in, and the reviewer has nothing to confirm.
        assert not any("资料已递交" in comment for comment in host.comments)
        shown = space.summary("node_handin")
        assert (shown["handin"]["state"], shown["can_complete"]) == ("unknown", True)
        assert space.summary("node_review", who=space.sqe_key, headers=space.sqe)["mode"] == "readonly"
        # Taken up again once Feishu Project does move the node: read first, asked under the same key, handed in.
        host.inert_nodes.clear()
        space.write_all()
        assert space.handed()["handin"] == "done" and host.node("handin")["status"] == 3 and any("资料已递交" in comment for comment in host.comments)
        keys = [key for who, what, key in host.idempotency if what == "node:handin:confirm"]
        assert len(keys) == 2 and len(set(keys)) == 1

        # The same for the reviewer's own node: what the review wrote stays, and the review is not closed.
        [item] = space.review().json()["items"]
        host.inert_nodes.add(("sqe_review", "confirm"))
        request_id = str(uuid.uuid4())
        first = space.confirm(request_id, items=[{"key": item["key"], "stance": "approved"}])
        assert first.json() == {"review": {"decision": "approved", "state": "unknown", "reason": None}}
        assert space.stored_review(round_id)["state"] == "writing" and host.node("sqe_review")["status"] == 2 and host.values["field_approval"] == "801"
        shown = space.summary("node_review", who=space.sqe_key, headers=space.sqe)
        assert (shown["mode"], shown["review"]["state"]) == ("confirm", "writing")
        host.inert_nodes.clear()
        space.acting(space.sqe_key)
        done = client.post(ITEM + "/review", json={"request_id": str(uuid.uuid4()), "node_id": "node_review", "expected_round_id": round_id}, headers=space.sqe)
        assert done.json() == {"review": {"decision": "approved", "state": "done", "reason": None}} and host.node("sqe_review")["status"] == 3


def test_a_reader_who_sees_fewer_files_voids_nothing_and_a_round_reviewed_to_its_end_is_not_voided_for_its_files(auth_store_factory, monkeypatch):
    from product.store import meego_writebacks

    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        round_id = space.handed_round(unable=1)
        writes, comments = len(host.item_writes), len(host.comments)
        # The reviewer's rights do not show them the control plan's field: their reading comes without its file.
        host.hidden[space.sqe_key] = {"field_files"}
        shown = space.summary("node_review", who=space.sqe_key, headers=space.sqe)
        assert shown["evidence_limited"] and shown["materials"]["changed"] is None and shown["round"] is None and shown["voided"] is None
        # Their restricted view cannot establish that the files changed, or disclose the old items.
        refused = space.review()
        assert (refused.status_code, refused.json()["error"]) == (403, "meego_evidence_unavailable")
        status, payload, _ = space.job(round_id, meego_writebacks.MATERIALS)
        assert status == "queued" and payload["asked"]
        # The server reads the work item as the round's writers: the files are the round's, and nothing is written.
        space.write_all()
        status, _payload, result = space.job(round_id, meego_writebacks.MATERIALS)
        assert (status, result["reason"]) == ("succeeded", "materials_unchanged")
        assert space.handed()["voided"] is None and host.values["field_ppap"] == "703" and (len(host.item_writes), len(host.comments)) == (writes, comments)
        # They read again and again: the one check is not set off anew.
        for _ in range(3):
            space.summary("node_review", who=space.sqe_key, headers=space.sqe)
            space.review()
        assert space.job(round_id, meego_writebacks.MATERIALS)[0] == "succeeded"
        # The supplier, who sees every field, reads the round as it stands.
        shown = space.summary("node_handin")
        assert (shown["materials"]["changed"], shown["voided"], shown["handin"]["state"]) == (False, None, "done")
        host.hidden.clear()

        # Reviewed to its end. From here on a changed file, told of or read, does not touch the round.
        [item] = space.review().json()["items"]
        assert space.confirm(items=[{"key": item["key"], "stance": "approved"}]).json()["review"]["state"] == "done"
        with space.seed._conn() as conn:
            conn.execute("DELETE FROM engine.jobs WHERE id = %s", (meego_writebacks.job_id(round_id, meego_writebacks.MATERIALS),))
        writes, comments = len(host.item_writes), len(host.comments)
        host.files.append({"uid": "added-after-review", "name": "补充说明.xlsx", "size": "1KB", "type": "application/vnd.ms-excel"})
        assert client.post(EVENTS, json=materials_event("after-review")).status_code == 200
        shown = space.summary("node_handin")
        assert (shown["materials"]["changed"], shown["voided"], shown["review"]["state"]) == (True, None, "done")
        assert space.job(round_id, meego_writebacks.MATERIALS) is None
        space.write_all()
        assert space.handed()["voided"] is None and host.values["field_ppap"] == "703" and (len(host.item_writes), len(host.comments)) == (writes, comments)
        # Its hand-in node rolled back in Feishu Project (a later review sent the work item back) still voids it:
        # the supplier hands in anew, and the old conclusion is cleared with one comment.
        host.files.pop()
        host.node("handin").update(status=2, actual_begin_time=(datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat(), actual_finish_time="")
        assert client.post(EVENTS, json=rollback_event("after-review-rollback", "node_handin")).status_code == 200
        assert space.job(round_id, meego_writebacks.REOPENED)[0] == "queued"
        space.write_all()
        assert space.handed()["voided"] == "reopened" and host.values["field_ppap"] in (None, "") and len(host.comments) == comments + 1
        shown = space.summary("node_handin")
        assert (shown["voided"], shown["mode"], shown["can_submit"], shown["can_complete"]) == ({"cause": "reopened"}, "submit", True, False)


@pytest.mark.parametrize("stop_at", ["before_send", "before_receipt", "after_receipt"])
def test_a_saved_rejection_finishes_even_if_the_confirmation_process_stops(auth_store_factory, monkeypatch, stop_at):
    from product.meego_writeback import Steps
    from product.store import meego_reviews, meego_writebacks

    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        round_id = space.handed_round(unable=1)
        [item] = space.review().json()["items"]
        before = space.charged()
        calls, comments = len(space.host.node_calls), len(space.host.comments)
        request = str(uuid.uuid4())
        with monkeypatch.context() as interrupted:

            def stopped(*args, **kwargs):
                raise RuntimeError("simulated interruption")

            owner, method = {"before_send": (Steps, "node"), "before_receipt": (meego_reviews, "note"), "after_receipt": (meego_reviews, "close")}[stop_at]
            interrupted.setattr(owner, method, stopped)
            with pytest.raises(RuntimeError, match="simulated interruption"):
                space.confirm(request, items=[{"key": item["key"], "stance": "rejected", "words": "请补充检测记录"}])
        assert len(space.host.node_calls) == calls + (stop_at != "before_send")
        kept = space.stored_review(round_id)
        assert kept["id"] == request and kept["state"] == "writing"
        assert ("rollback" in kept["steps"]) == (stop_at == "after_receipt")
        assert space.job(round_id, meego_writebacks.REVIEW)[0] == "queued"
        space.write_all()
        assert space.stored_review(round_id)["state"] == "returned"
        assert space.host.values["field_approval"] == "803"
        assert space.summary("node_handin")["returned"]["items"][0]["words"] == "请补充检测记录"
        assert len(space.host.comments) == comments + 1
        assert len(space.host.node_calls) == calls + 1 and space.charged() == before


def test_disconnected_native_endpoint_recovers_the_saved_rejection(auth_store_factory, monkeypatch):
    from api import meego_routes

    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        round_id = space.handed_round(unable=1)
        [item] = space.review().json()["items"]
        monkeypatch.setattr(meego_routes, "REVIEW_TRIES", 1)
        space.unreachable.add("/node/handin/operate")
        before = len(space.host.node_calls)
        assert space.confirm(items=[{"key": item["key"], "stance": "rejected", "words": "签字不全"}]).json()["review"]["state"] == "unknown"
        assert space.writeback()
        assert space.stored_review(round_id)["state"] == "writing" and len(space.host.node_calls) == before
        space.unreachable.clear()
        space.write_all()
        assert space.stored_review(round_id)["state"] == "returned" and len(space.host.node_calls) == before + 1


def test_what_is_left_of_a_rejection_is_carried_on_by_the_server_as_the_reviewer(auth_store_factory, monkeypatch):
    """The reviewer rejected and may not come back. A rollback nobody answered for is read back and asked again; once
    the node is back, what follows it is written until it is done, each as the reviewer."""
    from product.store import meego_writebacks

    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        round_id = space.handed_round(unable=1)
        [item] = space.review().json()["items"]
        stances = [{"key": item["key"], "stance": "rejected", "words": "签字不全"}]

        # A gateway's 502 for the rollback: not known, and nobody clicks again.
        host.node_refusals[("handin", "rollback")] = (502, 0, "", "")
        assert space.confirm(items=stances).json()["review"]["state"] == "unknown"
        assert space.stored_review(round_id)["state"] == "writing" and space.job(round_id, meego_writebacks.REVIEW)[0] == "queued"
        # Still not answering: the server keeps it to try again later.
        assert space.writeback()
        status, _payload, result = space.job(round_id, meego_writebacks.REVIEW)
        assert (status, result["state"]) == ("queued", "unknown") and space.stored_review(round_id)["state"] == "writing"
        # Answering again, with the comment not getting through yet: the node is rolled back under the same key, the
        # round is returned, the status and the stances are written, and the comment stays to be written.
        del host.node_refusals[("handin", "rollback")]
        space.unreachable.add("/comment/create")
        comments = len(host.comments)
        assert space.writeback()
        kept = space.stored_review(round_id)
        assert kept["state"] == "returned" and host.node("handin")["status"] == 2 and host.values["field_ppap"] is None
        assert (host.values["field_approval"], kept["steps"]["checks"]["state"], kept["steps"]["comment"]["state"]) == ("803", "written", "unknown")
        assert len(host.comments) == comments and space.job(round_id, meego_writebacks.REVIEW)[0] == "queued"
        keys = [key for who, what, key in host.idempotency if what == "node:handin:rollback"]
        assert len(keys) >= 2 and len(set(keys)) == 1
        # The supplier already reads what came back.
        assert space.summary("node_handin")["returned"] == {"items": [{"field_name": "控制计划", "file": "控制计划.xlsx", "words": "签字不全"}]}
        # Getting through: the comment is written once, by the reviewer, and nothing is left.
        space.unreachable.clear()
        writes = len(host.item_writes)
        space.write_all()
        assert len(host.comments) == comments + 1 and host.comments[-1].endswith(" 第 1 轮资料被退回，1 项整改意见见「PPAP 审核意见」，改好后重新提交")
        assert host.item_writes[writes:] == [(space.sqe_key, "comment")]
        status, _payload, result = space.job(round_id, meego_writebacks.REVIEW)
        assert (status, result["state"]) == ("succeeded", "written") and space.stored_review(round_id)["steps"]["comment"]["state"] == "written"
        space.write_all()
        assert len(host.comments) == comments + 1

        # The field is refused, but the notification still needs delivery.
        second = space.handed_round(unable=1)
        [item] = space.review().json()["items"]
        host.values["field_approval"], host.locked = None, {"field_approval"}
        space.unreachable.add("/comment/create")
        assert space.confirm(items=[{"key": item["key"], "stance": "rejected", "words": "仍然签字不全"}]).json()["review"]["state"] == "returned"
        kept = space.stored_review(second)
        assert (kept["steps"]["fields"]["state"], kept["steps"]["comment"]["state"]) == ("refused", "unknown")
        returned_at = kept["closed_at"]
        before = len(host.comments), len(host.node_calls)
        host.locked.clear()
        space.unreachable.clear()
        space.write_all()
        kept = space.stored_review(second)
        assert kept["closed_at"] == returned_at
        assert host.values["field_approval"] is None
        assert (kept["steps"]["fields"]["state"], kept["steps"]["comment"]["state"]) == ("refused", "written")
        assert (len(host.comments), len(host.node_calls)) == (before[0] + 1, before[1])
        assert space.job(second, meego_writebacks.REVIEW)[0] == "succeeded"


def test_required_attachment_is_checked_before_preparing_and_again_before_charging(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        host.definitions.append({"field_key": "field_extra", "field_alias": "", "field_type_key": "multi_file", "field_name": "工程更改附件"})
        space.configure(
            [
                {"field_key": "field_files", "type_code": CONTROL_PLAN, "reference": False},
                {"field_key": "field_extra", "type_code": MATERIAL, "reference": False},
            ]
        )
        required = {"class": "field", "key": "field_extra", "field_type_key": "multi-file", "finished": False, "not_finished_owner": [space.supplier_key]}
        host.required["handin"] = host.required["parallel"] = {"form_items": [required]}
        before = space.charged()
        request = str(uuid.uuid4())
        response = space.submit(space.supplier, request, "node_handin")
        assert response.status_code == 409 and "工程更改附件" in response.json()["message"]
        assert space.submission(request) is None and not space.downloaded and space.charged() == before

        host.required["handin"] = {"form_items": []}
        assert space.submit(space.supplier, request, "node_handin").status_code == 202
        host.required["handin"] = {"form_items": [required]}
        space.prepare()
        assert space.submission(request)[:2] == ("blocked", "required_attachments")
        assert space.charged() == before and not host.node_calls

        host.required["handin"] = {"form_items": [{**required, "not_finished_owner": [space.sqe_key]}]}
        again = str(uuid.uuid4())
        assert space.submit(space.supplier, again, "node_handin").status_code == 202
        space.prepare()
        rounds, usage = space.charged()
        assert space.submission(again)[0] == "accepted" and rounds == 1 and len(usage) == 1


@pytest.mark.parametrize("change", ["reopen", "reassign", "disconnect", "finish", "version", "outage", "recovered"])
def test_approval_checks_the_visit_again_and_cannot_strand_a_waiting_submission(auth_store_factory, monkeypatch, change):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        space.acting(space.admin_key)
        plan = space.client.get(APPROVALS, headers=space.admin).json()
        for approval in plan["approvals"]:
            assert space.client.delete(APPROVALS + "/" + approval["id"], headers=space.admin).status_code == 204
        request = str(uuid.uuid4())
        assert space.submit(space.supplier, request, "node_handin").status_code == 202
        space.prepare()
        assert space.submission(request)[0] == "waiting"
        charged = space.charged()
        node = space.host.node("handin")
        if change == "reopen":
            node["actual_begin_time"] = datetime.now(timezone.utc).isoformat()
        elif change == "reassign":
            node["owners"] = [space.sqe_key]
        elif change == "disconnect":
            space.host.connections = []
        elif change == "finish":
            node["status"] = 3
        elif change == "version":
            space.host.template["version"] += 1
        else:
            space.unreachable.add("/workflow/query")
        space.approve()
        if change == "reassign":
            space.prepare()
            assert space.submission(request)[0] == "accepted" and space.charged()[0] == 1
            return
        if change == "recovered":
            assert space.submission(request)[0] == "waiting" and space.charged() == charged
            space.unreachable.clear()
            space.prepare()
            assert space.submission(request)[0] == "accepted" and space.charged()[0] == 1
            return
        space.prepare()
        reason = "meego_unavailable" if change == "outage" else "submission_changed"
        assert space.submission(request)[:2] == ("blocked", reason)
        assert space.charged() == charged and not space.host.node_calls


def test_a_registered_flow_cannot_fall_back_to_a_paid_submission_without_node_context(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        space.unreachable.add("/workflow/query")
        shown = space.summary()
        assert not shown["can_submit"] and not shown["can_complete"] and not shown["can_release"]
        charged = space.charged()
        request_id = str(uuid.uuid4())
        assert space.submit(space.supplier, request_id).status_code == 502
        assert space.submission(request_id) is None and space.charged() == charged


def test_a_failed_supplier_retry_preserves_the_release_and_never_authorizes_another_visit(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        space.handed_round(ng=1)
        host = space.host
        host.node_refusals[("handin", "confirm")] = (400, 20038, "Param missing", "测试必填(field_example) required")
        charged = space.charged()
        assert space.release(space.sqe, space.sqe_key).json()["handin"]["state"] == "refused"
        assert space.submit(space.supplier, str(uuid.uuid4()), node_id="node_handin").json()["handin"]["state"] == "refused"
        assert space.summary("node_handin")["can_complete"] and space.charged() == charged
        host.node("handin")["actual_begin_time"] = datetime.now(timezone.utc).isoformat()
        shown = space.summary("node_handin")
        assert not shown["can_complete"] and not shown["can_submit"]
        assert space.submit(space.supplier, str(uuid.uuid4()), node_id="node_handin").status_code == 409
        assert space.charged() == charged and len(host.node_calls) == 2


def test_only_the_registered_review_can_receive_or_decide_even_when_node_titles_match(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        host.nodes.append({**host.node("sqe_review"), "id": "node_other", "state_key": "other", "owners": [space.admin_key]})
        host.connections.insert(0, {"source_state_key": "handin", "target_state_key": "other"})
        round_id = space.handed_round(unable=1)
        assert space.sqe_key in host.comments[-1] and space.admin_key not in host.comments[-1]
        assert space.review("node_other", who=space.admin_key, headers=space.admin).status_code == 409
        host.node("sqe_review")["name"] = "资料评审"
        [item] = space.review().json()["items"]
        calls, writes = len(host.node_calls), len(host.item_writes)
        for shape in ({"template_id": 700, "version": 2}, {"template_id": 701, "version": 1}, {}):
            host.template = shape
            assert space.review().status_code == 409
            assert space.confirm(items=[{"key": item["key"], "stance": "approved"}]).status_code == 409
        assert space.stored_review(round_id) is None and (len(host.node_calls), len(host.item_writes)) == (calls, writes)


def test_the_control_is_in_submit_confirm_or_read_only_mode_by_node_and_owner(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        # Beside the review node runs another one of the SQE's that the hand-in node does not lead to.
        host.nodes.append({"id": "node_side", "state_key": "side", "name": "并行节点", "status": 2, "owners": [space.sqe_key], "actual_begin_time": host.node("handin")["actual_begin_time"]})

        def mode(node_id: str | None, who: str, headers: dict) -> tuple:
            shown = space.summary(node_id, who=who, headers=headers)
            return shown["mode"], shown["can_submit"]

        # The registered submission node is known before the first round.
        assert mode("node_handin", space.supplier_key, space.supplier) == ("submit", True)
        assert mode("node_side", space.sqe_key, space.sqe) == ("readonly", False)
        round_id = space.handed_round(unable=1)

        # Handed in. The node it was submitted from stays the one that submits, whoever looks.
        assert mode("node_handin", space.supplier_key, space.supplier) == ("submit", False)
        assert mode("handin", space.sqe_key, space.sqe) == ("submit", False)
        # The node that follows confirms, for its owner alone; everyone else there only reads.
        assert mode("node_review", space.sqe_key, space.sqe) == ("confirm", False)
        assert mode("sqe_review", space.sqe_key, space.sqe) == ("confirm", False)
        assert mode("node_review", space.supplier_key, space.supplier) == ("readonly", False)
        assert mode("node_review", space.admin_key, space.admin) == ("readonly", False)
        # A node the hand-in node does not lead to, a node that cannot be told, or none named: read only.
        assert mode("node_side", space.sqe_key, space.sqe) == ("readonly", False)
        assert mode("elsewhere", space.sqe_key, space.sqe) == ("readonly", False)
        assert mode(None, space.sqe_key, space.sqe) == ("readonly", False)
        # Where the workflow's connections cannot be read, which node follows cannot be told: nobody confirms.
        host.connections = None
        assert mode("node_side", space.sqe_key, space.sqe) == mode("node_review", space.sqe_key, space.sqe) == ("readonly", False)
        host.connections = [{"source_state_key": "handin", "target_state_key": "sqe_review"}]

        # Nothing is submitted from a node that confirms or reads: the round's hand-in node is never taken for another.
        charged = space.charged()
        space.acting(space.sqe_key)
        refused = client.post(ITEM + "/submissions", json=space.submit_command(space.sqe, str(uuid.uuid4()), "node_review"), headers=space.sqe)
        assert (refused.status_code, refused.json()["error"], refused.json()["message"]) == (409, "not_hand_in_node", "这个节点不提交资料，请到递交资料的节点里提交。")
        assert space.charged() == charged

        # Reviewed to its end, the review node only reads too.
        [item] = space.review().json()["items"]
        assert space.confirm(items=[{"key": item["key"], "stance": "approved"}]).json()["review"]["state"] == "done"
        assert mode("node_review", space.sqe_key, space.sqe) == ("readonly", False)
        assert space.summary("node_review", who=space.sqe_key, headers=space.sqe)["review"] == {"pending": 1, "decision": "approved", "state": "done"}
        assert space.stored_review(round_id)["node_key"] == "sqe_review"


def test_every_summary_and_review_read_writes_one_log_line_naming_only_the_work_item_and_the_kind_of_read(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        space.handed_round(unable=1)
        before = len(space.reads())
        space.summary("node_handin")
        assert space.review().status_code == 200
        # A read that is refused is a read all the same.
        assert space.review(who=space.supplier_key, headers=space.supplier).status_code == 403
        assert space.reads()[before:] == [{"read": "summary", "work_item": OBJECT_REF}, {"read": "review", "work_item": OBJECT_REF}, {"read": "review", "work_item": OBJECT_REF}]
        # The items, a submission read back and the writebacks are not counted as reads.
        space.items()
        space.write_all()
        assert len(space.reads()) == before + 3


def test_manual_release_requires_the_designated_review_owner_and_completes_the_handin_node(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        # The node's form has a required field left empty, whoever asks to complete it.
        host.node_refusals[("handin", "confirm")] = (400, 20038, "Param missing", "测试必填(field_7zllh1) required")

        def can_release(who: str, headers: dict, node_id: str = "node_handin") -> bool:
            return space.summary(node_id, who=who, headers=headers)["can_release"]

        # Before any round there is nothing to release; who may not is told so first.
        refused = space.release(space.sqe, space.sqe_key)
        assert (refused.status_code, refused.json()["error"]) == (409, "release_not_open")
        refused = space.release(space.supplier, space.supplier_key)
        assert (refused.status_code, refused.json()["error"]) == (403, "release_not_allowed")
        space.acting(space.sqe_key)
        assert client.post(ITEM + "/release", json={"request_id": str(uuid.uuid4())}, headers=space.sqe).json() == {"error": "invalid_release_request"}

        # A round that passed needs no release, though its node is still under way.
        earlier = space.handed_round(unable=1)
        assert host.values["field_ppap"] == "703" and not can_release(space.sqe_key, space.sqe)
        refused = space.release(space.sqe, space.sqe_key)
        assert (refused.status_code, refused.json()["error"], refused.json()["message"]) == (409, "release_not_open", "这一轮现在不能人工放行，请刷新后看最新状态。")

        # The supplier replaces the file and submits again; this round finds something to fix: 不符合, and nothing moves.
        host.files[0] = {**host.files[0], "uid": "second-file"}
        checking = space.summary("node_handin")
        assert checking["checking_materials"] and not checking["can_submit"]
        space.write_all()
        assert space.summary("node_handin")["can_submit"]
        calls = len(host.node_calls)
        round_id = space.handed_round(ng=1, unable=2)
        assert host.values["field_ppap"] == "702" and len(host.node_calls) == calls and space.handed()["handin"] is None
        shown = space.summary("node_handin")
        assert (shown["can_release"], shown["can_complete"], shown["handin"], shown["review"]) == (False, False, None, {"pending": 2, "decision": None, "state": None})
        refused = space.release(space.sqe, space.sqe_key, expected_round_id=earlier)
        assert (refused.status_code, refused.json()["error"]) == (409, "decision_round_changed")
        assert host.values["field_ppap"] == "702" and len(host.node_calls) == calls
        # A parallel owner cannot release even if the parallel node has the same title.
        host.nodes.append({**host.node("sqe_review"), "id": "node_side", "state_key": "side", "owners": [space.admin_key]})
        host.connections.append({"source_state_key": "handin", "target_state_key": "side"})
        assert can_release(space.sqe_key, space.sqe) and not can_release(space.admin_key, space.admin) and not can_release(space.sqe_key, space.sqe, "node_review")
        for headers, who in ((space.supplier, space.supplier_key), (space.admin, space.admin_key)):
            refused = space.release(headers, who)
            assert (refused.status_code, refused.json()["error"]) == (403, "release_not_allowed")
        assert host.values["field_ppap"] == "702" and len(host.node_calls) == calls
        # Who may is read from the workflow as it is now: unreadable, nobody may.
        space.unreachable.add("/workflow/query")
        assert space.release(space.sqe, space.sqe_key).status_code == 403
        space.unreachable.clear()

        # Released: the conclusion is set as the SQE; the node is asked to complete as the SQE, and Feishu Project
        # says a required field is empty. The conclusion stays 人工放行 and the answer says why.
        writes, charged = len(host.item_writes), space.charged()
        held = space.release(space.sqe, space.sqe_key)
        refusal = {"state": "refused", "reason": {"code": "required", "message": "必填栏「测试必填」还没填。"}, "node": HANDIN_NODE}
        assert (held.status_code, held.json()) == (200, {"handin": refusal})
        assert host.values["field_ppap"] == "704" and host.item_writes[writes:] == [(space.sqe_key, "field_ppap")]
        assert host.node_calls[-1] == (space.sqe_key, "handin", {"action": "confirm"}) and host.node("handin")["status"] == 2
        # The supplier's 提交 would now only complete the node.
        shown = space.summary("node_handin")
        assert (shown["field_conclusion"], shown["can_complete"], shown["handin"], shown["voided"]) == ("人工放行", True, refusal, None)

        # The field filled, the SQE's next click completes the node; the conclusion is not written again.
        del host.node_refusals[("handin", "confirm")]
        writes = len(host.item_writes)
        done = space.release(space.sqe, space.sqe_key)
        assert (done.status_code, done.json()) == (200, {"handin": {"state": "done", "reason": None, "node": HANDIN_NODE}})
        assert host.values["field_ppap"] == "704" and host.item_writes[writes:] == [(space.sqe_key, "comment")]
        assert (host.node("handin")["status"], host.node("sqe_review")["status"]) == (3, 2)
        handed = space.handed()
        assert (handed["handin"], handed["handin_by"], handed["round_id"]) == ("done", space.sqe_key, round_id)
        # No new round, nothing charged, and nothing more to release.
        assert space.sqe_key in host.comments[-1] and space.admin_key not in host.comments[-1]
        assert space.charged() == charged and not can_release(space.sqe_key, space.sqe)
        assert space.release(space.sqe, space.sqe_key).status_code == 409

        # What the round found to fix is now the SQE's to take a stance on, before what it left undecided.
        view = space.review().json()
        assert view["round"] == {"id": round_id, "number": 2, "conclusion": "不符合", "released": True} and view["overview"] == {"audited": 1, "pending": 3}
        assert [item["number"] for item in view["items"]] == ["2-1", "2-S1", "2-S2"] and view["items"][0]["text"].startswith("没有写检验频次（《控制计划》")
        assert space.summary("node_handin")["review"] == {"pending": 3, "decision": None, "state": None}


def test_rejecting_rolls_the_handin_node_back_clears_the_conclusion_and_returns_the_items_in_the_reviewers_words(auth_store_factory, monkeypatch):
    """S4: the SQE does not accept an item. The hand-in node is under way again, and the supplier reads what came
    back in the SQE's own words, by field and file."""
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        round_id = space.handed_round(unable=2)

        # Only an owner of the node reads what waits for the SQE.
        for headers, who in ((space.supplier, space.supplier_key), (space.admin, space.admin_key)):
            refused = space.review(who=who, headers=headers)
            assert (refused.status_code, refused.json()["error"], refused.json()["message"]) == (403, "review_not_owner", "只有本节点的负责人可以确认。")
        assert space.review("node_handin").status_code == 403
        shown = space.review()
        assert shown.status_code == 200 and shown.headers["Cache-Control"] == "private, no-store"
        view = shown.json()
        assert set(view) == {"round", "node_began_at", "overview", "input_files", "unaudited_fields", "items", "previous_rejected", "form", "review", "stale"}
        assert view["round"] == {"id": round_id, "number": 1, "conclusion": "待审核", "released": False} and view["overview"] == {"audited": 1, "pending": 2}
        assert (view["unaudited_fields"], view["previous_rejected"], view["review"], view["stale"]) == ([], [], None, False)
        first, second = view["items"]
        assert set(first) == {"key", "number", "document", "file", "field_name", "location", "text"}
        assert (first["number"], first["document"], first["file"], first["field_name"]) == ("1-S1", "控制计划", "控制计划.xlsx", "控制计划")
        assert first["text"] == "重新取证：签字。未读到的原因：需要核对签字是否齐全。"
        # What the space configured for a conditional approval, and the fields an item the SQE adds may belong to.
        assert view["form"] == {"category": {"type": "text", "options": []}, "deadline": True, "list": True, "fields": [{"field_key": "field_files", "name": "控制计划"}]}

        # A confirmation that cannot be taken, each said by its code; nothing is kept or written of it.
        words = "受控章不清楚，请重新盖章"
        stances = [{"key": first["key"], "stance": "rejected", "words": words}, {"key": second["key"], "stance": "approved"}]
        wrong = [
            (400, "invalid_review_request", {"items": stances, "extra": 1}),
            (400, "invalid_review_request", {"items": [{"key": first["key"], "stance": "maybe"}, stances[1]]}),
            (400, "invalid_review_request", {"items": stances, "added": [{"text": "", "stance": "approved"}]}),
            (400, "invalid_review_request", {"items": stances, "added": [{"text": "缺批次号", "stance": "approved", "field_key": "field_ppap"}]}),
            (409, "review_items_changed", {"items": stances[:1]}),
            (409, "review_items_changed", {"items": [*stances, {"key": "9-S9", "stance": "approved"}]}),
            (409, "review_words_required", {"items": [{"key": first["key"], "stance": "rejected"}, stances[1]]}),
            # Written for a round whose files changed; this one's did not, so every item needs a stance.
            (409, "review_items_changed", {"note": "文件换过了"}),
        ]
        for status, code, body in wrong:
            refused = space.confirm(**body)
            assert (refused.status_code, refused.json()["error"]) == (status, code) and refused.json()["message"], body
        assert client.post(ITEM + "/review", json={"request_id": str(uuid.uuid4()), "items": stances}, headers=space.sqe).status_code == 400
        space.acting(space.supplier_key)
        refused = client.post(ITEM + "/review", json={"request_id": str(uuid.uuid4()), "node_id": "node_review", "items": stances}, headers=space.supplier)
        assert (refused.status_code, refused.json()["error"]) == (403, "review_not_owner")
        assert space.stored_review(round_id) is None and host.node("handin")["status"] == 3

        # Rejected: one item of the round's, and one the SQE adds in the control plan's field.
        writes, comments = len(host.item_writes), len(host.comments)
        request_id = str(uuid.uuid4())
        added = [{"text": "缺少追溯批次号", "stance": "rejected", "words": "请补上批次号", "field_key": "field_files"}]
        rejected = space.confirm(request_id, items=stances, added=added)
        returned = {"review": {"decision": "rejected", "state": "returned", "reason": None}}
        assert (rejected.status_code, rejected.json(), rejected.headers["Cache-Control"]) == (200, returned, "no-store")
        # The hand-in node is rolled back as the SQE, for the reason they wrote; only PPAP's conclusion goes with it.
        who, node, body = host.node_calls[-1]
        assert (who, node, set(body)) == (space.sqe_key, "handin", {"action", "rollback_reason", "fields"}) and body["action"] == "rollback"
        assert words in body["rollback_reason"] and "请补上批次号" in body["rollback_reason"] and body["fields"] == [{"field_key": "field_ppap", "field_value": None}]
        assert (host.node("handin")["status"], host.node("sqe_review")["status"]) == (2, 1)
        assert host.values["field_ppap"] is None
        # Then, each on its own: the customer's status field, the stances in 「PPAP 核对项」, and one comment to the submitter.
        assert host.values["field_approval"] == "803" and host.values.get("field_category") is None and host.uploads == []
        checks = host.values["field_checks"]
        assert checks.startswith("**第 1 轮评审结果：不认可**") and f"【不认可】控制计划（控制计划.xlsx）：{first['text']}（SQE：{words}）" in checks
        assert f"【认可】控制计划（控制计划.xlsx）：{second['text']}" in checks and "补 1）【不认可】控制计划：缺少追溯批次号（SQE：请补上批次号）" in checks
        assert len(host.comments) == comments + 1 and f'"id": "{space.supplier_key}"' in host.comments[-1]
        assert host.comments[-1].endswith(" 第 1 轮资料被退回，2 项整改意见见「PPAP 审核意见」，改好后重新提交")
        # Every one of them is the SQE's own act in Feishu Project.
        assert {writer for writer, _ in host.item_writes[writes:]} == {space.sqe_key}
        opinion = host.values["field_opinion"]
        assert "控制计划.xlsx" in opinion and words in opinion and "请补上批次号" in opinion
        assert first["text"] not in opinion and second["text"] not in opinion and "缺少追溯批次号" not in opinion
        assert {what for _, what in host.item_writes[writes:]} == {"field_approval", "field_checks", "field_opinion", "comment"}
        kept = space.stored_review(round_id)
        assert (kept["id"], kept["state"], kept["decision"], kept["node_key"], kept["reviewer_key"]) == (request_id, "returned", "rejected", "sqe_review", space.sqe_key)
        assert {name: receipt["state"] for name, receipt in kept["steps"].items() if "state" in receipt} == {
            "node": "bound",
            "rollback": "written",
            "release": "unchanged",
            "fields": "written",
            "checks": "written",
            "opinion": "written",
            "comment": "written",
        }
        assert [(item["source"], item["stance"]) for item in kept["items"]] == [("system", "rejected"), ("system", "approved"), ("added", "rejected")]

        # The supplier reads what came back: the field, the file and the SQE's words, never the text written for the SQE.
        back = space.summary("node_handin")
        assert back["returned"] == {"items": [{"field_name": "控制计划", "file": "控制计划.xlsx", "words": words}, {"field_name": "控制计划", "file": None, "words": "请补上批次号"}]}
        assert (back["voided"], back["mode"], back["can_submit"], back["can_complete"], back["field_conclusion"]) == ({"cause": "returned"}, "submit", True, False, None)
        assert back["review"] == {"pending": 2, "decision": "rejected", "state": "returned"} and back["handin"]["state"] == "done"
        assert first["text"] not in json.dumps(back, ensure_ascii=False)

        # The rollback's own event is not taken for someone else's: nothing is queued, cleared or said again.
        from product.store import meego_writebacks

        assert client.post(EVENTS, json=rollback_event("own-rollback", "node_handin")).status_code == 200
        assert space.job(round_id, meego_writebacks.REOPENED) is None
        space.write_all()
        assert space.summary("node_handin")["voided"] == {"cause": "returned"} and len(host.comments) == comments + 1

        # The request that gave the review, sent again after a lost reply, is answered as it was; another comes too late.
        calls = len(host.node_calls)
        assert space.confirm(request_id, items=stances, added=added).json() == returned
        late = space.confirm(items=stances)
        assert (late.status_code, late.json()["error"]) == (409, "review_not_open")
        assert len(host.node_calls) == calls and space.review().json()["review"] == returned["review"]

        # Submitted again, files unchanged or not, it is a new round: nothing of the rejection is carried into it, and
        # the same reviewer is reminded of what they rejected the last time, as they wrote it.
        second_round = space.handed_round(unable=2)
        again = space.summary("node_handin")
        assert (again["returned"], again["voided"], again["round"]["number"], again["handin"]["state"]) == (None, None, 2, "done")
        view = space.review().json()
        assert view["round"]["number"] == 2 and view["review"] is None and [item["number"] for item in view["items"]] == ["2-S1", "2-S2"]
        assert view["previous_rejected"] == [{"text": first["text"], "words": words}, {"text": "缺少追溯批次号", "words": "请补上批次号"}]
        assert space.stored_review(second_round) is None and space.stored_review(round_id)["state"] == "returned"


def test_conditional_approval_writes_status_category_deadline_and_list_then_completes_the_node(auth_store_factory, monkeypatch):
    """S4: conditionally approved. The customer's own fields take the result in one write, the list goes into the
    field chosen for it, the stances into 「PPAP 核对项」, and the SQE's node is completed."""
    from io import BytesIO

    from openpyxl import load_workbook
    from product import meego_review

    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        round_id = space.handed_round(unable=2)
        first, second = space.review().json()["items"]
        stances = [{"key": first["key"], "stance": "conditional", "words": "下批补做盐雾试验"}, {"key": second["key"], "stance": "approved"}]
        # The space chose a category and a deadline field: a conditional approval names both.
        for body in (
            {"items": stances},
            {"items": stances, "category": "B 类"},
            {"items": stances, "category": "B 类", "deadline": "2027-02-30"},
            {"items": stances, "category": "", "deadline": "2027-01-15"},
        ):
            refused = space.confirm(**body)
            assert (refused.status_code, refused.json()["error"]) == (400, "invalid_review_request")
        assert space.stored_review(round_id) is None

        writes, idempotent = len(host.item_writes), len(host.idempotency)
        request_id = str(uuid.uuid4())
        done = space.confirm(request_id, items=stances, category="B 类", deadline="2027-01-15")
        answer = {"review": {"decision": "conditional", "state": "done", "reason": None}}
        assert (done.status_code, done.json()) == (200, answer)
        # Status, category and deadline in one write; the deadline is that day in the space's own time.
        assert host.values["field_approval"] == "802" and host.values["field_category"] == "B 类"
        assert host.values["field_deadline"] == int(datetime(2027, 1, 15, tzinfo=timezone(timedelta(hours=8))).timestamp() * 1000)
        assert host.item_writes[writes : writes + 3] == [(space.sqe_key, "field_approval"), (space.sqe_key, "field_category"), (space.sqe_key, "field_deadline")]
        assert len({key for who, what, key in host.idempotency[idempotent : idempotent + 3]}) == 1
        # The list: one workbook named by the round, holding what was approved conditionally and nothing else.
        [(who, field, name, data)] = host.uploads
        assert (who, field, name) == (space.sqe_key, "field_list", meego_review.list_name(1)) and name == "PPAP条件认可清单-第1轮.xlsx"
        rows = [[cell.value for cell in row] for row in load_workbook(BytesIO(data)).active.iter_rows()]
        assert rows == [list(meego_review.LIST_HEADER), ["1-S1", "控制计划", "控制计划.xlsx", "控制计划", first["location"] or None, first["text"], "下批补做盐雾试验"]]
        checks = host.values["field_checks"]
        assert checks.startswith("**第 1 轮评审结果：条件认可**") and "【条件认可】" in checks and "（SQE：下批补做盐雾试验）" in checks
        # Last, the SQE's own node is completed as them.
        assert host.node_calls[-1] == (space.sqe_key, "sqe_review", {"action": "confirm"}) and host.node("sqe_review")["status"] == 3
        assert {writer for writer, _ in host.item_writes[writes:]} == {space.sqe_key} and host.values["field_ppap"] == "703"
        kept = space.stored_review(round_id)
        assert (kept["id"], kept["state"], kept["decision"], kept["category"], kept["deadline"]) == (request_id, "done", "conditional", "B 类", "2027-01-15")
        assert {name: receipt["state"] for name, receipt in kept["steps"].items() if "state" in receipt} == {"fields": "written", "upload": "written", "checks": "written", "node": "written"}

        shown = space.summary("node_review", who=space.sqe_key, headers=space.sqe)
        assert (shown["mode"], shown["review"], shown["voided"]) == ("readonly", {"pending": 2, "decision": "conditional", "state": "done"}, None)
        # The same request again reads what became of it; nothing is written, uploaded or completed twice.
        writes, calls = len(host.item_writes), len(host.node_calls)
        assert space.confirm(request_id, items=stances, category="B 类", deadline="2027-01-15").json() == answer
        late = space.confirm(items=stances, category="C 类", deadline="2027-03-01")
        assert (late.status_code, late.json()["error"]) == (409, "review_not_open")
        assert (len(host.item_writes), len(host.node_calls), len(host.uploads)) == (writes, calls, 1)
        # The round's own result written again later finds 「PPAP 核对项」 written and leaves the stances in place.
        space.again(round_id)
        assert host.values["field_checks"] == checks


def test_a_conditional_approval_names_its_category_by_one_of_the_fields_own_options(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        # As the customer's form has it: the category is a single select.
        options = [{"label": "供应商原因", "value": "901", "is_disabled": 2}, {"label": "客户原因", "value": "902", "is_disabled": 2}]
        next(field for field in host.definitions if field["field_key"] == "field_category").update(field_type_key="select", options=options)
        space.configure(review_fields=REVIEW_FIELDS)
        space.handed_round(unable=1)
        view = space.review().json()
        assert view["form"]["category"] == {"type": "select", "options": [{"label": "供应商原因", "value": "901"}, {"label": "客户原因", "value": "902"}]}
        [item] = view["items"]
        stances = [{"key": item["key"], "stance": "conditional"}]
        # Named by the option's value; its label, or a value the field does not have, is not taken.
        for category in ("供应商原因", "903"):
            refused = space.confirm(items=stances, category=category, deadline="2027-01-15")
            assert (refused.status_code, refused.json()["error"]) == (400, "invalid_review_request")
        done = space.confirm(items=stances, category="901", deadline="2027-01-15")
        assert done.json() == {"review": {"decision": "conditional", "state": "done", "reason": None}}
        assert (host.values["field_approval"], host.values["field_category"]) == ("802", "901")


def test_same_node_and_start_cannot_transfer_a_decision_between_registered_versions(auth_store_factory, monkeypatch):
    path = {"work_item_type_key": "story", "template_id": 700, "versions": [1, 2], "handin": "handin", "review": "sqe_review"}
    with HandoverSpace(auth_store_factory, monkeypatch, review_paths=[path]) as space:
        host = space.host
        round_id = space.handed_round(passed=True)
        form = space.review().json()
        host.template["version"] = 2
        calls = len(host.node_calls)
        old = space.confirm(items=[], expected_review_scope=form["review_scope"])
        assert (old.status_code, old.json()["error"]) == (409, "review_scope_changed")
        assert space.stored_review(round_id) is None and len(host.node_calls) == calls

        host.node_refusals[("sqe_review", "confirm")] = (400, 20038, "Param missing", "评审结论(field_r1) required")
        assert space.confirm(items=[]).json()["review"]["state"] == "node_pending"
        host.template["version"] = 1
        host.node("sqe_review").update(status=3, actual_finish_time=datetime.now(timezone.utc).isoformat())
        assert space.summary("node_handin")["review"]["state"] == "completion_unverified"
        assert space.stored_review(round_id)["state"] == "node_pending"
        assert len(host.node_calls) == calls + 1


def test_a_round_with_nothing_left_to_the_sqe_is_confirmed_without_a_single_item(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        # The space chose nowhere for a review's outcome to go: those steps are skipped, not failed.
        space.configure()
        round_id = space.handed_round(passed=True)
        assert host.values["field_ppap"] == "701" and host.comments[-1].endswith(" 第 1 轮资料已递交，没有待 SQE 判断的项，请在评审节点的「PPAP 预审」控件里确认")
        view = space.review().json()
        assert view["round"] == {"id": round_id, "number": 1, "conclusion": "符合", "released": False} and (view["items"], view["overview"]) == ([], {"audited": 1, "pending": 0})
        assert view["form"] == {"category": {"type": None, "options": []}, "deadline": False, "list": False, "fields": [{"field_key": "field_files", "name": "控制计划"}]}
        assert space.summary("node_review", who=space.sqe_key, headers=space.sqe)["review"] == {"pending": 0, "decision": None, "state": None}
        for expected, reason in ((None, "decision_round_required"), (str(uuid.uuid4()), "decision_round_changed")):
            refused = space.confirm(expected_round_id=expected, items=[])
            assert (refused.status_code, refused.json()["error"]) == (409, reason)
            assert space.stored_review(round_id) is None and host.node("sqe_review")["status"] == 2
        old_visit = view["node_began_at"]
        host.node("sqe_review")["actual_begin_time"] = datetime.now(timezone.utc).isoformat()
        saved_counts = len(host.item_writes), len(host.node_calls), space.charged()
        legacy_form = {"request_id": str(uuid.uuid4()), "expected_round_id": round_id, "node_id": "node_review", "items": []}
        refused = space.client.post(ITEM + "/review", json=legacy_form, headers=space.sqe)
        assert refused.status_code == 409 and "更新 PPAP 插件" in refused.json()["message"]
        for prior in (old_visit, None):
            refused = space.confirm(items=[], expected_node_began_at=prior)
            assert (refused.status_code, refused.json()["error"]) == (409, "review_visit_changed")
            assert space.stored_review(round_id) is None and host.node("sqe_review")["status"] == 2
        assert (len(host.item_writes), len(host.node_calls), space.charged()) == saved_counts
        assert space.review().json()["node_began_at"] == host.node("sqe_review")["actual_begin_time"]
        # No item, so nothing to disagree with: approved.
        done = space.confirm(items=[])
        assert (done.status_code, done.json()) == (200, {"review": {"decision": "approved", "state": "done", "reason": None}})
        assert host.values.get("field_approval") is None and host.uploads == [] and host.node("sqe_review")["status"] == 3
        assert host.values["field_checks"] == "**第 1 轮评审结果：完全认可**\n\n第 1 轮没有要 SQE 核对的项。\n"
        assert {name: receipt["state"] for name, receipt in space.stored_review(round_id)["steps"].items() if "state" in receipt} == {
            "fields": "not_configured",
            "checks": "written",
            "node": "written",
        }


def test_a_refused_completion_leaves_the_node_to_feishu_without_replaying_the_decision(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        round_id = space.handed_round(unable=1)
        [item] = space.review().json()["items"]
        # The review node's own form has a required field the SQE left empty.
        host.node("sqe_review")["owners"].append(space.admin_key)
        host.nodes.append({**host.node("sqe_review"), "id": "node_parallel", "state_key": "parallel"})
        host.connections.append({"source_state_key": "handin", "target_state_key": "parallel"})
        assert space.review(who=space.admin_key, headers=space.admin).status_code == 200
        host.node_refusals[("sqe_review", "confirm")] = (400, 20038, "Param missing", "评审结论(field_r1) required")
        request_id = str(uuid.uuid4())
        first = space.confirm(request_id, items=[{"key": item["key"], "stance": "approved"}])
        pending = {"decision": "approved", "state": "node_pending", "reason": {"code": "required", "message": "必填栏「评审结论」还没填。"}}
        assert (first.status_code, first.json()) == (200, {"review": pending})
        # What it wrote stays written.
        assert host.values["field_approval"] == "801" and host.values["field_checks"].startswith("**第 1 轮评审结果：完全认可**")
        assert host.node("sqe_review")["status"] == 2 and space.stored_review(round_id)["state"] == "node_pending"
        shown = space.summary("node_review", who=space.sqe_key, headers=space.sqe)
        assert (shown["mode"], shown["review"]) == ("readonly", {"pending": 1, "decision": "approved", "state": "node_pending"})
        assert space.review().json()["review"] == pending

        writes, calls = len(host.item_writes), len(host.node_calls)
        # A co-owner and the signer in a parallel successor see the pending decision, with nothing to resume.
        for node_id, who, headers in (("node_review", space.admin_key, space.admin), ("node_parallel", space.sqe_key, space.sqe)):
            assert space.summary(node_id, who=who, headers=headers)["mode"] == "readonly"
            assert space.review(node_id, who=who, headers=headers).status_code == 409
            refused = client.post(ITEM + "/review", json={"request_id": request_id, "node_id": node_id, "expected_round_id": round_id}, headers=headers)
            assert (refused.status_code, refused.json()["error"]) == (409, "review_not_open")
        # A second open form can't send a new decision that quietly executes the earlier approval.
        changed = space.confirm(items=[{"key": item["key"], "stance": "rejected", "words": "改主意了"}])
        assert (changed.status_code, changed.json()["error"]) == (409, "review_not_open")
        assert space.confirm(request_id, items=[{"key": item["key"], "stance": "approved"}]).json() == {"review": pending}
        assert len(host.item_writes) == writes and len(host.node_calls) == calls
        # Even after the required field is filled, an old plugin cannot send another native command.
        del host.node_refusals[("sqe_review", "confirm")]
        assert space.confirm().json() == {"review": pending}
        assert (len(host.item_writes), len(host.node_calls)) == (writes, calls)
        assert space.stored_review(round_id)["id"] == request_id
        assert host.node("sqe_review")["status"] == host.node("parallel")["status"] == 2


def test_native_completion_without_a_decision_is_visible_but_does_not_sign(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        round_id = space.handed_round(unable=1)
        host = space.host
        before = len(host.item_writes), len(host.node_calls), space.charged()
        node = host.node("sqe_review")
        node.update(status=3, owners=[], actual_finish_time=datetime.now(timezone.utc).isoformat())
        for entry in ("node_handin", "node_review"):
            shown = space.summary(entry)
            assert shown["review"]["state"] == "native_completed_only"
            assert shown["review"]["decision"] is None and shown["mode"] != "confirm"
        node.update(status=2, actual_begin_time=datetime.now(timezone.utc).isoformat(), actual_finish_time=None)
        assert space.summary("node_review")["review"]["state"] is None
        assert space.stored_review(round_id) is None
        assert (len(host.item_writes), len(host.node_calls), space.charged()) == before


def test_reading_a_native_completion_settles_only_the_saved_review_on_its_original_visit(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        round_id = space.handed_round(passed=True)
        host.node_refusals["sqe_review", "confirm"] = (400, 20038, "Param missing", "评审结论(field_r1) required")
        assert space.confirm(items=[]).json()["review"]["state"] == "node_pending"
        node = host.node("sqe_review")
        visit = node["actual_begin_time"]
        saved = space.stored_review(round_id)
        writes, calls = len(host.item_writes), len(host.node_calls)
        charged = space.charged()

        # A saved personal confirmation cannot establish that the whole node finished.
        node["sub_status"] = [{"owner": space.sqe_key, "status": 1, "checked_time": int(datetime.now(timezone.utc).timestamp() * 1000)}]
        assert space.summary("node_handin")["review"]["state"] == "awaiting_node"
        before_reopen = space.stored_review(round_id)["steps"]
        assert before_reopen["personal_confirmation"]["state"] == "observed" and before_reopen["node"] == saved["steps"]["node"]
        finished = datetime.now(timezone.utc).isoformat()
        node["actual_begin_time"] = finished
        shown = space.summary("node_review", who=space.sqe_key, headers=space.sqe)
        assert (shown["mode"], shown["review"]["state"]) == ("readonly", "review_reopened")
        assert space.review().json()["review"]["state"] == "review_reopened"
        assert space.confirm().status_code == 409
        assert space.stored_review(round_id)["steps"] == before_reopen
        node.update(status=3, actual_finish_time=finished, actual_begin_time=finished)
        assert space.summary("node_handin")["review"]["state"] == "completion_unverified"
        receipt = space.review().json()
        assert receipt["review"]["state"] == "completion_unverified"
        assert not receipt["items"] and not receipt["previous_rejected"] and "input_files" not in receipt
        assert space.confirm().status_code == 409
        assert space.stored_review(round_id)["state"] == "node_pending"

        node["actual_begin_time"] = visit
        original = host.files[0]
        host.files[0] = {**original, "uid": "different-source"}
        assert space.summary("node_handin")["evidence_limited"]
        assert space.stored_review(round_id)["state"] == "node_pending"
        host.files[0] = original
        host.files.append({**original, "uid": "additional-source"})
        assert space.summary("node_handin")["materials"]["changed"]
        assert space.stored_review(round_id)["state"] == "node_pending"
        host.files.pop()

        # The reader sees the same completed visit and the same sources as the original SQE.
        assert space.summary("node_handin")["review"]["state"] == "done"
        assert space.review().json()["review"] == {"decision": "approved", "state": "done", "reason": None}
        settled = space.stored_review(round_id)
        assert (settled["id"], settled["reviewer_key"], settled["items"]) == (saved["id"], space.sqe_key, saved["items"])
        assert settled["steps"]["node"] == saved["steps"]["node"]
        assert settled["steps"]["observed_completion"] == {"state": "observed", "began_at": visit, "at": finished}
        assert (len(host.item_writes), len(host.node_calls), space.charged()) == (writes, calls, charged)

        # A historical approval stays done in its own receipt. A later visit has its own progress.
        later = datetime.now(timezone.utc).isoformat()
        node.update(status=2, actual_begin_time=later, actual_finish_time="")
        assert space.summary("node_handin")["review"]["state"] == "review_reopened"
        assert space.review().json()["review"]["state"] == "review_reopened"
        assert space.confirm(saved["id"], items=[]).json()["review"]["state"] == "review_reopened"
        node.update(status=3, actual_finish_time=datetime.now(timezone.utc).isoformat())
        assert space.summary("node_handin")["review"]["state"] == "completion_unverified"
        assert space.stored_review(round_id) == settled
        assert (len(host.item_writes), len(host.node_calls), space.charged()) == (writes, calls, charged)


def test_one_native_signature_is_never_repeated_and_does_not_complete_the_whole_node(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        round_id = space.handed_round(passed=True)
        host = space.host
        node = host.node("sqe_review")
        node["owners"].append(space.supplier_key)
        mine = {"owner": space.sqe_key, "status": 0, "checked_time": 0}
        peer = {"owner": space.supplier_key, "status": 0, "checked_time": 0}
        node["sub_status"] = [mine, peer]
        assert space.review().json()["personal_confirmation"] is True
        host.inert_nodes.add(("sqe_review", "confirm"))
        operate = host.operate

        def sign_once(request, key, body):
            response = operate(request, key, body)
            if key == "sqe_review":
                assert request.headers["X-User-Key"] == space.sqe_key and mine["status"] == 0
                mine.update(status=1, checked_time=int(datetime.now(timezone.utc).timestamp() * 1000))
                return httpx.Response(502, json={})  # Feishu kept the personal signature. The acknowledgement was lost.
            return response

        monkeypatch.setattr(host, "operate", sign_once)
        request_id = str(uuid.uuid4())
        outcome = {"decision": "approved", "state": "awaiting_node", "reason": None}
        assert space.confirm(request_id, items=[]).json() == {"review": outcome}
        saved = space.stored_review(round_id)
        assert saved["steps"]["personal_confirmation"]["state"] == "observed"
        assert peer["status"] == 0 and node["status"] == 2
        counts = len(host.item_writes), len(host.node_calls), space.charged()
        assert sum(key == "sqe_review" for _, key, _ in host.node_calls) == 1
        assert space.summary("node_review", who=space.sqe_key, headers=space.sqe)["mode"] == "readonly"
        assert space.summary("node_handin")["review"]["state"] == "awaiting_node"
        assert space.confirm().json() == space.confirm(request_id, items=[]).json() == {"review": outcome}
        assert space.confirm(items=[]).status_code == 409

        node.pop("sub_status")
        assert space.summary("node_handin")["review"]["state"] == "signature_unverified"
        assert space.confirm().json()["review"]["state"] == "signature_unverified"
        node["sub_status"] = [peer]
        node.update(status=3, actual_finish_time=datetime.now(timezone.utc).isoformat())
        assert space.summary("node_handin")["review"]["state"] == "completion_unverified"
        assert space.stored_review(round_id)["steps"]["personal_confirmation"] == saved["steps"]["personal_confirmation"]
        peer.update(status=1, checked_time=int(datetime.now(timezone.utc).timestamp() * 1000))
        node.update(sub_status=[mine, peer], actual_finish_time=datetime.now(timezone.utc).isoformat())
        assert space.summary("node_handin")["review"]["state"] == "done"
        assert (len(host.item_writes), len(host.node_calls), space.charged()) == counts


def test_node_retry_keeps_an_unacknowledged_command_key(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        round_id = space.handed_round(passed=True)
        host = space.host
        command = ("sqe_review", "confirm")
        host.node_refusals[command] = (502, 0, "", "")
        assert space.confirm(items=[]).json()["review"]["state"] == "unknown"
        saved_id = space.stored_review(round_id)["steps"]["node"]["attempt_id"]
        assert space.confirm().json()["review"]["state"] == "unknown"
        assert space.stored_review(round_id)["steps"]["node"]["attempt_id"] == saved_id
        del host.node_refusals[command]
        assert space.confirm().json()["review"]["state"] == "done"
        keys = [key for _, op, key in host.idempotency if op == "node:sqe_review:confirm"]
        assert len(keys) == 3 and len(set(keys)) == 1


def test_older_unacknowledged_node_without_a_command_key_is_only_reconciled_by_reading(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        round_id = space.handed_round(passed=True)
        host = space.host
        host.node_refusals["sqe_review", "confirm"] = (502, 0, "", "")
        assert space.confirm(items=[]).json()["review"]["state"] == "unknown"
        # This is how a pre-upgrade ambiguous receipt was persisted.
        with space.seed._conn() as conn, conn.transaction():
            conn.execute("UPDATE product.meego_reviews SET steps = steps #- '{node,attempt_id}' WHERE round_id = %s", (round_id,))
        counts = len(host.node_calls), len(host.item_writes), space.charged()
        shown = space.summary("node_review", who=space.sqe_key, headers=space.sqe)
        assert (shown["mode"], shown["review"]["state"]) == ("readonly", "command_unverified")
        assert space.confirm().json()["review"]["state"] == "command_unverified"
        host.node("sqe_review").update(status=3, actual_finish_time=datetime.now(timezone.utc).isoformat())
        assert space.summary("node_handin")["review"]["state"] == "done"
        assert (len(host.node_calls), len(host.item_writes), space.charged()) == counts


def test_native_signature_given_before_the_ppap_decision_does_not_authorize_a_new_confirmation(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        round_id = space.handed_round(passed=True)
        node = space.host.node("sqe_review")
        counts = len(space.host.item_writes), len(space.host.node_calls), space.charged()
        mine = {"owner": space.sqe_key, "status": 1, "checked_time": int(datetime.now(timezone.utc).timestamp() * 1000)}
        node["sub_status"] = [mine]
        for expected in ("native_signed_first", "native_signature_unavailable"):
            shown = space.summary("node_review", who=space.sqe_key, headers=space.sqe)
            assert (shown["mode"], shown["review"]["state"]) == ("readonly", expected)
            assert space.confirm(items=[]).status_code == 409
            assert space.stored_review(round_id) is None
            mine["checked_time"] = 0
        assert (len(space.host.item_writes), len(space.host.node_calls), space.charged()) == counts


def test_a_review_feishu_project_turned_down_leaves_the_round_as_it_was_and_is_given_anew_in_its_row(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        round_id = space.handed_round(unable=1)
        [item] = space.review().json()["items"]
        approved = [{"key": item["key"], "stance": "approved"}]
        rejected = [{"key": item["key"], "stance": "rejected", "words": "签字不全"}]

        # The node's form locks the customer's status field for the SQE: the write is turned down, and nothing after it is done.
        host.locked = {"field_approval"}
        first = str(uuid.uuid4())
        failed = space.confirm(first, items=approved)
        reason = {"code": "write_refused", "message": "你不能修改「认可状态」，评审结果没有写完。"}
        assert (failed.status_code, failed.json()) == (200, {"review": {"decision": "approved", "state": "failed", "reason": reason}})
        assert host.values.get("field_approval") is None and host.node("sqe_review")["status"] == 2 and not any(node == "sqe_review" for _, node, _ in host.node_calls)
        assert host.values["field_checks"].startswith("**第 1 轮有 1 项待 SQE 判断")
        shown = space.summary("node_review", who=space.sqe_key, headers=space.sqe)
        assert (shown["mode"], shown["review"]) == ("confirm", {"pending": 1, "decision": "approved", "state": "failed"})
        assert space.review().json()["review"] == {"decision": "approved", "state": "failed", "reason": reason}
        host.locked = set()

        # Given anew, this time rejected; Feishu Project does not roll the hand-in node back. The round is as it was.
        host.node_refusals[("handin", "rollback")] = (400, 20090, "Your request has been Intercept", "Your request has been intercepted.")
        second = str(uuid.uuid4())
        failed = space.confirm(second, items=rejected)
        reason = {"code": "intercepted", "message": "资料没有退回：被空间的拦截规则挡下了。"}
        assert failed.json() == {"review": {"decision": "rejected", "state": "failed", "reason": reason}}
        kept = space.stored_review(round_id)
        assert (kept["id"], kept["state"], kept["decision"], kept["reason_code"]) == (second, "failed", "rejected", "intercepted")
        assert (host.node("handin")["status"], host.values["field_ppap"], host.values.get("field_approval")) == (3, "703", None)
        back = space.summary("node_handin")
        assert (back["voided"], back["returned"], back["handin"]["state"], back["review"]["state"]) == (None, None, "done", "failed")
        assert space.summary("node_review", who=space.sqe_key, headers=space.sqe)["mode"] == "confirm"

        # The rule lifted, the SQE confirms once more: the same row, under this request, with none of the old receipts.
        del host.node_refusals[("handin", "rollback")]
        third = str(uuid.uuid4())
        assert space.confirm(third, items=rejected).json() == {"review": {"decision": "rejected", "state": "returned", "reason": None}}
        kept = space.stored_review(round_id)
        assert (kept["id"], kept["state"], kept["reason_code"]) == (third, "returned", None) and "stopped" not in kept["steps"]
        with space.seed._conn() as conn:
            assert conn.execute("SELECT count(*) FROM product.meego_reviews WHERE round_id = %s", (round_id,)).fetchone() == (1,)
        assert host.node("handin")["status"] == 2 and space.summary("node_handin")["returned"] == {"items": [{"field_name": "控制计划", "file": "控制计划.xlsx", "words": "签字不全"}]}
        # Each try rolled back under its own key.
        keys = [key for who, what, key in host.idempotency if what == "node:handin:rollback"]
        assert len(keys) == 2 and len(set(keys)) == 2


def test_a_round_whose_files_changed_after_it_was_handed_in_can_only_be_rejected_with_one_sentence(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        round_id = space.handed_round(unable=2)
        first, second = space.review().json()["items"]
        # After handing in, the supplier puts another file into the bound field.
        host.files.append({"uid": "added-later", "name": "补充说明.xlsx", "size": "1KB", "type": "application/vnd.ms-excel"})
        view = space.review().json()
        assert view["stale"] is True and len(view["items"]) == 2 and view["review"] is None
        # Who reads decides nothing: the read sets one check off, and the server's own reading voids the round.
        shown = space.summary("node_review", who=space.sqe_key, headers=space.sqe)
        assert (shown["mode"], shown["voided"], shown["materials"]["changed"]) == ("confirm", None, True)
        space.write_all()
        shown = space.summary("node_review", who=space.sqe_key, headers=space.sqe)
        assert (shown["mode"], shown["voided"], shown["materials"]["changed"]) == ("confirm", {"cause": "materials"}, True)

        # The round no longer speaks for these files: no stance on its items is taken, only a rejection in one sentence.
        stances = [{"key": first["key"], "stance": "approved"}, {"key": second["key"], "stance": "approved"}]
        for body in ({"items": stances}, {"items": stances, "note": "  "}, {}):
            refused = space.confirm(**body)
            assert (refused.status_code, refused.json()["error"]) == (409, "review_materials_changed")
            assert refused.json()["message"] == "递交之后文件改过，这一轮只能不认可，请写一句话退回给供应商。"
        assert space.stored_review(round_id) is None and host.node("handin")["status"] == 3

        note = "递交后又换了文件，请确认后重新提交"
        host.files[-1]["uid"] = "same-name-new-original"
        calls = len(host.node_calls)
        old = space.confirm(note=note, expected_review_scope=view["review_scope"])
        assert (old.status_code, old.json()["error"]) == (409, "review_scope_changed")
        assert space.stored_review(round_id) is None and len(host.node_calls) == calls
        done = space.confirm(note=note, items=stances)
        assert done.json() == {"review": {"decision": "rejected", "state": "returned", "reason": None}}
        assert host.node_calls[-1][2]["rollback_reason"] == note and host.node("handin")["status"] == 2 and host.values["field_ppap"] is None
        kept = space.stored_review(round_id)
        assert [(item["source"], item["stance"], item["words"], item["field_name"]) for item in kept["items"]] == [("note", "rejected", note, None)]
        # What came back is that one sentence, belonging to no field; the supplier reads the round as returned.
        back = space.summary("node_handin")
        assert (back["returned"], back["voided"], back["can_submit"]) == ({"items": [{"field_name": None, "file": None, "words": note}]}, {"cause": "returned"}, True)
        assert "【不认可】递交之后文件改过（SQE：" + note + "）" in host.values["field_checks"]
        assert host.comments[-1].endswith(" 第 1 轮资料被退回，1 项整改意见见「PPAP 审核意见」，改好后重新提交")


def test_a_late_rollback_is_observed_without_a_new_decision_or_another_automatic_send(auth_store_factory, monkeypatch):
    from api import meego_routes
    from product.store import meego_writebacks

    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        round_id = space.handed_round(unable=1)
        [item] = space.review().json()["items"]
        host.node_refusals[("handin", "rollback")] = (502, 0, "", "")
        assert space.confirm(items=[{"key": item["key"], "stance": "rejected", "words": "签字不全"}]).json()["review"]["state"] == "unknown"
        monkeypatch.setattr(meego_routes, "REVIEW_TRIES", 2)
        assert space.writeback()
        assert space.stored_review(round_id)["state"] == "writing" and space.job(round_id, meego_writebacks.REVIEW)[0] == "queued"
        assert space.writeback()
        kept = space.stored_review(round_id)
        assert (kept["state"], kept["decision"]) == ("writing", "rejected")
        assert space.job(round_id, meego_writebacks.REVIEW)[0] == "queued"
        assert space.summary("node_handin")["returned"] is None
        assert space.summary("node_handin")["voided"] == {"cause": "returned"}
        assert space.confirm(items=[{"key": item["key"], "stance": "approved"}]).status_code == 409
        calls = len(host.node_calls)
        comments = len(host.comments)
        del host.node_refusals[("handin", "rollback")]
        assert space.writeback()
        assert host.node("handin")["status"] == 3 and len(host.node_calls) == calls
        assert len(host.comments) == comments
        # The original rollback becomes visible later. The worker finishes without another SQE request.
        host.node("handin").update(status=2, actual_begin_time=datetime.now(timezone.utc).isoformat(), actual_finish_time="")
        space.write_all()
        result = space.stored_review(round_id)
        assert (result["id"], result["state"]) == (kept["id"], "returned")
        assert len(host.node_calls) == calls and len(host.comments) == comments + 1
        assert space.job(round_id, meego_writebacks.REVIEW)[0] == "succeeded"
        assert space.summary("node_handin")["returned"]["items"][0]["words"] == "签字不全"


@pytest.mark.parametrize("changed", ["owner", "visit", "disconnected", "template"])
def test_pending_rollback_uses_the_original_actor_and_same_review_visit(auth_store_factory, monkeypatch, changed):
    from product.store import meego_writebacks

    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        round_id = space.handed_round(unable=1)
        [item] = space.review().json()["items"]
        host.node_refusals[("handin", "rollback")] = (502, 0, "", "")
        assert space.confirm(items=[{"key": item["key"], "stance": "rejected", "words": "签字不全"}]).json()["review"]["state"] == "unknown"
        del host.node_refusals[("handin", "rollback")]
        if changed == "disconnected":
            host.connections = []
        elif changed == "template":
            host.template["version"] += 1
        elif changed == "owner":
            host.node("sqe_review")["owners"] = [space.admin_key]
        else:
            host.node("sqe_review")["actual_begin_time"] = datetime.now(timezone.utc).isoformat()
        calls = len(host.node_calls)
        assert space.writeback()
        if changed == "owner":
            assert host.node_calls[calls:][0][0] == space.sqe_key
            assert host.node("handin")["status"] == 2 and space.stored_review(round_id)["state"] == "returned"
            return
        assert len(host.node_calls) == calls and host.node("handin")["status"] == 3
        assert space.stored_review(round_id)["state"] == "writing"
        assert space.job(round_id, meego_writebacks.REVIEW)[0] == "queued"


def test_a_rollback_nobody_answered_for_is_carried_on_by_the_next_click_under_the_same_key(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        round_id = space.handed_round(unable=1)
        [item] = space.review().json()["items"]
        # A gateway's 502 without Feishu Project's own code: nothing tells whether the node moved, and it has not.
        host.node_refusals[("handin", "rollback")] = (502, 0, "", "")
        request_id = str(uuid.uuid4())
        first = space.confirm(request_id, items=[{"key": item["key"], "stance": "rejected", "words": "签字不全"}])
        assert (first.status_code, first.json()) == (200, {"review": {"decision": "rejected", "state": "unknown", "reason": None}})
        kept = space.stored_review(round_id)
        assert (kept["state"], kept["steps"]["rollback"]["state"]) == ("writing", "unknown") and host.node("handin")["status"] == 3
        # Not known yet: nothing came back to the supplier so far, and the review stays its reviewer's to carry on.
        assert space.summary("node_handin")["returned"] is None
        shown = space.summary("node_review", who=space.sqe_key, headers=space.sqe)
        assert (shown["mode"], shown["review"]) == ("confirm", {"pending": 1, "decision": "rejected", "state": "writing"})
        assert space.review().json()["review"] == {"decision": "rejected", "state": "writing", "reason": None}

        # 「再试一次」: the workflow is read first, then the same request goes out under the same key, and the rest follows.
        del host.node_refusals[("handin", "rollback")]
        space.acting(space.sqe_key)
        again = client.post(ITEM + "/review", json={"request_id": str(uuid.uuid4()), "node_id": "node_review", "expected_round_id": round_id}, headers=space.sqe)
        assert again.json() == {"review": {"decision": "rejected", "state": "returned", "reason": None}}
        keys = [key for who, what, key in host.idempotency if what == "node:handin:rollback"]
        assert len(keys) == 2 and len(set(keys)) == 1
        assert host.node("handin")["status"] == 2 and space.stored_review(round_id)["id"] == request_id
        assert space.summary("node_handin")["returned"] == {"items": [{"field_name": "控制计划", "file": "控制计划.xlsx", "words": "签字不全"}]}


def test_a_click_that_finds_the_work_item_being_written_is_told_to_try_again(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        monkeypatch.setattr("api.meego_routes.CLICK_WAIT_SECONDS", 0.0)
        host.node_refusals[("handin", "confirm")] = (400, 20038, "Param missing", "测试必填(field_7zllh1) required")
        space.handed_round(passed=True)
        del host.node_refusals[("handin", "confirm")]
        calls = len(host.node_calls)
        # A writeback of the work item is under way: it holds the work item's one lock.
        with space.seed._conn() as holder:
            assert holder.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", ("meego-writeback:" + OBJECT_REF,)).fetchone() == (True,)
            busy = space.submit(space.supplier, node_id="node_handin")
            assert (busy.status_code, busy.json()) == (409, {"error": "work_item_busy", "message": "这个工作项正在写入，请稍后再试。"})
            assert space.release(space.sqe, space.sqe_key).json()["error"] == "work_item_busy"
            assert space.confirm(items=[]).json()["error"] == "work_item_busy"
            holder.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", ("meego-writeback:" + OBJECT_REF,))
        assert len(host.node_calls) == calls
        assert space.submit(space.supplier, node_id="node_handin").json()["handin"]["state"] == "done"


def test_a_handin_node_reopened_by_other_means_voids_the_conclusion_with_or_without_the_event(auth_store_factory, monkeypatch):
    """S7: someone rolls the hand-in node back in Feishu Project itself. The conclusion no longer stands, and nothing
    came back from a reviewer."""
    from product.store import meego_writebacks

    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host

        def reopen() -> None:
            # As Feishu Project leaves the nodes after a rollback done there: the hand-in node under way, the next not started.
            host.node("handin").update(status=2, actual_begin_time=datetime.now(timezone.utc).isoformat(), actual_finish_time="")
            host.node("sqe_review").update(status=1, actual_begin_time="", actual_finish_time="")

        # A rollback told of before anything is handed in says nothing about a round.
        space.submit_round("node_handin")
        assert client.post(EVENTS, json=rollback_event("early", "node_handin")).status_code == 200
        space.write_all()
        round_id = space.finish_round(unable=1)
        space.write_all()
        assert space.job(round_id, meego_writebacks.REOPENED) is None and space.handed()["handin"] == "done"
        # The event only says where to look: a rollback of another node leaves the round handed in.
        writes = len(host.item_writes)
        assert client.post(EVENTS, json=rollback_event("elsewhere", "node_review")).status_code == 200
        # The workflow may show a rollback only after its event came: looked for again shortly, a few times, then left.
        assert space.writeback()
        status, payload, result = space.job(round_id, meego_writebacks.REOPENED)
        assert (status, payload["looked"], result["state"], result["reason"]) == ("queued", 1, "retry", "not_reopened_yet")
        space.write_all()
        status, payload, result = space.job(round_id, meego_writebacks.REOPENED)
        assert (status, payload["looked"], result["reason"]) == ("succeeded", 4, "not_reopened")
        assert len(host.item_writes) == writes and host.values["field_ppap"] == "703"

        # With the event, and nobody opening the control: the server reads the workflow and clears the conclusion. The
        # event names its work item as one object here, and comes before the workflow shows the rollback.
        reads, comments = len(space.reads()), len(host.comments)
        assert client.post(EVENTS, json=rollback_event("reopened", "node_handin", one_item=True)).status_code == 200
        assert space.job(round_id, meego_writebacks.REOPENED)[0] == "queued"
        assert space.writeback()
        status, payload, result = space.job(round_id, meego_writebacks.REOPENED)
        assert (status, payload["looked"], result["reason"]) == ("queued", 1, "not_reopened_yet") and host.values["field_ppap"] == "703"
        reopen()
        space.write_all()
        said = "节点在第 1 轮之后被退回，需要重新提交"
        assert space.job(round_id, meego_writebacks.REOPENED)[0] == "succeeded" and host.values["field_ppap"] is None
        assert host.values["field_opinion"].splitlines()[0] == f"**{said}**" and host.values["field_checks"].splitlines()[0] == f"**{said}**"
        assert len(host.comments) == comments + 1 and host.comments[-1].endswith(" " + said) and f'"id": "{space.supplier_key}"' in host.comments[-1]
        assert len(space.reads()) == reads
        # Reopened by other means: no reviewer's items come back, and the files are submitted again from the node.
        shown = space.summary("node_handin")
        assert (shown["voided"], shown["returned"], shown["mode"], shown["can_submit"], shown["can_complete"]) == ({"cause": "reopened"}, None, "submit", True, False)
        # Nothing is left to confirm.
        assert space.summary("node_review", who=space.sqe_key, headers=space.sqe)["mode"] == "readonly"
        refused = space.review()
        assert (refused.status_code, refused.json()["error"], refused.json()["message"]) == (409, "review_not_open", "这一轮现在不能确认，请刷新后看最新状态。")
        assert space.confirm(items=[]).status_code == 409
        # The same event again, or another after the round is void, is left.
        assert client.post(EVENTS, json=rollback_event("reopened", "node_handin")).status_code == 200
        assert client.post(EVENTS, json=rollback_event("reopened-again", "node_handin")).status_code == 200
        space.write_all()
        assert len(host.comments) == comments + 1

        # Without the event: the next round is handed in, reopened the same way, and whoever reads first settles it.
        second = space.handed_round(unable=1)
        assert space.handed()["handin"] == "done" and host.values["field_ppap"] == "703" and space.summary("node_handin")["voided"] is None
        comments = len(host.comments)
        reopen()
        shown = space.summary("node_handin")
        assert (shown["voided"], shown["returned"], shown["can_complete"], shown["can_submit"]) == ({"cause": "reopened"}, None, False, True)
        assert space.job(second, meego_writebacks.REOPENED)[0] == "queued"
        space.write_all()
        assert host.values["field_ppap"] is None and host.comments[comments:] == [host.comments[-1]] and host.comments[-1].endswith(" 节点在第 2 轮之后被退回，需要重新提交")


def test_a_workflow_read_while_ppap_hands_the_round_in_never_voids_it(auth_store_factory, monkeypatch):
    """The control reads the workflow while PPAP is completing the hand-in node: the answer still shows the node under
    way, and the hand-in is recorded before the read is done. That read says nothing about the round handed in."""
    from product.store import meego_submissions, meego_writebacks

    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        round_id = space.handed_round(unable=1)
        handed = space.handed()
        comments = len(host.comments)
        # As things stood just before PPAP completed the node: not handed in, the node under way.
        with space.seed._conn() as conn:
            conn.execute("UPDATE product.meego_submissions SET handin = NULL, handed_at = NULL WHERE round_id = %s", (round_id,))
        done = dict(host.node("handin"))
        host.node("handin").update(status=2, actual_finish_time="")

        def handed_in_meanwhile() -> None:
            host.node("handin").update(done)
            with space.seed._conn() as conn:
                assert meego_submissions.mark_handin(conn, round_id, "done", at=handed["handed_at"])

        host.after_workflow_read = handed_in_meanwhile
        shown = space.summary("node_handin")
        assert host.after_workflow_read is None and shown["voided"] is None
        assert space.handed()["voided"] is None and space.job(round_id, meego_writebacks.REOPENED) is None
        # Read again, the workflow shows the node done: the round stands, handed in, and nobody was told otherwise.
        shown = space.summary("node_handin")
        assert shown["voided"] is None and space.handed()["handin"] == "done"
        space.write_all()
        assert host.values["field_ppap"] == "703" and len(host.comments) == comments
        assert space.summary("node_review", who=space.sqe_key, headers=space.sqe)["mode"] == "confirm"


def test_only_bound_field_changes_void_the_conclusion(auth_store_factory, monkeypatch):
    """S6: Feishu Project tells of a changed field; where it is one the space bound and its files are no longer the
    round's, the server clears the conclusion and tells the submitter, with nobody opening the control meanwhile."""
    from product.meego_writeback import void_text
    from product.store import meego_writebacks

    with WrittenSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        # Beside the control plan's field the space binds one for drawings, only compared against.
        host.definitions.append({"field_key": "field_drawing", "field_alias": "", "field_type_key": "multi_file", "field_name": "图纸"})
        plan = {"field_key": "field_files", "type_code": CONTROL_PLAN, "reference": False}
        space.configure([plan, {"field_key": "field_drawing", "type_code": "图纸", "reference": True}])
        space.submit_round()
        space.acting(space.admin_key)
        approved = client.post(APPROVALS, json={"scope": "space"}, headers=space.admin)
        assert approved.json()["settled"] == {"accepted": 1, "waiting": 0, "not_accepted": 0}
        shown = space.summary()
        standing = {"count": 1, "references": 0, "changed": False, "submission_changed": False}
        assert (shown["round"]["state"], shown["round"]["settled"], shown["materials"], shown["field_stale"], shown["voided"]) == ("running", False, standing, False, None)
        space.write_all()
        assert host.values["field_opinion"] == "**PPAP 第 1 轮审核中**\n"

        # Ended, its result not yet written: the control keeps asking. Written: settled, and the field is the round's.
        round_id = space.finish_round()
        shown = space.summary()
        assert (shown["round"]["settled"], shown["writeback"]) == (False, "pending")
        space.write_all()
        shown = space.summary()
        assert shown["round"]["settled"] is True and shown["field_stale"] is False and shown["field_conclusion"] in {"符合", "待审核"} and shown["writeback"] == "done"

        # A field only compared against says nothing about the conclusion: its change is not even checked.
        writes = len(host.item_writes)
        assert client.post(EVENTS, json=materials_event("e3d", field="field_drawing")).status_code == 200
        assert space.job(round_id, meego_writebacks.MATERIALS) is None
        # An audited field that still holds what the round read: checked, nothing written.
        assert client.post(EVENTS, json=materials_event("e3f")).status_code == 200
        space.write_all()
        assert space.job(round_id, meego_writebacks.MATERIALS)[2]["reason"] == "materials_unchanged" and len(host.item_writes) == writes
        assert space.summary()["voided"] is None
        with space.seed._conn() as conn:
            conn.execute("DELETE FROM engine.jobs WHERE id = %s", (meego_writebacks.job_id(round_id, meego_writebacks.MATERIALS),))

        # A person releases the work item, then the supplier adds a file. Nobody opens the control from here on.
        host.values["field_ppap"] = "704"
        host.files.append({"uid": "added-file", "name": "PFMEA.xlsx", "size": "1KB", "type": "application/vnd.ms-excel"})
        reads, writes = len(space.reads()), len(host.item_writes)

        # Not signed with the plugin's callback token, signed long ago, or not signed: refused, nothing queued.
        unsigned = [{**materials_event("e0"), "signature": signature} for signature in ("", "签名")]
        for wrong in (materials_event("e0", token="another-token"), materials_event("e0", at=time.time() - 3600), *unsigned):
            refused = client.post(EVENTS, json=wrong)
            assert (refused.status_code, refused.json()["error"]) == (401, "invalid_signature")
        # A field the space did not bind (PPAP's own, one an earlier version read from), another space, another event:
        # taken and left.
        others = (materials_event("e1", field="field_ppap"), materials_event("e1s", field="field_sheet"), materials_event("e1o", field="field_old"), materials_event("e2", project="B"))
        for ignored in (*others, materials_event("e3", event_type=1001)):
            assert client.post(EVENTS, json=ignored).status_code == 200
        assert space.job(round_id, meego_writebacks.MATERIALS) is None

        # A bound field changed: a space administrator's writer clears the conclusion, 人工放行 too, both records open by
        # saying why, and one comment tells the submitter.
        assert client.post(EVENTS, json=materials_event("e4")).status_code == 200
        space.write_all()
        assert space.job(round_id, meego_writebacks.MATERIALS)[0] == "succeeded"
        said = void_text(1, "materials")
        assert said == "文件在第 1 轮之后改过，需要重新提交"
        assert host.values["field_ppap"] is None and host.values["field_opinion"].splitlines()[0] == f"**{said}**"
        # All the opinion said stays below that line.
        assert host.values["field_opinion"].splitlines()[2].startswith("**PPAP 第 1 轮意见")
        assert host.values["field_checks"].splitlines()[0] == f"**{said}**" and host.values["field_checks"].splitlines()[2].startswith("**第 1 轮")
        assert {writer for writer, _ in host.item_writes[writes:]} == {space.admin_key}
        assert {what for _, what in host.item_writes[writes:]} == {"field_ppap", "field_opinion", "field_checks", "comment"}
        assert len(host.comments) == 2 and host.comments[1].endswith(" " + said) and f'"id": "{space.supplier_key}"' in host.comments[1]
        # All of it without a single read of the work item's summary or review.
        assert len(space.reads()) == reads

        shown = space.summary()
        assert (shown["voided"], shown["returned"], shown["materials"]["changed"], shown["field_stale"], shown["field_conclusion"]) == ({"cause": "materials"}, None, True, False, None)
        # The files are submitted as they are now.
        assert (shown["can_submit"], shown["can_complete"]) == (True, False)

        # The same event delivered again is not taken again.
        assert client.post(EVENTS, json=materials_event("e4")).status_code == 200
        assert space.job(round_id, meego_writebacks.MATERIALS)[0] == "succeeded"
        # What a person sets for the new files is theirs: a later event for the same files leaves it, and says nothing more.
        host.values["field_ppap"] = "704"
        assert space.summary()["field_stale"] is False
        assert client.post(EVENTS, json=materials_event("e5")).status_code == 200
        space.write_all()
        assert host.values["field_ppap"] == "704" and len(host.comments) == 2
        # A file put where the drawings go changes nothing the conclusion spoke for: what the person set stays, and
        # nobody reading the control queues a check for it either.
        host.attachments["field_drawing"] = [{"uid": "drawing-1", "name": "图纸.pdf", "size": "1KB", "type": "application/pdf"}]
        assert client.post(EVENTS, json=materials_event("e5d", field="field_drawing")).status_code == 200
        shown = space.summary()
        assert (shown["materials"]["references"], shown["field_stale"]) == (1, False)
        space.write_all()
        assert host.values["field_ppap"] == "704" and len(host.comments) == 2

        # A change told of while the check is carried out, maybe after it read the attachments, sets it off again
        # from the start once it ends: the change is never lost.
        assert client.post(EVENTS, json=materials_event("e6")).status_code == 200
        busy = meego_writebacks.claim(space.api, "busy-writer")
        assert busy is not None and busy["phase"] == meego_writebacks.MATERIALS
        assert client.post(EVENTS, json=materials_event("e7")).status_code == 200
        status, payload, _ = space.job(round_id, meego_writebacks.MATERIALS)
        assert status == "leased" and payload["again"] is True
        meego_writebacks.note(space.api, busy, {"steps": {"materials": {"state": "checked", "changed": True}}})
        meego_writebacks.finish(space.api, busy, {"state": "written", "reason": "materials_cleared"})
        status, payload, _ = space.job(round_id, meego_writebacks.MATERIALS)
        assert status == "queued" and "again" not in payload and "steps" not in payload and payload["cleared"]
        space.write_all()
        assert space.job(round_id, meego_writebacks.MATERIALS)[0] == "succeeded" and host.values["field_ppap"] == "704"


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
        # Read as changed, and checked for: what the field still holds is not taken for these files, and nothing is
        # completed on the strength of it. The round is void once the server has read the work item itself.
        assert shown["evidence_limited"] and shown["checking_materials"] and shown["round"] is None
        assert (shown["voided"], shown["materials"]["changed"], shown["field_conclusion"], shown["can_complete"]) == (None, None, None, False)
        status, payload, _ = space.job(round_id, meego_writebacks.MATERIALS)
        assert status == "queued" and payload["asked"]
        # Read again before the check ran: the same check, not another.
        space.summary()
        assert space.job(round_id, meego_writebacks.MATERIALS)[1] == payload
        space.write_all()
        assert host.values["field_ppap"] is None and len(host.comments) == 2 and host.comments[1].endswith(" 文件在第 1 轮之后改过，需要重新提交")
        shown = space.summary()
        assert shown["evidence_limited"] and not shown["checking_materials"] and shown["can_submit"] and shown["field_conclusion"] is None
        assert space.job(round_id, meego_writebacks.MATERIALS)[0] == "succeeded"
        # Read again and again, nothing more is queued or said.
        space.summary()
        space.write_all()
        assert len(host.comments) == 2


def test_supplier_sees_no_guessed_field_when_two_sources_have_the_same_filename(auth_store_factory, monkeypatch):
    with FormSpace(auth_store_factory, monkeypatch) as space:
        filename = space.host.files[0]["name"]
        space.host.attachments["field_drawing"][0]["name"] = filename
        space.handed_round(ng=1)
        groups = [group for group in space.items()["groups"] if group["file"] == filename]
        assert groups and all("field_name" not in group for group in groups)
        space.host.hidden[space.supplier_key] = {"field_drawing"}
        assert space.items() == {"state": "unavailable", "round": None, "groups": []}


def test_a_hidden_reference_withholds_the_round_even_when_its_audited_files_are_visible(auth_store_factory, monkeypatch):
    with FormSpace(auth_store_factory, monkeypatch) as space:
        round_id = space.handed_round(unable=1)
        shown = space.items()
        assert shown["state"] == "shown" and space.review().json()["overview"]["pending"] > 0
        before = space.charged(), len(space.host.node_calls)
        for user, headers, node in ((space.supplier_key, space.supplier, "node_handin"), (space.sqe_key, space.sqe, "node_review")):
            space.host.hidden[user] = {"field_drawing"}
            summary = space.summary(node, who=user, headers=headers)
            assert summary["evidence_limited"] and summary["materials"]["count"] > 0
            assert all(summary[k] is None for k in ("round", "returned", "items_round", "handin", "review", "field_conclusion"))
            assert not any(summary[k] for k in ("can_complete", "can_release", "can_submit"))
            details = space.client.get(ITEM + "/items", headers=headers)
            assert details.json() == {"state": "unavailable", "round": None, "groups": []}
        assert space.review().status_code == 403 and space.confirm(items=[]).status_code == 403
        assert (space.charged(), len(space.host.node_calls)) == before and space.handed()["round_id"] == round_id
        del space.host.hidden[space.supplier_key]
        assert space.items() == shown and space.review().status_code == 403
        del space.host.hidden[space.sqe_key]
        assert space.review().json()["overview"]["pending"] > 0


def test_only_previous_round_loses_its_opinions_when_its_reference_is_no_longer_visible(auth_store_factory, monkeypatch):
    with FormSpace(auth_store_factory, monkeypatch) as space:
        space.handed_round(unable=1)
        stances = [{"key": item["key"], "stance": "rejected", "words": "请补检验方法"} for item in space.review().json()["items"]]
        assert stances and space.confirm(items=stances).json()["review"]["state"] == "returned"
        # The new submission uses only the two audited fields. Its reviewer can still review it.
        drawings = space.host.attachments.pop("field_drawing")
        space.handed_round(unable=1)
        current = space.review().json()
        assert current["items"] and current["previous_rejected"] == []
        assert not space.summary("node_review", who=space.sqe_key, headers=space.sqe)["has_previous_rejections"]
        space.host.attachments["field_drawing"] = drawings
        restored = space.review().json()
        assert restored["items"] == current["items"] and restored["previous_rejected"][0]["words"] == "请补检验方法"


def test_the_sqe_can_return_verified_changed_files_without_reading_the_missing_source(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        round_id = space.handed_round(unable=1)
        before = space.charged()
        space.host.files[0]["uid"] = "changed-source"
        assert space.summary("node_review", who=space.sqe_key, headers=space.sqe)["evidence_limited"]
        space.write_all()
        assert space.handed()["voided"] == "materials"
        read = space.review().json()
        assert read["stale"] and read["round"] == {"id": round_id} and read["items"] == [] and "overview" not in read and "input_files" not in read
        refused = space.confirm(items=[])
        assert (refused.status_code, refused.json()["error"]) == (409, "review_materials_changed")
        returned = space.confirm(note="请重新递交当前资料。")
        assert returned.json()["review"]["state"] == "returned" and space.charged() == before
        assert space.summary("node_handin")["can_submit"]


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
        # An attachment the round did not audit, and an SQE's release.
        host.files.append({"uid": "never-audited", "name": "说明.txt", "size": "1KB", "type": "text/plain"})
        host.values["field_ppap"] = "704"
        shown = space.summary()
        assert shown["evidence_limited"] and shown["items_round"] is None
        assert shown["materials"]["changed"] is None and shown["field_conclusion"] is None and shown["voided"] is None
        assert host.values["field_ppap"] == "704"
        assert client.post(EVENTS, json=materials_event("old-round")).status_code == 200
        space.write_all()
        assert space.job(round_id, meego_writebacks.MATERIALS)[2]["reason"] == "materials_unchanged" and host.values["field_ppap"] == "704"
        assert space.summary()["voided"] is None and len(host.comments) == 1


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
        for files in ([original, extra], [extra], [extra]):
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
        assert host.values["field_ppap"] is None and opinion.splitlines()[0] == f"**{void_text(1, 'materials')}**" and "**PPAP 第 1 轮意见" in opinion
        assert host.attachments.get("field_sheet", []) == []
        [comment] = host.comments
        assert comment.endswith(" 第 1 轮：文件在审核期间改过，请重新提交")
        assert space.job(round_id, meego_writebacks.RESULT)[1]["steps"]["conclusion"]["state"] == "withheld"
        shown = space.summary()
        assert shown["evidence_limited"] and shown["round"] is None and shown["can_submit"]
        # Read back the stored invalidation independently of this viewer's redacted summary.
        with space.seed._conn() as conn:
            assert conn.execute("SELECT void_cause FROM product.meego_submissions WHERE round_id=%s", (round_id,)).fetchone() == ("materials",)
        assert client.post(EVENTS, json=materials_event("late")).status_code == 200
        space.write_all()
        assert len(host.comments) == 1 and host.values["field_ppap"] is None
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
        assert len(host.comments) == 1 and space.plan()["writebacks"] == []

        # A refused writeback of a round no longer counts once a later round is written to the work item.
        host.reject_requests = {"comment": (1000053856, "Comment Limit")}
        space.submit_round()
        space.write_all()
        second = space.finish_round()
        space.write_all()
        assert space.job(second, "result")[0] == "failed" and len(host.comments) == 1
        space.submit_round()
        space.write_all()
        assert host.values["field_opinion"] == "**PPAP 第 3 轮审核中**\n" and space.plan()["writebacks"] == []


def test_a_round_that_ends_after_a_later_one_was_accepted_only_adds_its_comment(auth_store_factory, monkeypatch):
    with WrittenSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        space.submit_round()
        space.acting(space.admin_key)
        assert client.post(APPROVALS, json={"scope": "space"}, headers=space.admin).status_code == 201
        space.write_all()
        space.finish_round()
        # The next round is accepted before the first one's result is written.
        space.submit_round()
        assert space.summary()["round"]["number"] == 2
        space.write_all()
        assert host.attachments.get("field_sheet", []) == []
        assert host.values.get("field_ppap") is None and host.values["field_opinion"] == "**PPAP 第 2 轮审核中**\n"
        [comment] = host.comments
        assert comment == "第 1 轮已结束，之后已有新的一轮，以「PPAP 审核意见」为准"


def test_the_control_reads_its_node_and_the_work_item_and_takes_no_submission_once_either_is_over(auth_store_factory, monkeypatch):
    with WrittenSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        space.acting(space.supplier_key)
        # An ongoing node without a verifiable start cannot accept even an otherwise valid first submission.
        incomplete = space.submit_command(space.supplier, node_id="node_ppap")
        refused = client.post(ITEM + "/submissions", json=incomplete, headers=space.supplier)
        assert (refused.status_code, refused.json()["error"]) == (502, "meego_unreadable")
        assert space.submission(incomplete["request_id"]) is None
        host.nodes[0]["actual_begin_time"] = datetime.now(timezone.utc).isoformat()
        # The node the control sits in, matched by its id or its state key, as the supplier may see it.
        for node_id in ("node_ppap", "ppap_review"):
            shown = client.get(ITEM + "/summary", params={"node_id": node_id}, headers=space.supplier).json()
            assert (shown["node"], shown["can_submit"], shown["mode"]) == ({"id": node_id, "state": "ongoing"}, True, "submit")
        # The workflow is read as the person looking, never as anyone else.
        assert set(host.workflow_reads) == {space.supplier_key}
        # A node it cannot tell, or none named: nothing is held up.
        assert client.get(ITEM + "/summary", params={"node_id": "elsewhere"}, headers=space.supplier).json()["node"] is None
        shown = client.get(ITEM + "/summary", headers=space.supplier).json()
        assert (shown["node"], shown["can_submit"]) == (None, True)
        # Nor one named in a form the server does not know: the control works without it.
        assert client.get(ITEM + "/summary", params={"node_id": "../x"}, headers=space.supplier).json()["node"] is None
        assert client.post(ITEM + "/submissions", json={"request_id": str(uuid.uuid4()), "extra": 1}, headers=space.supplier).status_code == 400

        # The node handed the materials on: nothing more is submitted from it.
        host.nodes[0]["status"] = 3
        shown = client.get(ITEM + "/summary", params={"node_id": "node_ppap"}, headers=space.supplier).json()
        assert (shown["node"]["state"], shown["can_submit"], shown["block"]) == ("done", False, {"code": "node_done", "message": "本节点已完成，资料已递交。"})
        refused = client.post(ITEM + "/submissions", json=space.submit_command(space.supplier, str(uuid.uuid4()), "node_ppap"), headers=space.supplier)
        assert (refused.status_code, refused.json()["error"]) == (409, "node_done")
        host.nodes[0]["status"] = 2

        # The work item was terminated, or reached its end state.
        for status in ({"state_key": "closed", "is_archived_state": False}, {"state_key": "accepted", "is_archived_state": True}):
            host.status = status
            shown = client.get(ITEM + "/summary", headers=space.supplier).json()
            assert (shown["work_item"], shown["block"]["code"], shown["block"]["message"]) == ({"ended": True}, "work_item_ended", "工作项已结束，不能再提交。")
            refused = client.post(ITEM + "/submissions", json=space.submit_command(space.supplier, str(uuid.uuid4())), headers=space.supplier)
            assert (refused.status_code, refused.json()["error"]) == (409, "work_item_ended")
        host.status = {"state_key": "started"}
        assert client.post(ITEM + "/submissions", json=space.submit_command(space.supplier, str(uuid.uuid4()), "node_ppap"), headers=space.supplier).status_code == 202


def test_no_submission_before_the_node_has_started_nor_from_a_node_the_workflow_does_not_tell(auth_store_factory, monkeypatch):
    with WrittenSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host
        space.acting(space.supplier_key)
        before = space.charged()
        # The node the control sits in has not started: files put in it now are not kept, so nothing is submitted.
        host.nodes[0]["status"] = 1
        sentence = "本节点还没开始，现在上传的文件不会保存。等节点开始后再上传文件、提交。"
        shown = client.get(ITEM + "/summary", params={"node_id": "node_ppap"}, headers=space.supplier).json()
        assert (shown["node"], shown["can_submit"], shown["block"]) == ({"id": "node_ppap", "state": "unreached"}, False, {"code": "node_not_started", "message": sentence})
        request_id = str(uuid.uuid4())
        refused = client.post(ITEM + "/submissions", json=space.submit_command(space.supplier, request_id, "ppap_review"), headers=space.supplier)
        assert (refused.status_code, refused.json()["error"], refused.json()["message"]) == (409, "node_not_started", sentence)
        # Refused before anything is imported, frozen or charged.
        assert space.submission(request_id) is None and space.charged() == before

        # The workflow cannot be read just now: which node the control sits in is not known, and a round is never made
        # that names no node to hand in. Asked again later.
        host.nodes[0]["status"] = 2
        space.unreachable.add("/workflow/query")
        unread = {"code": "meego_unreadable", "message": "暂时读不到飞书项目，请稍后再点。"}
        shown = client.get(ITEM + "/summary", params={"node_id": "node_ppap"}, headers=space.supplier).json()
        assert (shown["node"], shown["can_submit"], shown["block"]) == (None, False, unread)
        request_id = str(uuid.uuid4())
        later = client.post(ITEM + "/submissions", json=space.submit_command(space.supplier, request_id, "node_ppap"), headers=space.supplier)
        assert (later.status_code, later.json()) == (502, {"error": unread["code"], "message": unread["message"]})
        assert space.submission(request_id) is None and space.charged() == before
        # Read, and it holds no such node: the same.
        space.unreachable.clear()
        unknown = {"code": "node_not_recognized", "message": "认不出这个控件所在的节点，这次没有提交，请刷新页面后再点。"}
        shown = client.get(ITEM + "/summary", params={"node_id": "node_gone"}, headers=space.supplier).json()
        assert (shown["node"], shown["can_submit"], shown["block"]) == (None, False, unknown)
        request_id = str(uuid.uuid4())
        later = client.post(ITEM + "/submissions", json=space.submit_command(space.supplier, request_id, "node_gone"), headers=space.supplier)
        assert (later.status_code, later.json()) == (502, {"error": unknown["code"], "message": unknown["message"]})
        assert space.submission(request_id) is None and space.charged() == before
        # A control that names no node (outside any node's form) submits as it always did, whatever the workflow says.
        space.unreachable.add("/workflow/query")
        shown = client.get(ITEM + "/summary", headers=space.supplier).json()
        assert (shown["node"], shown["can_submit"], shown["block"]) == (None, True, None)
        assert client.post(ITEM + "/submissions", json=space.submit_command(space.supplier, str(uuid.uuid4())), headers=space.supplier).status_code == 202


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
        [comment] = host.comments
        assert comment.endswith(" 第 1 轮没有审完，请重新提交")
        shown = space.summary()
        assert (shown["round"]["state"], shown["round"]["outcome"], shown["writeback"], shown["field_conclusion"], shown["can_submit"]) == ("failed", "incomplete", "done", None, True)
        # Nothing is for the SQE to check in it, whatever its unfinished checks counted.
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
        [comment] = host.comments
        assert comment.endswith(" 第 1 轮没有审完，请重新提交")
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
        host.comments.clear()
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


def test_return_waits_for_readable_attachment_feedback_before_notifying_once(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        host.definitions.append({"field_key": "feedback", "field_alias": "ppap_fix_field_files", "field_type_key": "multi_text", "field_name": "整改意见"})
        space.handed_round(unable=1)
        [item] = space.review().json()["items"]
        host.locked.add("feedback")
        before = len(host.comments)
        decision = space.confirm(items=[{"key": item["key"], "stance": "rejected", "words": "补充公差"}])
        assert decision.json()["review"]["state"] == "returned"
        assert len(host.comments) == before
        calls = len(host.node_calls)
        host.locked.remove("feedback")
        space.write_all()
        assert "补充公差" in host.values["feedback"]
        assert len(host.comments) == before + 1 and len(host.node_calls) == calls


def test_only_supplier_words_reach_the_field_selected_for_an_sqe_return(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        host.definitions.append({"field_key": "feedback", "field_alias": "ppap_fix_field_files", "field_type_key": "multi_text", "field_name": "整改意见"})
        space.handed_round(unable=1)
        first = space.review().json()["items"][0]
        decision = space.confirm(
            items=[{"key": first["key"], "stance": "rejected", "words": "更正版本"}],
            added=[{"text": "内部原因", "stance": "rejected", "words": "补批次号", "field_key": "field_files"}],
        )
        assert decision.status_code == 200
        note = host.values["feedback"]
        assert "控制计划.xlsx" in note and "更正版本" in note and "补批次号" in note
        assert first["text"] not in note and "内部原因" not in note


def test_native_feedback_follows_the_original_upload_and_is_cleared_on_resubmission(auth_store_factory, monkeypatch):
    with HandoverSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        host.definitions.append({"field_key": "feedback", "field_alias": "ppap_fix_field_files", "field_type_key": "multi_text", "field_name": "整改意见"})
        space.handed_round(ng=1, unable=1)
        group = space.items()["groups"][0]
        note = host.values["feedback"]
        assert group["file"] in note
        for row in group["rows"]:
            for key in ("number", "location", "problem", "fix", "basis"):
                assert row[key] in note
        assert "需要核对签字是否齐全" not in note
        space.submit_round("node_handin")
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
        # Items come from what the files hold alone: a type nobody handed in adds none.
        [group] = listed["groups"]
        assert (group["kind"], group["document"], group["file"], group["count"]) == ("file", "控制计划", "控制计划.xlsx", 1)
        assert {key: group["rows"][0][key] for key in ("kind", "number", "problem")} == {"kind": "item", "number": "1-1", "problem": "没有写检验频次"}
        assert "1-1）" in host.values["field_opinion"] and "没有写检验频次 →" in host.values["field_opinion"]
        assert "本次没有提交" not in json.dumps(listed, ensure_ascii=False)
        counts = payload["opinion"]["counts"]
        shown = space.summary()
        assert (shown["items_round"], shown["round"]["check_items"]) == (round_id, counts["customer"] + counts["technical"])
        [comment] = host.comments
        assert comment.endswith(f" 第 1 轮：需修改 {counts['supplier']} 处，详见「PPAP 审核意见」")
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
        reads = (len(host.workflow_reads), len(host.scope_reads))
        assert space.items() == listed and (len(host.workflow_reads), len(host.scope_reads)) == (reads[0], reads[1] + 1)
        # Written again (a release later, or after a lost reply), the records come from the kept items too.
        written = dict(host.values)
        host.values["field_opinion"] = host.values["field_checks"] = None
        host.comments.clear()
        with space.seed._conn() as conn:
            conn.execute(
                "UPDATE engine.jobs SET status = 'queued', payload = payload - 'steps', lease_until = NULL WHERE id = %s",
                (meego_writebacks.job_id(round_id, meego_writebacks.RESULT),),
            )
        space.write_all()
        assert (host.values["field_opinion"], host.values["field_checks"]) == (written["field_opinion"], written["field_checks"]) and len(host.comments) == 1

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

        # A new submission waiting for approval: the control still lists this round's items.
        space.acting(space.admin_key)
        assert client.delete(APPROVALS + "/" + approved.json()["approval"]["id"], headers=space.admin).status_code == 204
        space.submit_round()
        assert space.summary()["submission"]["state"] == "waiting" and space.items() == listed


class FormSpace(HandoverSpace):
    """A hand-over space whose form has a field per kind of file: the control plan, sample photos, drawings only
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
        self.configure(rows, REVIEW_FIELDS)
        return self


def test_each_file_is_audited_as_the_type_of_the_field_it_sits_in_and_unbound_fields_are_not_read_or_charged(auth_store_factory, monkeypatch):
    """S1: the space said which field holds what. A file is audited as its field's type whatever it is called, a file
    only compared against joins the batch without a charge or items of its own, and fields nobody bound are left alone."""
    with FormSpace(auth_store_factory, monkeypatch) as space:
        host = space.host
        # PPAP's own fields may hold files too (an earlier version's sheet, a list it uploaded): never anyone's to audit.
        host.attachments["field_sheet"] = [{"uid": "sheet-0", "name": "PPAP意见表-第0轮.xlsx"}]
        host.attachments["field_list"] = [{"uid": "list-0", "name": "PPAP条件认可清单-第0轮.xlsx"}]
        shown = space.summary("node_handin")
        # Counted: what is audited, and what is only compared against. Nothing else on the work item.
        assert (shown["materials"], shown["block"]) == ({"count": 2, "references": 1, "changed": False, "submission_changed": False}, None)

        space.submit_round("node_handin")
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
        assert host.values["field_ppap"] == "703" and space.handed()["handin"] == "done"

        # The reviewer reads which file sits in which field, and which fields nobody audited: the unbound ones, with
        # the field an earlier version read from among them. PPAP's own are not listed.
        view = space.review().json()
        assert view["overview"] == {"audited": 2, "pending": 2}
        assert sorted(view["input_files"]["audited"]) == ["IMG_0001.png", "供应商资料-终版.xlsx"]
        assert view["input_files"]["references"] == ["A-100.xlsx"]
        assert [(item["document"], item["file"], item["field_name"]) for item in view["items"]] == [("控制计划", "供应商资料-终版.xlsx", "控制计划"), ("生产件样品照片", "IMG_0001.png", "样品照片")]
        assert view["unaudited_fields"] == [{"name": "PPAP 资料", "count": 1}, {"name": "会议纪要", "count": 2}]
        assert [field["field_key"] for field in view["form"]["fields"]] == ["field_files", "field_photo", "field_drawing"]
        assert "A-100.xlsx" not in json.dumps(view["items"], ensure_ascii=False) + host.values["field_opinion"] + host.values["field_checks"]
        # Nothing was fetched since, and never from a field nobody bound.
        assert sorted(space.downloaded) == sorted([FILE_UID, "photo-1", "drawing-1"])

        # The conclusion speaks for the audited files alone. A file put into an unbound field changes nothing, and
        # neither does one put where the drawings go, replaced there or taken out: told of or read, nothing is checked.
        from product.store import meego_writebacks

        host.attachments["field_other"].append({"uid": "other-3", "name": "补充纪要.xlsx", "size": "1KB", "type": "application/vnd.ms-excel"})
        original_drawing = host.attachments["field_drawing"]
        host.attachments["field_drawing"] = [{"uid": "drawing-2", "name": "A-101.xlsx", "size": "1KB", "type": "application/vnd.ms-excel"}]
        assert space.client.post(EVENTS, json=materials_event("drawing-changed", field="field_drawing")).status_code == 200
        shown = space.summary("node_handin")
        assert shown["evidence_limited"] and shown["materials"] == {"count": 2, "references": 1, "changed": None, "submission_changed": False}
        assert space.review().status_code == 403 and space.handed()["voided"] is None and space.job(round_id, meego_writebacks.MATERIALS) is None
        host.attachments["field_drawing"] = original_drawing
        assert space.review().json()["stale"] is False
        # A picture added where the sample photos go is a change: the server reads it so and voids the round.
        host.attachments["field_photo"].append({"uid": "photo-2", "name": "IMG_0002.png", "size": "1KB", "type": "image/png"})
        assert space.client.post(EVENTS, json=materials_event("photo-changed", field="field_photo")).status_code == 200
        space.write_all()
        shown = space.summary("node_handin")
        assert (shown["voided"], shown["materials"]) == ({"cause": "materials"}, {"count": 3, "references": 1, "changed": True, "submission_changed": False})


def test_a_file_to_audit_that_cannot_be_read_or_sits_in_two_fields_ends_the_submission_naming_it(auth_store_factory, monkeypatch):
    """The round's conclusion speaks for every file handed in to be audited. One of them nobody can read, or the same
    file in two fields: the submission ends before any round, uncharged, and the control is told which file."""
    with FormSpace(auth_store_factory, monkeypatch) as space:
        client, host = space.client, space.host

        def ended(code: str) -> str:
            request_id = str(uuid.uuid4())
            assert space.submit(space.supplier, request_id, node_id="node_handin").status_code == 202
            space.prepare()
            assert space.submission(request_id)[:2] == ("blocked", code) and space.charged() == (0, [])
            space.acting(space.supplier_key)
            shown = client.get(ITEM + f"/submissions/{request_id}", headers=space.supplier).json()["submission"]
            summary = space.summary("node_handin")
            # Nothing is under way, the files can be put right and submitted again, and the summary says the same.
            assert (shown["state"], summary["round"], summary["can_submit"], summary["submission"]["reason"]) == ("blocked", None, True, shown["reason"])
            assert shown["reason_code"] == code
            host.hidden[space.supplier_key] = {"field_files"}
            hidden = client.get(ITEM + f"/submissions/{request_id}", headers=space.supplier).json()["submission"]
            assert hidden["reason_code"] == "meego_evidence_unavailable" and shown["reason"] != hidden["reason"]
            assert space.summary("node_handin")["submission"] == hidden and "xlsx" not in hidden["reason"]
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
        # reviewer. The drawing nobody can open is left out and holds nothing up.
        host.files.append({"uid": "plan-copy", "name": "供应商资料-副本.xlsx", "size": "1KB", "type": "application/vnd.ms-excel"})
        space.contents["plan-copy"] = good
        space.submit_round("node_handin")
        rounds, usage = space.charged()
        assert rounds == 1 and [points for _, points, _, _ in usage] == [500, 500]
        space.write_all()
        round_id = space.finish_round(unable=1)
        space.write_all()
        inputs = {item["original_filename"]: item["role"] for item in space.api.get_round(round_id)["inputs"]}
        assert inputs == {"供应商资料-终版.xlsx": "target", "IMG_0001.png": "target"}
        assert space.review().json()["overview"] == {"audited": 2, "pending": 2}
