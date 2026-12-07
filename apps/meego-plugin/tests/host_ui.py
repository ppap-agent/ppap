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
    return {"task": {**last, "completion_reason": "processed", "files": files}, "sources": {}, "release": None}


class WorkItem:
    def __init__(self, page, dist, *, active=True):
        self.page = page
        self.originals = []
        self.dist = dist
        self.calls = []
        self.sessions = []
        self.connected = True
        self.unexpected = []
        self.active = synthetic_round("task-new", "round-new", active=True) if active else None
        self.last = synthetic_round("task-old", "round-old")
        self.details = round_details(self.last)
        self.pdf = None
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
            navigation: {open: async (url) => { window.lastNavigation = url; }},
            Field: {load: async () => ({name:'PPAP 资料'})},
          };
        """)

    def response(self, route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname == "fixture.invalid":
            relative = url.path.removeprefix("/pkg/MII_DEMO/").lstrip("/")
            file = self.dist / (relative or "index.html")
            if file.is_file() and self.dist in file.resolve().parents:
                return route.fulfill(body=file.read_bytes(), content_type=mimetypes.guess_type(str(file))[0] or "application/octet-stream")
        if url.hostname == "ppap.icoastline.com" and url.path.startswith("/ppap/"):
            path = url.path.removeprefix("/ppap")
            cors = {"Access-Control-Allow-Origin": HOST, "Access-Control-Allow-Headers": "Authorization,Content-Type", "Access-Control-Allow-Methods": "GET,POST,OPTIONS"}
            if req.method == "OPTIONS":
                return route.fulfill(status=204, headers=cors)

            def answer(body):
                return route.fulfill(json=body, headers=cors)

            self.calls.append((req.method, path))
            if req.method == "POST" and path == "/integrations/meego/session":
                self.sessions.append(req.post_data_json)
                if not self.connected:
                    return answer({"state": "connect_required", "connect_url": "https://ppap.example/connect"})
                return answer({"state": "connected", "token": "fixture", "web_url": "https://ppap.example", "display_name": "只读同事"})
            if req.method == "GET" and req.headers.get("authorization") == "Bearer fixture":
                if path == ITEM + "/summary":
                    return answer(self.summary)
                if path == ITEM + "/tasks/task-old":
                    return answer(self.details)
                if path == "/audit-rounds/round-old/fact-answers":
                    return answer({"round_id": "round-old", "revision": 1, "questions": []})
                if path == "/integrations/meego/rounds/round-old/writeback":
                    return answer({"round_id": "round-old", "comment": "unknown", "field": "not_configured", "reports": {"state": "not_configured", "found": None, "total": 0}})
                if path == "/rounds/round-old/files/ref/versions/ref-v1/download" and self.pdf:
                    return route.fulfill(body=self.pdf, content_type="application/pdf", headers=cors)
                if re.fullmatch(r"/files/(plan|ref)/versions/[^/]+/office", path):
                    self.originals.append((path, parse_qs(url.query)))
                    return answer({"available": False, "notice": "未配置文档预览，请核对冻结原件。"})
        self.unexpected.append((req.method, req.url))
        return route.abort()

    def open(self, entry="tab"):
        self.page.goto(f"{HOST}/pkg/MII_DEMO/?entry={entry}")

    def checked(self):
        assert not self.unexpected, self.unexpected
        assert not self.errors, self.errors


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
        page.get_by_role("button", name="核对写回回执").click()
        expect(page.get_by_text("评论：暂无法核对评论", exact=True)).to_be_visible()
        expect(page.get_by_text("结论：未配置本轮所需的结论选项", exact=True)).to_be_visible()
        expect(page.get_by_text("报告：未配置报告附件字段", exact=True)).to_be_visible()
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
            expect(page.get_by_role("button", name="核对写回回执")).to_be_hidden()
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
