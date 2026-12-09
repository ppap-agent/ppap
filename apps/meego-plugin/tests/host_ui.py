"""Offline Chromium journeys on built plugin entries. Only host SDK and authorized API replies are simulated."""

import json
import mimetypes
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pymupdf
import pytest
from playwright.sync_api import expect, sync_playwright

PLUGIN = Path(__file__).resolve().parents[1]
HOST = "https://fixture.invalid"
ITEM = "/integrations/meego/work-items/space/work/17"
DATE = "2026-05-01T00:00:00Z"


@pytest.fixture(scope="module")
def dist(tmp_path_factory):
    output = tmp_path_factory.mktemp("meego-ui")
    vite = PLUGIN.parent / "web/node_modules/.bin/vite"
    subprocess.run([str(vite), "build", "tests/host", "--base", "./", "--target", "esnext", "--minify", "false", "--outDir", str(output)], cwd=PLUGIN, check=True)
    return output


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        chrome = playwright.chromium.launch(executable_path=shutil.which("google-chrome") or shutil.which("chromium"))
        yield chrome
        chrome.close()


def synthetic_round(task_id, round_id, *, active=False):
    return {
        "id": task_id,
        "round_id": round_id,
        "number": "PPAP-2" if active else "PPAP-1",
        "state": "reviewing" if active else "completed",
        "created_at": DATE,
        "creator": {"name": "审核员", "mine": False},
        "progress": {"completed": 4 if active else 8, "total": 8},
        "conclusion": None if active else "NG",
        "attention_count": None if active else 1,
    }


def host_page(browser, width):
    mobile = width < 600
    return browser.new_page(
        viewport={"width": width, "height": 720},
        is_mobile=mobile,
        has_touch=mobile,
        **({"user_agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1 Mobile/15E148 Safari/604.1"} if mobile else {}),
    )


def round_details(last):
    files = [
        {
            "file": {"id": name + "-v1", "file_id": name, "original_filename": label + ".xlsx"},
            "selection": "selected",
            "reference_only": name == "ref",
            "match": {"state": "matched" if name == "plan" else "reference", "document_type": "控制计划", "rule": {"title": "送审条款"}},
        }
        for name, label in [("plan", "送审控制计划"), ("ref", "冻结比对件")]
    ]
    checks = [
        {
            "rule_item": {"id": f"CP:{i}", "category": "控制计划", "rule_to_check": f"检查要求 {i}"},
            "execution": "completed",
            "outcome": "NG",
            "attention": True,
            "finding": {"status": "NG", "suggestions": "比对此处取值。"},
            "evidence": [],
        }
        for i in range(1, 15)
    ]
    checks[-1]["evidence"] = [
        {"file_version_id": row["file"]["id"], "locator": {"kind": "xlsx_cell", "sheet": "数据", "cell": cell}, "label": "数据!" + cell, "excerpt": value}
        for row, cell, value in zip(files, ("A1", "B5"), ("12 mm", "18 mm"), strict=True)
    ]
    files[0]["audit"] = {
        "round_id": "round-old",
        "file_version_id": "plan-v1",
        "result_attempt": 1,
        "execution": "completed",
        "conclusion": "NG",
        "confirmed_conclusion": "NG",
        "counts": {"pass_count": 0, "ng_count": 14, "unknown_count": 0, "not_covered_count": 0, "error_count": 0},
        "progress": {"completed": 14, "total": 14},
        "checks": checks,
        "report": {"state": "not_eligible", "report_id": None, "artifact": None},
    }
    scope = {"target_file_version_ids": ["plan-v1"], "reference_file_version_ids": ["ref-v1"], "excluded_files": []}
    return {"task": {**last, "completion_reason": "processed", "files": files, "confirmation_scope": scope}, "sources": {}, "release": None}


class WorkItem:
    def __init__(self, page, dist, *, active=True):
        self.page = page
        self.originals = []
        self.review_requests = []
        self.dist = dist
        self.calls = []
        self.sessions = []
        self.connected = True
        # "meego": a member of a registered installation without a PPAP account; None: a server that does not say.
        self.identity = None
        self.unexpected = []
        self.active = synthetic_round("task-new", "round-new", active=True) if active else None
        self.last = synthetic_round("task-old", "round-old")
        self.details = round_details(self.last)
        self.pdf = None
        self.office_ready = False
        self.active_details = None
        self.live_files = None
        # What a read of the work item finds of the last round's writeback.
        self.receipt = {"round_id": "round-old", "comment": "unknown", "field": "not_configured", "reports": {"state": "not_configured", "found": None, "total": 0}}
        self.summary = {
            "active": self.active,
            "last": self.last,
            "attachment_count": 1,
            "work_item_url": "https://project.feishu.cn/space/work/detail/17",
            "materials_changed": True,
            "comment_written": None,
            "ai_node": None,
            "attachment_field_keys": ["material"],
            "last_release": None,
        }
        self.errors = []
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.route("**/*", self.response)
        # Deliberately omit desktop-only shared modules, theme setup and form-change listeners.
        page.add_init_script("""
          const context = { spaceId: 'space', workObjectId: 'work', workItemId: 17 };
          window.JSSDK = {
            utils: {getAuthCode: async () => ({code:'synthetic'})},
            [new URLSearchParams(location.search).get('entry') || 'tab']: {getContext: async () => context, getProps: async () => ({ai_node_running:'running'}), watch:async () => () => {}},
            modal: {open: async options => {window.dialog = {entry: options.entry, context: options.context, fullScreen: options.fullScreen};}},
            Context: {load: async () => ({ colorScheme:'light', watch: () => () => {}, getCustomContext: async () => window.initialContext })},
            navigation: {open: async (url) => {
              if (window.hostNavigationRejected) throw new Error('navigation not supported');
              window.lastNavigation = url;
            }},
            Field: {load: async () => ({name:'PPAP 资料'})},
          };
        """)

    def response(self, route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname == "fixture.invalid":
            if self.office_ready and url.path == "/document-server/api.js":
                return route.fulfill(
                    content_type="application/javascript",
                    body="""
                    window.DocsAPI = {DocEditor: class {
                        constructor(id, config) {
                            const frame = document.createElement('iframe');
                            frame.title = '冻结表格预览';
                            frame.srcdoc = config.fixture_cell;
                            document.getElementById(id).append(frame);
                            this.frame = frame;
                            config.events.onDocumentReady();
                        }
                        destroyEditor() { this.frame.remove(); }
                    }};
                """,
                )
            relative = url.path.removeprefix("/pkg/MII_DEMO/").lstrip("/")
            file = self.dist / (relative or "index.html")
            if file.is_file() and self.dist in file.resolve().parents:
                return route.fulfill(body=file.read_bytes(), content_type=mimetypes.guess_type(str(file))[0] or "application/octet-stream")
        if url.hostname == "ppap.icoastline.com" and url.path.startswith("/ppap/"):
            path = url.path.removeprefix("/ppap")
            cors = {"Access-Control-Allow-Origin": HOST, "Access-Control-Allow-Headers": "Authorization,Content-Type", "Access-Control-Allow-Methods": "GET,POST,PUT,DELETE,OPTIONS"}
            if req.method == "OPTIONS":
                return route.fulfill(status=204, headers=cors)

            def answer(body):
                return route.fulfill(json=body, headers=cors)

            self.calls.append((req.method, path))
            if req.method == "POST" and path == "/integrations/meego/session":
                self.sessions.append(req.post_data_json)
                if not self.connected:
                    return answer({"state": "connect_required", "connect_url": "https://ppap.example/connect"})
                return answer({"state": "connected", "token": "fixture", "web_url": "https://ppap.example", "display_name": "只读同事", **({"identity": self.identity} if self.identity else {})})
            if req.method == "POST" and path == "/integrations/meego/connect-link" and req.headers.get("authorization") == "Bearer fixture":
                return answer({"connect_url": "https://ppap.example/connect"})
            if req.method == "PUT" and path == "/rounds/round-old/reviews" and req.headers.get("authorization") == "Bearer fixture" and self.details["task"]["creator"]["mine"]:
                data = req.post_data_json
                self.review_requests.append(data)
                checks = self.details["task"]["files"][0]["audit"]["checks"]
                check = next(row for row in checks if row.get("review_item_key") == data["item_key"])
                check["review"] = {k: v for k, v in data.items() if k != "item_key"} | {"version": data["version"] + 1}
                return answer({})
            if req.method == "GET" and req.headers.get("authorization") == "Bearer fixture":
                if path == ITEM + "/summary":
                    return answer(self.summary)
                if path == ITEM + "/tasks/task-old":
                    return answer(self.details)
                if path == ITEM + "/tasks/task-new" and self.active_details:
                    return answer(self.active_details)
                if self.live_files is not None:
                    if path == ITEM + "/files":
                        return answer({"files": self.live_files})
                    if path == "/rules":
                        return answer({"rules": []})
                    if path == "/audit-customers":
                        return answer({"customers": [], "type_names": {}})
                    if path == "/audit-customers/default":
                        return answer({"customer_preference": None})
                if path == "/audit-rounds/round-old/fact-answers":
                    return answer({"round_id": "round-old", "revision": 1, "questions": []})
                if path == "/integrations/meego/rounds/round-old/writeback":
                    return answer(self.receipt)
                if path == "/rounds/round-old/files/ref/versions/ref-v1/download" and self.pdf:
                    return route.fulfill(body=self.pdf, content_type="application/pdf", headers=cors)
                if re.fullmatch(r"/files/(plan|ref)/versions/[^/]+/office", path):
                    params = parse_qs(url.query)
                    self.originals.append((path, params))
                    if self.office_ready:
                        return answer({"available": True, "script_url": HOST + "/document-server/api.js", "config": {"fixture_cell": params["sheet"][0] + "!" + params["cell"][0]}})
                    return answer({"available": False, "notice": "未配置文档预览，请核对冻结原件。"})
        self.unexpected.append((req.method, req.url))
        return route.abort()

    def open(self, entry="tab"):
        self.page.goto(f"{HOST}/pkg/MII_DEMO/?entry={entry}")

    def checked(self):
        assert not self.unexpected, self.unexpected
        assert not self.errors, self.errors


def test_mobile_first_start_continues_the_task_already_prepared_on_web(browser, dist):
    page = host_page(browser, 375)
    commands = []

    class FirstAudit(WorkItem):
        def response(self, route):
            request = route.request
            url = urlsplit(request.url)
            path = url.path.removeprefix("/ppap")
            if url.hostname != "ppap.icoastline.com" or request.method == "OPTIONS":
                return super().response(route)
            headers = {"Access-Control-Allow-Origin": HOST}
            if path == "/audit-customers/default":
                return route.fulfill(json={"customer_preference": "UAES"}, headers=headers)
            if path == "/integrations/meego/files/import":
                return route.fulfill(json={"id": "test-version", "file_id": "test-file"}, headers=headers)
            if path == "/file-validations":
                return route.fulfill(json={"id": "validated"}, headers=headers)
            if path == "/file-validations/validated":
                return route.fulfill(json={"id": "validated", "status": "succeeded", "result": {"state": "valid"}}, headers=headers)
            if request.method == "POST" and path == ITEM + "/tasks":
                commands.append(request.post_data_json)
                # The person had already prepared this work item's audit on the web.
                task = {**synthetic_round("task-new", None, active=True), "state": "pending_confirm", "creator": {"name": "我", "mine": True}}
                self.summary["active"] = task
                self.active_details = {"task": {**task, "files": [], "customer_preference": "UAES"}, "sources": {}, "release": None}
                return route.fulfill(status=409, json={"error": "meego_task_exists", "task_id": "task-new"}, headers=headers)
            return super().response(route)

    try:
        case = FirstAudit(page, dist, active=False)
        case.summary.update(last=None, materials_changed=None)
        case.live_files = [{"uid": "origin-v1", "name": "控制计划.xlsx", "field_key": "material", "size": 3}]
        case.open()
        page.get_by_role("button", name="查看资料", exact=True).click()
        page.get_by_role("button", name="准备审核 1 份资料", exact=True).click()
        expect(page.get_by_text("这个工作项已有审核，请继续现有任务。")).to_be_visible()
        expect(page.get_by_role("button", name="准备审核 1 份资料", exact=True)).to_have_count(0)
        handoff = urlsplit(page.get_by_role("link", name="在 PPAP 网页打开本次审核").get_attribute("href"))
        assert urlsplit(parse_qs(handoff.query)["return_to"][0]).path == "/tasks/task-new"
        assert len(commands) == 1 and commands[0]["files"][0]["file_version_id"] == "test-version"
        case.checked()
    finally:
        page.close()


def test_what_another_person_prepared_but_nobody_accepted_does_not_hold_the_work_item(browser, dist):
    """#388: until a submission is accepted, whoever has the work item may prepare their own; it takes the other's place."""
    page = host_page(browser, 375)
    commands = []

    class Replacing(WorkItem):
        def response(self, route):
            request = route.request
            url = urlsplit(request.url)
            path = url.path.removeprefix("/ppap")
            if url.hostname != "ppap.icoastline.com" or request.method == "OPTIONS":
                return super().response(route)
            headers = {"Access-Control-Allow-Origin": HOST}
            if path == "/audit-customers/default":
                return route.fulfill(json={"customer_preference": "UAES"}, headers=headers)
            if path == "/integrations/meego/files/import":
                return route.fulfill(json={"id": "test-version", "file_id": "test-file"}, headers=headers)
            if path == "/file-validations":
                return route.fulfill(json={"id": "validated"}, headers=headers)
            if path == "/file-validations/validated":
                return route.fulfill(json={"id": "validated", "status": "succeeded", "result": {"state": "valid"}}, headers=headers)
            if request.method == "POST" and path == ITEM + "/tasks":
                commands.append(request.post_data_json)
                task = {**synthetic_round("task-new", None, active=True), "state": "pending_confirm", "creator": {"name": "我", "mine": True}}
                self.summary["active"] = task
                self.active_details = {"task": {**task, "files": [], "customer_preference": "UAES"}, "sources": {}, "release": None}
                return route.fulfill(status=202, json=task, headers=headers)
            return super().response(route)

    try:
        case = Replacing(page, dist, active=False)
        case.identity = "meego"
        theirs = {**synthetic_round("task-new", None, active=True), "state": "pending_confirm", "creator": {"name": "供应商同事", "mine": False}}
        case.summary.update(last=None, materials_changed=None, active=theirs)
        case.active_details = {"task": {**theirs, "files": [], "customer_preference": "UAES"}, "sources": {}, "release": None}
        case.live_files = [{"uid": "origin-v1", "name": "控制计划.xlsx", "field_key": "material", "size": 3}]
        case.open()
        page.get_by_role("button", name="查看资料", exact=True).click()
        expect(page.get_by_text("供应商同事 已准备一次审核，尚未受理。你也可以自己准备并提交，新的提交会替换它。")).to_be_visible()
        page.get_by_role("button", name="准备审核 1 份资料", exact=True).click()
        expect(page.get_by_role("button", name="核对送审范围", exact=True)).to_be_visible()
        expect(page.get_by_text("供应商同事 已准备一次审核")).to_have_count(0)
        assert len(commands) == 1 and commands[0]["files"][0]["file_version_id"] == "test-version"
        case.checked()
    finally:
        page.close()


def test_a_finished_round_is_reviewed_and_written_back_by_the_enterprise_not_by_the_member_who_submitted(browser, dist):
    """#388: the result is the enterprise's to review; PPAP writes it back by itself, and the member is told so."""
    page = host_page(browser, 375)
    try:
        case = WorkItem(page, dist, active=False)
        case.identity = "meego"
        case.last["creator"]["mine"] = True
        case.details["task"]["can_review"] = False
        case.receipt["comment"] = "not_observed"
        case.details["task"]["files"][0]["audit"]["checks"][-1]["review_item_key"] = "clause-14"
        case.summary["comment_written"] = False
        case.open()
        page.get_by_role("button", name="查看待处理").click()
        expect(page.get_by_text("结论还没写回工作项，PPAP 会自动写回，无需你操作。", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="写回工作项", exact=True)).to_have_count(0)
        expect(page.get_by_role("button", name="人工放行", exact=True)).to_have_count(0)
        page.get_by_role("textbox", name="搜索本轮检查项").fill("CP:14")
        page.locator('[data-clause="CP:14"]').click()
        expect(page.get_by_role("region", name="人工复核", exact=True)).to_have_count(0)
        case.checked()
    finally:
        page.close()

    page = host_page(browser, 375)
    try:
        # A person of the enterprise who did not start the round reviews it and may write it back by hand.
        case = WorkItem(page, dist, active=False)
        case.details["task"]["can_review"] = True
        case.receipt["comment"] = "not_observed"
        case.details["task"]["files"][0]["audit"]["checks"][-1]["review_item_key"] = "clause-14"
        case.summary["comment_written"] = False
        case.open()
        page.get_by_role("button", name="查看待处理").click()
        expect(page.get_by_role("button", name="写回工作项", exact=True)).to_be_visible()
        expect(page.get_by_text("结论还没写回工作项。", exact=True)).to_be_visible()
        page.get_by_role("textbox", name="搜索本轮检查项").fill("CP:14")
        page.locator('[data-clause="CP:14"]').click()
        page.get_by_role("navigation", name="检查项详情视图").get_by_role("button", name="复核", exact=True).click()
        expect(page.get_by_role("region", name="人工复核", exact=True).get_by_role("button", name="保存复核")).to_be_visible()
        case.checked()
    finally:
        page.close()


def test_reselect_after_same_name_replacement_revises_the_original_draft(browser, dist):
    page = host_page(browser, 375)
    revisions = []

    class PendingAudit(WorkItem):
        def response(self, route):
            request = route.request
            url = urlsplit(request.url)
            path = url.path.removeprefix("/ppap")
            if url.hostname != "ppap.icoastline.com" or request.method == "OPTIONS":
                return super().response(route)
            headers = {"Access-Control-Allow-Origin": HOST}
            if path == "/audit-tasks/task-new/precheck":
                return route.fulfill(json={"conclusion": "not_run", "files": [], "blocks": [], "warnings": []}, headers=headers)
            if path == "/integrations/meego/files/import":
                assert request.post_data_json["uid"] == "new-uid"
                return route.fulfill(json={"id": "new-version", "file_id": "new-file"}, headers=headers)
            if path == "/file-validations":
                return route.fulfill(json={"id": "new-check"}, headers=headers)
            if path == "/file-validations/new-check":
                return route.fulfill(json={"id": "new-check", "status": "succeeded", "result": {"state": "valid"}}, headers=headers)
            if request.method == "POST" and path == "/audit-tasks":
                revisions.append(request.post_data_json)
                self.summary["active"]["state"] = "matching"
                self.active_details["task"]["state"] = "matching"
                return route.fulfill(json=self.active_details["task"], headers=headers)
            return super().response(route)

    try:
        case = PendingAudit(page, dist, active=False)
        active = {**synthetic_round("task-new", None, active=True), "state": "pending_confirm", "creator": {"name": "我", "mine": True}}
        case.summary.update(last=None, active=active)
        case.live_files = [{"uid": "new-uid", "name": "同名控制计划.xlsx", "field_key": "material", "size": 3}]
        old = {
            "file": {"id": "old-version", "file_id": "old-file", "original_filename": "同名控制计划.xlsx"},
            "selection": "selected",
            "validation_id": "old-check",
            "match": None,
        }
        case.active_details = {
            "task": {**active, "files": [old], "customer_preference": "UAES", "input_revision": 2},
            "sources": {"old-version": "old-uid"},
            "release": None,
        }
        case.open()
        page.get_by_role("button", name="核对并确认", exact=True).click()
        page.get_by_role("button", name="重新选择资料", exact=True).click()
        page.get_by_role("button", name="更新本轮送审资料", exact=True).click()
        expect(page.get_by_role("button", name="更新本轮送审资料", exact=True)).to_have_count(0)
        assert len(revisions) == 1
        command = revisions[0]
        assert command["task_id"] == "task-new" and command["expected_revision"] == 2
        assert [(row["file_version_id"], row["selection"]) for row in command["files"]] == [("new-version", "selected"), ("old-version", "removed")]
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize(("entry", "width"), [("tab", 1280), ("tab", 375), ("control", 375), ("button", 375), ("aiNode", 375)])
def test_first_paint_distinguishes_rounds_and_only_reads_summary(browser, dist, entry, width):
    page = host_page(browser, width)
    try:
        case = WorkItem(page, dist)
        case.open(entry)
        expect(page.locator("body")).to_contain_text("不符合")
        expect(page.locator("body")).to_contain_text(re.compile("审核中|审核进行中"))
        expect(page.locator("body")).to_contain_text(re.compile("变更前|变化前"))
        expect(page.locator("body")).to_contain_text("写回状态暂不可用")
        assert case.sessions == [{"code": "synthetic", **({"app": "ai_node"} if entry == "aiNode" else {"plugin_id": "MII_DEMO"})}]
        assert ("GET", ITEM + "/summary") in case.calls
        assert all(path in ("/integrations/meego/session", ITEM + "/summary") for _method, path in case.calls)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("width", [375, 1280])
def test_review_searches_whole_round_and_returns_to_same_clause(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = WorkItem(page, dist, active=False)
        case.last["attention_count"] = 14
        case.open()
        page.get_by_role("button", name="查看待处理").click()
        expect(page.get_by_text("还不能确认写回结果。", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="重新核对")).to_be_visible()
        search = page.get_by_role("textbox", name="搜索本轮检查项")
        off_page = page.locator('[data-clause="CP:14"]')
        expect(page.get_by_role("button", name="下一页")).to_be_visible()
        expect(off_page).to_have_count(0)
        search.fill("CP:14")
        off_page.click()
        expect(page.get_by_role("heading", name="检查项详情")).to_be_focused()
        original = page.get_by_role("region", name="原件", exact=True)
        if width == 375:
            switcher = page.get_by_role("navigation", name="检查项详情视图")
            expect(page.get_by_role("button", name="重新核对")).to_be_hidden()
            assert case.originals == []
            switcher.get_by_role("button", name="原件").click()
        expect(original).to_contain_text("未配置文档预览")
        if width == 375:
            switcher.get_by_role("button", name="判定").click()
        page.get_by_text("冻结比对件.xlsx · 数据!B5", exact=True).click()
        expect(original).to_contain_text("冻结比对件.xlsx")
        expect(original).to_contain_text("未配置文档预览")
        assert case.originals == [(f"/files/{f}/versions/{f}-v1/office", {"round_id": ["round-old"], "sheet": ["数据"], "cell": [c]}) for f, c in [("plan", "A1"), ("ref", "B5")]]
        if width == 375:
            expect(search).to_be_hidden()
            expect(page.get_by_role("button", name="展开复核")).to_have_count(0)
        else:
            expect(search).to_be_visible()
            page.get_by_role("button", name="展开复核").click()
            dialog = page.evaluate("window.dialog")
            assert dialog == {
                "entry": "ppapReview",
                "fullScreen": True,
                "context": {
                    "item": {"project_key": "space", "work_item_type_key": "work", "work_item_id": "17"},
                    "initial": {"view": "attention", "taskId": "task-old", "roundId": "round-old", "fileId": "plan-v1", "clauseId": "CP:14"},
                },
            }
            expanded = host_page(browser, width)
            try:
                host = WorkItem(expanded, dist, active=False)
                expanded.add_init_script("window.initialContext = " + json.dumps(dialog["context"]))
                host.open("modal")
                expect(expanded.get_by_role("heading", name="检查项详情")).to_be_focused()
                expect(expanded.get_by_role("article", name="检查项详情")).to_contain_text("检查要求 14")
                assert ("POST", "/integrations/meego/session") in host.calls
                assert ("GET", ITEM + "/tasks/task-old") in host.calls
                host.checked()
            finally:
                expanded.close()
        expect(page.get_by_role("button", name="保存复核")).to_have_count(0)
        if width == 375:
            expect(page.get_by_role("navigation", name="检查项详情视图").get_by_role("button", name="复核", exact=True)).to_have_count(0)
        page.get_by_role("button", name="返回问题列表").click()
        expect(off_page).to_be_focused()
        expect(search).to_have_value("CP:14")
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("supplier_actions", [True, False])
def test_copy_rectification_uses_only_evidenced_supplier_actions(browser, dist, supplier_actions):
    page = host_page(browser, 922)
    try:
        case = WorkItem(page, dist, active=False)
        page.add_init_script("""
            Object.defineProperty(navigator, 'clipboard', {value: {
                writeText: async text => { window.copiedRectification = text; }
            }});
            window.JSSDK.toast = {success: async () => {}};
        """)
        checks = case.details["task"]["files"][0]["audit"]["checks"]
        sources = checks[-1]["evidence"]
        replace = {
            "point_id": "wrong-part",
            "kind": "wrong_document",
            "action_kind": "supply",
            "instruction": "换交零件号 b75-X 的《图纸》；当前提交的零件号为 B75-X。",
            "obligation_key": ["document", "wrong_document", "图纸", "b75-X", "ref-v1"],
            "sources": sources,
        }
        complete = {
            "point_id": "missing-field",
            "kind": "missing_required_field",
            "action_kind": "complete_field",
            "instruction": "在所示原件位置写明检验频次。",
            "obligation_key": ["missing_required_field", "CP:13", "检验频次", "plan-v1", "missing-field"],
            "sources": sources[:1],
        }
        checks[-1]["diagnostic_actions"] = [
            *([replace] if supplier_actions else []),
            {"point_id": "unread", "kind": "unread", "action_kind": "reread", "instruction": "系统未读清。", "sources": sources},
        ]
        checks[0]["diagnostic_actions"] = []
        if supplier_actions:
            checks[-2]["diagnostic_actions"] = [replace, complete]
            checks[-3]["diagnostic_actions"] = [{**complete, "instruction": "已推翻的动作不外发。"}]
            checks[-3]["review"] = {"judgment": "disagree", "next_step": "旧复核文字不外发。"}
        case.open()
        page.get_by_role("button", name="查看待处理").click()
        if supplier_actions:
            page.get_by_role("textbox", name="搜索本轮检查项").fill("CP:14")
            page.locator('[data-clause="CP:14"]').click()
            issue = page.get_by_role("article", name="检查项详情")
            expect(issue.get_by_text(replace["instruction"], exact=True)).to_be_visible()
            page.get_by_role("button", name="返回问题列表").click()
        page.get_by_role("button", name="更多操作").click()
        copy = page.get_by_text("复制整改清单", exact=True)
        if not supplier_actions:
            expect(copy).to_have_count(0)
        else:
            copy.click()
            page.wait_for_function("window.copiedRectification")
            copied = page.evaluate("window.copiedRectification")
            assert copied.startswith("PPAP-1 · 已核验的整改与核对事项")
            assert copied.count(replace["instruction"]) == 1
            assert copied.count(complete["instruction"]) == 1
            assert "送审控制计划.xlsx · 数据!A1" in copied
            assert "冻结比对件.xlsx · 数据!B5" in copied
            assert "CP:13" in copied and "CP:14" in copied
            for excluded in ("比对此处取值", "检查要求", "系统未读清", "已推翻的动作", "旧复核文字"):
                assert excluded not in copied
        case.checked()
    finally:
        page.close()


def test_button_cold_session_does_not_read_audit_before_connection(browser, dist):
    page = host_page(browser, 375)
    try:
        case = WorkItem(page, dist)
        case.connected = False
        case.open("button")
        expect(page.get_by_role("heading", name="连接 PPAP")).to_be_visible()
        page.get_by_role("link", name="连接 PPAP", exact=True).click()
        assert page.evaluate("window.lastNavigation") == "https://ppap.example/connect"
        # Return without authorizing; never infer success from the click or leak the work item.
        with page.expect_response(lambda r: r.url.endswith("/integrations/meego/session")):
            page.get_by_role("button", name="我已完成连接").click()
        expect(page.get_by_role("heading", name="连接 PPAP")).to_be_visible()
        assert all(path == "/integrations/meego/session" for _, path in case.calls)
        case.connected = True
        page.get_by_role("button", name="我已完成连接").click()
        expect(page.get_by_role("button", name="查看本轮进度")).to_be_visible()
        assert ("GET", ITEM + "/summary") in case.calls
        case.checked()
    finally:
        page.close()


def test_a_member_without_a_ppap_account_sees_the_work_item_and_may_connect_one(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = WorkItem(page, dist)
        case.identity = "meego"
        case.open("tab")
        # No connection step stands between the member and the work item's audits (#388).
        expect(page.get_by_role("button", name="查看本轮进度")).to_be_visible()
        note = page.get_by_label("当前身份")
        expect(note).to_contain_text("飞书项目身份")
        expect(note).to_contain_text("由空间所属企业批准后开始")
        assert ("POST", "/integrations/meego/connect-link") not in case.calls
        # Connecting a PPAP account is the person's own later step; the link is asked for only then.
        note.get_by_role("button", name="连接 PPAP 账号").click()
        note.get_by_role("link", name="连接 PPAP", exact=True).click()
        assert page.evaluate("window.lastNavigation") == "https://ppap.example/connect"
        case.identity = "ppap"
        note.get_by_role("button", name="我已完成连接").click()
        expect(page.get_by_label("当前身份")).to_have_count(0)
        expect(page.get_by_role("button", name="查看本轮进度")).to_be_visible()
        case.checked()
    finally:
        page.close()


def test_a_member_submits_and_sees_it_wait_for_the_enterprises_approval(browser, dist):
    page = host_page(browser, 375)
    sent = []

    class Submitting(WorkItem):
        def response(self, route):
            request = route.request
            url = urlsplit(request.url)
            path = url.path.removeprefix("/ppap")
            if url.hostname != "ppap.icoastline.com" or request.method == "OPTIONS":
                return super().response(route)
            headers = {"Access-Control-Allow-Origin": HOST}
            if path == "/audit-tasks/task-new/precheck":
                return route.fulfill(json={"conclusion": "not_run", "files": [], "blocks": [], "warnings": []}, headers=headers)
            if path == "/integrations/feishu/usage/quota":
                # A member has no Feishu authorization of their own: the enterprise's eligibility is not theirs to ask.
                return route.fulfill(status=409, json={"error": "usage_quota_unavailable"}, headers=headers)
            if path == "/audit-tasks/task-new" and request.method == "GET":
                return route.fulfill(json=self.active_details["task"], headers=headers)
            if path == "/audit-tasks/task-new/confirm":
                sent.append(request.post_data_json)
                submission = {"id": sent[-1]["request_id"], "state": "waiting", "reason": None, "input_revision": 2, "target_count": 1, "points": 500, "submitted_at": "2026-12-09T08:00:00Z"}
                self.active_details["task"]["submission"] = submission
                self.summary["active"]["submission"] = submission
                return route.fulfill(status=202, json=self.active_details["task"], headers=headers)
            return super().response(route)

    try:
        case = Submitting(page, dist, active=False)
        case.identity = "meego"
        active = {**synthetic_round("task-new", None, active=True), "state": "pending_confirm", "creator": {"name": "我", "mine": True}}
        case.summary.update(last=None, active=active)
        case.live_files = [{"uid": "plan-uid", "name": "控制计划.xlsx", "field_key": "material", "size": 3}]
        rule = {"id": "rule-1", "title": "控制计划", "body": {}}
        row = {
            "file": {"id": "plan-version", "file_id": "plan-file", "original_filename": "控制计划.xlsx"},
            "selection": "selected",
            "validation_id": "plan-check",
            "validation": {"state": "valid"},
            "match": {"state": "matched", "rule": rule, "document_type": "控制计划", "metadata": {}},
        }
        scope = {"target_file_version_ids": ["plan-version"], "reference_file_version_ids": [], "excluded_files": []}
        task = {**active, "files": [row], "customer_preference": "UAES", "input_revision": 2, "completion_reason": None, "confirmation_basis_digest": "a" * 64, "confirmation_scope": scope}
        case.active_details = {"task": task, "sources": {"plan-version": "plan-uid"}, "release": None}
        case.open()
        page.get_by_role("button", name="核对并确认", exact=True).click()
        expect(page.get_by_text("提交不扣点。企业批准后才开始审核。")).to_be_visible()
        page.get_by_role("button", name="提交审核", exact=True).click()
        # Submitted is not started: the person is told who decides next, and cannot send it twice.
        expect(page.get_by_text("已提交 1 份资料（500 点），等待企业批准。批准后会自动开始审核。")).to_be_visible()
        expect(page.get_by_role("button", name="已提交", exact=True)).to_be_disabled()
        expect(page.get_by_role("button", name="确认并开始审核")).to_have_count(0)
        expect(page.locator("body")).to_contain_text("本轮已提交，等待企业批准")
        assert [(command["expected_revision"], command["expected_confirmation_basis_digest"]) for command in sent] == [(2, "a" * 64)]
        case.checked()
    finally:
        page.close()


def test_the_approval_plan_shows_what_waits_only_to_the_enterprise_and_approves_by_scope(browser, dist):
    page = host_page(browser, 1280)
    plans = "/integrations/meego/spaces/space/approvals"
    sent = []

    def waiting(ident, name, ordinal, previous):
        ref = "space/story/" + ident
        return {
            "id": "submission-" + ident,
            "work_item": ref,
            "work_item_name": name,
            "work_item_url": "https://project.feishu.cn/space/story/detail/" + ident,
            "submitted_by": "供应商张三",
            "target_count": 2,
            "points": 1000,
            "ordinal": ordinal,
            "previous_conclusion": previous,
            "input_revision": 1,
            "state": "waiting",
            "reason": None,
            "submitted_at": "2026-12-09T08:00:00Z",
            "task_id": "task-" + ident,
        }

    class Plan(WorkItem):
        allowed = True
        plan = {"approvals": [], "waiting": [waiting("17", "支架总成 PPAP", 2, "NG"), waiting("18", "", 1, None)], "waiting_points": 2000}

        def response(self, route):
            request = route.request
            url = urlsplit(request.url)
            path = url.path.removeprefix("/ppap")
            if url.hostname != "ppap.icoastline.com" or request.method == "OPTIONS" or not path.startswith(plans):
                return super().response(route)
            headers = {"Access-Control-Allow-Origin": HOST}
            self.calls.append((request.method, path))
            if request.headers.get("authorization") != "Bearer fixture" or not self.allowed or self.identity == "meego":
                return route.fulfill(status=403, json={"error": "access_denied"}, headers=headers)
            approval = None
            if request.method == "POST":
                sent.append(request.post_data_json)
                approval = {
                    "id": "approval-1",
                    "scope": sent[-1]["scope"],
                    "target": sent[-1].get("target"),
                    "work_item": "space/story/17",
                    "work_item_name": "支架总成 PPAP",
                    "work_item_url": "https://project.feishu.cn/space/story/detail/17",
                    "max_audits": sent[-1].get("max_audits"),
                    "used_audits": 1,
                    "approved_by": "联电李四",
                    "approved_at": "2026-12-09T09:00:00Z",
                    "withdrawn_at": None,
                }
                self.plan = {"approvals": [approval], "waiting": self.plan["waiting"][1:], "waiting_points": 1000}
            elif request.method == "DELETE":
                approval = self.plan["approvals"][0]
                self.plan = {**self.plan, "approvals": []}
            return route.fulfill(status=201 if request.method == "POST" else 200, json={**self.plan, **({"approval": approval} if approval else {})}, headers=headers)

    try:
        case = Plan(page, dist, active=False)
        # A member of the space without a PPAP account of the enterprise: nothing of the plan is asked for or shown.
        case.identity = "meego"
        case.open("page")
        expect(page.get_by_role("heading", name="PPAP 批准计划")).to_be_visible()
        expect(page.get_by_text("这里没有需要你批准的提交。")).to_be_visible()
        expect(page.locator("body")).not_to_contain_text("支架总成")
        assert all(path == "/integrations/meego/session" for _method, path in case.calls)
        # A connected person the space's enterprise does not count among its own is answered the same way.
        case.identity, case.allowed = "ppap", False
        page.get_by_role("button", name="我是该企业成员，连接 PPAP 账号").click()
        page.get_by_role("button", name="我已完成连接").click()
        expect(page.get_by_text("这里没有需要你批准的提交。")).to_be_visible()
        expect(page.get_by_role("button", name="我是该企业成员，连接 PPAP 账号")).to_have_count(0)

        # The enterprise's own person sees what waits, in the terms the decision needs.
        case.allowed = True
        page.reload()
        section = page.get_by_role("region", name="等待批准")
        expect(section.get_by_role("heading")).to_have_text("等待批准（2 条，全部批准共 2000 点）")
        first, second = section.get_by_role("listitem").all()
        expect(first).to_contain_text("支架总成 PPAP")
        expect(first).to_contain_text("2 份资料 · 1000 点")
        expect(first).to_contain_text("第 2 次提交")
        expect(first).to_contain_text("上一轮不符合")
        expect(second).to_contain_text("工作项 18")
        expect(second).to_contain_text("此前未审核")
        first.get_by_role("link", name="支架总成 PPAP").click()
        assert page.evaluate("window.lastNavigation") == "https://project.feishu.cn/space/story/detail/17"

        # The suggested approval is the work item with a limit; nothing is sent until it is confirmed.
        first.get_by_role("button", name="批准…").click()
        expect(first.get_by_role("radio", name="这个工作项：本次和之后的提交都自动开始审核")).to_be_checked()
        limit = first.get_by_role("spinbutton", name="最多审核次数")
        expect(limit).to_have_value("3")
        limit.fill("0")
        first.get_by_role("button", name="确认批准").click()
        expect(first.get_by_role("alert")).to_contain_text("次数上限请填 1 到 10000 的整数")
        assert sent == []
        limit.fill("2")
        first.get_by_role("button", name="确认批准").click()
        expect(page.get_by_text("已批准，1 条提交开始审核。")).to_be_visible()
        assert sent == [{"scope": "work_item", "target": "space/story/17", "max_audits": 2}]
        expect(section.get_by_role("listitem")).to_have_count(1)
        in_force = page.get_by_role("region", name="生效中的批准")
        expect(in_force.get_by_role("listitem")).to_contain_text("已审核 1 / 2 次")
        expect(in_force.get_by_role("listitem")).to_contain_text("联电李四 于 2026-12-09 批准")

        # The other scopes: one submission carries no limit, the whole space may go without one.
        remaining = section.get_by_role("listitem")
        remaining.get_by_role("button", name="批准…").click()
        remaining.get_by_role("radio", name="仅本次提交（1000 点）").check()
        expect(remaining.get_by_role("spinbutton")).to_have_count(0)
        remaining.get_by_role("radio", name="整个空间：所有工作项的提交都自动开始审核").check()
        expect(remaining.get_by_role("spinbutton", name="最多审核次数")).to_have_value("")
        remaining.get_by_role("button", name="取消").click()

        in_force.get_by_role("button", name="撤回").click()
        expect(page.get_by_text("已撤回。已经开始的审核不受影响，之后的提交需要重新批准。")).to_be_visible()
        expect(in_force).to_contain_text("还没有批准。")
        assert ("DELETE", plans + "/approval-1") in case.calls
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.set_viewport_size({"width": 375, "height": 720})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        case.checked()
    finally:
        page.close()


def test_pdf_source_renders_the_cited_page_and_never_substitutes_for_missing_evidence(browser, dist):
    page = host_page(browser, 375)
    try:
        case = WorkItem(page, dist, active=False)
        rows = case.details["task"]["files"]
        rows[1]["file"]["original_filename"] = "冻结图纸.pdf"
        checks = rows[0]["audit"]["checks"]
        for check, n in zip(checks[:2], (2, 5), strict=True):
            check["evidence"] = [{"file_version_id": "ref-v1", "locator": {"kind": "pdf_page", "page": n}, "label": f"第 {n} 页", "excerpt": "图示位置"}]
        with pymupdf.open() as pdf:
            for color in ((1, 0, 0), (0, 1, 0)):
                sheet = pdf.new_page(width=200, height=160)
                sheet.draw_rect(sheet.rect, color=color, fill=color)
            case.pdf = pdf.tobytes()
        case.open()
        page.get_by_role("button", name="查看待处理").click()
        page.locator('[data-clause="CP:1"]').click()
        page.get_by_role("navigation", name="检查项详情视图").get_by_role("button", name="原件").click()
        rendered = page.get_by_role("img", name="冻结图纸.pdf · 第 2 页")
        expect(rendered).to_be_visible()
        assert rendered.evaluate("canvas => Array.from(canvas.getContext('2d').getImageData(20,20,1,1).data).slice(0,3)") == [0, 255, 0]
        page.get_by_role("button", name="返回问题列表").click()
        page.locator('[data-clause="CP:2"]').click()
        page.get_by_role("navigation", name="检查项详情视图").get_by_role("button", name="原件").click()
        missing = page.get_by_text("无法定位原件第 5 页：本文件共 2 页。", exact=True)
        expect(missing).to_be_visible()
        expect(page.locator("canvas")).to_have_count(0)
        page.get_by_role("button", name="从第一页浏览原件").click()
        expect(page.get_by_role("img", name="冻结图纸.pdf · 第 1 页")).to_be_visible()
        expect(missing).to_be_visible()
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("width", [375, 1280])
def test_compares_frozen_excel_and_pdf_without_inventing_an_original(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = WorkItem(page, dist, active=False)
        case.office_ready = True
        files = case.details["task"]["files"]
        files[1]["file"]["original_filename"] = "冻结图纸.pdf"
        checks = files[0]["audit"]["checks"]
        evidence = checks[-1]["evidence"]
        evidence[1].update(locator={"kind": "pdf_page", "page": 2}, label="第 2 页")
        evidence.append({**evidence[0], "locator": {"kind": "xlsx_cell", "sheet": "数据", "cell": "A3"}, "label": "数据!A3"})
        absent = {**evidence[1], "file_version_id": "other-round-or-unauthorized"}
        checks[0]["evidence"] = [evidence[0], evidence[2], absent]
        evidence.append(absent)
        with pymupdf.open() as pdf:
            for color in ((1, 0, 0), (0, 1, 0)):
                sheet = pdf.new_page(width=200, height=160)
                sheet.draw_rect(sheet.rect, color=color, fill=color)
            case.pdf = pdf.tobytes()

        if width == 1280:
            page.add_init_script(
                "window.initialContext = "
                + json.dumps(
                    {
                        "item": {"project_key": "space", "work_item_type_key": "work", "work_item_id": "17"},
                        "initial": {"view": "attention", "taskId": "task-old", "roundId": "round-old", "fileId": "plan-v1", "clauseId": "CP:14"},
                    }
                )
            )
            case.open("modal")
        else:
            case.open()
            page.get_by_role("button", name="查看待处理").click()
            page.get_by_role("textbox", name="搜索本轮检查项").fill("CP:14")
            page.locator('[data-clause="CP:14"]').click()
        compare = page.get_by_role("button", name="对照两份原件", exact=True)
        compare.click()
        expect(page.get_by_role("heading", name="对照两份原件")).to_be_focused()
        left = page.get_by_role("region", name="原件 A", exact=True)
        right = page.get_by_role("region", name="原件 B", exact=True)
        cell = page.get_by_label("原件 A 的引用位置")
        expect(left).to_be_visible()
        expect(cell.locator("option")).to_have_text(["送审控制计划.xlsx · 数据!A1", "送审控制计划.xlsx · 数据!A3"])
        cell.select_option(label="送审控制计划.xlsx · 数据!A3")
        expect(left.frame_locator("iframe").locator("body")).to_have_text("数据!A3")
        assert case.originals[-1] == ("/files/plan/versions/plan-v1/office", {"round_id": ["round-old"], "sheet": ["数据"], "cell": ["A3"]})
        pdf_path = ("GET", "/rounds/round-old/files/ref/versions/ref-v1/download")
        if width == 375:
            expect(right).to_have_count(0)
            assert pdf_path not in case.calls
            page.get_by_role("button", name="查看原件 B").click()
            expect(left).to_have_count(0)
        expect(right).to_be_visible()
        rendered = right.get_by_role("img", name="冻结图纸.pdf · 第 2 页")
        expect(rendered).to_be_visible()
        assert rendered.evaluate("canvas => Array.from(canvas.getContext('2d').getImageData(20,20,1,1).data).slice(0,3)") == [0, 255, 0]
        assert pdf_path in case.calls
        if width == 1280:
            assert left.bounding_box()["x"] < right.bounding_box()["x"]
            assert abs(left.bounding_box()["y"] - right.bounding_box()["y"]) < 28
            page.set_viewport_size({"width": 375, "height": 720})
            expect(right).to_have_count(0)
            expect(left.frame_locator("iframe").locator("body")).to_have_text("数据!A3")
            page.set_viewport_size({"width": 1280, "height": 720})
            expect(right.get_by_role("img", name="冻结图纸.pdf · 第 2 页")).to_be_visible()
        else:
            page.get_by_role("button", name="查看原件 A").click()
            expect(left.frame_locator("iframe").locator("body")).to_have_text("数据!A3")
        page.get_by_role("button", name="退出对照").click()
        expect(compare).to_be_focused()
        expect(page.get_by_role("region", name="冻结原件对照", exact=True)).to_have_count(0)
        page.get_by_role("button", name="返回问题列表").click()
        search = page.get_by_role("textbox", name="搜索本轮检查项")
        if width == 375:
            expect(search).to_have_value("CP:14")
        search.fill("CP:1")
        page.locator('[data-clause="CP:1"]').click()
        expect(compare).to_have_count(0)  # Same file at two locations and an out-of-scope citation are not a pair.
        case.checked()
    finally:
        page.close()


def test_running_progress_keeps_frozen_files_when_a_live_attachment_is_replaced(browser, dist):
    page = host_page(browser, 375)
    try:
        case = WorkItem(page, dist)
        running = round_details(case.active)
        rows = running["task"]["files"]
        rows[0]["file"]["original_filename"] = "同名控制计划.xlsx"
        rows[0]["audit"].update(round_id="round-new", execution="running", conclusion=None, confirmed_conclusion=None, progress={"completed": 6, "total": 8})
        rows[1]["file"]["original_filename"] = "已移除但仍是本轮比对件.xlsx"
        running["sources"] = {"plan-v1": "plan-old-attachment", "ref-v1": "removed-from-live"}
        running["task"]["confirmation_scope"] = {
            "target_file_version_ids": ["plan-v1"],
            "reference_file_version_ids": ["ref-v1"],
            "excluded_files": [],
        }
        case.active_details = running
        case.live_files = [
            {"uid": uid, "name": name, "size": "200 KB", "content_type": "test", "field_key": "material"} for uid, name in [("same-name-replacement", "同名控制计划.xlsx"), ("new", "新增未送审.xlsx")]
        ]
        case.open()
        page.get_by_role("button", name="查看本轮进度").click()
        progress = page.get_by_role("region", name="本轮冻结资料")
        expect(progress.get_by_text("同名控制计划.xlsx", exact=True)).to_be_visible()
        expect(progress.get_by_text("6 / 8 项", exact=True)).to_be_visible()
        expect(progress.get_by_text("已移除但仍是本轮比对件.xlsx", exact=True)).to_be_visible()
        expect(progress.get_by_text("新增未送审.xlsx", exact=True)).to_have_count(0)
        page.get_by_role("button", name="当前附件").click()
        live = page.get_by_role("region", name=re.compile("^当前附件"))
        expect(live.get_by_text("同名控制计划.xlsx", exact=True)).to_be_visible()
        expect(live.get_by_text("新增未送审.xlsx", exact=True)).to_be_visible()
        expect(live.get_by_text("6 / 8 项", exact=True)).to_have_count(0)
        case.checked()
    finally:
        page.close()


def test_empty_attention_opens_all_results(browser, dist):
    page = host_page(browser, 375)
    try:
        case = WorkItem(page, dist, active=False)
        case.last.update(conclusion="PASS", attention_count=0)
        for check in case.details["task"]["files"][0]["audit"]["checks"]:
            check.update(attention=False, outcome="PASS")
        case.open()
        page.get_by_role("button", name="查看审核结果").click()
        expect(page.locator('[data-clause="CP:1"]')).to_be_visible()
        page.get_by_role("radiogroup", name="显示范围").get_by_text("待处理", exact=True).click()
        expect(page.get_by_text("本轮没有待处理的检查项。", exact=True)).to_be_visible()
        case.checked()
    finally:
        page.close()


def test_rejected_host_navigation_leaves_the_exact_web_link_usable(browser, dist):
    page = host_page(browser, 375)
    try:
        case = WorkItem(page, dist, active=False)
        page.add_init_script("window.hostNavigationRejected = true")
        case.open()
        page.get_by_role("button", name="查看待处理").click()
        page.locator('[data-clause="CP:1"]').click()
        link = page.get_by_role("link", name="在 PPAP 网页查看")
        href = link.get_attribute("href")
        assert href
        entry = urlsplit(href)
        assert entry.path == "/enter-current"
        target = urlsplit(parse_qs(entry.query)["return_to"][0])
        assert target.path == "/tasks/task-old"
        assert parse_qs(target.query) == {"expectedRound": ["round-old"], "file": ["plan-v1"], "clause": ["CP:1"], "focus": ["review"]}
        link.click()
        expect(page.get_by_role("status").get_by_text("宿主导航不可用", exact=False)).to_be_visible()
        # The second click is an ordinary anchor, not a retry that calls the failed SDK again.
        page.context.route(href, lambda route: route.fulfill(body="web fixture", content_type="text/plain"))
        with page.expect_popup() as popup:
            link.click()
        expect(popup.value.locator("body")).to_have_text("web fixture")
        assert popup.value.url == href
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("width", [375, 1280])
def test_native_review_requires_explicit_frozen_citations_and_keeps_draft(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = WorkItem(page, dist, active=False)
        case.last["creator"]["mine"] = True
        task = case.details["task"]
        checks = task["files"][0]["audit"]["checks"]
        checks[-1]["review_item_key"] = "clause-14"
        checks[-2]["review_item_key"] = "clause-13"
        # A supplied evidence item outside the frozen scope must not be offered as an original.
        task["files"].append({"file": {"id": "outside", "file_id": "outside", "original_filename": "其他文件.xlsx"}, "selection": "removed"})
        checks[-1]["evidence"].append({"file_version_id": "outside", "locator": {"kind": "xlsx_cell", "sheet": "数据", "cell": "Z9"}, "label": "数据!Z9", "excerpt": "错批次"})
        case.open()
        page.get_by_role("button", name="查看待处理").click()
        search = page.get_by_role("textbox", name="搜索本轮检查项")
        search.fill("CP:14")
        page.locator('[data-clause="CP:14"]').click()
        review_tab = page.get_by_role("navigation", name="检查项详情视图").get_by_role("button", name="复核", exact=True)
        if width == 375:
            review_tab.click()
        form = page.get_by_role("region", name="人工复核", exact=True)
        form.get_by_text("人工确认满足要求", exact=True).click()
        form.get_by_role("textbox", name="理由", exact=True).fill("需要以本轮冻结比对件复核。")
        save = form.get_by_role("button", name="保存复核")
        expect(save).to_be_disabled()  # Even two valid machine suggestions are not human citations.
        form.get_by_text("从机器证据选择要引用的原件", exact=True).click()
        expect(form.get_by_role("button", name="引用原件 数据!Z9")).to_have_count(0)
        form.get_by_role("button", name="引用原件 数据!A1").click()
        expect(save).to_be_enabled()
        page.get_by_role("button", name="返回问题列表").click()
        search.fill("CP:13")
        page.locator('[data-clause="CP:13"]').click()
        if width == 375:
            review_tab.click()
        expect(form.get_by_role("textbox", name="理由", exact=True)).to_have_value("")
        page.get_by_role("button", name="返回问题列表").click()
        search.fill("CP:14")
        page.locator('[data-clause="CP:14"]').click()
        expect(form.get_by_role("textbox", name="理由", exact=True)).to_have_value("需要以本轮冻结比对件复核。")
        expect(form.get_by_text("已选原件引用（1/20）", exact=True)).to_be_visible()
        form.get_by_text("自行填写原件引用", exact=True).click()
        form.get_by_role("combobox", name="本轮原件").click()
        page.get_by_role("option", name="冻结比对件.xlsx（比对）").click()
        form.get_by_role("textbox", name="原件位置").fill("工作表数据 B6")
        form.get_by_role("textbox", name="原文摘录").fill("18.5 mm")
        expect(save).to_be_disabled()  # An unfinished manual citation must not disappear on save.
        form.get_by_role("button", name="添加这条原件引用").click()
        save.click()
        expect(form.get_by_text("工作表数据 B6", exact=False)).to_be_visible()
        assert case.review_requests[0]["citations"] == [
            {"file_version_id": "plan-v1", "location": "数据!A1", "excerpt": "12 mm"},
            {"file_version_id": "ref-v1", "location": "工作表数据 B6", "excerpt": "18.5 mm"},
        ]
        form.get_by_role("button", name="修改复核").click()
        form.get_by_role("textbox", name="理由", exact=True).fill("同一证据，补充判断理由。")
        save.click()
        expect(form.get_by_text("同一证据，补充判断理由。", exact=True)).to_be_visible()
        assert case.review_requests[1]["version"] == 1
        assert case.review_requests[1]["citations"] == case.review_requests[0]["citations"]
        case.checked()
    finally:
        page.close()


def test_unknown_writeback_offers_only_readback_until_the_comment_state_is_known(browser, dist):
    page = host_page(browser, 375)
    try:
        case = WorkItem(page, dist, active=False)
        case.last["creator"]["mine"] = True
        case.open()
        page.get_by_role("button", name="查看待处理").click()
        write = page.get_by_role("button", name="写回工作项", exact=True)
        expect(write).to_have_count(0)
        expect(page.get_by_text("还不能确认写回结果。", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="重新核对")).to_be_visible()
        expect(write).to_have_count(0)
        case.summary["comment_written"] = False
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(write).to_be_visible()
        assert all(method != "POST" or not path.endswith("/writeback") for method, path in case.calls)
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("lose_receipt", [False, True])
def test_configuration_reads_first_and_only_supplements_the_selected_type(browser, dist, lose_receipt):
    page = host_page(browser, 375)
    requests = []
    types = [{"key": "technical", "name": "技术评审"}, {"key": "delivery", "name": "交付"}]
    fields = [
        {"alias": "ppap_files", "name": "PPAP 资料", "state": "ready", "detail": "沿用该附件字段。"},
        {"alias": "ppap_conclusion", "name": "PPAP 审核结论", "state": "missing", "detail": "当前类型缺少此单选字段。"},
        {"alias": "ppap_reports", "name": "PPAP 审核报告", "state": "conflict", "detail": "同名字段不是附件，不会覆盖。"},
    ]

    class Configuration(WorkItem):
        def response(self, route):
            req = route.request
            if req.method != "POST" or not req.url.endswith("/integrations/meego/configuration"):
                return super().response(route)
            body = req.post_data_json
            requests.append(body)
            chosen = body.get("work_item_type_key")
            if body.get("apply"):
                assert chosen == "delivery"
                fields[1].update(state="ready" if lose_receipt else "created", detail="已从飞书读回全部选项。")
                if lose_receipt:
                    return route.abort("failed")
            return route.fulfill(
                headers={"Access-Control-Allow-Origin": HOST},
                json={
                    "project_key": "space",
                    "project_name": "质量空间",
                    "types": types,
                    "work_item_type_key": chosen,
                    "fields": fields if chosen else [],
                    "layout_verified": False,
                },
            )

    try:
        host = Configuration(page, dist)
        host.open("configuration")
        expect(page.get_by_text("选择要接入的工作项类型")).to_be_visible()
        assert len(requests) == 1 and not requests[0].get("apply")
        expect(page.get_by_role("button", name="补齐 PPAP 标准字段")).to_have_count(0)
        page.get_by_role("combobox").select_option(label="交付")
        expect(page.get_by_text("同名字段不是附件，不会覆盖。")).to_be_visible()
        page.get_by_role("button", name="补齐 PPAP 标准字段").click()
        expect(page.get_by_text("已从飞书读回全部选项。")).to_be_visible()
        expect(page.get_by_text("字段已就绪。")).to_have_count(0)
        expect(page.get_by_role("button", name="补齐 PPAP 标准字段")).to_have_count(0)
        assert [bool(r.get("apply")) for r in requests] == [False, False, True] + ([False] if lose_receipt else [])
        assert all(r["project_key"] == "space" and r["plugin_id"] == "MII_DEMO" for r in requests)
        assert not host.sessions
        host.checked()
    finally:
        page.close()


def test_configuration_denied_does_not_offer_personal_binding_or_field_writes(browser, dist):
    page = host_page(browser, 1280)
    commands = []

    class OrdinaryMember(WorkItem):
        def response(self, route):
            if route.request.method == "POST" and route.request.url.endswith("/integrations/meego/configuration"):
                commands.append(route.request.post_data_json)
                return route.fulfill(status=403, headers={"Access-Control-Allow-Origin": HOST}, json={"error": "meego_access_denied"})
            return super().response(route)

    try:
        host = OrdinaryMember(page, dist)
        host.open("configuration")
        expect(page.get_by_role("alert")).to_contain_text("空间管理员")
        expect(page.get_by_role("button", name="补齐 PPAP 标准字段")).to_have_count(0)
        assert len(commands) == 1 and not commands[0].get("apply") and not host.sessions
        host.checked()
    finally:
        page.close()


def test_configuration_a_single_type_needs_no_selection_but_still_requires_explicit_action(browser, dist):
    page = host_page(browser, 680)
    requests = []
    names = [("ppap_files", "PPAP 资料"), ("ppap_conclusion", "PPAP 审核结论"), ("ppap_reports", "PPAP 审核报告")]

    class FreshSpace(WorkItem):
        def response(self, route):
            if route.request.method != "POST" or not route.request.url.endswith("/integrations/meego/configuration"):
                return super().response(route)
            body = route.request.post_data_json
            requests.append(body)
            chosen = body.get("work_item_type_key")
            fields = [{"alias": a, "name": n, "state": "created" if body.get("apply") else "missing", "detail": ""} for a, n in names]
            return route.fulfill(
                headers={"Access-Control-Allow-Origin": HOST},
                json={
                    "project_key": "space",
                    "project_name": "质量空间",
                    "types": [{"key": "parts", "name": "零件送审"}],
                    "work_item_type_key": chosen,
                    "fields": fields if chosen else [],
                    "layout_verified": False,
                },
            )

    try:
        host = FreshSpace(page, dist)
        host.open("configuration")
        create = page.get_by_role("button", name="补齐 PPAP 标准字段")
        expect(create).to_be_enabled()
        expect(page.get_by_role("combobox")).to_have_count(0)
        assert all(not r.get("apply") for r in requests)
        create.click()
        expect(page.get_by_text("字段已就绪。")).to_be_visible()
        expect(page.get_by_text("请回到工作项详情检查布局", exact=False)).to_be_visible()
        expect(create).to_have_count(0)
        assert [r["work_item_type_key"] for r in requests if r.get("apply")] == ["parts"]
        host.checked()
    finally:
        page.close()
