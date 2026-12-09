"""Meego plugin host: binding confirmation, Bearer host sessions, attachment import and writeback readback."""

from __future__ import annotations

import json
import re
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, Lock

import httpx
import pytest
from api import create_app
from fastapi.testclient import TestClient
from product.feishu import UserTokens
from product.identity import SESSION_COOKIE, Resource
from product.meego import MeegoClient
from product.settings import Settings

PLUGIN = "MII_TEST"
AI_APP = "MII_AI"
CUSTOMER_PLUGIN = "MII_CUSTOMER"


@pytest.fixture(autouse=True)
def _fresh_plugin_tokens():
    MeegoClient._tokens.clear()
    MeegoClient._enterprises.clear()
    yield
    MeegoClient._tokens.clear()
    MeegoClient._enterprises.clear()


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
        # The Feishu enterprise Feishu Project reports for this tenant; empty means the plugin may not read it.
        self.enterprise = enterprise
        self.user_key = str(uuid.uuid4().int)[:19]
        self.user_status = "activated"
        self.comments: list[str] = []
        self.downloads = 0
        self.fail_comment_unknown = False
        # The space's conclusion field: None means the space has not created one.
        self.conclusion_options: dict[str, str] | None = None
        self.conclusion: str | None = None
        self.field_updates = 0
        self.fail_field_unknown = False
        self.files = [{"uid": FILE_UID, "name": "PFMEA.xlsx", "size": "12KB", "type": "application/vnd.ms-excel"}]
        # The space's report attachment field: None means the space has not created one.
        self.reports: list[dict] | None = None
        self.uploads = 0
        self.fail_upload_unknown = False
        # The AI node of work item 42: flow state and AI status, changed only with the AI app's token.
        self.node_state, self.ai_status = "DOING", "running"
        self.node_calls: list[str] = []
        self.fail_confirm_unknown = False
        # Which app's token each auth-code exchange used.
        self.code_tokens: list[str | None] = []
        # The plugin whose token the work-item calls must carry: the copy the person connected through.
        self.browser_identities: dict[str, dict] = {}
        self.union_user_rows: list[dict] = []
        self.union_lookups: list[dict] = []
        self.deny_work_item = False
        self.plugin_token = "p-token"
        # People of the space other than the one acting now: PPAP may read a work item as them while they are away (#388).
        self.others: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content or b"{}") if request.method == "POST" and "json" in request.headers.get("content-type", "") else {}
        # Acting as a person always asks Feishu Project for strict per-person read checks (#388).
        assert not request.headers.get("X-User-Key") or request.headers.get("x-auth-mode") == "1"
        if path == "/open-apis/authen/v1/user_info":
            data = self.browser_identities.get(request.headers.get("Authorization", ""), {"tenant_key": self.enterprise, "open_id": "unverified"})
            return httpx.Response(200, json={"code": 0, "data": data})
        if path == "/open_api/authen/plugin_token":
            if body.get("plugin_id") == CUSTOMER_PLUGIN and body.get("plugin_secret") != "customer-secret":
                return httpx.Response(200, json={"data": {}, "error": {"code": 10002, "msg": "bad secret"}})
            token = {AI_APP: "ai-token", CUSTOMER_PLUGIN: "c-token"}.get(body.get("plugin_id"), "p-token")
            return httpx.Response(200, json={"data": {"token": token, "expire_time": 7200}, "error": {"code": 0}})
        if path.startswith("/open_api/ai_node/"):
            assert request.headers.get("X-Plugin-Token") == "ai-token" and request.headers.get("X-User-Key") == self.user_key
            assert (body["project_key"], body["work_item_id"], body["state_key"]) == ("proj_1", 42, "node_ppap")
            self.node_calls.append(path.rsplit("/", 1)[1])
            if path.endswith("/query"):
                return httpx.Response(200, json={"err_code": 0, "data": {"node_state": self.node_state, "ai_info": {"status": self.ai_status}}})
            if path.endswith("/edit"):
                if self.ai_status != "running":
                    return httpx.Response(500, json={"err_code": 50006, "err_msg": "AI node status error"})
                self.ai_status = body["status"]
                return httpx.Response(200, json={"err_code": 0, "data": {}})
            if self.ai_status != "done":
                return httpx.Response(500, json={"err_code": 50006, "err_msg": "AI node status error, need done"})
            self.node_state = "PASSED"
            if self.fail_confirm_unknown:
                raise httpx.ReadTimeout("lost reply", request=request)
            return httpx.Response(200, json={"err_code": 0, "data": {}})
        if path == "/open_api/authen/user_plugin_token":
            self.code_tokens.append(request.headers.get("X-Plugin-Token"))
            if body.get("code") != "good-code":
                return httpx.Response(200, json={"data": {}, "error": {"code": 20006, "msg": "bad code"}})
            return httpx.Response(200, json={"data": {"token": "u-token", "user_key": self.user_key, "saas_tenant_key": self.tenant}, "error": {"code": 0}})
        assert request.headers.get("X-Plugin-Token") == self.plugin_token
        if path == "/open_api/commercial/tenant":
            if not self.enterprise:
                return httpx.Response(401, json={"err_code": 10301, "err_msg": "Check Token Perm Failed"})
            assert request.url.params["tenant_key"] == self.tenant
            return httpx.Response(200, json={"err_code": 0, "data": {"tenant": {"tenant_key": self.tenant, "tenant_key_lark": self.enterprise}}})
        if path == "/open_api/user/query" and "out_ids" in body:
            assert not request.headers.get("X-User-Key")
            self.union_lookups.append(body)
            return httpx.Response(200, json={"err_code": 0, "data": self.union_user_rows})
        if path == "/open_api/user/query":
            return httpx.Response(200, json={"err_code": 0, "data": [{"user_key": self.user_key, "name_cn": "飞书项目用户", "status": self.user_status, "out_id": "on_x"}]})
        if path.endswith("/work_item/story/query"):
            assert request.headers.get("X-User-Key") in {self.user_key, *self.others}
            if self.deny_work_item:
                return httpx.Response(403, json={"err_code": 30005})
            fields = [{"field_key": "field_files", "field_type_key": "multi_file", "field_alias": "", "field_name": "附件", "field_value": self.files}]
            if self.reports is not None:
                fields.append({"field_key": "field_reports", "field_type_key": "multi_file", "field_alias": "", "field_name": "PPAP 审核报告", "field_value": self.reports})
            if self.conclusion is not None:
                fields.append({"field_key": "field_ppap", "field_type_key": "select", "field_value": {"label": "?", "value": self.conclusion}})
            return httpx.Response(200, json={"err_code": 0, "data": [{"id": 42, "name": "PPAP 交付", "fields": fields}]})
        if path.endswith("/field/all"):
            fields = [
                {"field_key": "priority", "field_type_key": "select", "field_name": "优先级", "options": [{"label": "P0", "value": "0"}]},
                {"field_key": "field_files", "field_alias": "", "field_type_key": "multi_file", "field_name": "附件"},
            ]
            if self.conclusion_options is not None:
                options = [{"label": label, "value": value, "is_disabled": 2} for label, value in self.conclusion_options.items()]
                fields.append({"field_key": "field_ppap", "field_alias": "ppap_conclusion", "field_type_key": "select", "field_name": "PPAP 审核结论", "options": options})
            if self.reports is not None:
                fields.append({"field_key": "field_reports", "field_alias": "", "field_type_key": "multi_file", "field_name": "PPAP 审核报告"})
            return httpx.Response(200, json={"err_code": 0, "data": fields})
        if request.method == "PUT" and path.endswith("/work_item/story/42"):
            update = json.loads(request.content)["update_fields"][0]
            assert update["field_key"] == "field_ppap"
            self.field_updates += 1
            assert set(update["field_value"]) == {"label", "value"}
            self.conclusion = update["field_value"]["value"]
            if self.fail_field_unknown:
                raise httpx.ReadTimeout("lost reply", request=request)
            return httpx.Response(200, json={"err_code": 0, "err": {}})
        if path.endswith("/work_item/story/42/file/upload"):
            assert b'name="field_key"' in request.content
            name = re.search(rb'filename\*?=(?:utf-8\'\')?"?([^"\r\n]+)', request.content).group(1)
            self.uploads += 1
            target = self.reports if b"field_reports" in request.content else self.files
            target.append({"uid": "r" + str(self.uploads), "name": urllib.parse.unquote(name.decode())})
            if self.fail_upload_unknown:
                raise httpx.ReadTimeout("lost reply", request=request)
            return httpx.Response(200, json={"err_code": 0, "data": ["https://file/r"]})
        if path.endswith("/file/download"):
            self.downloads += 1
            return httpx.Response(200, content=b"workbook bytes", headers={"Content-Type": "application/octet-stream"})
        if path == "/open_api/comment/query":
            rich = [{"status": "NORMAL", "content": {"rich_text": {"doc_text": text}}} for text in self.comments]
            return httpx.Response(200, json={"err_code": 0, "data": {"comments": rich, "next_cursor": ""}})
        if path == "/open_api/comment/create":
            assert body["object"] == {"type": "WORKITEM", "work_item_type_key": "story", "work_item_id": "42"}
            text = "".join(run["text"] for paragraph in body["content"]["rich_text"] for run in paragraph["content"])
            self.comments.append(text)
            if self.fail_comment_unknown:
                raise httpx.ReadTimeout("lost reply", request=request)
            return httpx.Response(200, json={"err_code": 0, "data": {"comment_id": "c1"}})
        return httpx.Response(404, json={"err_code": 404})


def feishu_login(store, tenant_key: str, name: str = "owner"):
    principal = store.upsert_feishu_identity(tenant_key, name + "-" + uuid.uuid4().hex[:6], name)
    now = datetime.now(timezone.utc)
    tokens = UserTokens("user-access-" + name, "user-refresh-" + name, now + timedelta(hours=1), now + timedelta(days=1))
    return principal, store.create_session(principal, tokens)


def connect(client: TestClient, browser: str, plugin_id: str | None = None) -> str:
    plugin = {"plugin_id": plugin_id} if plugin_id else {}
    started = client.post("/integrations/meego/session", json={"code": "good-code", **plugin})
    assert started.status_code == 200
    if started.json()["state"] == "connected":
        # A registered installation admits the member at once; connecting a PPAP account is their own later step.
        assert started.json()["identity"] == "meego"
        started = client.post("/integrations/meego/connect-link", headers={"Authorization": "Bearer " + started.json()["token"]})
        assert started.status_code == 200, started.text
    else:
        assert started.json()["state"] == "connect_required"
    path = started.json()["connect_url"].split("://", 1)[1].split("/", 1)[1]
    client.cookies.set(SESSION_COOKIE, browser)
    page = client.get("/" + path)
    assert page.status_code == 200, page.text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    ticket = re.search(r'name="ticket" value="([^"]+)"', page.text).group(1)
    done = client.post("/integrations/meego/connect", data={"ticket": ticket, "csrf": csrf, "decision": "approve"})
    assert done.status_code == 200 and "连接成功" in done.text
    client.cookies.clear()
    session = client.post("/integrations/meego/session", json={"code": "good-code", **plugin})
    assert session.json()["state"] == "connected" and session.json().get("identity") == "ppap"
    return session.json()["token"]


def test_binding_requires_browser_confirmation_and_issues_bearer_only_sessions(auth_store_factory):
    tenant = "meego-feishu-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    store = auth_store_factory(settings_for(), reset=False, role="api")
    principal, browser = feishu_login(store, tenant)
    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        assert client.post("/integrations/meego/session", json={"code": "bad-code"}).status_code == 401
        token = connect(client, browser)
        bearer = {"Authorization": "Bearer " + token}
        me = client.get("/integrations/meego/me", headers=bearer)
        assert me.status_code == 200
        assert me.json()["display_name"] == principal.display_name
        # The ordinary Product API accepts the host session as the same person.
        assert client.get("/audit-tasks", headers=bearer).status_code == 200
        # A host token is never a browser cookie.
        client.cookies.set(SESSION_COOKIE, token)
        assert client.get("/audit-tasks").status_code == 401
        client.cookies.clear()
        # Disconnecting revokes every host session of that binding.
        assert client.delete("/integrations/meego/connection", headers=bearer).status_code == 200
        assert client.get("/integrations/meego/me", headers=bearer).status_code == 401
        assert client.post("/integrations/meego/session", json={"code": "good-code"}).json()["state"] == "connect_required"


def test_the_enterprise_comes_from_feishu_project_and_decides_who_may_connect(auth_store_factory):
    tenant = "meego-feishu-" + uuid.uuid4().hex
    other = "meego-feishu-" + uuid.uuid4().hex
    fake = FakeMeego()
    store = auth_store_factory(settings_for(current_tenant_allowlist=f"{tenant},{other}"), reset=False, role="api")
    _, browser = feishu_login(store, tenant)
    _, other_browser = feishu_login(store, other, "other")
    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        # Without Feishu Project naming the enterprise nobody connects.
        unknown = client.post("/integrations/meego/session", json={"code": "good-code"})
        assert unknown.status_code == 502 and unknown.json()["error"] == "meego_tenant_unknown"
        fake.enterprise = tenant
        connect(client, browser)
        # A connection made into another enterprise's PPAP is never reused; the person connects in the named one.
        MeegoClient._enterprises.clear()
        fake.enterprise = other
        connect(client, other_browser)
        # The allowlist still decides which enterprises are served.
        store.settings.current_tenant_allowlist = tenant
        refused = client.post("/integrations/meego/session", json={"code": "good-code"})
        assert refused.status_code == 403 and refused.json()["error"] == "tenant_not_allowed"
        # A configured exception puts the tenant in the named enterprise without asking Feishu Project.
        store.settings.meego_tenant_overrides = {fake.tenant: tenant}
        fake.enterprise = ""
        connect(client, browser)


def test_connect_page_rejects_other_tenant_reused_ticket_and_forged_confirmation(auth_store_factory):
    tenant = "meego-feishu-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    store = auth_store_factory(settings_for(), reset=False, role="api")
    _, outsider = feishu_login(store, "other-tenant-" + uuid.uuid4().hex, "outsider")
    _, owner = feishu_login(store, tenant)
    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        started = client.post("/integrations/meego/session", json={"code": "good-code"}).json()
        path = "/" + started["connect_url"].split("://", 1)[1].split("/", 1)[1]
        unsigned = client.get(path, follow_redirects=False)
        assert unsigned.status_code == 302 and "/authen/v1/authorize" in unsigned.headers["location"]
        client.cookies.set(SESSION_COOKIE, outsider)
        assert "不属于" in client.get(path).text
        client.cookies.set(SESSION_COOKIE, owner)
        page = client.get(path)
        ticket = re.search(r'name="ticket" value="([^"]+)"', page.text).group(1)
        forged = client.post("/integrations/meego/connect", data={"ticket": ticket, "csrf": "forged", "decision": "approve"})
        assert forged.status_code == 400
        csrf = re.search(r'name="csrf" value="([^"]+)"', client.get(path).text).group(1)
        assert client.post("/integrations/meego/connect", data={"ticket": ticket, "csrf": csrf, "decision": "approve"}).status_code == 200
        assert "用过" in client.get(path).text


def test_meego_routes_are_off_without_configuration(auth_store_factory):
    store = auth_store_factory(Settings(feishu_app_id="meego-off"), reset=False, role="api")
    principal, browser = feishu_login(store, "meego-off-" + uuid.uuid4().hex)
    with httpx.Client(transport=httpx.MockTransport(FakeMeego())) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        assert client.post("/integrations/meego/session", json={"code": "good-code"}).json()["error"] == "meego_disabled"
        assert client.get("/audit-tasks", headers={"Authorization": "Bearer anything"}).status_code == 401
        client.cookies.set(SESSION_COOKIE, browser)
        assert client.get("/audit-tasks", headers={"Authorization": "Bearer ignored"}).status_code == 200


def test_attachment_import_binds_source_before_download_and_replays_one_version(auth_store_factory):
    tenant = "meego-feishu-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    store = auth_store_factory(settings_for(), reset=False, role="api")
    _, browser = feishu_login(store, tenant)
    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        bearer = {"Authorization": "Bearer " + connect(client, browser)}
        listed = client.get("/integrations/meego/work-items/proj_1/story/42/files", headers=bearer)
        assert listed.status_code == 200
        assert listed.json()["files"][0]["name"] == "PFMEA.xlsx"
        request_id = str(uuid.uuid4())
        command = {"request_id": request_id, "project_key": "proj_1", "work_item_type_key": "story", "work_item_id": "42", "uid": FILE_UID}
        first = client.post("/integrations/meego/files/import", json=command, headers=bearer)
        assert first.status_code == 201, first.text
        assert first.json()["id"] == request_id
        again = client.post("/integrations/meego/files/import", json=command, headers=bearer)
        assert again.status_code == 201 and again.json()["id"] == request_id
        assert fake.downloads == 1
        other = client.post("/integrations/meego/files/import", json={**command, "uid": "file-uid-2"}, headers=bearer)
        assert other.status_code == 404
        fake.files.append({"uid": "file-uid-2", "name": "CP.xlsx", "size": "1KB", "type": ""})
        conflict = client.post("/integrations/meego/files/import", json={**command, "uid": "file-uid-2"}, headers=bearer)
        assert conflict.status_code == 409
        assert client.post("/integrations/meego/files/import", json={**command, "work_item_id": "../x"}, headers=bearer).status_code == 400
        assert client.put(f"/integrations/meego/tasks/{uuid.uuid4()}/work-item", json=command, headers=bearer).status_code == 403


def finished_task(task_id: str, conclusion: str = "NG", *, objection: bool = False) -> dict:
    """The web Task view of a finished round (shape of store.get_audit_task), its standing included."""
    outcomes = {"NG": ["PASS", "NG", "NG"], "PASS": ["PASS"], "UNKNOWN": ["PASS", "UNABLE"]}[conclusion]
    checks = [{"finding": {"status": outcome}, "outcome": outcome, "objected": False, "attention": outcome != "PASS"} for outcome in outcomes]
    if objection:
        checks[0].update(review={"judgment": "disagree"}, objected=True, attention=True)
    counts = {"pass_count": outcomes.count("PASS"), "ng_count": outcomes.count("NG"), "unknown_count": outcomes.count("UNABLE"), "not_covered_count": 0, "error_count": 0}
    audit = {"execution": "completed", "conclusion": conclusion, "confirmed_conclusion": conclusion, "counts": counts, "checks": checks}
    return {
        "id": task_id,
        "round_id": task_id[2:],
        "state": "completed",
        "execution": "completed",
        "has_execution_error": False,
        "created_at": "2026-11-16T07:00:00Z",
        "round_started_at": "2026-11-16T07:30:00Z",
        "conclusion": conclusion,
        "machine_conclusion": conclusion,
        "objection": objection,
        "files": [{"file": {"original_filename": "PFMEA.xlsx"}, "selection": "selected", "match": {"state": "matched"}, "audit": audit}],
    }


def test_writeback_reads_back_before_writing_and_never_rewrites_after_unknown(auth_store_factory, monkeypatch):
    tenant = "meego-feishu-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    store = auth_store_factory(settings_for(), reset=False, role="api")
    principal, browser = feishu_login(store, tenant)
    round_id = str(uuid.uuid4())
    monkeypatch.setattr(store, "resource", lambda rid: Resource(rid, principal.tenant_id, "audit_round", created_by=principal.user_id))
    monkeypatch.setattr(store, "get_round", lambda rid: {"id": rid, "source_draft_id": "t-" + rid})
    monkeypatch.setattr(store, "round_writeback", lambda rid: {"provider": "meego", "object_kind": "work_item", "object_ref": "proj_1/story/42"})
    monkeypatch.setattr(store, "get_audit_task", lambda who, task_id: finished_task(task_id))
    # Each round written back is the work item's latest one when it is written.
    newest = [round_id]
    monkeypatch.setattr(store, "list_audit_tasks", lambda who, limit, offset, target=None, **_: [finished_task("t-" + newest[0])])
    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        bearer = {"Authorization": "Bearer " + connect(client, browser)}
        written = client.post(f"/integrations/meego/rounds/{round_id}/writeback", headers=bearer)
        assert written.status_code == 200 and written.json()["state"] == "written"
        assert "enter-current" in written.json()["link"]
        assert "PFMEA.xlsx：不符合" in fake.comments[0] and f"PPAP 审核轮次 {round_id}" in fake.comments[0]
        repeat = client.post(f"/integrations/meego/rounds/{round_id}/writeback", headers=bearer)
        assert repeat.json()["state"] == "already_written"
        assert len(fake.comments) == 1
        # A lost reply after the comment landed is resolved by reading back once.
        fake.fail_comment_unknown = True
        other_round = newest[0] = str(uuid.uuid4())
        landed = client.post(f"/integrations/meego/rounds/{other_round}/writeback", headers=bearer)
        assert landed.json()["state"] == "written"
        assert len(fake.comments) == 2
        # Unknown with nothing to read back stays unknown; it is not retried.

        def lost(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/open_api/comment/create":
                raise httpx.ReadTimeout("lost before landing", request=request)
            return fake(request)

        with httpx.Client(transport=httpx.MockTransport(lost)) as lost_http, TestClient(create_app(store.settings, auth_store=store, http=lost_http)) as lost_client:
            newest[0] = str(uuid.uuid4())
            unknown = lost_client.post(f"/integrations/meego/rounds/{newest[0]}/writeback", headers=bearer)
            assert unknown.status_code == 502 and unknown.json()["error"] == "meego_writeback_unknown"
        assert len(fake.comments) == 2


def test_files_added_from_the_tab_join_the_package_once(auth_store_factory):
    tenant = "meego-feishu-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    store = auth_store_factory(settings_for(), reset=False, role="api")
    _, browser = feishu_login(store, tenant)
    path = "/integrations/meego/work-items/proj_1/story/42/files"
    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        bearer = {"Authorization": "Bearer " + connect(client, browser)}
        # The space's only material attachment field takes the file; it then is part of the package.
        added = client.post(path, params={"name": "控制计划.xlsx"}, content=b"workbook", headers={**bearer, "Content-Type": "application/vnd.ms-excel"})
        assert (added.status_code, added.json()) == (201, {"state": "uploaded"})
        assert "控制计划.xlsx" in [row["name"] for row in client.get(path, headers=bearer).json()["files"]]
        # A name the package already holds is not sent again.
        assert client.post(path, params={"name": "控制计划.xlsx"}, content=b"workbook", headers=bearer).json() == {"state": "exists"}
        assert fake.uploads == 1
        # A lost reply is settled by reading the field back.
        fake.fail_upload_unknown = True
        assert client.post(path, params={"name": "PSW.pdf"}, content=b"%PDF", headers=bearer).json() == {"state": "uploaded"}
        assert fake.uploads == 2
        # Paths and empty files are refused.
        assert client.post(path, params={"name": "a/b.pdf"}, content=b"x", headers=bearer).status_code == 400
        assert client.post(path, params={"name": "empty.pdf"}, content=b"", headers=bearer).status_code == 400
        # The report field never takes material: with it present, the material field is still the one chosen.
        fake.reports = []
        assert client.post(path, params={"name": "x.pdf"}, content=b"x", headers=bearer).status_code == 201
        assert fake.reports == [] and "x.pdf" in [row["name"] for row in fake.files]
        assert client.post(path, params={"name": "x.pdf"}, content=b"x").status_code == 401


def test_writeback_refuses_feishu_or_missing_targets(auth_store_factory, monkeypatch):
    tenant = "meego-feishu-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    store = auth_store_factory(settings_for(), reset=False, role="api")
    principal, browser = feishu_login(store, tenant)
    monkeypatch.setattr(store, "resource", lambda rid: Resource(rid, principal.tenant_id, "audit_round", created_by=principal.user_id))
    monkeypatch.setattr(store, "get_round", lambda rid: {"id": rid, "source_draft_id": "t-" + rid})
    monkeypatch.setattr(store, "get_audit_task", lambda who, task_id: {**finished_task(task_id), "state": "reviewing", "execution": "running"})
    monkeypatch.setattr(store, "round_writeback", lambda rid: {"provider": "feishu", "object_kind": "docx", "object_ref": "doc-token"})
    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        bearer = {"Authorization": "Bearer " + connect(client, browser)}
        assert client.post(f"/integrations/meego/rounds/{uuid.uuid4()}/writeback", headers=bearer).json()["error"] == "writeback_target_missing"
        monkeypatch.setattr(store, "round_writeback", lambda rid: {"provider": "meego", "object_kind": "work_item", "object_ref": "proj_1/story/42"})
        assert client.post(f"/integrations/meego/rounds/{uuid.uuid4()}/writeback", headers=bearer).json()["error"] == "round_incomplete"


def test_work_item_audits_are_this_persons_tasks_for_that_item_with_readback_state(auth_store_factory, monkeypatch):
    tenant = "meego-feishu-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    store = auth_store_factory(settings_for(), reset=False, role="api")
    principal, browser = feishu_login(store, tenant)
    written_round, open_round = str(uuid.uuid4()), str(uuid.uuid4())
    seen: list[dict] = []

    def listed(who, limit, offset, target=None):
        seen.append({"user": who.user_id, "target": target})
        return [
            {"id": "older", "round_id": written_round, "created_at": "2026-11-15T01:00:00+00:00", "files": [{"file": {"id": "v-mine"}}, {"file": {"id": "v-other"}}]},
            {"id": "draft", "round_id": None, "created_at": "2026-11-16T03:00:00+00:00"},
            {"id": "newer", "round_id": open_round, "created_at": "2026-11-16T02:00:00+00:00"},
        ]

    # The real query accepts the target filter; a person with no tasks for the item gets none.
    assert store.list_audit_tasks(principal, target={"provider": "meego", "object_kind": "work_item", "object_ref": "proj_1/story/42"}) == []
    monkeypatch.setattr(store, "list_audit_tasks", listed)
    monkeypatch.setattr(store, "file_sources", lambda ids, provider: {"v-mine": "proj_1/story/42/" + FILE_UID, "v-other": "proj_1/story/43/x"} if provider == "meego" else {})
    fake.comments.append(f"PPAP 审核结果（PPAP 审核轮次 {written_round}）")
    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        bearer = {"Authorization": "Bearer " + connect(client, browser)}
        reply = client.get("/integrations/meego/work-items/proj_1/story/42/audits", headers=bearer)
        assert reply.status_code == 200, reply.text
        assert [row["id"] for row in reply.json()["audits"]] == ["draft", "newer", "older"]
        assert reply.json()["written_round_ids"] == [written_round]
        # Each audited file is tied to the attachment of this work item it came from; other items' files are not.
        assert reply.json()["sources"] == {"v-mine": FILE_UID}
        assert seen == [{"user": principal.user_id, "target": {"provider": "meego", "object_kind": "work_item", "object_ref": "proj_1/story/42"}}]
        assert client.get("/integrations/meego/work-items/proj_1/story/..%2Fx/audits", headers=bearer).status_code in {400, 404}
        assert client.get("/integrations/meego/work-items/proj_1/story/42/audits").status_code == 401

        # Comments that cannot be read leave the written state unknown, never "not written".
        def no_comments(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/open_api/comment/query":
                return httpx.Response(503, json={"err_code": 503})
            return fake(request)

        def denied(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/open_api/comment/query":
                return httpx.Response(200, json={"err_code": 30005})
            return fake(request)

        with httpx.Client(transport=httpx.MockTransport(no_comments)) as down, TestClient(create_app(store.settings, auth_store=store, http=down)) as down_client:
            unknown = down_client.get("/integrations/meego/work-items/proj_1/story/42/audits", headers=bearer)
            assert unknown.status_code == 200 and unknown.json()["written_round_ids"] is None
        with httpx.Client(transport=httpx.MockTransport(denied)) as shut, TestClient(create_app(store.settings, auth_store=store, http=shut)) as shut_client:
            assert shut_client.get("/integrations/meego/work-items/proj_1/story/42/audits", headers=bearer).status_code == 403


def test_writeback_sets_the_conclusion_field_only_for_the_latest_round_and_reads_back_first(auth_store_factory, monkeypatch):
    tenant = "meego-feishu-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    store = auth_store_factory(settings_for(), reset=False, role="api")
    principal, browser = feishu_login(store, tenant)
    latest, older = str(uuid.uuid4()), str(uuid.uuid4())
    monkeypatch.setattr(store, "resource", lambda rid: Resource(rid, principal.tenant_id, "audit_round", created_by=principal.user_id))
    monkeypatch.setattr(store, "get_round", lambda rid: {"id": rid, "source_draft_id": "t-" + rid})
    monkeypatch.setattr(store, "round_writeback", lambda rid: {"provider": "meego", "object_kind": "work_item", "object_ref": "proj_1/story/42"})
    monkeypatch.setattr(store, "get_audit_task", lambda who, task_id: finished_task(task_id))
    rounds = [
        {"id": "t-" + latest, "round_id": latest, "state": "completed", "created_at": "2026-11-16T02:00:00+00:00"},
        {"id": "t-" + older, "round_id": older, "state": "completed", "created_at": "2026-11-15T02:00:00+00:00"},
        {"id": "draft", "round_id": None, "state": "pending_confirm", "created_at": "2026-11-16T03:00:00+00:00"},
    ]
    monkeypatch.setattr(store, "list_audit_tasks", lambda who, limit, offset, target=None, **_: rounds)
    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        bearer = {"Authorization": "Bearer " + connect(client, browser)}
        # A space without the field still gets the comment.
        first = client.post(f"/integrations/meego/rounds/{latest}/writeback", headers=bearer).json()
        assert (first["state"], first["field"]) == ("written", "not_configured")
        assert "北京时间" in fake.comments[0]
        fake.conclusion_options = {"符合": "opt_pass", "不符合": "opt_ng", "待审核": "opt_unknown"}
        # The round's overall conclusion (NG) goes into the field; the comment is not repeated.
        again = client.post(f"/integrations/meego/rounds/{latest}/writeback", headers=bearer).json()
        assert (again["state"], again["field"]) == ("already_written", "written")
        assert fake.conclusion == "opt_ng" and len(fake.comments) == 1
        # Reading first: an equal value is not written again.
        assert client.post(f"/integrations/meego/rounds/{latest}/writeback", headers=bearer).json()["field"] == "unchanged"
        assert fake.field_updates == 1
        # An older round is never written back: no comment, no field, the newer conclusion stays.
        fake.conclusion = "opt_pass"
        older_reply = client.post(f"/integrations/meego/rounds/{older}/writeback", headers=bearer)
        assert (older_reply.status_code, older_reply.json()["error"]) == (409, "writeback_older_round")
        assert fake.conclusion == "opt_pass" and fake.field_updates == 1 and len(fake.comments) == 1
        # A lost reply is settled by reading the field back.
        fake.fail_field_unknown = True
        assert client.post(f"/integrations/meego/rounds/{latest}/writeback", headers=bearer).json()["field"] == "written"
        assert fake.conclusion == "opt_ng"


def test_writeback_attaches_each_report_once_per_round_outside_the_audited_attachments(auth_store_factory, monkeypatch):
    tenant = "meego-feishu-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    store = auth_store_factory(settings_for(), reset=False, role="api")
    principal, browser = feishu_login(store, tenant)
    round_id = str(uuid.uuid4())
    latest = [round_id]
    monkeypatch.setattr(store, "resource", lambda rid: Resource(rid, principal.tenant_id, "audit_round", created_by=principal.user_id))
    monkeypatch.setattr(store, "get_round", lambda rid: {"id": rid, "source_draft_id": "t-" + rid})
    monkeypatch.setattr(store, "round_writeback", lambda rid: {"provider": "meego", "object_kind": "work_item", "object_ref": "proj_1/story/42"})
    monkeypatch.setattr(store, "list_audit_tasks", lambda who, limit, offset, target=None, **_: [finished_task("t-" + latest[0])])

    def with_report(task_id):
        task = finished_task(task_id)
        row = task["files"][0]
        row["file"]["id"] = "v-1"
        row["audit"].update(round_id=task["round_id"], result_attempt=1, report={"state": "ready", "report_id": "rep-1", "artifact": {"artifact_id": "a-1", "filename": "x.pdf"}})
        return task

    monkeypatch.setattr(store, "get_audit_task", lambda who, task_id: with_report(task_id))
    asked: list[dict] = []
    monkeypatch.setattr(store, "audit_report_pdf", lambda who, reference, artifact_id: (asked.append(reference) or {"filename": "x.pdf"}, b"%PDF-1.7 report"))
    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        bearer = {"Authorization": "Bearer " + connect(client, browser)}
        # A space without the report field still gets the comment.
        assert client.post(f"/integrations/meego/rounds/{round_id}/writeback", headers=bearer).json()["reports"]["state"] == "not_configured"
        old_name = "PPAP 审核报告 · PFMEA · 2026-11-16 1530.pdf"
        fake.reports = [{"name": old_name, "uid": "legacy"}]
        old_receipt = client.get(f"/integrations/meego/rounds/{round_id}/writeback", headers=bearer)
        assert old_receipt.json()["reports"] == {"state": "legacy_unattributed", "found": 0, "total": 1}
        first = client.post(f"/integrations/meego/rounds/{round_id}/writeback", headers=bearer).json()
        assert first["reports"] == {"state": "written", "written": 1, "total": 1}
        assert fake.reports[0]["name"] == old_name
        assert round_id in fake.reports[1]["name"]
        assert asked[0]["round_id"] == round_id and asked[0]["file_version_id"] == "v-1"
        fake.conclusion_options = {"不符合": "opt_ng"}
        fake.conclusion = "opt_ng"
        receipt = client.get(f"/integrations/meego/rounds/{round_id}/writeback", headers=bearer)
        assert receipt.status_code == 200
        assert receipt.json() == {"round_id": round_id, "comment": "present", "field": "matches", "reports": {"state": "observed", "found": 1, "total": 1}}
        assert len(fake.comments) == 1 and fake.field_updates == 0 and fake.uploads == 1 and fake.node_calls == []
        assert client.get(f"/integrations/meego/rounds/{round_id}/writeback").status_code == 401
        # Written back again: the name is already there, nothing is sent twice.
        assert client.post(f"/integrations/meego/rounds/{round_id}/writeback", headers=bearer).json()["reports"]["written"] == 1
        assert fake.uploads == 1
        # Reports are results; the package read from the work item does not include them.
        files = client.get("/integrations/meego/work-items/proj_1/story/42/files", headers=bearer).json()
        assert [row["name"] for row in files["files"]] == ["PFMEA.xlsx"]
        # A second round in the same minute cannot claim the first round's PDF, even with the same filename.
        next_round = latest[0] = str(uuid.uuid4())
        before = client.get(f"/integrations/meego/rounds/{next_round}/writeback", headers=bearer).json()
        assert before["reports"] == {"state": "legacy_unattributed", "found": 0, "total": 1}
        # A lost upload reply is settled by reading back the new round-specific name.
        fake.fail_upload_unknown = True
        landed = client.post(f"/integrations/meego/rounds/{next_round}/writeback", headers=bearer).json()["reports"]
        assert landed["state"] == "written" and fake.uploads == 2
        assert next_round in fake.reports[-1]["name"]
        assert client.get(f"/integrations/meego/rounds/{next_round}/writeback", headers=bearer).json()["reports"]["found"] == 1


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
            client.work_item_files("u1", work_item("other_space", "story", "42"))
    assert caught.value.code == "meego_access_denied"


AI_NODE = {"meego_ai_node_plugin_id": AI_APP, "meego_ai_node_token": "node-token", "meego_ai_node_plugin_secret": "ai-secret"}


def node_event(event_type: int, after: str = "", *, source: str = "normal", work_item_id: int = 42, state_key: str = "node_ppap", app: str = AI_APP) -> dict:
    """A signed AI node lifecycle event in Meego's shape."""
    import hashlib

    request_time = 1767872405616 + event_type
    data = {
        "event_type": event_type,
        "project_key": "proj_1",
        "work_item_type_key": "story",
        "work_item_info": [{"work_item_id": work_item_id, "work_item_type_key": "story"}],
        "user_info": {"user_key": "someone"},
        "ai_node_info": {"state_key": state_key, "node_state": "REACHED"} if state_key else {},
        "change_ai_node_info": {"before": {"status": "idle"}, "after": {"status": after}} if after else {},
    }
    signature = hashlib.sha256(f"{AI_APP}{request_time}node-token".encode()).hexdigest()
    return {"request_time": request_time, "signature": signature, "source": source, "source_plugin_id": app, "data": data}


def test_ai_node_events_only_keep_the_signed_nodes_status(auth_store_factory):
    tenant = "meego-feishu-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    store = auth_store_factory(settings_for(), reset=False, role="api")
    principal, browser = feishu_login(store, tenant)
    work_item_id = int(str(uuid.uuid4().int)[:12])
    path = f"/integrations/meego/work-items/proj_1/story/{work_item_id}/audits"

    def post(client, event_type, after="", **extra):
        return client.post("/integrations/meego/ai-node/events", json=node_event(event_type, after, work_item_id=work_item_id, **extra))

    with httpx.Client(transport=httpx.MockTransport(fake)) as http:
        with TestClient(create_app(store.settings, auth_store=store, http=http)) as off:
            assert post(off, 8001, "running").status_code == 409
        store.settings.meego_ai_node_plugin_id, store.settings.meego_ai_node_token = AI_APP, "node-token"
        try:
            with TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
                bearer = {"Authorization": "Bearer " + connect(client, browser)}
                assert client.get(path, headers=bearer).json()["ai_node"] is None
                forged = {**node_event(8001, "running", work_item_id=work_item_id), "signature": "0" * 64}
                assert client.post("/integrations/meego/ai-node/events", json=forged).status_code == 401
                assert post(client, 8001, "running", app="MII_OTHER").status_code == 400
                assert client.get(path, headers=bearer).json()["ai_node"] is None
                # Reaching the node only records it; Meego's retries write the same row again.
                assert post(client, 8001, "running").status_code == 200
                assert post(client, 8001, "running").status_code == 200
                assert client.get(path, headers=bearer).json()["ai_node"]["status"] == "running"
                assert fake.downloads == 0 and fake.node_calls == []
                # PPAP's own completion reports back as openapi events; a late "done" never reopens a completed node.
                assert post(client, 8003, source="openapi").status_code == 200
                assert post(client, 8001, "done", source="openapi").status_code == 200
                node = client.get(path, headers=bearer).json()["ai_node"]
                assert node["status"] == "completed" and node["outside"] is False
                # A rollback (8004, no status change in Meego) reaching the node again waits again;
                # a removal without a node key changes nothing.
                assert post(client, 8004).status_code == 200
                assert post(client, 8005, state_key="").status_code == 200
                assert client.get(path, headers=bearer).json()["ai_node"]["status"] == "running"
                # A person completing the node in Feishu Project, past PPAP, is recorded as such; a late
                # "done" keeps that record, and the flow coming back to the node clears it.
                assert post(client, 8003).status_code == 200
                assert post(client, 8001, "done").status_code == 200
                node = client.get(path, headers=bearer).json()["ai_node"]
                assert node["status"] == "completed" and node["outside"] is True
                assert post(client, 8004).status_code == 200
                node = client.get(path, headers=bearer).json()["ai_node"]
                assert node["status"] == "running" and node["outside"] is False
                assert post(client, 8001, "stopped").status_code == 200
                assert client.get(path, headers=bearer).json()["ai_node"]["status"] == "stopped"
        finally:
            store.settings.meego_ai_node_plugin_id, store.settings.meego_ai_node_token = "", ""


def test_writeback_completes_the_waiting_ai_node_only_for_a_conforming_latest_round(auth_store_factory, monkeypatch):
    tenant = "meego-feishu-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    store = auth_store_factory(settings_for(**AI_NODE), reset=False, role="api")
    principal, browser = feishu_login(store, tenant)
    round_id = str(uuid.uuid4())
    conclusion = {"value": "NG"}

    def task_of(task_id):
        return finished_task(task_id, conclusion["value"])

    monkeypatch.setattr(store, "resource", lambda rid: Resource(rid, principal.tenant_id, "audit_round", created_by=principal.user_id))
    monkeypatch.setattr(store, "get_round", lambda rid: {"id": rid, "source_draft_id": "t-" + rid})
    monkeypatch.setattr(store, "round_writeback", lambda rid: {"provider": "meego", "object_kind": "work_item", "object_ref": "proj_1/story/42"})
    monkeypatch.setattr(store, "get_audit_task", lambda who, task_id: task_of(task_id))
    latest = [{"id": "t-" + round_id, "round_id": round_id, "state": "completed", "created_at": "2026-11-16T02:00:00+00:00"}]
    monkeypatch.setattr(store, "list_audit_tasks", lambda who, limit, offset, target=None, **_: latest)
    writeback = f"/integrations/meego/rounds/{round_id}/writeback"
    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        bearer = {"Authorization": "Bearer " + connect(client, browser)}
        # No waiting PPAP node on this work item (the shared test database may hold an earlier run's row).
        assert client.post("/integrations/meego/ai-node/events", json=node_event(8001, "stopped")).status_code == 200
        assert client.post(writeback, headers=bearer).json()["node"] == "none" and fake.node_calls == []
        assert client.post("/integrations/meego/ai-node/events", json=node_event(8001, "running")).status_code == 200
        # Not conforming: the node keeps waiting for a re-audit.
        assert client.post(writeback, headers=bearer).json()["node"] == "not_passed"
        assert fake.node_calls == [] and fake.ai_status == "running"
        # Conforming: the AI status is set done, then the node is completed, each read first.
        conclusion["value"] = "PASS"
        assert client.post(writeback, headers=bearer).json()["node"] == "completed"
        assert fake.node_calls == ["query", "edit", "query", "confirm"] and fake.node_state == "PASSED"
        # Written back again: the node is already completed and is not sent again.
        assert client.post(writeback, headers=bearer).json()["node"] == "none"
        assert len(fake.node_calls) == 4
        # Rolled back: Meego leaves the AI status done; the node waits again and completes without a second edit.
        fake.node_state = "REACHED"
        assert client.post("/integrations/meego/ai-node/events", json=node_event(8004)).status_code == 200
        assert client.post(writeback, headers=bearer).json()["node"] == "completed"
        assert fake.node_calls[4:] == ["query", "confirm"] and fake.node_state == "PASSED"
        del fake.node_calls[4:]
        # Reached again and a lost confirm reply: read back once, never confirmed twice.
        fake.node_state, fake.ai_status, fake.fail_confirm_unknown = "DOING", "running", True
        assert client.post("/integrations/meego/ai-node/events", json=node_event(8001, "running")).status_code == 200
        assert client.post(writeback, headers=bearer).json()["node"] == "completed"
        assert fake.node_calls[4:] == ["query", "edit", "query", "confirm", "query"]
        # A person stopped the node: it is left to them.
        fake.node_state, fake.ai_status, fake.fail_confirm_unknown = "DOING", "stopped", False
        assert client.post("/integrations/meego/ai-node/events", json=node_event(8001, "running")).status_code == 200
        assert client.post(writeback, headers=bearer).json()["node"] == "failed"
        assert fake.node_calls[-1] == "query"


def test_the_round_creator_releases_a_non_conforming_latest_round_without_changing_its_conclusion(auth_store_factory, monkeypatch):
    tenant = "meego-feishu-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    fake.conclusion_options = {"符合": "opt_pass", "不符合": "opt_ng", "待审核": "opt_unknown"}
    store = auth_store_factory(settings_for(**AI_NODE), reset=False, role="api")
    principal, browser = feishu_login(store, tenant, "质量工程师")
    round_id, older = str(uuid.uuid4()), str(uuid.uuid4())
    # Another member of the enterprise created the round first: they may read it, not release it.
    creator = {"value": str(uuid.uuid4())}
    monkeypatch.setattr(store, "resource", lambda rid: Resource(rid, principal.tenant_id, "audit_round", created_by=creator["value"]))
    monkeypatch.setattr(store, "get_round", lambda rid: {"id": rid, "source_draft_id": "t-" + rid})
    monkeypatch.setattr(store, "round_writeback", lambda rid: {"provider": "meego", "object_kind": "work_item", "object_ref": "proj_1/story/42"})
    monkeypatch.setattr(store, "get_audit_task", lambda who, task_id: finished_task(task_id))
    rounds = [
        {"id": "t-" + round_id, "round_id": round_id, "state": "completed", "created_at": "2026-11-16T02:00:00+00:00"},
        {"id": "t-" + older, "round_id": older, "state": "completed", "created_at": "2026-11-15T02:00:00+00:00"},
    ]
    monkeypatch.setattr(store, "list_audit_tasks", lambda who, limit, offset, target=None, **_: rounds)
    release = f"/integrations/meego/rounds/{round_id}/release"
    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        bearer = {"Authorization": "Bearer " + connect(client, browser)}
        assert client.post("/integrations/meego/ai-node/events", json=node_event(8001, "stopped")).status_code == 200
        assert client.post(release, headers=bearer, json={"reason": "客户已书面接受偏差"}).status_code == 403
        creator["value"] = principal.user_id
        assert client.post(release, headers=bearer, json={"reason": "  "}).status_code == 400
        # Nothing waits on PPAP: there is nothing to release.
        assert client.post(release, headers=bearer, json={"reason": "客户已书面接受偏差"}).json()["error"] == "release_no_waiting_node"
        fake.node_state, fake.ai_status = "DOING", "running"
        assert client.post("/integrations/meego/ai-node/events", json=node_event(8001, "running")).status_code == 200
        # Only the latest round speaks for the work item.
        assert client.post(f"/integrations/meego/rounds/{older}/release", headers=bearer, json={"reason": "旧轮次"}).json()["error"] == "release_older_round"
        # The machine conclusion is written back as it is; the node keeps waiting.
        assert client.post(f"/integrations/meego/rounds/{round_id}/writeback", headers=bearer).json()["node"] == "not_passed"
        assert fake.conclusion == "opt_ng" and fake.node_calls == []
        released = client.post(release, headers=bearer, json={"reason": "客户已书面接受偏差"})
        assert released.status_code == 200, released.text
        assert released.json()["node"] == "completed" and released.json()["release"]["reason"] == "客户已书面接受偏差"
        assert fake.node_state == "PASSED"
        # The release is its own comment; the round's conclusion and the field stay non-conforming.
        assert len(fake.comments) == 2 and "PPAP 人工放行" in fake.comments[1] and "客户已书面接受偏差" in fake.comments[1]
        assert "不符合" in fake.comments[1] and fake.conclusion == "opt_ng"
        assert f"PPAP 审核轮次 {round_id}" not in fake.comments[1]
        # Repeating keeps the first release and writes nothing again.
        again = client.post(release, headers=bearer, json={"reason": "另一个理由"}).json()
        assert again["release"]["reason"] == "客户已书面接受偏差" and again["state"] == "already_written" and len(fake.comments) == 2
        # The tab reads the release next to the round, not as its conclusion.
        audits = client.get("/integrations/meego/work-items/proj_1/story/42/audits", headers=bearer).json()
        assert audits["releases"][round_id]["reason"] == "客户已书面接受偏差"
        # Reached again later (a rollback): writing the same released round back completes the node again.
        fake.node_state, fake.ai_status = "DOING", "running"
        assert client.post("/integrations/meego/ai-node/events", json=node_event(8001, "running")).status_code == 200
        assert client.post(f"/integrations/meego/rounds/{round_id}/writeback", headers=bearer).json()["node"] == "completed"


def test_the_ai_node_card_uses_the_plugin_connection_through_its_own_app(auth_store_factory):
    tenant = "meego-feishu-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    store = auth_store_factory(settings_for(), reset=False, role="api")
    principal, browser = feishu_login(store, tenant)
    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        assert client.post("/integrations/meego/session", json={"code": "good-code", "app": "ai_node"}).status_code == 409
        connect(client, browser)
        store.settings.meego_ai_node_plugin_id, store.settings.meego_ai_node_token, store.settings.meego_ai_node_plugin_secret = AI_APP, "node-token", "ai-secret"
        try:
            fake.code_tokens.clear()
            reply = client.post("/integrations/meego/session", json={"code": "good-code", "app": "ai_node"})
            # The same person, already connected in the plugin: no second connection.
            assert reply.status_code == 200 and reply.json()["state"] == "connected"
            assert fake.code_tokens == ["ai-token"]
            bearer = {"Authorization": "Bearer " + reply.json()["token"]}
            assert client.get("/integrations/meego/work-items/proj_1/story/42/audits", headers=bearer).status_code == 200
            assert client.post("/integrations/meego/session", json={"code": "bad-code", "app": "ai_node"}).status_code == 401
        finally:
            store.settings.meego_ai_node_plugin_id, store.settings.meego_ai_node_token, store.settings.meego_ai_node_plugin_secret = "", "", ""


def test_a_reviewer_objection_keeps_a_conforming_round_from_completing_the_node_until_released(auth_store_factory, monkeypatch):
    tenant = "meego-feishu-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    store = auth_store_factory(settings_for(**AI_NODE), reset=False, role="api")
    principal, browser = feishu_login(store, tenant)
    round_id = str(uuid.uuid4())
    judgment = {"value": "disagree"}

    def task_of(task_id):
        # The machine found the clause conforming; the reviewer's judgment is kept beside it.
        return finished_task(task_id, "PASS", objection=bool(judgment["value"]))

    monkeypatch.setattr(store, "resource", lambda rid: Resource(rid, principal.tenant_id, "audit_round", created_by=principal.user_id))
    monkeypatch.setattr(store, "get_round", lambda rid: {"id": rid, "source_draft_id": "t-" + rid})
    monkeypatch.setattr(store, "round_writeback", lambda rid: {"provider": "meego", "object_kind": "work_item", "object_ref": "proj_1/story/42"})
    monkeypatch.setattr(store, "get_audit_task", lambda who, task_id: task_of(task_id))
    latest = [{"id": "t-" + round_id, "round_id": round_id, "state": "completed", "created_at": "2026-11-16T02:00:00+00:00"}]
    monkeypatch.setattr(store, "list_audit_tasks", lambda who, limit, offset, target=None, **_: latest)
    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        bearer = {"Authorization": "Bearer " + connect(client, browser)}
        assert client.post("/integrations/meego/ai-node/events", json=node_event(8001, "running")).status_code == 200
        node = client.get("/integrations/meego/work-items/proj_1/story/42/audits", headers=bearer).json()["ai_node"]
        assert node == {"status": "running", "outside": False}
        # Conforming, but the reviewer objected: the node waits, nothing is sent to Meego.
        assert client.post(f"/integrations/meego/rounds/{round_id}/writeback", headers=bearer).json()["node"] == "review_objection"
        assert fake.node_calls == []
        # A release with a reason lets it pass; the comment says the round conformed but was objected to.
        released = client.post(f"/integrations/meego/rounds/{round_id}/release", headers=bearer, json={"reason": "复核意见已与客户确认"}).json()
        assert released["node"] == "completed" and "复核人有异议" in fake.comments[-1]
        # Without an objection a conforming round needs no release.
        judgment["value"] = None
        other = str(uuid.uuid4())
        latest[0].update(id="t-" + other, round_id=other)
        assert client.post(f"/integrations/meego/rounds/{other}/release", headers=bearer, json={"reason": "x"}).json()["error"] == "release_not_needed"


def test_a_customer_enterprise_runs_its_own_copy_of_the_plugin_with_its_own_credentials(auth_store_factory):
    tenant = "meego-feishu-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    fake.plugin_token = "c-token"
    store = auth_store_factory(settings_for(meego_plugins={CUSTOMER_PLUGIN: "customer-secret"}), reset=False, role="api")
    _, browser = feishu_login(store, tenant)
    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        # A plugin PPAP does not serve is refused before its code is exchanged.
        unknown = client.post("/integrations/meego/session", json={"code": "good-code", "plugin_id": "MII_OTHER"})
        assert unknown.status_code == 403 and unknown.json()["error"] == "meego_plugin_unknown"
        assert fake.code_tokens == []
        bearer = {"Authorization": "Bearer " + connect(client, browser, plugin_id=CUSTOMER_PLUGIN)}
        # The code is exchanged, and the work item read, with the customer's copy's own credentials.
        assert set(fake.code_tokens) == {"c-token"}
        files = client.get("/integrations/meego/work-items/proj_1/story/42/files", headers=bearer)
        assert files.status_code == 200, files.text
        # The connection belongs to that copy: the default plugin's code (and its own token) starts its own connection.
        fake.plugin_token = "p-token"
        assert client.post("/integrations/meego/session", json={"code": "good-code"}).json()["state"] == "connect_required"
        # A copy no longer served closes its connections instead of calling with no credentials.
        store.settings.meego_plugins = {}
        gone = client.get("/integrations/meego/work-items/proj_1/story/42/files", headers=bearer)
        assert gone.status_code == 403 and gone.json()["error"] == "meego_plugin_unknown"


def test_plugin_settings_list_the_default_plugin_first_and_only_those_with_a_secret():
    settings = settings_for(meego_plugins={CUSTOMER_PLUGIN: "customer-secret", "MII_EMPTY": ""})
    assert settings.meego_plugin_ids() == [PLUGIN, CUSTOMER_PLUGIN]
    assert settings.meego_plugin_secret_for(CUSTOMER_PLUGIN) == "customer-secret"
    assert settings.meego_plugin_secret_for("MII_OTHER") == ""
    assert Settings(meego_plugin_id="", meego_plugin_secret="", meego_plugins={CUSTOMER_PLUGIN: "x"}).meego_enabled()


def test_authorized_item_summary_and_pageable_rounds_share_one_frozen_standing(auth_store_factory, monkeypatch):
    """A result survives 51 newer drafts. A newer result doesn't hide a still-active round."""
    from product import build_product_store
    from psycopg.types.json import Jsonb

    tenant = "meego-summary-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    seed = auth_store_factory(settings_for(), reset=False)
    store = build_product_store(seed.settings, objects=seed.objects, role="api")
    owner, browser = feishu_login(store, tenant)
    prefix = "/integrations/meego/work-items/proj_1/story/42"
    target = {"provider": "meego", "object_kind": "work_item", "object_ref": "proj_1/story/42"}
    version = store.receive_meego_upload(owner, str(uuid.uuid4()), target["object_ref"], FILE_UID, "PFMEA.xlsx", lambda: (b"file", "application/octet-stream"))
    rid = str(uuid.uuid4())
    rule = {"rules": [{"id": "1", "rule_to_check": "件号不同则不符合。"}]}
    with seed._conn() as conn:
        conn.execute("INSERT INTO product.rule_versions (id,tenant_id,title,body) VALUES (%s,%s,'件号',%s)", (rid, owner.tenant_id, Jsonb(rule)))

    def seed_task(seq, *, accepted=False, other_item=False):
        task, round_id = str(uuid.uuid4()), str(uuid.uuid4()) if accepted else None
        created = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=seq)
        with seed._conn() as conn:
            conn.execute("INSERT INTO product.resources (id, tenant_id, kind) VALUES (%s,%s,'audit_draft')", (task, owner.tenant_id))
            conn.execute(
                """INSERT INTO product.audit_drafts (id,tenant_id,created_by,status,task_fingerprint,task_day,task_sequence,created_at,customer_preference)
                   VALUES (%s,%s,%s,%s,'fingerprint',current_date,%s,%s,'uaes')""",
                (task, owner.tenant_id, owner.user_id, "accepted" if accepted else "open", seq, created),
            )
            seed.save_draft_writeback(conn, task, {**target, "object_ref": "proj_1/story/999"} if other_item else target)
            conn.execute("INSERT INTO product.draft_items(draft_id,file_version_id,role) VALUES (%s,%s,'target')", (task, version.id))
            if round_id:
                conn.execute("INSERT INTO product.resources (id, tenant_id, kind) VALUES (%s,%s,'audit_round')", (round_id, owner.tenant_id))
                conn.execute(
                    """INSERT INTO product.audit_rounds (id,tenant_id,created_by,source_draft_id,idempotency_key,request_fingerprint,execution,result_attempt)
                       VALUES (%s,%s,%s,%s,%s,'fingerprint','completed',1)""",
                    (round_id, owner.tenant_id, owner.user_id, task, round_id),
                )
                conn.execute(
                    """INSERT INTO product.round_inputs(round_id,file_version_id,role,rule_version_id,rule_title,rule_body)
                       VALUES (%s,%s,'target',%s,'件号',%s)""",
                    (round_id, version.id, rid, Jsonb(rule)),
                )
                conn.execute(
                    """INSERT INTO product.findings(id,round_id,item_key,classification,item,status,locator) VALUES (%s,%s,'1','规则','件号','NG',%s)""",
                    (str(uuid.uuid4()), round_id, Jsonb({"file_version_id": version.id, "rule_item_id": "1"})),
                )
        return task, round_id

    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        bearer = {"Authorization": "Bearer " + connect(client, browser)}
        bare = client.get(prefix + "/summary", headers=bearer)
        assert bare.status_code == 200, bare.text
        assert bare.json()["active"] is bare.json()["last"] is bare.json()["materials_changed"] is bare.json()["comment_written"] is None
        assert bare.json()["attachment_field_keys"] == ["field_files"]
        past, round_id = seed_task(1, accepted=True)
        for seq in range(2, 53):
            active, _ = seed_task(seq)
        foreign, _ = seed_task(53, other_item=True)
        fake.comments.append(f"PPAP 审核轮次 {round_id}")
        # No full task or round history hydration on the summary/history path.
        with monkeypatch.context() as m:
            m.setattr(store, "get_audit_task", lambda *args: pytest.fail("eager detail read"))
            m.setattr(store, "_round_histories", lambda *args: pytest.fail("eager round-history projection"))
            summary = client.get(prefix + "/summary", headers=bearer)
            assert summary.status_code == 200, summary.text
            data = summary.json()
            assert (data["active"]["id"], data["active"]["state"], data["active"]["progress"]) == (active, "pending_confirm", {"completed": 0, "total": 1})
            assert (data["last"]["id"], data["last"]["conclusion"], data["last"]["attention_count"]) == (past, "NG", 1)
            assert data["materials_changed"] is False and data["comment_written"] is True
            second, _ = seed_task(54, accepted=True)
            fake.files = [{**fake.files[0], "uid": "replacement-with-same-name"}]
            data = client.get(prefix + "/summary", headers=bearer).json()
            assert (data["last"]["id"], data["active"]["id"], data["materials_changed"], data["comment_written"]) == (second, active, True, False)
            first = client.get(prefix + "/history?limit=1", headers=bearer).json()
            later = client.get(prefix + "/history?limit=1&offset=1", headers=bearer).json()
            assert [entry["id"] for page in [first, later] for entry in page["audits"]] == [second, past]
            assert first["next_offset"] == 1 and later["next_offset"] is None
            assert "files" not in first["audits"][0]
        assert client.get(prefix + "/tasks/" + foreign, headers=bearer).status_code == 403
        detail = client.get(prefix + "/tasks/" + past, headers=bearer)
        assert detail.status_code == 200, detail.text
        assert detail.json()["sources"] == {version.id: FILE_UID}
        assert detail.json()["task"]["conclusion"] == "NG"
        assert client.get(prefix + "/summary").status_code == 401

        def host(request):
            if request.url.path == "/open_api/comment/query":
                return httpx.Response(503, json={"err_code": 503})
            if "/no_access/" in request.url.path:
                return httpx.Response(403, json={"err_code": 30005})
            return fake(request)

        with httpx.Client(transport=httpx.MockTransport(host)) as other_http, TestClient(create_app(store.settings, auth_store=store, http=other_http)) as other:
            assert other.get(prefix + "/summary", headers=bearer).json()["comment_written"] is None
            for path in ["/summary", "/history", "/tasks/" + past]:
                assert other.get(prefix.replace("proj_1", "no_access") + path, headers=bearer).status_code == 403


def test_material_comparison_distinguishes_omission_exclusion_and_unbound_sources():
    from api.meego_routes import material_changes

    files = [{"uid": "one", "name": "Drawing.pdf"}, {"uid": "unsupported", "name": "Note.txt"}]
    assert material_changes(files, [("one", True), ("excluded", False)]) is False
    assert material_changes(files, [("replaced", True), (None, False)]) is True
    assert material_changes(files, [(None, True)]) is None
    assert material_changes([*files, {"uid": "two", "name": "Drawing.pdf"}], [("one", True)]) is True


@pytest.mark.parametrize("start_from", ["browser_draft", "host", "both"])
def test_meego_work_item_has_one_first_task_across_host_and_browser(auth_store_factory, start_from):
    from product import build_product_store

    tenant = "meego-web-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    fake.reports = [{"uid": "not-an-original", "name": "上轮报告.pdf"}]
    seed = auth_store_factory(settings_for(usage_charge_enabled=False), reset=False)
    store = build_product_store(seed.settings, objects=seed.objects, role="api")
    principal, browser = feishu_login(store, tenant)
    _, unbound = feishu_login(store, tenant, "colleague")
    entry = "/integrations/meego/work-items/proj_1/story/42/web-intake"
    native = entry.removesuffix("/web-intake") + "/tasks"
    allowed = {"Origin": seed.settings.canonical_web_url()}
    foreign_origin = {"Origin": "https://projectplg.feishupkg.com"}

    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        host = connect(client, browser)
        bearer = {"Authorization": "Bearer " + host}
        assert client.get(entry).status_code == 401
        assert client.get(entry, headers={"Authorization": "Bearer " + host}).status_code == 401
        client.cookies.set(SESSION_COOKIE, unbound)
        assert client.get(entry).json() == {"error": "meego_connection_required"}
        client.cookies.set(SESSION_COOKIE, browser)
        info = client.get(entry)
        assert info.status_code == 200, info.text
        assert info.json()["task_id"] is None and info.json()["name"] == "PPAP 交付"
        assert info.json()["work_item_url"].endswith("/proj_1/story/detail/42")
        assert [row["uid"] for row in info.json()["files"]] == [FILE_UID]
        assert client.post(entry, json={"uid": FILE_UID}, headers=foreign_origin).status_code == 403
        assert client.post(entry, json={"uid": "not-an-original"}, headers=allowed).status_code == 404
        assert client.get(entry.replace("/42/", "/41/")).status_code == 403

        imported = client.post(entry, json={"uid": FILE_UID}, headers=allowed)
        assert imported.status_code == 201, imported.text
        version = imported.json()
        retry = client.post(entry, json={"uid": FILE_UID}, headers=allowed)
        assert retry.status_code == 201 and retry.json() == version and fake.downloads == 1
        assert store.file_sources([version["id"]], "meego") == {version["id"]: f"proj_1/story/42/{FILE_UID}"}

        validation_id = str(uuid.uuid4())
        checked = client.post("/file-validations", json={"request_id": validation_id, "source_file_id": version["file_id"], "source_file_version_id": version["id"]})
        assert checked.status_code == 202, checked.text
        with seed._conn() as conn:
            conn.execute('UPDATE engine.jobs SET status=\'succeeded\',result=\'{"state":"valid","reasons":[]}\' WHERE id=%s', (validation_id,))

        body = {
            "request_id": str(uuid.uuid4()),
            "customer_preference": "UAES",
            "files": [{"file_version_id": version["id"], "validation_id": validation_id, "selection": "selected", "removal_reason": None}],
        }
        task_id = body["request_id"]
        if start_from == "browser_draft":
            task_id = str(uuid.uuid4())
            prepared = client.post(
                "/drafts",
                json={"request_id": task_id, "upload_preparation": {"version": 1, "customer_preference": "UAES", "uploads": [], "files": body["files"]}},
            )
            assert prepared.status_code == 201, prepared.text
            body.update(source_draft_id=task_id, expected_draft_revision=prepared.json()["preparation_revision"])
            stale = client.post(entry + "/tasks", json={**body, "expected_draft_revision": body["expected_draft_revision"] + 1}, headers=allowed)
            assert stale.status_code == 409 and stale.json() == {"error": "draft_revision_conflict"}
        forged = {**body, "writeback_target": {"provider": "meego", "object_kind": "work_item", "object_ref": "proj_1/story/43"}}
        assert client.post(entry + "/tasks", json=forged, headers=allowed).status_code == 400
        assert client.post("/audit-tasks", json=forged).status_code == 400
        assert client.post(entry + "/tasks", json=body, headers=foreign_origin).status_code == 403
        unrelated = {**body, "files": [{**body["files"][0], "file_version_id": str(uuid.uuid4())}]}
        assert client.post(entry + "/tasks", json=unrelated, headers=allowed).json() == {"error": "meego_material_changed"}

        assert client.post(native, json=body).status_code == 401
        assert client.post(native.replace("/42/", "/41/"), json=body, headers=bearer).status_code == 404
        assert client.post(native, json=unrelated, headers=bearer).json() == {"error": "meego_material_changed"}
        duplicate_body = {key: body[key] for key in ("customer_preference", "files")} | {"request_id": str(uuid.uuid4())}
        attempts = [(entry + "/tasks", body, allowed), (native, duplicate_body, bearer)]

        def submit(attempt):
            path, data, headers = attempt
            return client.post(path, json=data, headers=headers)

        if start_from == "both":
            gate = Barrier(2, timeout=10)

            def race(attempt):
                gate.wait()
                return submit(attempt)

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(race, attempts))
            assert sorted(reply.status_code for reply in results) == [202, 409], [reply.text for reply in results]
            winner = next(index for index, reply in enumerate(results) if reply.status_code == 202)
            started, conflict = results[winner], results[1 - winner]
        else:
            winner = int(start_from == "host")
            started = submit(attempts[winner])
            conflict = submit(attempts[1 - winner])

        task_id = duplicate_body["request_id"] if winner else task_id
        assert started.status_code == 202, started.text
        assert started.json()["id"] == task_id and started.json()["state"] == "matching" and started.json()["round_id"] is None
        assert conflict.status_code == 409 and conflict.json() == {"error": "meego_task_exists", "task_id": task_id}
        assert submit(attempts[winner]).json()["id"] == task_id
        assert client.get(native + "/" + task_id, headers=bearer).json()["task"]["id"] == task_id
        assert client.get(entry).json()["task_id"] == task_id
        revision_id = str(uuid.uuid4())
        revision = {"files": body["files"], "customer_preference": "UAES", "task_id": task_id, "request_id": revision_id, "expected_revision": 0}
        revised = client.post("/audit-tasks", json=revision, headers=bearer)
        assert revised.status_code == 202, revised.text
        assert revised.json()["id"] == task_id and revised.json()["input_revision"] == 1
        receipt = client.get(f"/audit-tasks/{task_id}/recognitions/{revision_id}", headers=bearer)
        assert receipt.json()["state"] == "accepted" and receipt.json()["input_revision"] == 1
        with seed._conn() as conn:
            assert store.draft_writeback(conn, task_id) == {"provider": "meego", "object_kind": "work_item", "object_ref": "proj_1/story/42"}
            assert conn.execute("SELECT count(*) FROM product.audit_drafts WHERE tenant_id=%s AND task_fingerprint IS NOT NULL", (principal.tenant_id,)).fetchone() == (1,)
            assert conn.execute("SELECT count(*) FROM product.audit_rounds WHERE tenant_id=%s", (principal.tenant_id,)).fetchone() == (0,)
            assert conn.execute("SELECT count(*) FROM product.usage_events WHERE tenant_id=%s", (principal.tenant_id,)).fetchone() == (0,)
        assert client.delete("/integrations/meego/connection", headers={"Authorization": "Bearer " + host}).status_code == 200
        assert client.get(entry).json() == {"error": "meego_connection_required"}


@pytest.mark.parametrize("surface", ["host", "web"])
def test_acceptance_checks_the_current_meego_original_but_not_an_accepted_replay(auth_store_factory, surface):
    from io import BytesIO

    from documents.ai import AIResult
    from openpyxl import Workbook
    from product import build_product_store
    from product.rules import install_customer_presets
    from product.seed_standard_suites import install_official_sources
    from product.store.suites import SuiteStore, repository_leaves
    from worker import process_claimed

    calls = []
    tenant = f"meego-confirm-{uuid.uuid4()}"
    fake = FakeMeego(tenant)
    replacement_uid = "same-name-new-attachment"
    fake.files[0]["name"] = "控制计划.xlsx"

    def provider(request):
        path = request.url.path
        if path.endswith("/partner_ai/v1/tenant_ai_items/test-item"):
            calls.append("quota")
            return httpx.Response(200, json={"code": 0, "data": {"tenant_ai_item": {"enabled": True, "user_quota": 1000, "ai_package_purchased": True}}})
        if path.endswith("/file/download"):
            workbook = Workbook()
            workbook.active.append(["控制计划", "零件号", json.loads(request.content)["uuid"]])
            stream = BytesIO()
            workbook.save(stream)
            workbook.close()
            return httpx.Response(200, content=stream.getvalue(), headers={"Content-Type": "application/octet-stream"})
        if path.endswith("/work_item/story/query"):
            calls.append("inventory")
        return fake(request)

    def recognize(operation, **_):
        return AIResult({"document_type": "控制计划"} if operation == "document_classification" else {"part_number": "P-1", "customer": "UAES"})

    seed = auth_store_factory(settings_for(usage_charge_enabled=True, feishu_ai_item_id="test-item", git_sha="a" * 40))
    api = build_product_store(seed.settings, objects=seed.objects, role="api")
    worker = build_product_store(seed.settings, objects=seed.objects, role="worker")
    owner, browser = feishu_login(api, tenant)
    suites = SuiteStore(seed.settings, seed.objects, role="migrator")
    leaves = repository_leaves()
    plan = leaves["UAES:U08"]
    install_official_sources(suites, [plan, *(leaves[key] for key in plan.related_suite_keys)])
    with seed._conn() as conn:
        install_customer_presets(conn, owner.tenant_id)

    item = "/integrations/meego/work-items/proj_1/story/42"
    with httpx.Client(transport=httpx.MockTransport(provider)) as http, TestClient(create_app(api.settings, auth_store=api, http=http)) as client:
        bearer = {"Authorization": "Bearer " + connect(client, browser)}
        headers = bearer if surface == "host" else {"Origin": seed.settings.canonical_web_url()}
        if surface == "web":
            client.cookies.set(SESSION_COOKIE, browser)
        command_path = item + ("/tasks" if surface == "host" else "/web-intake/tasks")

        def import_original(uid, task_id=None):
            if surface == "host":
                response = client.post(
                    "/integrations/meego/files/import",
                    json={"request_id": str(uuid.uuid4()), "project_key": "proj_1", "work_item_type_key": "story", "work_item_id": "42", "uid": uid},
                    headers=headers,
                )
            else:
                source_path = f"/integrations/meego/tasks/{task_id}/web-materials" if task_id else item + "/web-intake"
                response = client.post(source_path, json={"uid": uid}, headers=headers)
            assert response.status_code == 201, response.text
            version = response.json()
            validation_id = str(uuid.uuid4())
            validation = client.post("/file-validations", json={"request_id": validation_id, "source_file_id": version["file_id"], "source_file_version_id": version["id"]}, headers=headers)
            assert validation.status_code == 202, validation.text
            process_claimed(worker, worker.claim_job("validate"), "validate")
            return {"file_version_id": version["id"], "validation_id": validation_id, "selection": "selected", "removal_reason": None}

        def command(task_path, revision):
            response = client.get(task_path, headers=headers)
            assert response.status_code == 200, response.text
            current = response.json()
            assert current["state"] == "pending_confirm", current
            assert current["input_revision"] == revision and current["round_id"] is None
            assert current["confirmation_basis_digest"], json.dumps(current["files"], ensure_ascii=False)
            return {"expected_revision": revision, "expected_confirmation_basis_digest": current["confirmation_basis_digest"], "request_id": str(uuid.uuid4())}

        original = import_original(FILE_UID)
        created = client.post(command_path, json={"request_id": str(uuid.uuid4()), "customer_preference": "UAES", "files": [original]}, headers=headers)
        assert created.status_code == 202, created.text
        task_id = created.json()["id"]
        task_path = f"/audit-tasks/{task_id}"
        process_claimed(worker, worker.claim_job("match-original"), "match-original", rule_ai=recognize)
        stale = command(task_path, 0)

        # Only Feishu changes: PPAP still holds the original basis/revision, and the name is identical.
        fake.files[0]["uid"] = replacement_uid
        calls.clear()
        blocked = client.post(task_path + "/confirm", json=stale, headers=headers)
        assert blocked.status_code == 409 and blocked.json() == {"error": "meego_material_changed"}
        assert calls == ["inventory"]
        receipt = client.get(task_path, params={"request_id": stale["request_id"]}, headers=headers).json()
        assert receipt["id"] == task_id and receipt["state"] == "pending_confirm" and receipt["round_id"] is None
        assert receipt["acceptance"]["state"] == "rejected"
        with seed._conn() as conn:
            for table in ("audit_rounds", "usage_events"):
                assert conn.execute(f"SELECT COUNT(*) FROM product.{table} WHERE tenant_id=%s", (owner.tenant_id,)).fetchone() == (0,)

        if surface == "web":
            materials = client.get(f"/integrations/meego/tasks/{task_id}/web-materials", headers=headers)
            assert materials.status_code == 200 and materials.json()["files"][0]["uid"] == replacement_uid
            assert materials.json()["saved_versions"] == {original["file_version_id"]: FILE_UID}
        new_file = import_original(replacement_uid, task_id)
        revision = client.post(
            "/audit-tasks",
            json={
                "task_id": task_id,
                "request_id": str(uuid.uuid4()),
                "expected_revision": 0,
                "customer_preference": "UAES",
                "files": [new_file, {**original, "selection": "removed", "removal_reason": "工作项已换成新附件"}],
            },
            headers=headers,
        )
        assert revision.status_code == 202, revision.text
        process_claimed(worker, worker.claim_job("match-replacement"), "match-replacement", rule_ai=recognize)
        ready = command(task_path, 1)
        fake.deny_work_item = True
        unavailable = client.post(task_path + "/confirm", json=ready, headers=headers)
        assert unavailable.status_code == 409 and unavailable.json() == {"error": "meego_material_unavailable"}
        fake.deny_work_item = False
        ready = command(task_path, 1)
        accepted = client.post(task_path + "/confirm", json=ready, headers=headers)
        assert accepted.status_code == 201, accepted.text
        result = accepted.json()
        assert result["id"] == task_id and result["acceptance"]["state"] == "accepted"
        assert result["confirmation_scope"]["target_file_version_ids"] == [new_file["file_version_id"]]

        # The original receipt must stay readable even when the work item cannot be read.
        with seed._conn() as conn:
            usage = conn.execute("SELECT id, file_version_id, consumed_points FROM product.usage_events WHERE tenant_id=%s ORDER BY id", (owner.tenant_id,)).fetchall()
        assert {event[1] for event in usage} == {uuid.UUID(new_file["file_version_id"])} and sum(event[2] for event in usage) == 500
        calls.clear()
        fake.deny_work_item = True
        replay = client.post(task_path + "/confirm", json=ready, headers=headers)
        assert replay.status_code == 201 and replay.json()["round_id"] == result["round_id"]
        assert replay.json()["acceptance"] == result["acceptance"]
        assert not calls
        with seed._conn() as conn:
            assert conn.execute("SELECT id FROM product.audit_rounds WHERE tenant_id=%s", (owner.tenant_id,)).fetchall() == [(uuid.UUID(result["round_id"]),)]
            assert conn.execute("SELECT id, file_version_id, consumed_points FROM product.usage_events WHERE tenant_id=%s ORDER BY id", (owner.tenant_id,)).fetchall() == usage

        if surface != "web":
            return

        def finish(expected_round):
            audit_job = worker.claim_job("complete-reaudit")
            assert audit_job.kind == "audit" and audit_job.round_id == expected_round
            assert worker.complete_job(audit_job, "complete-reaudit", {"findings": [], "coverage": {}}, "succeeded")
            with seed._conn() as conn, conn.transaction():
                # Report rendering is a separately tested downstream operation.
                conn.execute("UPDATE engine.jobs SET status='succeeded' WHERE audit_round_id=%s AND kind='report_pdf'", (expected_round,))

        previous = result["round_id"]
        finish(previous)
        fake.deny_work_item = False

        # Old round is readable; the scoped picker is not the first-task flow.
        assert client.get(f"/rounds/{previous}/reaudit-inputs", headers=headers).json()["source"] == {"kind": "meego_work_item"}
        source_path = f"/integrations/meego/rounds/{previous}/web-materials"
        summary_path = item + "/summary"
        history_path = item + "/history"

        def start_and_finish(file):
            response = client.post(
                "/audit-tasks",
                json={"request_id": str(uuid.uuid4()), "predecessor_id": previous, "customer_preference": "UAES", "files": [file]},
                headers=headers,
            )
            assert response.status_code == 202, response.text
            new_id = response.json()["id"]
            assert new_id != task_id
            assert response.json()["source"]["kind"] == "meego_work_item"
            assert api.list_audit_tasks(owner, target={"provider": "meego", "object_kind": "work_item", "object_ref": "proj_1/story/42"}, projection="item_head")[0]["id"] == new_id
            process_claimed(worker, worker.claim_job("match-reaudit"), "match-reaudit", rule_ai=recognize)
            new_path = f"/audit-tasks/{new_id}"
            receipt = command(new_path, 0)
            confirmed = client.post(new_path + "/confirm", json=receipt, headers=headers)
            assert confirmed.status_code == 201, confirmed.text
            new_round = confirmed.json()["round_id"]
            assert confirmed.json()["confirmation_scope"]["target_file_version_ids"] == [file["file_version_id"]]
            assert client.post(new_path + "/confirm", json=receipt, headers=headers).json()["round_id"] == new_round
            finish(new_round)
            summary = client.get(summary_path, headers=bearer)
            assert summary.status_code == 200 and summary.json()["last"]["round_id"] == new_round, summary.text
            history = client.get(history_path, headers=bearer)
            assert history.status_code == 200 and {row["round_id"] for row in history.json()["audits"]} >= {previous, new_round}, history.text
            return new_round

        current = client.get(source_path, headers=headers)
        assert current.status_code == 200 and current.json()["task_id"] is None, current.text
        assert current.json()["saved_versions"] == {new_file["file_version_id"]: replacement_uid}
        unchanged = start_and_finish(new_file)

        changed_uid = "same-name-reaudit-attachment"
        fake.files[0]["uid"] = changed_uid
        current = client.get(source_path, headers=headers)
        assert [entry["uid"] for entry in current.json()["files"]] == [changed_uid]
        assert client.post(source_path, json={"uid": replacement_uid}, headers=headers).status_code == 404
        fake.deny_work_item = True
        assert client.get(source_path, headers=headers).status_code == 403
        fake.deny_work_item = False
        imported = client.post(source_path, json={"uid": changed_uid}, headers=headers)
        assert imported.status_code == 201, imported.text
        version = imported.json()
        validation_id = str(uuid.uuid4())
        checked = client.post("/file-validations", json={"request_id": validation_id, "source_file_id": version["file_id"], "source_file_version_id": version["id"]}, headers=headers)
        assert checked.status_code == 202, checked.text
        process_claimed(worker, worker.claim_job("validate-reaudit"), "validate-reaudit")
        changed = start_and_finish({"file_version_id": version["id"], "validation_id": validation_id, "selection": "selected", "removal_reason": None})
        assert changed != unchanged
        with seed._conn() as conn:
            assert conn.execute("SELECT COUNT(*) FROM product.audit_rounds WHERE tenant_id = %s", (owner.tenant_id,)).fetchone() == (3,)


def test_acceptance_rejects_frozen_files_that_are_not_current_meego_attachments(auth_store_factory, monkeypatch):
    """A work-item round must recheck every file it will freeze, including a reaudit that inherits the previous target."""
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
    with store._conn() as conn:
        refused = (bound_task, missing_task, stale_task)
        assert conn.execute("SELECT source_draft_id FROM product.audit_rounds WHERE source_draft_id = ANY(%s::uuid[])", (list(refused),)).fetchall() == []
        assert conn.execute("SELECT count(*) FROM product.usage_events WHERE tenant_id=%s", (principal.tenant_id,)).fetchone() == (0,)


def test_meego_web_uses_the_same_writeback_receipt_and_deduplication_without_host_ui(auth_store_factory, monkeypatch):
    tenant = "meego-web-writeback-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    fake.conclusion_options = {"不符合": "opt_ng"}
    store = auth_store_factory(settings_for(**AI_NODE), reset=False, role="api")
    owner, cookie = feishu_login(store, tenant)
    colleague, other_cookie = feishu_login(store, tenant, "colleague")
    identity = str(uuid.uuid4())
    target = {"provider": "meego", "object_kind": "work_item", "object_ref": "proj_1/story/42"}
    seen_target = [target]
    newest = [identity]
    monkeypatch.setattr(store, "resource", lambda rid: Resource(rid, owner.tenant_id, "audit_round", created_by=owner.user_id))
    monkeypatch.setattr(store, "get_round", lambda rid: {"id": rid, "source_draft_id": "t-" + rid})
    monkeypatch.setattr(store, "round_writeback", lambda _rid: seen_target[0])
    monkeypatch.setattr(store, "get_audit_task", lambda who, task_id: finished_task(task_id))
    monkeypatch.setattr(store, "list_audit_tasks", lambda *args, **kwargs: [finished_task("t-" + newest[0])])
    web = f"/integrations/meego/rounds/{identity}/web-writeback"
    host_path = web.replace("/web-writeback", "/writeback")
    origin = {"Origin": store.settings.canonical_web_url()}

    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        bearer = {"Authorization": "Bearer " + connect(client, cookie)}
        assert client.get(web).status_code == 401
        assert client.get(web, headers=bearer).status_code == 401
        client.cookies.set(SESSION_COOKIE, cookie)
        seen_target[0] = {"provider": "feishu", "object_kind": "docx", "object_ref": "unrelated"}
        assert client.get(web).status_code == 404
        seen_target[0] = {**target, "object_ref": "proj_1/story/43"}
        assert client.post(web, headers=origin).status_code == 403
        seen_target[0] = target

        ready = client.get(web).json()
        assert ready["can_write"] is True and ready["work_item_url"].endswith("proj_1/story/detail/42")
        assert ready["comment"] == "not_observed" and ready["field"] == "different_or_empty"
        assert not fake.comments and fake.field_updates == 0 and fake.uploads == 0
        assert client.post(web, headers={"Origin": "https://projectplg.feishupkg.com"}).status_code == 403
        assert client.post(web, headers=origin).json()["state"] == "written"
        assert client.post(host_path, headers=bearer).json()["state"] == "already_written"
        assert client.post(web, headers=origin).json()["state"] == "already_written"
        received = client.get(web).json()
        assert received["comment"] == "present" and received["field"] == "matches"
        assert len(fake.comments) == 1 and fake.field_updates == 1
        newest[0] = str(uuid.uuid4())
        assert client.get(web).json()["can_write"] is False
        assert client.post(web, headers=origin).json() == {"error": "writeback_older_round"}
        newest[0] = identity

        # A round from a work item follows the enterprise (#388): another linked colleague reads the receipt and may
        # write the round back as well. It is already on the work item, so nothing is written a second time.
        other = FakeMeego(tenant)
        other.tenant = fake.tenant
        other.comments = list(fake.comments)
        other.conclusion_options, other.conclusion = fake.conclusion_options, fake.conclusion
        assert colleague.tenant_id == owner.tenant_id and colleague.user_id != owner.user_id
        with httpx.Client(transport=httpx.MockTransport(other)) as colleague_http, TestClient(create_app(store.settings, auth_store=store, http=colleague_http)) as other_client:
            connect(other_client, other_cookie)
            other_client.cookies.set(SESSION_COOKIE, other_cookie)
            details = other_client.get(web)
            assert details.status_code == 200 and details.json()["comment"] == "present" and details.json()["can_write"] is True
            again = other_client.post(web, headers=origin)
            assert again.status_code == 200 and again.json()["state"] == "already_written", again.text
            assert len(other.comments) == 1

        # A separate node can still need work after the comment and field landed.
        from product.meego import work_item
        from product.store.meego import MeegoStore

        item = work_item("proj_1", "story", "42")
        MeegoStore(store).record_ai_node(item, "node_ppap", "running")
        task_state = ["PASS", False]
        monkeypatch.setattr(store, "get_audit_task", lambda who, task_id: finished_task(task_id, task_state[0], objection=task_state[1]))
        assert client.get(web).json()["node_pending"] is True and fake.node_calls == ["query"]
        fake.node_state = "PASSED"  # vendor is ahead of the last event in PPAP
        assert client.get(web).json()["node_pending"] is False and fake.node_calls == ["query", "query"]
        task_state[1] = True
        assert client.get(web).json()["node_pending"] is False and fake.node_calls == ["query", "query"]


def test_meego_web_cold_user_needs_an_exact_identity_enterprise_and_work_item_grant(auth_store_factory):
    tenant = "web-cold-" + uuid.uuid4().hex
    fake = FakeMeego(tenant)
    seed = auth_store_factory(settings_for(usage_charge_enabled=False), reset=False, role="api")
    owner, browser = feishu_login(seed, tenant)
    colleague, cold = feishu_login(seed, tenant, "cold-colleague")
    union = "on_from_the_provider"
    entry = "/integrations/meego/work-items/proj_1/story/42/web-intake"
    auth = {"Origin": seed.settings.canonical_web_url()}
    owner_user_key = fake.user_key
    colleague_user_key = "9827000123456"
    attested = {"tenant_key": tenant, "open_id": colleague.subject, "union_id": union}
    auth_header = "Bearer user-access-cold-colleague"
    fake.browser_identities[auth_header] = attested
    real_vendor_row = {"out_id": union, "status": "activated", "user_key": colleague_user_key, "name_cn": "同事"}
    fake.union_user_rows = [real_vendor_row]
    with httpx.Client(transport=httpx.MockTransport(fake)) as http, TestClient(create_app(seed.settings, auth_store=seed, http=http)) as client:
        client.cookies.set(SESSION_COOKIE, cold)
        assert client.get(entry).json() == {"error": "meego_connection_required"}
        assert fake.union_lookups == []  # no registered enterprise installation
        connect(client, browser)
        client.cookies.set(SESSION_COOKIE, cold)
        fake.user_key = colleague_user_key
        cold_open = client.get(entry)
        assert cold_open.status_code == 200, cold_open.text
        assert cold_open.json()["task_id"] is None
        assert fake.union_lookups == [{"out_ids": [union], "tenant_key": fake.tenant}]
        imported = client.post(entry, json={"uid": FILE_UID}, headers=auth)
        assert imported.status_code == 201 and fake.downloads == 1
        # No new persisted link or implicit token; the next request must prove itself again.
        with seed._conn() as conn:
            assert conn.execute("SELECT user_key FROM product.meego_bindings WHERE user_id=%s AND tenant_id=%s", (colleague.user_id, owner.tenant_id)).fetchall() == []
            assert conn.execute("SELECT user_key FROM product.meego_bindings WHERE user_id=%s AND tenant_id=%s", (owner.user_id, owner.tenant_id)).fetchall() == [(owner_user_key,)]

        fake.browser_identities[auth_header] = {**attested, "open_id": "other"}
        checks = len(fake.union_lookups)
        assert client.get(entry).status_code == 403
        fake.browser_identities[auth_header] = {**attested, "union_id": ""}
        assert client.get(entry).status_code == 403 and len(fake.union_lookups) == checks
        fake.browser_identities[auth_header] = attested

        # An override is a demo routing policy, not proof that two enterprises are the same.
        fake.enterprise = "a-different-real-enterprise"
        seed.settings.meego_tenant_overrides = {fake.tenant: tenant}
        assert client.get(entry).status_code == 403 and len(fake.union_lookups) == checks
        fake.enterprise = tenant
        fake.union_user_rows = [{**real_vendor_row, "out_id": "on_other_union"}]
        assert client.get(entry).status_code == 403
        fake.union_user_rows = [real_vendor_row, {**real_vendor_row, "user_key": "a-second-candidate"}]
        assert client.get(entry).status_code == 403
        fake.union_user_rows = [{**real_vendor_row, "status": "frozen"}]
        assert client.post(entry, json={"uid": FILE_UID}, headers=auth).status_code == 403
        fake.union_user_rows = [real_vendor_row]
        fake.deny_work_item = True
        assert client.get(entry).json() == {"error": "meego_access_denied"}
        assert client.post(entry, json={"uid": FILE_UID}, headers=auth).status_code == 403
        assert fake.downloads == 1
        fake.deny_work_item = False

        # Disconnecting an existing link must not be silently undone by cold lookup.
        host = connect(client, cold)
        assert client.delete("/integrations/meego/connection", headers={"Authorization": "Bearer " + host}).status_code == 200
        client.cookies.set(SESSION_COOKIE, cold)
        queries_before = len(fake.union_lookups)
        assert client.get(entry).json() == {"error": "meego_connection_required"}
        assert len(fake.union_lookups) == queries_before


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

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content or b"{}") if request.method == "POST" else {}
        assert not request.headers.get("X-User-Key") or request.headers.get("x-auth-mode") == "1"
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
            if self.create_barrier and alias == "ppap_files":
                self.create_barrier.wait(timeout=15)
            with self.field_lock:
                if any(f["field_alias"] == alias for f in self.definitions):
                    return httpx.Response(200, json={"err_code": 1000051468})
                key = "field_" + str(len(self.definitions) + 1)
                definition = {"field_key": key, "field_name": body["field_name"], "field_type_key": body["field_type_key"], "field_alias": alias}
                if definition["field_type_key"] == "select":
                    assert body["value_type"] == 0
                    assert body["field_value"] == [{"label": "符合"}, {"label": "不符合"}, {"label": "尚有未确定项"}]
                    definition["options"] = [{"label": o["label"], "value": str(i + 701), "is_disabled": 2} for i, o in enumerate(body["field_value"])]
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


def test_enterprise_plugin_configuration_uses_only_its_registered_installation(auth_store_factory):
    host = FieldDefinitionHost()
    host.plugin_token = "c-token"
    host.user_status = "initialized"
    enterprise = host.enterprise
    installation = host.tenant
    other_installation = "saas_" + uuid.uuid4().hex
    settings = settings_for(
        meego_plugins={CUSTOMER_PLUGIN: "customer-secret"},
        meego_configuration_installations={CUSTOMER_PLUGIN: [{"meego_tenant_key": installation, "project_key": "A", "ppap_tenant_key": enterprise}]},
        current_tenant_allowlist=enterprise,
        meego_tenant_overrides={other_installation: enterprise},
    )
    registered = {"meego_tenant_key": installation, "project_key": "A", "ppap_tenant_key": enterprise}
    for conflict in ({**registered, "project_key": "C", "ppap_tenant_key": "another-feishu-enterprise"}, registered):
        # A person signs in before a space is known, so one plugin and tenant name one enterprise; a space is listed once.
        with pytest.raises(ValueError):
            settings_for(meego_configuration_installations={CUSTOMER_PLUGIN: [registered, conflict]})
    store = auth_store_factory(settings, reset=False, role="api")
    project_reads = []

    def route(request: httpx.Request) -> httpx.Response:
        assert request.url.path != "/open_api/commercial/tenant", "An enterprise plugin cannot use the ISV API"
        if request.url.path == "/open_api/projects/detail":
            project_reads.append(json.loads(request.content)["project_keys"])
        return host(request)

    path = "/integrations/meego/configuration"
    body = {"plugin_id": CUSTOMER_PLUGIN, "code": "good-code", "project_key": "A", "work_item_type_key": "story", "apply": True}
    with httpx.Client(transport=httpx.MockTransport(route)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        host.tenant = other_installation
        denied = client.post(path, json={**body, "plugin_id": f" {CUSTOMER_PLUGIN} ", "tenant_key": installation, "feishu_tenant_key": enterprise})
        assert denied.status_code == 403 and denied.json()["error"] == "meego_access_denied"
        host.tenant = installation
        settings.current_tenant_allowlist = "another-feishu-enterprise"
        denied = client.post(path, json=body)
        assert denied.status_code == 403 and denied.json()["error"] == "tenant_not_allowed"
        settings.current_tenant_allowlist = enterprise
        assert client.post(path, json={**body, "project_key": "B"}).status_code == 403
        assert client.post(path, json={**body, "code": "bad-code"}).status_code == 401
        for status in ("frozen", "resigned", "", "unknown"):
            host.user_status = status
            assert client.post(path, json=body).status_code == 401
        assert project_reads == [] and host.writes == [] and host.scope_reads == []

        host.user_status = "initialized"
        assert client.post("/integrations/meego/session", json={"plugin_id": CUSTOMER_PLUGIN, "code": "good-code"}).status_code == 401
        host.space_admin = False
        assert client.post(path, json=body).status_code == 403
        assert project_reads == [["A"]] and host.writes == [] and host.scope_reads == []

        host.space_admin = True
        configured = client.post(path, json=body)
        assert configured.status_code == 200, configured.text
        assert [field["state"] for field in configured.json()["fields"]] == ["created"] * 3
        assert project_reads == [["A"], ["A"]] and len(host.writes) == 3 and set(host.code_tokens) == {"c-token"}


def test_registered_tab_admits_non_admins_under_their_own_work_item_rights(auth_store_factory):
    host = FieldDefinitionHost()
    host.plugin_token = "c-token"
    host.user_status = "initialized"
    host.space_admin = False
    host.definitions = [{"field_key": "field_files", "field_alias": "ppap_files", "field_type_key": "multi_file", "field_name": "PPAP 资料"}]
    settings = settings_for(
        meego_plugins={CUSTOMER_PLUGIN: "customer-secret"},
        # One plugin serves every space it is registered in, and no other.
        meego_configuration_installations={
            CUSTOMER_PLUGIN: [
                {"meego_tenant_key": host.tenant, "project_key": "A", "ppap_tenant_key": host.enterprise, "allow_initialized_tab": True},
                {"meego_tenant_key": host.tenant, "project_key": "C", "ppap_tenant_key": host.enterprise, "allow_initialized_tab": True},
            ]
        },
        current_tenant_allowlist=host.enterprise,
    )
    store = auth_store_factory(settings, reset=False, role="api")
    principal, browser = feishu_login(store, host.enterprise)
    session = "/integrations/meego/session"
    prefix = "/integrations/meego/work-items/A/story/42"
    auth = {"code": "good-code", "plugin_id": CUSTOMER_PLUGIN}

    def route(request: httpx.Request) -> httpx.Response:
        # The tab never asks who administers the space: the person's rights on the work item decide.
        assert request.url.path not in {"/open_api/commercial/tenant", "/open_api/B/work_item/story/query", "/open_api/projects/detail"}
        return host(request)

    with httpx.Client(transport=httpx.MockTransport(route)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        assert client.post(session, json={**auth, "code": "bad-code"}).status_code == 401
        tenant = host.tenant
        host.tenant = "saas_other"
        assert client.post(session, json=auth).status_code == 403
        host.tenant = tenant
        token = connect(client, browser, CUSTOMER_PLUGIN)
        headers = {"Authorization": "Bearer " + token}
        assert client.get("/integrations/meego/me", headers=headers).json()["display_name"] == principal.display_name
        assert client.get(prefix + "/summary", headers=headers).json()["attachment_count"] == 1
        assert client.get(prefix + "/files", headers=headers).json()["files"][0]["name"] == "PFMEA.xlsx"
        assert client.get(prefix + "/history", headers=headers).json()["audits"] == []
        assert client.get(prefix.replace("/A/", "/C/") + "/summary", headers=headers).status_code == 200
        assert client.get(prefix.replace("/A/", "/B/") + "/files", headers=headers).status_code == 403
        assert (
            client.post(
                "/integrations/meego/files/import",
                headers=headers,
                json={"project_key": "B", "work_item_type_key": "story", "work_item_id": "42", "request_id": str(uuid.uuid4()), "uid": FILE_UID},
            ).status_code
            == 403
        )
        host.deny_work_item = True
        assert client.get(prefix + "/summary", headers=headers).status_code == 403
        host.deny_work_item = False
        for status in ("activated", "initialized"):
            host.user_status = status
            assert client.get(prefix + "/files", headers=headers).status_code == 200
        for status in ("frozen", "resigned", "", "unknown"):
            host.user_status = status
            assert client.post(session, json=auth).status_code == 401
            assert client.get(prefix + "/files", headers=headers).status_code == 401
        host.user_status = "initialized"
        settings.meego_configuration_installations[CUSTOMER_PLUGIN][0].allow_initialized_tab = False
        assert client.get(prefix + "/summary", headers=headers).status_code == 403
        assert client.get(prefix.replace("/A/", "/C/") + "/summary", headers=headers).status_code == 200
        settings.meego_configuration_installations[CUSTOMER_PLUGIN][1].allow_initialized_tab = False
        assert client.get(prefix + "/summary", headers=headers).status_code == 401
        assert host.downloads == host.uploads == 0


def test_a_registered_member_needs_no_ppap_account_to_see_and_prepare_but_cannot_spend(auth_store_factory):
    """#388: the Feishu Project identity alone opens the tab; accepting an audit waits for the enterprise's approval."""
    from io import BytesIO

    from documents.ai import AIResult
    from openpyxl import Workbook
    from product import build_product_store
    from product.rules import install_customer_presets
    from product.seed_standard_suites import install_official_sources
    from product.store.suites import SuiteStore, repository_leaves
    from worker import process_claimed

    host = FieldDefinitionHost()
    host.plugin_token = "c-token"
    host.space_admin = False
    host.files[0]["name"] = "控制计划.xlsx"
    host.definitions = [{"field_key": "field_files", "field_alias": "ppap_files", "field_type_key": "multi_file", "field_name": "PPAP 资料"}]
    feishu_calls = []

    def route(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert path not in {"/open_api/commercial/tenant", "/open_api/projects/detail"}
        if "/open-apis/" in path:
            feishu_calls.append(path)
        if path.endswith("/file/download"):
            workbook = Workbook()
            workbook.active.append(["控制计划", "零件号", "P-1"])
            stream = BytesIO()
            workbook.save(stream)
            workbook.close()
            return httpx.Response(200, content=stream.getvalue(), headers={"Content-Type": "application/octet-stream"})
        return host(request)

    def recognize(operation, **_):
        return AIResult({"document_type": "控制计划"} if operation == "document_classification" else {"part_number": "P-1", "customer": "UAES"})

    seed = auth_store_factory(
        settings_for(
            usage_charge_enabled=True,
            feishu_ai_item_id="test-item",
            git_sha="a" * 40,
            meego_plugins={CUSTOMER_PLUGIN: "customer-secret"},
            meego_configuration_installations={CUSTOMER_PLUGIN: [{"meego_tenant_key": host.tenant, "project_key": "A", "ppap_tenant_key": host.enterprise, "allow_initialized_tab": True}]},
            current_tenant_allowlist=host.enterprise,
        )
    )
    api = build_product_store(seed.settings, objects=seed.objects, role="api")
    worker = build_product_store(seed.settings, objects=seed.objects, role="worker")
    # Somebody of the enterprise has signed in before, so its rules are installed; the member never does.
    owner, owner_browser = feishu_login(api, host.enterprise)
    _, stranger_browser = feishu_login(api, "another-enterprise-" + uuid.uuid4().hex, "stranger")
    suites = SuiteStore(seed.settings, seed.objects, role="migrator")
    leaves = repository_leaves()
    plan = leaves["UAES:U08"]
    install_official_sources(suites, [plan, *(leaves[key] for key in plan.related_suite_keys)])
    with seed._conn() as conn:
        install_customer_presets(conn, owner.tenant_id)

    auth = {"code": "good-code", "plugin_id": CUSTOMER_PLUGIN}
    item = "/integrations/meego/work-items/A/story/42"
    with httpx.Client(transport=httpx.MockTransport(route)) as http, TestClient(create_app(api.settings, auth_store=api, http=http)) as client:
        entered = client.post("/integrations/meego/session", json=auth)
        assert entered.status_code == 200, entered.text
        assert (entered.json()["state"], entered.json()["identity"], entered.json()["display_name"]) == ("connected", "meego", "飞书项目用户")
        member = {"Authorization": "Bearer " + entered.json()["token"]}
        assert client.get("/integrations/meego/me", headers=member).json()["identity"] == "meego"
        # Entering again is the same member, not a second one.
        assert client.post("/integrations/meego/session", json=auth).json()["identity"] == "meego"
        with seed._conn() as conn:
            assert conn.execute("SELECT COUNT(*) FROM product.identities WHERE provider='meego' AND app_id=%s", (CUSTOMER_PLUGIN,)).fetchone() == (1,)
            assert conn.execute("SELECT COUNT(*) FROM product.meego_bindings WHERE plugin_id=%s AND revoked_at IS NULL", (CUSTOMER_PLUGIN,)).fetchone() == (1,)

        # What the member may read is what Feishu Project lets this person read.
        assert client.get(item + "/summary", headers=member).json()["attachment_count"] == 1
        assert client.get(item + "/history", headers=member).json()["audits"] == []
        assert client.get(item.replace("/A/", "/B/") + "/summary", headers=member).status_code == 403
        host.deny_work_item = True
        assert client.get(item + "/summary", headers=member).status_code == 403
        host.deny_work_item = False
        assert client.delete("/integrations/meego/connection", headers=member).status_code == 409

        # Preparing is free and needs no Feishu eligibility.
        imported = client.post(
            "/integrations/meego/files/import", json={"request_id": str(uuid.uuid4()), "project_key": "A", "work_item_type_key": "story", "work_item_id": "42", "uid": FILE_UID}, headers=member
        )
        assert imported.status_code == 201, imported.text
        version = imported.json()
        validation_id = str(uuid.uuid4())
        assert client.post("/file-validations", json={"request_id": validation_id, "source_file_id": version["file_id"], "source_file_version_id": version["id"]}, headers=member).status_code == 202
        process_claimed(worker, worker.claim_job("validate"), "validate")
        files = [{"file_version_id": version["id"], "validation_id": validation_id, "selection": "selected", "removal_reason": None}]
        created = client.post(item + "/tasks", json={"request_id": str(uuid.uuid4()), "customer_preference": "UAES", "files": files}, headers=member)
        assert created.status_code == 202, created.text
        task_path = "/audit-tasks/" + created.json()["id"]
        process_claimed(worker, worker.claim_job("match-original"), "match-original", rule_ai=recognize)
        task = client.get(task_path, headers=member).json()
        assert task["state"] == "pending_confirm" and task["confirmation_basis_digest"], task

        # Submitting is not spending: nothing is accepted or charged until the enterprise approves.
        command = {"expected_revision": task["input_revision"], "expected_confirmation_basis_digest": task["confirmation_basis_digest"], "request_id": str(uuid.uuid4())}
        submitted = client.post(task_path + "/confirm", json=command, headers=member)
        assert submitted.status_code == 202 and submitted.json()["submission"]["state"] == "waiting", submitted.text
        with seed._conn() as conn:
            for table in ("audit_rounds", "usage_events"):
                assert conn.execute(f"SELECT COUNT(*) FROM product.{table} WHERE tenant_id=%s", (owner.tenant_id,)).fetchone() == (0,)
        assert feishu_calls == []

        # Connecting a PPAP account is for people of that enterprise only.
        link = client.post("/integrations/meego/connect-link", headers=member).json()["connect_url"]
        path = "/" + link.split("://", 1)[1].split("/", 1)[1]
        client.cookies.set(SESSION_COOKIE, stranger_browser)
        assert client.get(path).status_code == 400
        client.cookies.clear()
        connected = {"Authorization": "Bearer " + connect(client, owner_browser, CUSTOMER_PLUGIN)}
        assert client.get("/integrations/meego/me", headers=connected).json() == {
            "display_name": owner.display_name,
            "meego_name": "飞书项目用户",
            "web_url": seed.settings.canonical_web_url(),
            "identity": "ppap",
        }
        assert client.post("/integrations/meego/connect-link", headers=connected).status_code == 409
        # The member's own session ended with the connection; what they prepared stays in the enterprise.
        assert client.get(item + "/summary", headers=member).status_code == 401
        seen = client.get(task_path, headers=connected)
        assert seen.status_code == 200 and seen.json()["state"] == "pending_confirm"

        # Withdrawing the registration ends a session that only the registration admits.
        assert client.delete("/integrations/meego/connection", headers=connected).json() == {"disconnected": True}
        again = client.post("/integrations/meego/session", json=auth).json()
        assert again["identity"] == "meego"
        api.settings.meego_configuration_installations[CUSTOMER_PLUGIN][0].allow_initialized_tab = False
        assert client.get(item + "/summary", headers={"Authorization": "Bearer " + again["token"]}).status_code == 401


def test_a_members_submission_is_accepted_only_under_the_enterprises_approval(auth_store_factory, monkeypatch):
    """#388: the supplier submits, the enterprise that pays approves, and the usage belongs to the approver."""
    from io import BytesIO

    from api.access import object_denied
    from api.notifications import dispatch_approval_notification, dispatch_meego_writeback
    from documents.ai import AIResult
    from openpyxl import Workbook
    from product import build_product_store
    from product.meego_writeback import marker
    from product.rules import install_customer_presets
    from product.seed_standard_suites import install_official_sources
    from product.store import meego_approvals, meego_writebacks
    from product.store.suites import SuiteStore, repository_leaves
    from worker import process_claimed

    host = FieldDefinitionHost()
    host.plugin_token = "c-token"
    host.space_admin = False
    host.files[0]["name"] = "控制计划.xlsx"
    options = [{"label": label, "value": value, "is_disabled": 2} for label, value in (("符合", "opt_pass"), ("不符合", "opt_ng"), ("待审核", "opt_unknown"))]
    host.definitions = [
        {"field_key": "field_files", "field_alias": "ppap_files", "field_type_key": "multi_file", "field_name": "PPAP 资料"},
        {"field_key": "field_ppap", "field_alias": "ppap_conclusion", "field_type_key": "select", "field_name": "PPAP 审核结论", "options": options},
    ]
    host.conclusion = "opt_none"
    eligible = {"enabled": True}
    eligibility_checks = []
    # Whose name each comment was written in, and whom Feishu Project refuses to let write.
    wrote_as, cannot_write = [], set()
    # The test sets the server's writebacks off itself, one at a time.
    monkeypatch.setattr("api.run_meego_writebacks", lambda *args: None)

    def route(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/open_api/comment/create" or (request.method == "PUT" and path.endswith("/work_item/story/42")):
            if request.headers["X-User-Key"] in cannot_write:
                return httpx.Response(403, json={"err_code": 30005})
            if path == "/open_api/comment/create":
                wrote_as.append(request.headers["X-User-Key"])
        if path.endswith("/partner_ai/v1/tenant_ai_items/test-item"):
            eligibility_checks.append(request.headers["Authorization"])
            return httpx.Response(200, json={"code": 0, "data": {"tenant_ai_item": {"enabled": eligible["enabled"], "user_quota": 1000, "ai_package_purchased": True}}})
        if path.endswith("/file/download"):
            workbook = Workbook()
            workbook.active.append(["控制计划", "零件号", "P-1"])
            stream = BytesIO()
            workbook.save(stream)
            workbook.close()
            return httpx.Response(200, content=stream.getvalue(), headers={"Content-Type": "application/octet-stream"})
        return host(request)

    def recognize(operation, **_):
        return AIResult({"document_type": "控制计划"} if operation == "document_classification" else {"part_number": "P-1", "customer": "UAES"})

    seed = auth_store_factory(
        settings_for(
            usage_charge_enabled=True,
            feishu_ai_item_id="test-item",
            git_sha="a" * 40,
            meego_plugins={CUSTOMER_PLUGIN: "customer-secret"},
            meego_configuration_installations={CUSTOMER_PLUGIN: [{"meego_tenant_key": host.tenant, "project_key": "A", "ppap_tenant_key": host.enterprise, "allow_initialized_tab": True}]},
            current_tenant_allowlist=host.enterprise,
        )
    )
    api = build_product_store(seed.settings, objects=seed.objects, role="api")
    worker = build_product_store(seed.settings, objects=seed.objects, role="worker")
    first, first_browser = feishu_login(api, host.enterprise, "first")
    second, second_browser = feishu_login(api, host.enterprise, "second")
    suites = SuiteStore(seed.settings, seed.objects, role="migrator")
    leaves = repository_leaves()
    plan = leaves["UAES:U08"]
    install_official_sources(suites, [plan, *(leaves[key] for key in plan.related_suite_keys)])
    with seed._conn() as conn:
        install_customer_presets(conn, first.tenant_id)

    supplier_key, first_key, second_key, peer_key = host.user_key, *(str(uuid.uuid4().int)[:19] for _ in range(3))
    # Everyone here has the work item; what each may do with it is the subject.
    host.others = {supplier_key, first_key, second_key, peer_key}
    auth = {"code": "good-code", "plugin_id": CUSTOMER_PLUGIN}
    item = "/integrations/meego/work-items/A/story/42"
    approvals = "/integrations/meego/spaces/A/approvals"

    def counts():
        with seed._conn() as conn:
            rounds = conn.execute("SELECT COUNT(*) FROM product.audit_rounds WHERE tenant_id=%s", (first.tenant_id,)).fetchone()[0]
            usage = conn.execute("SELECT user_id::text, SUM(consumed_points) FROM product.usage_events WHERE tenant_id=%s GROUP BY 1", (first.tenant_id,)).fetchall()
        return rounds, dict(usage)

    with httpx.Client(transport=httpx.MockTransport(route)) as http, TestClient(create_app(api.settings, auth_store=api, http=http)) as client:

        def acting(user_key):
            host.user_key = user_key

        def submit(task_path, headers, request_id=None):
            task = client.get(task_path, headers=headers).json()
            assert task["state"] == "pending_confirm" and task["confirmation_basis_digest"], task
            command = {"expected_revision": task["input_revision"], "expected_confirmation_basis_digest": task["confirmation_basis_digest"], "request_id": request_id or str(uuid.uuid4())}
            return client.post(task_path + "/confirm", json=command, headers=headers)

        def finish(round_id):
            job = worker.claim_job("complete")
            assert job.kind == "audit" and job.round_id == round_id
            assert worker.complete_job(job, "complete", {"findings": [], "coverage": {}}, "succeeded")
            # The round ends when its reports do. Here none can be made; the Worker that says so queues the writeback.
            while (report := worker.claim_job("report")) is not None:
                assert report.kind == "report_pdf"
                assert worker.complete_job(report, "report", {"error": "report_pdf_failed"}, "failed")

        def write_back():
            """The server's due writebacks, as the API process carries them out; how each ended."""
            while dispatch_meego_writeback(api, client.app.state.write_meego_round, "writer"):
                pass
            with seed._conn() as conn:
                return {payload["round_id"]: (status, result) for payload, status, result in conn.execute("SELECT payload, status, result FROM engine.jobs WHERE kind='meego_writeback'").fetchall()}

        # The supplier prepares and submits with the Feishu Project identity alone.
        entered = client.post("/integrations/meego/session", json=auth).json()
        assert entered["identity"] == "meego"
        supplier = {"Authorization": "Bearer " + entered["token"]}
        imported = client.post(
            "/integrations/meego/files/import", json={"request_id": str(uuid.uuid4()), "project_key": "A", "work_item_type_key": "story", "work_item_id": "42", "uid": FILE_UID}, headers=supplier
        )
        assert imported.status_code == 201, imported.text
        version = imported.json()
        validation_id = str(uuid.uuid4())
        assert client.post("/file-validations", json={"request_id": validation_id, "source_file_id": version["file_id"], "source_file_version_id": version["id"]}, headers=supplier).status_code == 202
        process_claimed(worker, worker.claim_job("validate"), "validate")
        file = {"file_version_id": version["id"], "validation_id": validation_id, "selection": "selected", "removal_reason": None}
        # A colleague of the supplier's prepared the work item's audit first and left it unsubmitted. That does not
        # hold the work item: whoever has it may prepare their own, and the one submitted takes the other's place.
        acting(peer_key)
        peer = {"Authorization": "Bearer " + client.post("/integrations/meego/session", json=auth).json()["token"]}
        left = client.post(item + "/tasks", json={"request_id": str(uuid.uuid4()), "customer_preference": "UAES", "files": [file]}, headers=peer)
        assert left.status_code == 202, left.text
        process_claimed(worker, worker.claim_job("match-left"), "match-left", rule_ai=recognize)
        again = client.post(item + "/tasks", json={"request_id": str(uuid.uuid4()), "customer_preference": "UAES", "files": [file]}, headers=peer)
        assert (again.status_code, again.json()["task_id"]) == (409, left.json()["id"]), again.text
        acting(supplier_key)
        created = client.post(item + "/tasks", json={"request_id": str(uuid.uuid4()), "customer_preference": "UAES", "files": [file]}, headers=supplier)
        assert created.status_code == 202, created.text
        task_path = "/audit-tasks/" + created.json()["id"]
        process_claimed(worker, worker.claim_job("match-original"), "match-original", rule_ai=recognize)

        waiting = submit(task_path, supplier)
        assert waiting.status_code == 202, waiting.text
        closed = client.get("/audit-tasks/" + left.json()["id"], headers=supplier).json()
        assert (closed["state"], closed["completion_reason"], closed["round_id"]) == ("completed", "replaced", None), closed
        assert client.get(item + "/summary", headers=supplier).json()["active"]["id"] == created.json()["id"]
        replaced = waiting.json()["submission"]
        assert (replaced["state"], replaced["target_count"], replaced["points"]) == ("waiting", 1, 500)
        # Submitting again replaces what waits; repeating a request changes nothing.
        request_id = str(uuid.uuid4())
        for _ in range(2):
            again = submit(task_path, supplier, request_id)
            assert again.status_code == 202 and again.json()["submission"]["id"] == request_id
        with seed._conn() as conn:
            states = conn.execute("SELECT id::text, state FROM product.meego_submissions WHERE tenant_id=%s", (first.tenant_id,)).fetchall()
        assert dict(states) == {replaced["id"]: "replaced", request_id: "waiting"}
        assert counts() == (0, {}) and eligibility_checks == []
        assert client.get(item + "/summary", headers=supplier).json()["active"]["submission"]["state"] == "waiting"
        assert client.get(item + "/tasks/" + created.json()["id"], headers=supplier).json()["task"]["submission"]["id"] == request_id
        # Whoever cannot approve sees no submission and decides nothing.
        assert client.get(approvals, headers=supplier).status_code == 403
        assert client.post(approvals, json={"scope": "space"}, headers=supplier).status_code == 403
        assert counts() == (0, {})

        # A person of the enterprise with their own PPAP account sees what waits.
        acting(first_key)
        approver = {"Authorization": "Bearer " + connect(client, first_browser, CUSTOMER_PLUGIN)}
        listed = client.get(approvals, headers=approver)
        assert listed.status_code == 200, listed.text
        assert listed.json()["approvals"] == [] and listed.json()["waiting_points"] == 500
        (row,) = listed.json()["waiting"]
        assert (row["id"], row["work_item"], row["submitted_by"], row["ordinal"], row["points"]) == (request_id, "A/story/42", "飞书项目用户", 1, 500)
        assert (row["work_item_name"], row["previous_conclusion"]) == ("PPAP 交付", None) and row["work_item_url"].endswith("/A/story/detail/42")
        # Nobody of the enterprise had connected here when it was submitted: there was no one to tell.
        assert meego_approvals.claim_notice(api, "test-notifier") is None
        assert client.get(approvals.replace("/A/", "/B/"), headers=approver).status_code == 403
        assert client.post(approvals, json={"scope": "work_item", "target": "B/story/42"}, headers=approver).status_code == 400
        assert client.post(approvals, json={"scope": "space", "max_audits": 0}, headers=approver).status_code == 400

        # Eligibility is confirmed with the approver's own Feishu authorization, at approval.
        eligible["enabled"] = False
        refused = client.post(approvals, json={"scope": "submission", "target": request_id}, headers=approver)
        assert refused.status_code == 409 and refused.json() == {"error": "usage_ai_disabled"}
        assert eligibility_checks == ["Bearer user-access-first"] and counts() == (0, {})
        eligible["enabled"] = True

        # One submission: accepted as submitted, the supplier away; the usage is the approver's.
        approved = client.post(approvals, json={"scope": "submission", "target": request_id}, headers=approver)
        assert approved.status_code == 201, approved.text
        assert approved.json()["waiting"] == [] and approved.json()["approval"]["approved_by"] == first.display_name
        assert (approved.json()["approval"]["scope"], approved.json()["approval"]["used_audits"]) == ("submission", 1)
        # Spent by the audit it started: nothing of it is left in force.
        assert approved.json()["approvals"] == []
        assert counts() == (1, {first.user_id: 500})
        checks = len(eligibility_checks)
        acting(supplier_key)
        task = client.get(task_path, headers=supplier).json()
        assert task["acceptance"]["state"] == "accepted" and task["creator"]["mine"], task
        round_one = task["round_id"]
        with seed._conn() as conn:
            assert conn.execute("SELECT i.provider FROM product.audit_rounds r JOIN product.identities i ON i.user_id=r.created_by WHERE r.id=%s", (round_one,)).fetchone() == ("meego",)
            assert conn.execute("SELECT state, round_id::text FROM product.meego_submissions WHERE id=%s", (request_id,)).fetchone() == ("accepted", round_one)
        # A repeated request is the same acceptance.
        assert submit_again(client, task_path, supplier, request_id, task) == round_one
        assert counts() == (1, {first.user_id: 500})
        # While the round is audited nothing takes its place: a second submission of the work item is not accepted.
        early = client.post("/audit-tasks", json={"request_id": str(uuid.uuid4()), "predecessor_id": round_one, "customer_preference": "UAES", "files": [file]}, headers=supplier)
        assert early.status_code == 409 and early.json()["error"] == "reaudit_source_not_finished", early.text
        finish(round_one)

        # The round goes back to the work item with nobody there, in the approver's name; the comment says whose
        # submission and whose approval it was, so the approver is not taken for its author.
        assert host.comments == [] and write_back()[round_one][0] == "succeeded"
        (comment,) = host.comments
        assert marker(round_one) in comment and "由 PPAP 写回。提交人：飞书项目用户；批准人：" + first.display_name in comment
        assert wrote_as == [first_key] and host.conclusion == "opt_unknown"
        assert write_back()[round_one][1]["written_as"] == first.user_id
        # The result is the enterprise's to review and the server's to write: the supplier who submitted does neither.
        acting(supplier_key)
        for method, path, body in (
            ("PUT", f"/rounds/{round_one}/reviews", {"item_key": "x", "judgment": "confirm", "rationale": "", "next_step": "", "version": 0}),
            ("PUT", f"/rounds/{round_one}/review-hints", {"item_key": "x", "action": "dismiss"}),
            (
                "POST",
                f"/audit-rounds/{round_one}/fact-answers",
                {"operation_id": str(uuid.uuid4()), "expected_revision": 0, "file_version_id": version["id"], "field": "x", "expected_question_fingerprint": "a" * 64, "value": True},
            ),
            ("POST", f"/integrations/meego/rounds/{round_one}/writeback", None),
            ("POST", f"/integrations/meego/rounds/{round_one}/release", {"reason": "客户已接受"}),
        ):
            assert client.request(method, path, json=body, headers=supplier).status_code == 403, path
        assert client.get(item + "/tasks/" + created.json()["id"], headers=supplier).json()["task"]["can_review"] is False
        acting(first_key)
        assert client.get(task_path, headers=approver).json()["can_review"] is True
        # A person of the enterprise who did not start the round may review it (the synthetic round has no item to review).
        assert object_denied(api, first, round_one, review=True) is None and object_denied(api, first, round_one, modify=True) is not None
        again = client.post(f"/integrations/meego/rounds/{round_one}/writeback", headers=approver)
        assert again.status_code == 200 and again.json()["state"] == "already_written" and len(host.comments) == 1, again.text

        def resubmit(previous):
            acting(supplier_key)
            started = client.post("/audit-tasks", json={"request_id": str(uuid.uuid4()), "predecessor_id": previous, "customer_preference": "UAES", "files": [file]}, headers=supplier)
            assert started.status_code == 202, started.text
            process_claimed(worker, worker.claim_job("match-reaudit"), "match-reaudit", rule_ai=recognize)
            path = "/audit-tasks/" + started.json()["id"]
            return path, submit(path, supplier)

        # The single approval is used: the next submission waits again, and the enterprise's connected people are told once.
        second_path, outcome = resubmit(round_one)
        assert outcome.status_code == 202 and outcome.json()["submission"]["state"] == "waiting", outcome.text
        assert counts() == (1, {first.user_id: 500})
        # The notice is the API's to send: an audit Worker never takes it.
        assert worker.claim_job("not-a-notifier") is None
        delivered = []

        def feishu(request):
            delivered.append(json.loads(request.content))
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_waiting"}})

        monkeypatch.setattr("api.notifications.tenant_access_token", lambda *args: "tenant-token")
        notifying = api.settings.model_copy(update={"feishu_app_secret": "secret", "feishu_notifications_enabled": True})
        with httpx.Client(transport=httpx.MockTransport(feishu)) as http:
            assert dispatch_approval_notification(api, http, notifying, "notifier")
            assert not dispatch_approval_notification(api, http, notifying, "notifier")
        (message,) = delivered
        # It says how much waits and where to decide, and opens the space.
        assert message["receive_id"] == first.subject
        for said in ("有 1 条审核提交等待批准，共 500 点", "PPAP 交付", "PPAP 批准计划", notifying.meego_base_url.rstrip("/") + "/A"):
            assert said in message["content"], said

        # One work item, up to one audit: what waits is accepted, and the next one waits.
        acting(first_key)
        approved = client.post(approvals, json={"scope": "work_item", "target": "A/story/42", "max_audits": 1}, headers=approver)
        assert approved.status_code == 201 and approved.json()["waiting"] == [], approved.text
        by_work_item = approved.json()["approval"]
        assert (by_work_item["max_audits"], by_work_item["used_audits"], by_work_item["work_item_name"]) == (1, 1, "PPAP 交付")
        assert by_work_item["work_item_url"].endswith("/A/story/detail/42")
        assert counts() == (2, {first.user_id: 1000})
        acting(supplier_key)
        round_two = client.get(second_path, headers=supplier).json()["round_id"]
        finish(round_two)
        # The approver can no longer write on the work item, and nobody else of the enterprise is connected: the
        # result stays in PPAP, where the supplier reads it, until someone who can write opens the work item.
        cannot_write.add(first_key)
        assert write_back()[round_two][1]["state"] == "waiting_writer" and len(host.comments) == 1
        with seed._conn() as conn, conn.transaction():
            conn.execute("UPDATE engine.jobs SET attempt = %s, lease_until = NULL WHERE kind='meego_writeback' AND status='queued'", (meego_writebacks.RETRIES + 1,))
        status, result = write_back()[round_two]
        assert (status, result["state"]) == ("queued", "waiting_writer") and not dispatch_meego_writeback(api, client.app.state.write_meego_round, "writer")
        assert client.get(item + "/summary", headers=supplier).json()["last"]["round_id"] == round_two
        assert write_back()[round_two][1]["state"] == "waiting_writer", "a member opening the work item is nobody to write as"
        third_path, outcome = resubmit(round_two)
        assert outcome.status_code == 202 and outcome.json()["submission"]["state"] == "waiting", outcome.text
        acting(first_key)
        (row,) = client.get(approvals, headers=approver).json()["waiting"]
        # The plan says which submission of the work item this is and how its last audit ended
        # (the synthetic rounds finish without coverage, which stands as no conclusion).
        assert row["ordinal"] == 3 and row["previous_conclusion"] == "UNKNOWN", row
        assert counts() == (2, {first.user_id: 1000})

        # The approval is the enterprise's: another of its people withdraws it and approves the whole space.
        acting(second_key)
        other = {"Authorization": "Bearer " + connect(client, second_browser, CUSTOMER_PLUGIN)}
        withdrawn = client.delete(approvals + "/" + by_work_item["id"], headers=other)
        assert withdrawn.status_code == 200 and withdrawn.json()["approval"]["withdrawn_at"], withdrawn.text
        # The approval of the one submission was spent when that submission was audited.
        assert withdrawn.json()["approvals"] == []
        whole = client.post(approvals, json={"scope": "space"}, headers=other)
        assert whole.status_code == 201 and whole.json()["waiting"] == [], whole.text
        assert whole.json()["approval"]["approved_by"] == second.display_name
        assert counts() == (3, {first.user_id: 1000, second.user_id: 500})
        # The other person of the enterprise opens the work item: the round that waited is written in their name, once.
        assert client.get(item + "/summary", headers=other).status_code == 200
        status, result = write_back()[round_two]
        assert (status, result["state"], result["written_as"]) == ("succeeded", "written", second.user_id), result
        assert wrote_as == [first_key, second_key] and marker(round_two) in host.comments[1]
        assert "批准人：" + first.display_name in host.comments[1]
        # The round now being audited holds the work item: nothing else is accepted for it until it ends.
        acting(supplier_key)
        with seed._conn() as conn, conn.transaction():
            # Keep the Worker off the running audit while the next submission is prepared.
            conn.execute("UPDATE engine.jobs SET lease_until = now() + interval '1 hour' WHERE kind='audit' AND status='queued'")
        _, outcome = resubmit(round_two)
        assert outcome.status_code == 409 and outcome.json()["error"] == "work_item_audit_in_progress", outcome.text
        with seed._conn() as conn, conn.transaction():
            conn.execute("UPDATE engine.jobs SET lease_until = NULL WHERE kind='audit' AND status='queued'")
        assert counts() == (3, {first.user_id: 1000, second.user_id: 500})
        acting(second_key)

        # Under the space's approval a submission is accepted at once, though the approver's PPAP connection has ended.
        assert client.delete("/integrations/meego/connection", headers=other).json() == {"disconnected": True}
        acting(supplier_key)
        round_three = client.get(third_path, headers=supplier).json()["round_id"]
        finish(round_three)
        fourth_path, outcome = resubmit(round_three)
        assert outcome.status_code == 201 and outcome.json()["acceptance"]["state"] == "accepted", outcome.text
        assert counts() == (4, {first.user_id: 1000, second.user_id: 1000})
        assert len(eligibility_checks) == checks + 2
        finish(outcome.json()["round_id"])

        # Withdrawn, nothing more is accepted.
        acting(first_key)
        space_approval = next(entry for entry in client.get(approvals, headers=approver).json()["approvals"] if entry["scope"] == "space")
        assert client.delete(approvals + "/" + space_approval["id"], headers=approver).status_code == 200
        _, outcome = resubmit(outcome.json()["round_id"])
        assert outcome.status_code == 202 and outcome.json()["submission"]["state"] == "waiting", outcome.text
        assert counts() == (4, {first.user_id: 1000, second.user_id: 1000})


def submit_again(client, task_path, headers, request_id, task) -> str:
    command = {"expected_revision": task["input_revision"], "expected_confirmation_basis_digest": task["confirmation_basis_digest"], "request_id": request_id}
    replay = client.post(task_path + "/confirm", json=command, headers=headers)
    assert replay.status_code == 201, replay.text
    return replay.json()["round_id"]


def test_install_config_is_scoped_to_feishu_admin_and_one_enabled_type_without_ppap_binding(auth_store_factory):
    host = FieldDefinitionHost()
    store = auth_store_factory(settings_for(), reset=False, role="api")
    path = "/integrations/meego/configuration"
    auth = {"code": "good-code", "project_key": "A"}
    apply = {**auth, "work_item_type_key": "story", "apply": True}
    with httpx.Client(transport=httpx.MockTransport(host)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        host.user_status = "initialized"
        assert client.post(path, json=apply).status_code == 401 and not host.writes
        host.user_status = "activated"
        assert client.post(path, json={**apply, "code": "bad"}).status_code == 401
        assert client.post(path, json={**apply, "project_key": "B", "user_key": "fake-admin"}).status_code == 403
        assert client.post(path, json={**apply, "plugin_id": "MII_UNKNOWN"}).status_code == 403
        assert client.post(path, json={**auth, "apply": True}).status_code == 400
        for kind in ("retired", "not-in-A", "../issue"):
            assert client.post(path, json={**apply, "work_item_type_key": kind}).status_code == 400
        index = client.post(path, json=auth).json()
        assert index["work_item_type_key"] is None and [t["key"] for t in index["types"]] == ["story", "issue"]
        assert host.scope_reads == []
        preview = client.post(path, json={**auth, "work_item_type_key": "story"}).json()
        assert [f["state"] for f in preview["fields"]] == ["missing"] * 3 and not host.writes
        # The feature neither needs an existing personal connection nor creates one to configure a space.
        assert not index.get("connect_url") and client.get("/integrations/meego/me").status_code == 401


def test_configure_field_reconciles_lost_reply_and_partial_failure_then_real_consumers_use_the_readback(auth_store_factory):
    from product.meego import work_item
    from product.meego_writeback import conclusion_option

    host = FieldDefinitionHost()
    store = auth_store_factory(settings_for(), reset=False, role="api")
    path = "/integrations/meego/configuration"
    command = {"code": "good-code", "project_key": "A", "work_item_type_key": "story", "apply": True}
    with httpx.Client(transport=httpx.MockTransport(host)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        host.lose_ack = True
        host.reject_alias = "ppap_conclusion"
        first = client.post(path, json=command).json()
        assert [f["state"] for f in first["fields"]] == ["ready", "failed", "ready"]
        assert first["layout_verified"] is False
        host.lose_ack, host.reject_alias = False, ""
        second = client.post(path, json=command).json()
        assert [f["state"] for f in second["fields"]] == ["ready", "created", "ready"]
        assert {f["field_alias"] for f in host.definitions} == {"ppap_files", "ppap_conclusion", "ppap_reports"}
        assert [f["field_alias"] for f in host.writes] == ["ppap_files", "ppap_conclusion", "ppap_reports", "ppap_conclusion"]
        assert all(f["state"] == "ready" for f in client.post(path, json=command).json()["fields"])
        assert len(host.writes) == 4

        # Feed those actual definitions and generated IDs to the ordinary intake/writeback client.
        adapter = MeegoClient(http, store.settings)
        item = work_item("A", "story", "42")
        sources = adapter.material_field(host.user_key, item)
        report = adapter.report_field(host.user_key, item)
        field, options = adapter.conclusion_field(host.user_key, item)
        assert (sources, field, report) == ("field_1", "field_3", "field_2")
        assert conclusion_option(options, "UNKNOWN") == ("尚有未确定项", "703")
        host.definitions.append({"field_key": "other_field", "field_alias": "invoice_files", "field_name": "其他业务附件", "field_type_key": "multi_file"})
        host.metadata_only_files = True
        package = adapter.work_item_files(host.user_key, item)
        assert package["attachment_field_keys"] == [sources] and [f["name"] for f in package["files"]] == ["ppap_files.pdf"]


def test_field_setup_preserves_incompatible_customer_fields_and_does_not_claim_their_attachments(auth_store_factory):
    from product.meego import work_item

    host = FieldDefinitionHost()
    host.definitions = [
        {"field_key": "customer", "field_name": "PPAP 资料", "field_alias": "ppap_reports", "field_type_key": "multi_file"},
        {"field_key": "invoice", "field_name": "财务附件", "field_alias": "invoice_files", "field_type_key": "multi_file"},
    ]
    store = auth_store_factory(settings_for(), reset=False, role="api")
    command = {"code": "good-code", "project_key": "A", "work_item_type_key": "story", "apply": True}
    with httpx.Client(transport=httpx.MockTransport(host)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client:
        plan = client.post("/integrations/meego/configuration", json=command).json()
        assert [f["state"] for f in plan["fields"]] == ["conflict", "created", "conflict"]
        assert [w["field_alias"] for w in host.writes] == ["ppap_conclusion"]
        adapter = MeegoClient(http, store.settings)
        item = work_item("A", "story", "42")
        assert adapter.material_field(host.user_key, item) is adapter.report_field(host.user_key, item) is None
        host.metadata_only_files = True
        assert adapter.work_item_files(host.user_key, item)["files"] == []


def test_simultaneous_admins_create_one_copy_of_each_field(auth_store_factory):
    host = FieldDefinitionHost()
    host.create_barrier = Barrier(2)
    store = auth_store_factory(settings_for(), reset=False, role="api")
    command = {"code": "good-code", "project_key": "A", "work_item_type_key": "story", "apply": True}
    with httpx.Client(transport=httpx.MockTransport(host)) as http, TestClient(create_app(store.settings, auth_store=store, http=http)) as client, ThreadPoolExecutor(max_workers=2) as pool:
        answers = list(pool.map(lambda _: client.post("/integrations/meego/configuration", json=command), range(2)))
        assert all(a.status_code == 200 and all(r["state"] in ("ready", "created") for r in a.json()["fields"]) for a in answers)
        assert len(host.definitions) == 3 and len({r["field_alias"] for r in host.definitions}) == 3
