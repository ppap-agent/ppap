"""Native re-audit input choices through controlled public HTTP responses."""

from contextlib import contextmanager
from copy import deepcopy
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from .conftest import WEB, pick_audit_files, route_api_address

ROUND = "00000000-0000-4000-8000-000000000001"


def reaudit_routes(page, *, accept=False):
    files = [
        {
            "file": {"id": letter, "file_id": "file-" + letter, "original_filename": name, "status": "ready", "content_type": "application/octet-stream", "byte_size": 7, "sha256": None},
            "selection": "selected",
            "removal_reason": None,
            "validation": {"state": "valid", "reasons": []},
            "validation_id": "validation-" + letter,
            "match": None,
            # Historical rule metadata anchors replacement, never a new-audit choice.
            "rule_options": [{"id": "rule-" + letter, "title": f"原规则 {letter} · 原审核版本"}],
        }
        for letter, name in [("A", "原文件A.xlsx"), ("B", "原文件B.xlsx")]
    ]
    commands = []
    uploaded = {}
    task = None
    preparation = None
    route_api_address(page)

    def api(route):
        nonlocal task, preparation
        request = route.request
        path = urlsplit(request.url).path.removeprefix("/api")
        if path == "/public-config":
            route.fulfill(
                json={
                    "git_sha": "controlled-reaudit",
                    "api_url": WEB + "/api",
                    "profile": "isolated-dev",
                    "login": "isolated-dev",
                    "feishu_app_id": "",
                    "current_access": "allowed",
                    "usage_charge_enabled": False,
                }
            )
        elif path == "/me":
            route.fulfill(
                json={
                    "display_name": "测试用户",
                    "tenant_id": "test-tenant",
                    "user_id": "test-user",
                    "membership": "member",
                    "identity": {"provider": "isolated-dev", "app_id": "test-app", "tenant_key": "test-tenant", "subject": "test-user"},
                }
            )
        elif path == "/audit-customers":
            route.fulfill(json={"customers": [{"customer_id": "uaes", "name": "UAES", "key": "UAES", "coverage": None}], "unregistered": [], "type_names": {}})
        elif path == f"/rounds/{ROUND}/reaudit-inputs":
            route.fulfill(json={"predecessor_id": ROUND, "customer_preference": "UAES", "files": files})
        elif path == "/audit-tasks" and request.method == "GET":
            route.fulfill(json={"tasks": [], "next_offset": None})
        elif path == "/drafts" and request.method == "POST":
            body = request.post_data_json
            assert preparation is None
            assert body["upload_preparation"]["predecessor_id"] == ROUND
            preparation = {
                "id": body["request_id"],
                "status": "open",
                "task_id": None,
                "upload_preparation": deepcopy(body["upload_preparation"]),
                "preparation_revision": 0,
                "items": [],
                "predecessor_id": ROUND,
                "case_context": {},
                "writeback": {"available": False},
                "updated_at": "2026-10-22T00:00:00Z",
            }
            route.fulfill(status=201, json=deepcopy(preparation))
        elif preparation and path == "/drafts/" + preparation["id"] and request.method in ("GET", "PUT"):
            if request.method == "PUT":
                body = request.post_data_json
                if preparation["task_id"]:
                    assert body["task_revision"] == task["input_revision"]
                    preparation["task_revision"] = body["task_revision"]
                    task.update(pending_upload_revision=body["expected_revision"] + 1, confirmation_basis_digest=None, confirmation_scope=None)
                assert body["expected_revision"] == (preparation["preparation_revision"] or 0)
                assert body["upload_preparation"]["predecessor_id"] == ROUND
                preparation.update(upload_preparation=deepcopy(body["upload_preparation"]), preparation_revision=body["expected_revision"] + 1)
            route.fulfill(json=deepcopy(preparation))
        elif task and path == "/audit-tasks/" + task["id"] and request.method == "GET":
            route.fulfill(json=deepcopy(task))
        elif path == "/files" and request.method == "POST":
            body = request.post_data_json
            assert preparation is not None
            assert any(row["request_id"] == body["request_id"] and row["sha256"] == body["sha256"] for row in preparation["upload_preparation"]["uploads"])
            uploaded.update(
                {
                    "id": body["request_id"],
                    "file_id": "file-C",
                    "original_filename": body["original_filename"],
                    "status": "ready",
                    "content_type": body["content_type"],
                    "byte_size": body["byte_size"],
                    "sha256": body["sha256"],
                }
            )
            route.fulfill(status=201, json=uploaded)
        elif path.endswith("/validation"):
            route.fulfill(
                json={
                    "validation": {
                        "id": "validation-C",
                        "source_file_id": uploaded["file_id"],
                        "source_file_version_id": uploaded["id"],
                        "status": "succeeded",
                        "result": {"state": "valid", "reasons": []},
                    }
                }
            )
        elif path == "/audit-tasks" and request.method == "POST":
            body = request.post_data_json
            assert preparation is not None
            assert body["source_draft_id"] == preparation["id"]
            assert body["expected_draft_revision"] == preparation["preparation_revision"]
            assert body["files"] == preparation["upload_preparation"]["files"]
            commands.append(body)
            if not accept:
                route.fulfill(status=422, json={"error": "controlled_no_acceptance"})
                return
            returned = []
            for choice in body["files"]:
                source = next((file for file in files if file["file"]["id"] == choice["file_version_id"]), None)
                # A new upload carries rule options only as the replacement of an original file, whose options it inherits.
                replaced = next((file for file in files if file["file"]["id"] == choice.get("replacement_of_file_version_id")), None)
                row = {**source} if source else {"file": dict(uploaded), "validation": {"state": "valid", "reasons": []}, **({"rule_options": replaced["rule_options"]} if replaced else {})}
                for field in ("preferred_rule_version_id", "reference_only", "replacement_of_file_version_id"):
                    row.pop(field, None)
                row.update({key: value for key, value in choice.items() if key != "file_version_id"})
                row["match"] = (
                    {
                        "state": "unmatched",
                        "document_type": "控制计划",
                        "metadata": {"customer": None, "model": None, "part": None, "part_number": None},
                        "rule": None,
                        "gaps": ["no_rule_for_customer"],
                    }
                    if choice["selection"] == "selected"
                    else None
                )
                returned.append(row)
            task = {
                "id": body["source_draft_id"],
                "number": "PPAP-受控重审",
                "creator": {"name": "示例用户", "mine": True},
                "state": "pending_confirm",
                "recognition_request_id": body["request_id"],
                "input_revision": 0,
                "source_draft_id": body["source_draft_id"],
                "predecessor_id": ROUND,
                "round_id": None,
                "customer_preference": body["customer_preference"],
                "created_at": "2026-10-20T00:00:00Z",
                "updated_at": "2026-10-20T00:00:00Z",
                "completion_reason": None,
                "estimated_points": 0,
                "progress": {"completed": 0, "total": 2},
                "acceptance": None,
                "files": returned,
            }
            preparation.update(task_id=task["id"], preparation_revision=None)
            route.fulfill(status=201, json=task)
        else:
            route.fulfill(status=404, json={"error": "unexpected_request"})

    page.route("**/api/**", api)
    return commands


@pytest.fixture
def reaudit_page(request):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 853})
        page.set_default_timeout(5000)
        commands = reaudit_routes(page, accept=getattr(request, "param", False))
        page.goto(WEB + f"/tasks/new?fromRound={ROUND}")
        # The re-audit opens on the upload page with the original's files already selected.
        expect(page.get_by_role("checkbox", name="选择 原文件A.xlsx", exact=True)).to_be_checked()
        pick_audit_files(page, {"name": "补件C.xlsx", "mimeType": "application/octet-stream", "buffer": b"fixture"})
        expect(page.get_by_role("checkbox", name="选择 补件C.xlsx", exact=True)).to_be_checked()
        yield page, commands
        browser.close()


def choose_replacement(page, name):
    page.get_by_role("combobox", name="补件C.xlsx 的补件关系", exact=True).click()
    page.get_by_role("option", name=name, exact=True).click()


def recognition_command(page, commands):
    with page.expect_request(lambda request: request.method == "POST" and urlsplit(request.url).path == "/api/audit-tasks"):
        page.get_by_role("button", name="核对送审范围", exact=True).click()
    assert len(commands) == 1
    assert commands[0]["predecessor_id"] == ROUND
    return commands[0]["files"]


@pytest.mark.parametrize("reaudit_page", [True], indirect=True)
@pytest.mark.parametrize("width,height", [(1420, 930), (375, 812)])
def test_previous_receipt_and_replacement_can_be_used_without_dismissing_either(reaudit_page, width, height):
    page, commands = reaudit_page
    page.set_viewport_size({"width": width, "height": height})
    # The receipt from starting the previous round stays open when the person starts a re-audit.
    receipt = "de8f82c2-7cd6-4656-91d2-074a222da831"
    page.route(f"**/api/receipts/{receipt}", lambda route: route.fulfill(json={"id": receipt, "number": "R-20261215-0001"}))
    page.evaluate("id => dispatchEvent(new CustomEvent('ppap-receipt-issued', {detail: id}))", receipt)
    expect(page.get_by_text("R-20261215-0001", exact=True)).to_be_visible()
    choose_replacement(page, "替换：原文件A.xlsx")
    link = page.get_by_role("link", name="查看回执", exact=True)
    expect(link).to_be_in_viewport()
    files = recognition_command(page, commands)
    assert any(row.get("replacement_of_file_version_id") == "A" and row["selection"] == "selected" for row in files)
    expect(page.get_by_role("heading", name="预检并匹配规则", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="开始审核", exact=True)).to_be_in_viewport()
    page.get_by_role("button", name="关闭回执提示").click()
    expect(link).to_have_count(0)


def test_changing_and_clearing_a_replacement_restores_the_previously_selected_originals(reaudit_page):
    page, commands = reaudit_page
    choose_replacement(page, "替换：原文件A.xlsx")
    choose_replacement(page, "替换：原文件B.xlsx")
    expect(page.get_by_role("checkbox", name="选择 原文件A.xlsx", exact=True)).to_be_checked()
    choose_replacement(page, "新增文件 · 重新匹配")
    expect(page.get_by_role("checkbox", name="选择 原文件B.xlsx", exact=True)).to_be_checked()
    files = recognition_command(page, commands)
    assert [file["selection"] for file in files] == ["selected", "selected", "selected"]
    assert all(not file.get("replacement_of_file_version_id") for file in files)


def test_replacement_does_not_inherit_the_original_rule_version(reaudit_page):
    page, commands = reaudit_page
    # The earlier rule is provenance, not input to the new run.
    expect(page.get_by_role("combobox", name="原文件A.xlsx 的识别方式", exact=True)).to_have_count(0)
    choose_replacement(page, "替换：原文件A.xlsx")
    files = recognition_command(page, commands)
    assert "preferred_rule_version_id" not in files[1]
    assert files[2]["replacement_of_file_version_id"] == "A"
    assert "preferred_rule_version_id" not in files[2]


@pytest.mark.parametrize("reaudit_page", [True], indirect=True)
def test_reaudit_uses_the_release_without_a_version_picker(reaudit_page):
    page, commands = reaudit_page
    files = recognition_command(page, commands)
    assert all("preferred_rule_version_id" not in file for file in files[:2])
    expect(page.get_by_role("heading", name="预检并匹配规则", exact=True)).to_be_visible()
    expect(page.get_by_text("关联重审", exact=True)).to_be_visible()
    expect(page.get_by_text("本次按当前发布的规则重新审核", exact=False)).to_be_visible()
    expect(page.get_by_role("group", name="本次使用的规则版本", exact=True)).to_have_count(0)
    assert len(commands) == 1


@pytest.mark.parametrize("action", ["uncheck", "remove"])
def test_excluding_a_replacement_restores_its_original(reaudit_page, action):
    page, commands = reaudit_page
    choose_replacement(page, "替换：原文件A.xlsx")
    if action == "uncheck":
        page.get_by_role("checkbox", name="选择 补件C.xlsx", exact=True).uncheck()
    else:
        page.get_by_role("button", name="移除 补件C.xlsx", exact=True).click()
    expect(page.get_by_role("checkbox", name="选择 原文件A.xlsx", exact=True)).to_be_checked()
    if action == "uncheck":
        page.get_by_role("checkbox", name="选择 补件C.xlsx", exact=True).check()
        expect(page.get_by_role("checkbox", name="选择 原文件A.xlsx", exact=True)).to_have_count(0)
        page.get_by_role("checkbox", name="选择 补件C.xlsx", exact=True).uncheck()
    files = recognition_command(page, commands)
    assert [file["selection"] for file in files] == ["selected", "selected", "unselected" if action == "uncheck" else "removed"]
    assert files[0]["removal_reason"] is None


@pytest.mark.parametrize("action", ["uncheck", "remove"])
def test_replacement_changes_do_not_reverse_manual_exclusion(reaudit_page, action):
    page, commands = reaudit_page
    if action == "uncheck":
        page.get_by_role("checkbox", name="选择 原文件A.xlsx", exact=True).uncheck()
    else:
        page.get_by_role("button", name="移除 原文件A.xlsx", exact=True).click()
    choose_replacement(page, "替换：原文件A.xlsx")
    choose_replacement(page, "新增文件 · 重新匹配")
    if action == "uncheck":
        expect(page.get_by_role("checkbox", name="选择 原文件A.xlsx", exact=True)).not_to_be_checked()
    else:
        expect(page.get_by_role("checkbox", name="选择 原文件A.xlsx", exact=True)).to_have_count(0)
    files = recognition_command(page, commands)
    assert [file["selection"] for file in files] == ["unselected" if action == "uncheck" else "removed", "selected", "selected"]
    assert files[0]["removal_reason"] == (None if action == "uncheck" else "识别前移除")


@pytest.mark.parametrize("reaudit_page", [True], indirect=True)
def test_server_readback_retains_the_automatic_exclusion_until_replacement_is_cleared(reaudit_page):
    page, commands = reaudit_page
    choose_replacement(page, "替换：原文件A.xlsx")
    recognition_command(page, commands)
    # Recognition results open on the confirm-rules page, also after a reload.
    expect(page.get_by_role("heading", name="预检并匹配规则", exact=True)).to_be_visible()
    page.reload()
    expect(page.get_by_role("heading", name="预检并匹配规则", exact=True)).to_be_visible()
    page.get_by_role("button", name="上一步", exact=True).click()
    expect(page.get_by_role("checkbox", name="选择 原文件A.xlsx", exact=True)).to_have_count(0)
    choose_replacement(page, "新增文件 · 重新匹配")
    expect(page.get_by_role("checkbox", name="选择 原文件A.xlsx", exact=True)).to_be_checked()
    expect(page.get_by_role("checkbox", name="选择 原文件B.xlsx", exact=True)).to_be_checked()
    assert len(commands) == 1


@pytest.mark.parametrize("reaudit_page", [True], indirect=True)
def test_unselected_replacement_readback_retains_its_explicit_relation(reaudit_page):
    page, commands = reaudit_page
    choose_replacement(page, "替换：原文件A.xlsx")
    page.get_by_role("checkbox", name="选择 补件C.xlsx", exact=True).uncheck()
    files = recognition_command(page, commands)
    assert [file["selection"] for file in files] == ["selected", "selected", "unselected"]
    assert files[2]["replacement_of_file_version_id"] == "A"
    # Recognition results open on the confirm-rules page, also after a reload.
    expect(page.get_by_role("heading", name="预检并匹配规则", exact=True)).to_be_visible()
    page.reload()
    expect(page.get_by_role("heading", name="预检并匹配规则", exact=True)).to_be_visible()
    page.get_by_role("button", name="上一步", exact=True).click()
    page.get_by_role("checkbox", name="选择 补件C.xlsx", exact=True).check()
    expect(page.get_by_role("checkbox", name="选择 原文件A.xlsx", exact=True)).to_have_count(0)
    expect(page.get_by_role("combobox", name="补件C.xlsx 的补件关系", exact=True)).to_have_text("替换：原文件A.xlsx")
    assert len(commands) == 1


@pytest.mark.parametrize("reaudit_page", [True], indirect=True)
def test_the_decision_and_the_start_stay_on_screen_at_the_smallest_supported_window(reaudit_page):
    page, commands = reaudit_page
    page.set_viewport_size({"width": 1280, "height": 800})
    recognition_command(page, commands)
    heading = page.get_by_role("heading", name="预检并匹配规则", exact=True)
    start = page.get_by_role("button", name="开始审核", exact=True)
    expect(heading).to_be_in_viewport()
    expect(page.get_by_role("list", name="审核步骤", exact=True)).to_be_in_viewport()
    expect(start).to_be_in_viewport()
    # Only the file list scrolls; the page itself never does.
    assert page.evaluate("document.scrollingElement.scrollHeight <= window.innerHeight")
    # A single-action page keeps the task list folded, with the way back to it.
    expect(page.get_by_role("button", name="展开审核任务", exact=True)).to_be_visible()
    page.mouse.move(800, 400)
    page.mouse.wheel(0, 2000)
    expect(heading).to_be_in_viewport()
    expect(start).to_be_in_viewport()


def _reconcile_clause(version: str, clause_id: str, category: str, text: str, status: str, *, outcome: str | None = None):
    effective = outcome or status
    return {
        "rule_item": {"id": clause_id, "category": category, "priority": "P0", "rule_to_check": text, "type_of_rule": "text"},
        "execution": "completed",
        "coverage": "executed",
        "outcome": effective,
        "attention": effective not in {"PASS", "NA"},
        "review_item_key": f"{version}:rule:{clause_id}",
        "scope": {"total": 1, "checked": 1, "unknown": 0},
        "scope_notice": None,
        "verification_scope": "checker_execution",
        "evidence": [],
        "diagnostic_actions": [],
        "review": None,
        "finding": {
            "item_key": clause_id,
            "classification": category,
            "item": category,
            "priority": "P0",
            "locator": None,
            "review": None,
            "status": status,
            "suggestions": "核对原件记录。",
        },
    }


def _reconcile_rule(rule_id: str, title: str, checks: list[dict]) -> dict:
    return {
        "id": rule_id,
        "title": title,
        "body": {
            "kind": "engine",
            "type": "控制计划",
            "rule_profile": "v3",
            "customers": [],
            "models": [],
            "parts": [],
            "rules": [row["rule_item"] for row in checks],
        },
    }


def _reconcile_audit(round_id, version, rule, checks):
    ng_count = sum(row["finding"]["status"] == "NG" for row in checks)
    conclusion = "NG" if ng_count else "PASS"
    return {
        "round_id": round_id,
        "file_version_id": version,
        "result_attempt": 1,
        "rule": rule,
        "execution": "completed",
        "progress": {"completed": len(checks), "total": len(checks)},
        "failure": None,
        "conclusion": conclusion,
        "counts": {"pass_count": len(checks) - ng_count, "ng_count": ng_count, "unknown_count": 0, "not_covered_count": 0, "error_count": 0},
        "checks": checks,
        "unmapped_findings": [],
        "summary": {"conclusion": conclusion, "text": f"不符合 {ng_count} 项。" if ng_count else "符合。", "corrective_actions": [], "extended_suggestions": []},
        "report": {"state": "not_eligible", "report_id": None, "reason": "测试不读报告"},
    }


@contextmanager
def _reconciliation_page(r1_checks, r2_checks):
    r1_rule = _reconcile_rule("rule-r1", "控制计划规则", r1_checks)
    v1_file = {"id": "v1-cp", "file_id": "shared-file-id", "original_filename": "10-控制计划.pdf", "status": "ready", "content_type": "application/pdf", "byte_size": 100, "sha256": None}
    r1_round = {
        "id": ROUND,
        "execution": "completed",
        "coverage": {},
        "predecessor_id": None,
        "source_draft_id": "task-r1",
        "result_attempt": 1,
        "created_at": "2026-10-20T00:00:00Z",
        "writeback": {"available": False},
        "case_context": {},
        "progress": None,
        "failure": None,
        "inputs": [
            {
                "role": "target",
                "file_id": v1_file["file_id"],
                "file_version_id": "v1-cp",
                "original_filename": v1_file["original_filename"],
                "status": "ready",
                "rule_version_id": r1_rule["id"],
                "rule": r1_rule,
            }
        ],
        "findings": [],
        "read_view": {
            "unassigned_findings": [],
            "files": [
                {
                    "role": "target",
                    "file": v1_file,
                    "rule": r1_rule,
                    "audit": _reconcile_audit(ROUND, "v1-cp", r1_rule, r1_checks),
                }
            ],
        },
    }
    new_checks = [_reconcile_clause("v2-new", "L13:1", "新增附表签署", "底部须有批准签字。", "NG")]
    r2_rule = _reconcile_rule("rule-r2", "控制计划规则", r2_checks)
    new_rule = _reconcile_rule("rule-new", "新增附表规则", new_checks)
    r2_round = "00000000-0000-4000-8000-000000000023"
    r2_task = {
        "id": "00000000-0000-4000-8000-000000000022",
        "number": "PPAP-重审对账",
        "creator": {"name": "测试用户", "mine": True},
        "can_review": True,
        "state": "completed",
        "created_at": "2026-10-21T00:00:00Z",
        "updated_at": "2026-10-21T00:05:00Z",
        "source_draft_id": "00000000-0000-4000-8000-000000000022",
        "input_revision": 1,
        "round_id": r2_round,
        "predecessor_id": ROUND,
        "customer_preference": "UAES",
        "completion_reason": "processed",
        "estimated_points": 500,
        "acceptance": {"request_id": "acc-22", "state": "accepted", "reason": None},
        "progress": {"completed": 2, "total": 2},
        "files": [
            {
                "selection": "selected",
                "removal_reason": None,
                "replacement_of_file_version_id": "v1-cp",
                "file": {"id": "v2-cp", "file_id": "file-v2", "original_filename": "10-控制计划-修订版.pdf", "status": "ready", "content_type": "application/pdf", "byte_size": 120, "sha256": None},
                "validation": {"state": "valid", "reasons": []},
                "match": {"state": "matched", "document_type": "控制计划", "metadata": {"customer": "UAES", "model": None, "part": "支架", "part_number": "P-1"}, "rule": r2_rule, "gaps": []},
                "audit": _reconcile_audit(r2_round, "v2-cp", r2_rule, r2_checks),
            },
            {
                "selection": "selected",
                "removal_reason": None,
                "file": {"id": "v2-new", "file_id": "shared-file-id", "original_filename": "10-控制计划.pdf", "status": "ready", "content_type": "application/pdf", "byte_size": 90, "sha256": None},
                "validation": {"state": "valid", "reasons": []},
                "match": {"state": "matched", "document_type": "控制计划", "metadata": {"customer": "UAES", "model": None, "part": "支架", "part_number": "P-1"}, "rule": new_rule, "gaps": []},
                "audit": _reconcile_audit(r2_round, "v2-new", new_rule, new_checks),
            },
        ],
    }

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.set_default_timeout(5000)
        route_api_address(page)

        def api(route):
            path = urlsplit(route.request.url).path.removeprefix("/api")
            if path == "/public-config":
                route.fulfill(
                    json={
                        "git_sha": "reaudit-reconcile",
                        "api_url": WEB + "/api",
                        "profile": "isolated-dev",
                        "login": "isolated-dev",
                        "feishu_app_id": "",
                        "current_access": "allowed",
                        "usage_charge_enabled": False,
                    }
                )
            elif path == "/me":
                route.fulfill(
                    json={
                        "display_name": "测试用户",
                        "tenant_id": "test-tenant",
                        "user_id": "test-user",
                        "membership": "member",
                        "identity": {"provider": "isolated-dev", "app_id": "test-app", "tenant_key": "test-tenant", "subject": "test-user"},
                    }
                )
            elif path == "/audit-customers":
                route.fulfill(json={"customers": [{"customer_id": "uaes", "name": "UAES", "key": "UAES", "coverage": None}], "unregistered": [], "type_names": {"控制计划": "控制计划"}})
            elif path == "/audit-tasks":
                route.fulfill(json={"tasks": [r2_task], "next_offset": None})
            elif path == "/audit-tasks/" + r2_task["id"]:
                route.fulfill(json=r2_task)
            elif path == "/rounds/" + ROUND:
                route.fulfill(json=r1_round)
            elif path.endswith("/signoff"):
                route.fulfill(json={"round_id": r2_task["round_id"], "state": "unsigned", "can_sign": False, "can_withdraw": False, "reason": None, "history": []})
            elif path.endswith("/fact-answers"):
                route.fulfill(json={"round_id": r2_task["round_id"], "revision": 1, "model_calls": 0, "questions": [], "answers": [], "results": []})
            else:
                route.fulfill(status=404, json={"error": "unexpected_request"})

        page.route("**/api/**", api)
        page.goto(WEB + "/tasks/" + r2_task["id"])
        yield page, r2_task
        browser.close()


def test_reaudit_reconciliation_follows_explicit_replacement_and_jumps_to_clauses():
    r1_checks = [
        _reconcile_clause("v1-cp", "L08:1", "控制计划阶段", "表头阶段勾选生产。", "NG"),
        _reconcile_clause("v1-cp", "L08:2", "特殊特性控制方法", "每行特殊特性均须填写控制方法与检具。", "NG"),
        _reconcile_clause("v1-cp", "L08:3", "抽样容量与频次", "每道检验工序写明抽样容量与频次。", "PASS"),
        _reconcile_clause("v1-cp", "L08:4", "反应计划条款", "旧版条文要求。", "PASS"),
    ]
    r2_checks = [
        _reconcile_clause("v2-cp", "L08:1", "控制计划阶段", "表头阶段勾选生产。", "PASS"),
        _reconcile_clause("v2-cp", "L08:2", "特殊特性控制方法", "每行特殊特性均须填写控制方法与检具。", "NG"),
        _reconcile_clause("v2-cp", "L08:3", "抽样容量与频次", "每道检验工序写明抽样容量与频次。", "NG"),
        _reconcile_clause("v2-cp", "L08:4", "反应计划条款", "修订后条文要求立即停线隔离。", "NG"),
    ]
    with _reconciliation_page(r1_checks, r2_checks) as (page, r2_task):
        summary = page.get_by_role("region", name="与上次审核对比", exact=True)
        expect(summary.get_by_role("button", name="已解决 1", exact=True)).to_be_visible()
        expect(summary.get_by_role("button", name="仍为不符合 1", exact=True)).to_be_visible()
        expect(summary.get_by_role("button", name="新增问题 1", exact=True)).to_be_visible()
        expect(summary.get_by_role("button", name="条文已变更 1", exact=True)).to_be_visible()
        expect(summary.get_by_role("button", name="新增文件 1", exact=True)).to_be_visible()

        summary.get_by_role("button", name="已解决 1", exact=True).click()
        expect(page).to_have_url(WEB + f"/tasks/{r2_task['id']}?file=v2-cp&checkFilter=resolved")
        rows = page.get_by_role("region", name="审核项", exact=True).locator("tbody tr")
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text(["控制计划阶段"])
        expect(rows).to_contain_text(["已解决"])

        page.get_by_role("region", name="与上次审核对比", exact=True).get_by_role("button", name="条文已变更 1", exact=True).click()
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text(["反应计划条款"])

        # Same file_id and filename without replacement_of_file_version_id is never guessed as a replacement; switching clears the previous file's reconciliation filter.
        page.get_by_role("navigation", name="文件队列", exact=True).get_by_role("button", name="10-控制计划.pdf", exact=True).click()
        expect(page.get_by_role("region", name="与上次审核对比", exact=True)).to_contain_text("本轮新增文件（未与上次审核文件建立替换关联）。")
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text(["新增附表签署"])

        page.set_viewport_size({"width": 390, "height": 844})
        page.get_by_role("button", name="全部文件", exact=True).click()
        expect(summary.get_by_role("button", name="已解决 1", exact=True)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_reaudit_reconciliation_distinguishes_an_omitted_nonconformity_from_identical_results():
    r1_checks = [
        _reconcile_clause("v1-cp", "L08:1", "控制计划阶段", "表头阶段勾选生产。", "PASS"),
        _reconcile_clause("v1-cp", "L08:2", "特殊特性控制方法", "每行特殊特性均须填写控制方法与检具。", "NG"),
    ]
    r2_checks = [_reconcile_clause("v2-cp", "L08:1", "控制计划阶段", "表头阶段勾选生产。", "PASS")]
    with _reconciliation_page(r1_checks, r2_checks) as (page, task):
        comparison = page.get_by_role("region", name="与上次审核对比", exact=True)
        for width in (1440, 390):
            if width == 390:
                page.set_viewport_size({"width": width, "height": 844})
                page.get_by_role("button", name="全部文件", exact=True).click()
            omitted = comparison.get_by_role("button", name="本轮未覆盖的上轮条款", exact=True)
            expect(omitted).to_have_accessible_description("1")
            expect(comparison).to_contain_text("已解决 0")
            omitted.click()
            expect(page).to_have_url(WEB + f"/tasks/{task['id']}?file=v2-cp")
            expect(comparison).to_contain_text("本轮未覆盖")
            expect(comparison).to_contain_text("1 项条款")
            expect(comparison).not_to_contain_text("结果相同")
            expect(comparison).not_to_contain_text("已解决")
            comparison.get_by_role("button", name="查看上轮条款").click()
            expect(comparison.get_by_text("特殊特性控制方法", exact=False)).to_be_visible()
            expect(comparison).to_contain_text("上轮不符合")
            current = page.get_by_role("region", name="审核项", exact=True)
            expect(current).to_contain_text("控制计划阶段")
            expect(current).not_to_contain_text("特殊特性控制方法")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
