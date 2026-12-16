"""The tools against an in-memory Product API: what a client is told at each point of an audit."""

import asyncio
import json
import re
from types import SimpleNamespace
from uuid import uuid4

from api import create_app
from api.mcp_clarification import ClarificationRuntime
from api.mcp_gateway import Reply
from api.mcp_runtime import TaskRuntime
from api.mcp_tools import register_tools
from api.signing import is_signing
from fastapi.routing import APIRoute
from fastmcp import Client, FastMCP
from product.mcp import SCOPES, McpError, fingerprint
from product.settings import Settings
from product.workflow import task_id_for
from starlette.routing import Match

TOOLS = {
    "find_submissions",
    "prepare_audit",
    "prepare_rule_clarification",
    "get_rulebook",
    "get_rule_questions",
    "answer_rule_question",
    "get_task",
    "get_issue",
    "resolve_issue",
    "confirm_audit",
    "get_results",
    "get_finding",
    "record_review",
    "publish_report",
    "sign_round",
    "find_audits",
    "get_operation",
    "get_account",
}


def response(status, value):
    return SimpleNamespace(status_code=status, is_success=status < 300, json=lambda: value)


class Product:
    """A Feishu folder, its imports and checks, and the one audit task they become."""

    def __init__(self, *names, failing=()):
        self.folder = [{"token": "tok-" + name, "name": name, "type": "file"} for name in names]
        self.failing = set(failing)
        self.inside = {}  # a subfolder's token -> what it holds
        self.round = {"id": "round-1", "findings": [{"item_key": "k1", "status": "NG", "item": "须有零件号", "suggestions": "缺零件号", "locator": {"filename": "a.xlsx"}}]}
        self.audit = None
        self.imports = 0
        self.outcome = {"state": "proposed"}  # what the person did with a proposal, in the Web
        # Where the round's signoff stands, as GET /rounds/{id}/signoff says (#357).
        self.signoff = {"state": "unsigned", "signed_at": None, "signer": None, "signed": None, "current": None, "can_sign": True, "unavailable": None, "history": []}
        self.operations = {}
        self.settings = Settings()

    # -- the gateway's surface --

    async def request(self, actor, method, path, *, body=None, params=None, **_):
        if (method, path) == ("GET", "/integrations/feishu/files"):
            return response(200, {"files": self.inside.get(params["folder_token"], self.folder)})
        if path == "/integrations/feishu/files/import":
            name = body["file_token"].removeprefix("tok-")
            if name in self.failing:
                return response(502, {"error": "feishu_download_failed"})
            self.imports += 1
            return response(201, {"file_id": "file-" + name, "id": "ver-" + name, "status": "ready", "sha256": "sha-" + name, "original_filename": name, "byte_size": 1})
        if (method, path) == ("POST", "/file-validations"):
            return response(201, {"id": "check-" + body["source_file_version_id"]})
        if method == "GET" and path.startswith("/file-validations/"):
            return response(200, {"status": "succeeded", "result": {"state": "valid", "reasons": []}})
        if (method, path) == ("POST", "/audit-tasks"):
            rows = [
                {
                    "file": {"id": f["file_version_id"], "file_id": "file", "original_filename": f["file_version_id"].removeprefix("ver-"), "sha256": "s"},
                    "selection": f["selection"],
                    "removal_reason": f["removal_reason"],
                    "validation_id": f["validation_id"],
                    "validation": {"state": "valid", "reasons": []},
                    "match": {"state": "matched", "rule": {"id": "rule", "title": "控制计划要求"}, "document_type": "控制计划"},
                }
                for f in body["files"]
            ]
            revision = body["expected_revision"] + 1 if "task_id" in body else 0
            selected = [row["file"]["id"] for row in rows if row["selection"] == "selected"]
            self.audit = {
                "id": body.get("task_id") or body["request_id"],
                "number": "A-1",
                "state": "pending_confirm",
                "files": rows,
                "input_revision": revision,
                "customer_preference": body["customer_preference"],
                "deep_mode": False,
                "estimated_points": len(selected),
                "confirmation_basis_digest": "quote-" + fingerprint(selected)[:8],
                "confirmation_scope": {"target_file_version_ids": selected, "reference_file_version_ids": []},
                "creator": {"mine": True},
            }
            return response(202, self.audit)
        if method == "GET" and self.audit and path == f"/audit-tasks/{self.audit['id']}/precheck":
            return response(200, {"conclusion": "pass", "warnings": [], "blocks": []})
        if method == "GET" and self.audit and path == "/audit-tasks/" + self.audit["id"]:
            return response(200, self.audit)
        if method == "GET" and path == "/rounds/round-1":
            return response(200, self.round if (params or {}).get("read_view") == "true" else {k: v for k, v in self.round.items() if k != "read_view"})
        if method == "GET" and path == "/rounds/round-1/reviews/history":
            return response(200, {"versions": []})
        if method == "GET" and path == "/rounds/round-1/signoff":
            return response(200, self.signoff)
        return response(404, {"error": "missing"})

    async def get(self, actor, scope, path, *, params=None):
        found = await self.request(actor, "GET", path, params=params)
        if not found.is_success:
            raise McpError(found.json().get("error", "business_request_failed"), found.status_code)
        return found.json()

    async def write(self, actor, scope, tool, rid, method, path, body, *, probes, params=None, result_path=None):
        arguments = {"method": method, "path": path, "body": body, "probes": probes}
        if params:
            arguments["params"] = params
        recorded = self.operations.setdefault(rid, {"tool": tool, "state": "ready", "arguments": arguments, "required_scope": scope, "request_id": rid})
        if recorded["arguments"] != arguments:
            raise McpError("request_conflict", 409)
        recorded["state"] = "succeeded"
        return Reply(status="ok", data={}, request_id=rid)

    async def propose(self, actor, scope, tool, rid, method, path, *, page, request, probes):
        arguments = {"method": method, "path": path, "page": page, "request": request, "probes": probes}
        recorded = self.operations.setdefault(rid, {"id": "op-" + rid, "tool": tool, "state": "proposed", "arguments": arguments, "required_scope": scope, "request_id": rid})
        return await self.operation_reply(actor, recorded)

    async def operation_reply(self, actor, operation):
        """What became of a write or a proposal, read back without doing it again."""
        if operation["state"] == "proposed":
            outcome = self.outcome
            if outcome["state"] == "succeeded":
                return Reply(status="ok", request_id=operation["request_id"])
            if outcome["state"] == "declined":
                return Reply(status="denied", error=outcome.get("reason"), request_id=operation["request_id"])
            url = "https://ppap.example" + operation["arguments"]["page"] + "?intent=" + operation["id"]
            return Reply(status="confirmation_required", error=outcome.get("error"), request_id=operation["request_id"], confirmation_url=url)
        if operation["state"] == "succeeded":
            return Reply(status="ok", data={}, request_id=operation["request_id"])
        return Reply(status="error", error=operation["error"], request_id=operation["request_id"])

    def start(self):
        """The person starts the proposed audit on the task page."""
        self.audit["state"] = "reviewing"
        self.outcome = {"state": "succeeded"}

    @property
    def store(self):
        def operation(actor, rid):
            if rid not in self.operations:
                raise McpError("operation_not_found", 404)
            return self.operations[rid]

        return SimpleNamespace(settings=self.settings, operation=operation)


class Workflows:
    """The durable task rows: created once per request, changed only on the revision that was read."""

    def __init__(self):
        self.rows = {}

    def create(self, principal, task_id, request, state):
        row = self.rows.setdefault(task_id, {"id": task_id, "revision": 0, "state": state, "request": fingerprint(request), "mine": True})
        if row["request"] != fingerprint(request):
            raise McpError("request_conflict", 409)
        return row

    def load(self, principal, task_id):
        return self.rows.get(task_id)

    def save(self, principal, task_id, revision, state):
        row = self.rows[task_id]
        if row["revision"] != revision:
            return False
        row.update(revision=revision + 1, state=state)
        return True

    def open_shared(self, principal, task_id, state):
        return self.create(principal, task_id, {}, state)

    def by_source(self, principal, source_ref, limit=5):
        return [{"task_id": key} for key, row in self.rows.items() if row["state"]["source"]["token"] == source_ref]


class World:
    def __init__(self, *names, failing=(), scopes=frozenset(SCOPES)):
        self.product = Product(*names, failing=failing)
        self.runtime = TaskRuntime(self.product, Workflows())
        self.runtime.foreground, self.runtime.poll = 2.0, 0.01
        self.scopes = scopes

    def call(self, tool, **arguments):
        def require(scope):
            if scope not in self.scopes:
                raise McpError("insufficient_scope", 403, missing_scope=scope)

        actor = SimpleNamespace(session=SimpleNamespace(principal=SimpleNamespace(user_id="u", tenant_id="t", tenant_key="t", subject="u")), scopes=self.scopes, require=require)

        async def authority():
            return actor

        async def run():
            server = FastMCP("tools")
            register_tools(server, self.product, authority, self.runtime, ClarificationRuntime(self.runtime))
            async with Client(server) as client:
                if tool == "tools":
                    return {t.name for t in await client.list_tools()}
                return (await client.call_tool(tool, arguments)).structured_content

        return asyncio.run(run())


def test_the_tools_are_commands_and_queries_on_a_task_and_none_moves_bytes():
    assert World().call("tools") == TOOLS


def test_a_folder_link_becomes_a_priced_audit_without_the_client_sequencing_anything():
    world = World("控制计划.xlsx", "PFMEA.xlsx")
    ask = str(uuid4())
    task = task_id_for("u", ask)
    out = world.call("prepare_audit", request_id=ask, source="https://x.feishu.cn/drive/folder/fld1", customer="UAES")
    assert out["task_id"] == task and out["result"]["phase"] == "ready_to_confirm"
    assert [stage["state"] for stage in out["result"]["stages"]] == ["completed"] * 6
    assert out["result"]["files"]["total"] == 2 and out["result"]["quote"]["points"] == 2
    assert out["next"]["kind"] == "user_action" and out["next"]["then"]["tool"] == "confirm_audit"
    # The same request again is the same task, with nothing imported twice; another request under its ID is refused.
    assert world.call("prepare_audit", request_id=ask, source="https://x.feishu.cn/drive/folder/fld1", customer="UAES")["result"]["phase"] == "ready_to_confirm"
    assert world.product.imports == 2
    conflict = world.call("prepare_audit", request_id=ask, source="https://x.feishu.cn/drive/folder/other", customer="UAES")["next"]
    assert (conflict["kind"], conflict["strategy"], conflict["reason"]) == ("recover", "new_request_id", "request_conflict") and "新的随机 UUID" in conflict["message"]
    assert world.call("find_submissions", folder="fld1")["result"]["audits_from_this_folder"] == [{"task_id": task}]


def test_a_failed_file_is_an_issue_with_its_own_choices_and_the_rest_is_kept():
    world = World("a.xlsx", "b.xlsx", "c.xlsx", failing={"c.xlsx"})
    ask = str(uuid4())
    task = task_id_for("u", ask)
    out = world.call("prepare_audit", request_id=ask, source="fld1", customer="UAES")
    assert out["result"]["phase"] == "awaiting_decision" and out["result"]["stages"][1] == {"stage": "ingest", "state": "partial", "total": 3, "imported": 2, "failed": 1, "excluded": 0}
    (issue,) = [i for i in out["issues"] if i["code"] != "SOURCES"]
    assert issue["code"] == "IMPORT_FAILED" and out["next"]["issue_id"] == issue["id"]
    assert world.call("get_issue", task_id=task, issue_id=issue["id"])["result"]["allowed_actions"] == issue["allowed_actions"]

    stale = world.call("resolve_issue", task_id=task, issue_id=issue["id"], action_id="exclude", expected_revision=0, request_id=str(uuid4()))
    assert stale["next"] == {"kind": "call_tool", "tool": "get_task", "arguments": {"task_id": task}, "reason": "stale_revision"}
    refused = world.call("resolve_issue", task_id=task, issue_id=issue["id"], action_id="mark_pass", expected_revision=out["task_revision"], request_id=str(uuid4()))
    assert refused["next"]["reason"] == "action_not_allowed"

    decision = {"task_id": task, "issue_id": issue["id"], "action_id": "exclude", "expected_revision": out["task_revision"], "request_id": str(uuid4())}
    done = world.call("resolve_issue", **decision)
    assert done["result"]["phase"] == "ready_to_confirm" and [i["code"] for i in done["issues"]] == ["SOURCES"] and done["result"]["quote"]["files_to_audit"] == 2
    assert world.call("resolve_issue", **decision)["result"]["phase"] == "ready_to_confirm"


def test_starting_is_proposed_on_the_agreed_quote_and_done_by_the_user_in_the_web():
    world = World("a.xlsx")
    ask = str(uuid4())
    task = task_id_for("u", ask)
    quote = world.call("prepare_audit", request_id=ask, source="fld1", customer="UAES")["result"]["quote"]["quote_id"]
    assert world.call("confirm_audit", task_id=task, quote_id="an-older-quote", request_id=str(uuid4()))["next"]["reason"] == "quote_changed"

    request = str(uuid4())
    asked = world.call("confirm_audit", task_id=task, quote_id=quote, request_id=request)
    assert asked["next"]["kind"] == "user_action" and asked["next"]["action_id"] == "complete_in_web"
    assert asked["next"]["url"] == f"https://ppap.example/tasks/{task}?intent=op-{request}"
    assert asked["next"]["then"] == {"tool": "confirm_audit", "arguments": {"task_id": task, "quote_id": quote, "request_id": request, "notify_when_done": None}}
    assert world.product.audit["state"] == "pending_confirm"  # proposing starts nothing
    # The same request_id with another quote is not a second proposal.
    assert world.call("confirm_audit", task_id=task, quote_id="another", request_id=request)["next"]["reason"] == "request_conflict"
    world.product.start()
    started = world.call("confirm_audit", task_id=task, quote_id=quote, request_id=request)
    assert started["result"]["phase"] == "auditing" and started["next"]["kind"] == "wait"
    early = world.call("get_results", task_id=task)["next"]
    assert early["kind"] == "wait" and early["observe_with"] == "get_task" and early["reason"] == "results_not_ready"


def test_a_proposal_the_user_declined_or_could_not_complete_says_so():
    world = World("a.xlsx")
    ask = str(uuid4())
    task = task_id_for("u", ask)
    quote = world.call("prepare_audit", request_id=ask, source="fld1", customer="UAES")["result"]["quote"]["quote_id"]
    request = str(uuid4())
    asked = world.call("confirm_audit", task_id=task, quote_id=quote, request_id=request)
    world.product.outcome = {"state": "failed", "error": "task_revision_conflict"}
    tried = world.call("confirm_audit", task_id=task, quote_id=quote, request_id=request)["next"]
    assert tried["url"] == asked["next"]["url"] and tried["reason"] == "task_revision_conflict" and "没有完成" in tried["prompt"]
    world.product.outcome = {"state": "declined", "reason": "先等供应商补件"}
    said = world.call("get_operation", request_id=request)["next"]
    assert said["action_id"] == "denied_by_user" and said["reason"] == "先等供应商补件"


def test_a_folder_changed_since_it_was_prepared_is_put_to_the_user_before_anything_starts():
    world = World("a.xlsx")
    ask = str(uuid4())
    task = task_id_for("u", ask)
    quote = world.call("prepare_audit", request_id=ask, source="fld1", customer="UAES")["result"]["quote"]["quote_id"]
    world.product.folder.append({"token": "tok-late.xlsx", "name": "late.xlsx", "type": "file"})
    assert world.call("confirm_audit", task_id=task, quote_id=quote, request_id=str(uuid4()))["next"]["reason"] == "source_changed"
    seen = world.call("get_task", task_id=task)
    assert seen["result"]["phase"] == "awaiting_decision" and seen["issues"][0]["code"] == "SOURCE_CHANGED"
    choice = {"task_id": task, "issue_id": seen["issues"][0]["id"], "action_id": "refresh", "expected_revision": seen["task_revision"], "request_id": str(uuid4())}
    fresh = world.call("resolve_issue", **choice)
    assert fresh["result"]["phase"] == "ready_to_confirm" and fresh["result"]["quote"]["files_to_audit"] == 2 and fresh["result"]["quote"]["quote_id"] != quote


def test_what_is_not_a_feishu_link_or_not_permitted_is_said_in_words_the_user_can_act_on():
    world = World("a.xlsx")
    # What only the user can give is asked for, with the call to make again once they have (#349).
    refused = world.call("prepare_audit", request_id=str(uuid4()), source="/Users/me/ppap.xlsx", customer="UAES")["next"]
    assert (refused["kind"], refused["reason"], list(refused["ask"])) == ("user_action", "not_a_feishu_link", ["source"]) and "飞书" in refused["prompt"]
    assert refused["then"]["tool"] == "prepare_audit" and refused["then"]["arguments"]["customer"] == "UAES" and refused["then"]["new_request_id"]
    # Every audit names the rule set the user chose; a company name or "自动识别" is no rule set.
    unchosen = world.call("prepare_audit", request_id=str(uuid4()), source="fld1", customer="自动识别")["next"]
    assert (unchosen["reason"], list(unchosen["ask"])) == ("customer_required", ["customer"]) and "get_account" in unchosen["prompt"]
    limited = World("a.xlsx", scopes=frozenset({"audits:read", "files:read"})).call("prepare_audit", request_id=str(uuid4()), source="fld1", customer="UAES")
    assert limited["next"]["error_code"] == "insufficient_scope" and "「从飞书导入文件」" in limited["next"]["message"] and "重新连接" in limited["next"]["message"]
    assert world.call("get_task", task_id=str(uuid4()))["next"]["error_code"] == "task_not_found"


def test_a_submission_is_read_through_its_subfolders_as_one_audit():
    world = World()
    world.product.folder = [{"token": "fld-all", "name": "测试文件", "type": "folder"}]
    world.product.inside = {
        "fld-all": [{"token": "fld-cp", "name": "10 控制计划", "type": "folder"}, {"token": "fld-msa", "name": "06 测量系统分析评价", "type": "folder"}],
        "fld-cp": [{"token": "tok-cp.pdf", "name": "cp.pdf", "type": "file"}],
        "fld-msa": [{"token": "tok-msa.xls", "name": "msa.xls", "type": "file"}, {"token": "tok-kappa.xlsx", "name": "kappa.xlsx", "type": "file"}],
    }
    out = world.call("prepare_audit", request_id=str(uuid4()), source="fld-root", customer="UAES")
    assert out["result"]["phase"] == "ready_to_confirm" and [i["code"] for i in out["issues"]] == ["SOURCES"] and out["result"]["quote"]["files_to_audit"] == 3
    assert {row["filename"]: row["folder"] for row in out["result"]["files"]["items"]} == {
        "cp.pdf": "测试文件/10 控制计划",
        "msa.xls": "测试文件/06 测量系统分析评价",
        "kappa.xlsx": "测试文件/06 测量系统分析评价",
    }


def test_a_task_that_cannot_be_read_is_an_error_not_a_wait():
    world = World("a.xlsx")
    ask = str(uuid4())
    task = task_id_for("u", ask)
    assert world.call("prepare_audit", request_id=ask, source="fld1", customer="UAES")["result"]["phase"] == "ready_to_confirm"
    original = world.product.request

    async def broken(actor, method, path, **more):
        if method == "GET" and path == "/audit-tasks/" + task:
            return response(500, {"error": "internal_error"})
        return await original(actor, method, path, **more)

    world.product.request = broken
    seen = world.call("get_task", task_id=task)
    assert seen["result"] is None and seen["next"]["kind"] == "recover" and seen["next"]["reason"] == "internal_error"


def test_an_unfinished_audit_offers_no_delivery_and_says_why_before_any_approval():
    world = World("a.xlsx")
    ask = str(uuid4())
    task = task_id_for("u", ask)
    world.call("prepare_audit", request_id=ask, source="fld1", customer="UAES")
    world.product.audit.update(state="completed", round_id="round-1", conclusion="ERROR")
    seen = world.call("get_task", task_id=task)
    assert seen["result"]["phase"] == "completed" and "publish_report" not in {action["tool"] for action in seen["available_actions"]}
    refused = world.call("publish_report", task_id=task, request_id=str(uuid4()))
    assert refused["next"]["error_code"] == "round_has_errors" and "复审" in refused["next"]["message"]
    assert world.product.operations == {}  # nothing was put to the user


def test_finding_audits_lists_what_a_person_scans_for_not_whole_tasks():
    from api.mcp_tools import audit_line

    row = {
        "id": "t1",
        "number": "PPAP-1",
        "state": "completed",
        "created_at": "2026-11-21",
        "creator": {"mine": True},
        "subject": {"customer": "UAES", "part": "磁性罩"},
        "result_counts": {"NG": 3},
        "files": [{"file": {"original_filename": n}, "selection": "selected"} for n in ("a", "b", "c", "d")] + [{"file": {"original_filename": "x"}, "selection": "removed"}],
        "input_revision": 4,
    }
    line = audit_line(row)
    assert line == {
        "task_id": "t1",
        "number": "PPAP-1",
        "state": "已结束",
        "customer": "UAES",
        "part": "磁性罩",
        "files": 4,
        "first_files": ["a", "b", "c"],
        "result_counts": {"NG": 3},
        "has_execution_error": None,
        "created_at": "2026-11-21",
        "mine": True,
    }


def test_a_review_is_written_at_once_under_the_granted_scope():
    """Reviews are not a signing moment (#355): no browser step, and a replay with the same request writes nothing twice."""
    world = World("a.xlsx")
    ask = str(uuid4())
    task = task_id_for("u", ask)
    world.call("prepare_audit", request_id=ask, source="fld1", customer="UAES")
    world.product.audit.update(state="completed", round_id="round-1", conclusion="NG")
    review = {"task_id": task, "request_id": str(uuid4()), "item_key": "k1", "judgment": "confirm", "rationale": "已核对原件", "next_step": ""}
    assert world.call("record_review", **review)["result"] == {"item_key": "k1", "saved": True}
    assert world.call("record_review", **review)["result"] == {"item_key": "k1", "saved": True}


def test_result_summary_and_finding_share_the_checks_visible_diagnostic_action():
    world = World("a.xlsx")
    request = str(uuid4())
    task = task_id_for("u", request)
    world.call("prepare_audit", request_id=request, source="fld1", customer="UAES")
    world.product.audit.update(state="completed", round_id="round-1", conclusion="NG")
    action = {
        "point_id": "part",
        "kind": "missing_required_field",
        "action_kind": "complete_field",
        "instruction": "在原件中写明件号。",
        "sources": [{"file_version_id": "ver-a.xlsx", "label": "Sheet1!B2"}],
    }
    world.product.round["read_view"] = {"files": [{"audit": {"checks": [{"review_item_key": "k1", "diagnostic_actions": [action]}]}}]}
    summary = world.call("get_results", task_id=task)["result"]["findings"][0]
    assert summary["diagnostic_actions"] == [{k: v for k, v in action.items() if k != "sources"}]
    detail = world.call("get_finding", task_id=task, item_key="k1")["result"]["value"]
    assert detail["diagnostic_actions"] == [action]
    assert summary["status"] == detail["status"] == "NG"

    del world.product.round["read_view"]
    assert "diagnostic_actions" not in world.call("get_results", task_id=task)["result"]["findings"][0]


def test_signing_off_is_proposed_for_the_person_who_ran_the_round_and_done_by_them_in_the_web():
    """#357: sign_round only proposes; the person who ran the round signs it on the task page, and the client reads it back."""
    world = World("a.xlsx")
    ask = str(uuid4())
    task = task_id_for("u", ask)
    world.call("prepare_audit", request_id=ask, source="fld1", customer="UAES")
    world.product.audit.update(state="completed", round_id="round-1", conclusion="NG")
    world.product.round["signoff"] = {"state": "unsigned", "signed_at": None, "signer": None}
    seen = world.call("get_results", task_id=task)
    assert seen["result"]["signoff"]["state"] == "unsigned" and "sign_round" in {action["tool"] for action in seen["available_actions"]}
    # The task itself offers it too, beside the next step.
    assert "sign_round" in {action["tool"] for action in world.call("get_task", task_id=task)["available_actions"]}
    # Not for a round with a technical error.
    world.product.audit.update(conclusion="ERROR")
    assert "sign_round" not in {action["tool"] for action in world.call("get_results", task_id=task)["available_actions"]}
    assert "sign_round" not in {action["tool"] for action in world.call("get_task", task_id=task)["available_actions"]}
    world.product.audit.update(conclusion="NG")

    # Someone else's round is refused before anything is put to the user.
    world.product.signoff.update(can_sign=False, unavailable={"code": "not_creator", "message": "只有发起这一轮审核的人可以签发。"})
    refused = world.call("sign_round", task_id=task, request_id=str(uuid4()))
    assert refused["next"]["kind"] == "blocked" and refused["next"]["error_code"] == "access_denied" and world.product.operations == {}
    # An audit still making its reports is waited on.
    world.product.signoff.update(unavailable={"code": "not_finished", "message": "审核结束、报告生成完后才能签发。"})
    assert world.call("sign_round", task_id=task, request_id=str(uuid4()))["next"]["kind"] == "wait" and world.product.operations == {}
    # A round with a technical error has no whole conclusion: nothing is proposed, and its re-audit is the way on.
    world.product.signoff.update(unavailable={"code": "round_has_errors", "message": "这一轮有技术错误，结论不完整，不能签发。"})
    errored = world.call("sign_round", task_id=task, request_id=str(uuid4()))
    assert errored["next"]["kind"] != "wait" and "复审" in json.dumps(errored["next"], ensure_ascii=False) and world.product.operations == {}

    world.product.signoff.update(can_sign=True, unavailable=None)
    request = str(uuid4())
    asked = world.call("sign_round", task_id=task, request_id=request)
    assert asked["next"]["action_id"] == "complete_in_web" and asked["next"]["url"] == f"https://ppap.example/tasks/{task}?intent=op-{request}"
    proposal = world.product.operations[request]
    assert (proposal["tool"], proposal["arguments"]["method"], proposal["arguments"]["path"]) == ("sign_round", "POST", "/rounds/round-1/signoff")
    assert world.product.signoff["state"] == "unsigned"  # proposing signs nothing
    assert world.call("sign_round", task_id=task, request_id=request)["next"]["url"] == asked["next"]["url"]

    content = {"conclusion": "NG", "files": [{"filename": "a.xlsx", "conclusion": "NG"}], "reviewed_count": 1, "accepted_count": 2}
    world.product.signoff.update(state="signed", signed_at="2026-11-22T06:05:00+00:00", signer={"name": "Alice", "mine": True}, signed=content, can_sign=False)
    world.product.outcome = {"state": "succeeded"}
    done = world.call("sign_round", task_id=task, request_id=request)
    assert done["next"]["kind"] == "done", done
    assert {key: done["result"]["signoff"][key] for key in ("state", "signer", "conclusion", "reviewed_count", "accepted_count")} == {
        "state": "signed",
        "signer": "Alice",
        "conclusion": "NG",
        "reviewed_count": 1,
        "accepted_count": 2,
    }
    # A signed round is read back under a new request; nothing is proposed again.
    again = world.call("sign_round", task_id=task, request_id=str(uuid4()))
    assert again["result"]["signoff"]["state"] == "signed" and len(world.product.operations) == 1


def test_results_list_the_package_report_apart_and_say_how_an_earlier_round_gets_one():
    """#385: the round's package report is listed first and named as such; a round that will never have one lists none;
    one that ended before package reports says that opening its report page makes it, and is not offered for signing."""
    world = World("a.xlsx")
    ask = str(uuid4())
    task = task_id_for("u", ask)
    world.call("prepare_audit", request_id=ask, source="fld1", customer="UAES")
    world.product.audit.update(state="completed", round_id="round-1", conclusion="NG")
    world.product.audit["files"][0]["audit"] = {"conclusion": "NG", "report": {"state": "ready"}}
    world.product.round["signoff"] = {"state": "unsigned", "signed_at": None, "signer": None}
    ready = {"state": "ready", "report_id": "p1", "artifact": {"filename": "PPAP-1-整包审核报告.pdf"}, "reason": None, "backfill_allowed": False}
    world.product.audit["package_report"] = ready
    seen = world.call("get_results", task_id=task)
    assert seen["result"]["reports"] == [
        {"scope": "package", "filename": "PPAP-1-整包审核报告.pdf", "state": "ready"},
        {"scope": "file", "filename": "a.xlsx", "state": "ready"},
    ]
    assert seen["result"]["summary"] == "整包审核报告已就绪；逐文件报告已就绪 1 份。"
    assert "sign_round" in {action["tool"] for action in seen["available_actions"]}
    # A round that ended before package reports: opening its report page makes it, and it is signed after that.
    world.product.audit["package_report"] = {"state": "not_eligible", "report_id": None, "reason": "整包审核报告尚未生成。", "backfill_allowed": True}
    earlier = world.call("get_results", task_id=task)
    package, _file = earlier["result"]["reports"]
    assert package["scope"] == "package" and package["state"] == "not_eligible" and "在网页打开它的审核报告页会生成一次" in package["reason"]
    assert earlier["result"]["summary"].startswith(package["reason"].removesuffix("。"))
    assert not {"sign_round", "publish_report"} & {action["tool"] for action in earlier["available_actions"]}
    assert not {"sign_round", "publish_report"} & {action["tool"] for action in world.call("get_task", task_id=task)["available_actions"]}
    assert "在网页打开它的审核报告页会生成一次" in json.dumps(world.call("get_task", task_id=task)["result"], ensure_ascii=False)
    # Signing it now says the same, and nothing is put to the user.
    world.product.signoff.update(can_sign=False, unavailable={"code": "package_report_not_made", "message": "这一轮还没有整包审核报告。"})
    refused = world.call("sign_round", task_id=task, request_id=str(uuid4()))
    assert refused["next"]["kind"] != "wait" and "打开它的审核报告页" in json.dumps(refused["next"], ensure_ascii=False) and world.product.operations == {}
    # So does delivering its Feishu report document, in words of delivering only: no earlier document is taken for
    # this round's delivery.
    asked = world.call("publish_report", task_id=task, request_id=str(uuid4()))
    assert asked["next"]["reason"] == "report_document_needs_package_report" and "先在网页打开它的审核报告页" in asked["next"]["message"]
    assert "签发" not in asked["next"]["message"] and "交付" in asked["next"]["message"]
    assert "delivered" not in json.dumps(asked["result"]) and world.product.operations == {}
    # A round signed before package reports is told only that its document waits, never that it cannot be signed yet
    # (server3-3).
    world.product.round["signoff"] = {"state": "signed", "signed_at": "2026-11-22T06:05:00+00:00", "signer": {"name": "Alice", "mine": True}}
    signed = world.call("get_results", task_id=task)
    told = world.call("get_task", task_id=task)["result"]["summary"]
    for said in (signed["result"]["reports"][0]["reason"], signed["result"]["summary"], told):
        assert "生成后才能交付飞书报告文档" in said and "签发" not in said, said
    assert not {"sign_round", "publish_report"} & {action["tool"] for action in signed["available_actions"]}
    refused = world.call("publish_report", task_id=task, request_id=str(uuid4()))
    assert refused["next"]["reason"] == "report_document_needs_package_report" and "签发" not in refused["next"]["message"] and world.product.operations == {}
    world.product.round["signoff"] = {"state": "unsigned", "signed_at": None, "signer": None}
    # A round with a technical error is told only how its report is made: it is never signed or delivered.
    world.product.audit["conclusion"] = "ERROR"
    errored = world.call("get_results", task_id=task)
    assert "签发" not in errored["result"]["reports"][0]["reason"] and "签发" not in errored["result"]["summary"]
    assert "签发" not in world.call("get_task", task_id=task)["result"]["summary"]
    world.product.signoff.update(unavailable={"code": "round_has_errors", "message": "这一轮有技术错误，结论不完整，不能签发。"})
    refused = world.call("sign_round", task_id=task, request_id=str(uuid4()))
    assert refused["next"]["reason"] == "signoff_has_errors" and "复审" in refused["next"]["message"] and world.product.operations == {}
    world.product.audit["conclusion"] = "NG"
    # A round that will never have one lists none; one whose report failed says so.
    world.product.audit["package_report"] = {"state": "not_eligible", "report_id": None, "reason": "这一轮没有整包审核报告。", "backfill_allowed": False}
    never = world.call("get_results", task_id=task)["result"]
    assert [report["scope"] for report in never["reports"]] == ["file"] and never["summary"] == "这一轮没有整包审核报告；逐文件报告已就绪 1 份。"
    world.product.audit["package_report"] = {**ready, "state": "failed", "artifact": None, "reason": "报告生成失败。审核结果已保存。"}
    failed = world.call("get_results", task_id=task)["result"]
    assert failed["reports"][0] == {"scope": "package", "filename": "整包审核报告", "state": "failed", "reason": "报告生成失败。审核结果已保存。"}
    assert failed["summary"] == "整包审核报告生成失败；逐文件报告已就绪 1 份。"


def test_a_review_on_a_signed_round_says_to_withdraw_the_signoff_first():
    world = World("a.xlsx")
    ask = str(uuid4())
    task = task_id_for("u", ask)
    world.call("prepare_audit", request_id=ask, source="fld1", customer="UAES")
    world.product.audit.update(state="completed", round_id="round-1", conclusion="NG")

    async def refused(actor, scope, tool, rid, method, path, body, *, probes, params=None, result_path=None):
        return Reply(status="error", error="round_signed", request_id=rid)

    world.product.write = refused
    review = {"task_id": task, "request_id": str(uuid4()), "item_key": "k1", "judgment": "disagree", "rationale": "原件有零件号", "next_step": ""}
    said = world.call("record_review", **review)["next"]
    assert said["error_code"] == "round_signed" and "撤回签发" in said["message"]


def test_a_file_the_user_gives_joins_the_same_task_and_the_old_quote_no_longer_starts_it():
    world = World("a.xlsx")
    ask = str(uuid4())
    task = task_id_for("u", ask)
    ready = world.call("prepare_audit", request_id=ask, source="fld1", customer="UAES")
    old = ready["result"]["quote"]
    (sources,) = [i for i in ready["issues"] if i["code"] == "SOURCES"]
    # A link that is not a Feishu link is asked for again, and nothing changes.
    wrong = {"task_id": task, "issue_id": sources["id"], "action_id": "add_source", "expected_revision": ready["task_revision"], "request_id": str(uuid4()), "value": {"source": "b.xlsx on my desk"}}
    asked = world.call("resolve_issue", **wrong)["next"]
    assert asked["reason"] == "not_a_feishu_link" and asked["then"]["tool"] == "resolve_issue" and asked["then"]["arguments"]["action_id"] == "add_source"
    added = world.call("resolve_issue", **{**wrong, "request_id": str(uuid4()), "value": {"source": "https://x.feishu.cn/file/tok-b.xlsx"}})
    assert added["result"]["phase"] == "ready_to_confirm" and added["result"]["quote"]["files_to_audit"] == 2
    assert added["result"]["quote"]["quote_id"] != old["quote_id"] and len(added["result"]["sources"]) == 2
    # The quote the user agreed to before no longer starts anything: read the task and ask again.
    stale = world.call("confirm_audit", task_id=task, quote_id=old["quote_id"], request_id=str(uuid4()))["next"]
    assert (stale["kind"], stale["tool"], stale["reason"]) == ("call_tool", "get_task", "quote_changed")


# Routes MCP does not reach, and why. A key ending in "/" covers every route under it; any other key is one route.
LEFT_TO_WEB = {
    "/integrations/feishu/partner_ai/ai_item_uses/search": "飞书用量查询回调",
    "/integrations/meego/": "飞书项目插件自己的入口",
    "/login/": "网页登录",
    "/logout": "网页登录",
    "/oauth/": "MCP 授权本身",
    "/.well-known/oauth-authorization-server/": "MCP 客户端发现授权服务器",
    "/mcp/": "MCP 授权与连接管理本身",
    "/intents": "外部客户端提议的签字动作，本人在网页找到待处理的",
    "/intents/": "外部客户端提议的签字动作，由本人在网页完成或拒绝",
    "/receipts": "回执在网页查看与下载；MCP 读回签字提议的结果时附回执编号与链接",
    "/receipts/": "回执在网页查看与下载；MCP 读回签字提议的结果时附回执编号与链接",
    "/isolated-dev/": "开发环境",
    "/health": "运维探活",
    "/ready": "运维探活",
    "/version": "运维版本",
    "/capabilities": "部署能力自检",
    "/public-config": "网页启动配置",
    "/enter-current": "网页版本切换",
    "/enter-legacy": "网页版本切换",
    "/support": "网页客服二维码",
    "/support/qr": "网页客服二维码",
    "/office/content": "网页内嵌 Office 预览",
    "/integrations/feishu/events": "飞书事件回调",
    "/integrations/feishu/jsapi-config": "飞书客户端网页 JSAPI",
    "/integrations/feishu/docs/": "飞书云文档插件",
    "/integrations/feishu/tasks/{}/document": "飞书云文档插件",
    "/integrations/feishu/rounds/{}/writeback": "飞书云文档插件把结论写回它所在的文档",
    "/integrations/feishu/rounds/{}/report/retry": "交付人在网页结果页补设只读、补附报告 PDF；MCP 读回的交付记录写明哪一步没有完成",
    "/integrations/feishu/root-folder": "网页上传另存到飞书个人空间",
    "/files": "字节上传只在网页；MCP 的文件只来自飞书",
    "/files/": "字节上传、下载与预览只在网页；MCP 的文件只来自飞书",
    "/file-uploads/": "字节上传只在网页；MCP 的文件只来自飞书",
    "/drafts": "网页的上传准备草稿；MCP 由 prepare_audit 在服务端准备",
    "/drafts/": "网页的上传准备草稿；MCP 由 prepare_audit 在服务端准备",
    "/rounds/{}/files/": "原件下载与预览只在网页",
    "/rounds/{}/reaudit-inputs": "网页重审沿用上一轮文件；MCP 的复审来自新的飞书资料",
    "/rounds/{}/review-document-pairs": "网页复核时人工配对两份文件",
    "/rounds/{}/signoff/withdraw": "撤回签发由签发人本人在网页写明原因完成；MCP 只提议签发（sign_round）",
    "/audit-task-events": "网页实时推送；MCP 用 get_task",
    "/audit-tasks/{}/events": "网页实时推送；MCP 用 get_task",
    "/audit-tasks/{}/recognitions/{}": "识别回执已含在 get_task 的任务里",
    "/audit-tasks/{}/display-info": "网页编辑结果展示名",
    "/audit-tasks/{}/display-info/{}": "网页编辑结果展示名",
    "/audit-tasks/{}/precheck/report": "预检报告 PDF 下载只在网页；MCP 把预检问题列为 get_task 的 issues",
    "/audit-tasks/{}/reports/{}/pdf": "报告 PDF 下载只在网页；MCP 用 publish_report 交付到飞书",
    "/audit-tasks/{}/reports/{}/regenerations/{}": "重新生成的进度已含在 get_task 的报告状态里",
    "/audit-tasks/{}/package-report": "较早一轮的整包审核报告在网页打开报告页时补生成；MCP 在 get_results 的报告状态里读到它",
    "/audit-tasks/{}/charge": "结果页的本轮扣点；MCP 在报价里给出点数，签字回执附本轮扣点",
    "/audit-rounds/{}/fact-answers/": "答复回执与确认报告下载；MCP 按请求 ID 读回",
    "/audit-archive": "网页按文档归档检索；MCP 用 find_audits",
    "/audit-archive/": "网页按文档归档检索；MCP 用 find_audits",
    "/audit-report-packages": "报告打包下载只在网页",
    "/audit-report-packages/": "报告打包下载只在网页",
    "/audit-report-shares": "按人分享报告在网页；MCP 交付的是飞书报告文档",
    "/audit-report-shares/": "按人分享报告在网页；MCP 交付的是飞书报告文档",
    "/audit-share-targets": "按人分享报告在网页；MCP 交付的是飞书报告文档",
    "/review-hints/responses": "网页复核提示统计",
    "/audit-customers/default": "网页记住的默认客户",
    "/audit-usage": "网页费用明细",
    "/audit-usage/export": "网页导出 CSV",
    "/ops/": "运营后台只接受运营人员本人的网页登录",
    "/template-library": "模板下载只在网页",
    "/template-library/": "模板下载只在网页",
    "/template-submissions": "网页提交模板需求",
    "/rules": "网页规则页只读列出规则",
    "/rules/": "网页规则页只读查看一条规则版本",
    "/rule-questionnaires/cards": "单步发卡留给线下与网页；MCP 的澄清按计划一次确认（/rulebooks/{}/plan）",
    "/rulebooks/{}/revisions": "单步写修订留给线下导入与网页；MCP 的澄清按计划一次确认（/rulebooks/{}/plan）",
    "/rulebooks/{}/{}/{}/clarified": "单步标已澄清留给网页；MCP 的澄清按计划一次确认（/rulebooks/{}/plan）",
    "/rule-questionnaires/{}/answers/": "网页按操作编号读回一次作答；MCP 用同一 request_id 读回",
    "/rule-questionnaires/{}/answer-alerts": "「这个版本不再提醒」是本人在网页规则页的设置",
}


def _normal(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{}", path)


def _exercise_tools():
    """Only requests crossing the gateway count. A proposal is not an authorized write."""
    world = World("a.xlsx")
    product = world.product
    calls = set()
    request = product.request
    question = {"file_version_id": "ver-a.xlsx", "field": "id", "prompt": "编号", "fingerprint": "v1"}
    questionnaire = str(uuid4())
    revision = {"version": "v1.0", "revision": 0, "documents": [], "clarified": False}
    replies = {
        "/me": {},
        "/audit-customers": {"customers": []},
        "/audit-tasks": {"tasks": [], "total": 0},
        "/rulebooks/uaes": {"revisions": [revision]},
        "/rulebooks/uaes/v1.0/0": revision,
        "/rule-questionnaires": {"questionnaires": []},
        f"/rule-questionnaires/{questionnaire}": {"questions": [{"key": "q", "answers": []}]},
        "/integrations/feishu/rounds/round-1/report": {"report": None},
        "/audit-rounds/round-1/fact-answers": {"questions": [question], "revision": 1},
    }

    precheck_failed = False

    async def record(actor, method, path, **kwargs):
        calls.add((method, path, False))
        if method == "GET" and path.endswith("/precheck") and precheck_failed:
            return response(202, {"state": "failed", "attempt": 1, "error": "timeout", "completed": 0, "total": 1})
        if method == "GET" and path in replies:
            return response(200, replies[path])
        if method == "PUT" and path.endswith("/notification"):
            return response(200, {})
        if method == "POST" and path.endswith("/end"):
            return response(200, {})
        if method == "PUT" and path.endswith("/deep-mode"):
            product.audit["deep_mode"] = kwargs["body"]["deep_mode"]
            return response(200, {})
        reply = await request(actor, method, path, **kwargs)
        if method == "POST" and path == "/audit-tasks":
            product.audit["deep_mode_option"] = {"available": True}
        return reply

    product.request = record
    world.call("get_account")
    world.call("find_audits")
    world.call("answer_rule_question", questionnaire_id=questionnaire, question_key="q", request_id=str(uuid4()), text="确认")
    prepared = world.call("prepare_audit", request_id=str(uuid4()), source="fld1", customer="UAES", deep_mode=True)
    task = prepared["task_id"]
    world.call("confirm_audit", task_id=task, request_id=str(uuid4()), quote_id=prepared["result"]["quote"]["quote_id"], notify_when_done=False)

    def decide(task, action, value=None):
        task_view = world.call("get_task", task_id=task)
        issue = next(i for i in task_view["issues"] if any(a["id"] == action for a in i["allowed_actions"]))
        world.call("resolve_issue", task_id=task, issue_id=issue["id"], action_id=action, expected_revision=task_view["task_revision"], request_id=str(uuid4()), value=value)

    precheck_failed = True
    decide(task, "retry_precheck")
    precheck_failed = False
    product.audit.update(state="completed", round_id="round-1", conclusion="NG")
    product.audit["files"][0]["audit"] = {"report": {"state": "failed", "regenerate_allowed": True, "report_id": "r"}}
    product.round["findings"][0]["review_hint"] = "hint"
    world.call("get_finding", task_id=task, item_key="k1")
    world.call("record_review", task_id=task, request_id=str(uuid4()), item_key="k1", judgment="confirm", rationale="已核对原件", next_step="")
    for tool in ("sign_round", "publish_report"):
        world.call(tool, task_id=task, request_id=str(uuid4()))
    decide(task, "answer", {"value": "A"})
    decide(task, "accept")
    decide(task, "regenerate")

    task = world.call("prepare_audit", request_id=str(uuid4()), source="fld1", customer="UAES")["task_id"]
    product.audit["files"][0]["match"] = {"state": "unmatched"}
    decide(task, "close")

    product.settings.platform_operators = "t:u"
    task = world.call("prepare_rule_clarification", customer="UAES", version=revision["version"])["task_id"]
    decide(task, "confirm_plan")

    for operation in product.operations.values():
        args = operation["arguments"]
        calls.add((args["method"], args["path"], operation["state"] == "proposed"))
    return calls


def test_every_route_is_reached_by_mcp_or_has_a_reason():
    app = create_app(Settings(mcp_enabled=True, public_api_url="https://ppap.example/ppap"))
    routes = [route for route in app.routes if isinstance(route, APIRoute)]
    registered = {(method, _normal(route.path)) for route in routes for method in route.methods}
    reached = set()
    for method, path, proposed in _exercise_tools():
        scope = {"type": "http", "method": method, "path": path}
        route = next((route for route in routes if route.matches(scope)[0] == Match.FULL), None)
        assert route is not None, (method, path)
        assert is_signing(route) == proposed, (method, path, proposed)
        reached.add((method, _normal(route.path)))
    # The task includes notification preferences. MCP only updates them through the dedicated endpoint.
    excluded = {("GET", "/audit-tasks/{}/notification")}
    for key, reason in LEFT_TO_WEB.items():
        matches = {op for op in registered if (op[1].startswith(key) if key.endswith("/") else op[1] == key)}
        assert matches and reason, key
        excluded.update(matches)
    assert reached.isdisjoint(excluded), reached & excluded
    undecided = registered - reached - excluded
    assert not undecided, sorted(undecided)
    assert excluded <= registered, excluded - registered
