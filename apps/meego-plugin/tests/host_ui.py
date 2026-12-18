"""Offline Chromium journeys with the real shell and hosted UI on separate origins. Simulate only Feishu and the PPAP API."""

import mimetypes
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

PLUGIN = Path(__file__).resolve().parents[1]
HOST = "https://projectplg.feishupkg.com"
PACKAGE = "/b/plugin/pkg/MII_DEMO/1/"
HOSTED = "https://ppap.icoastline.com/meego-ui/"
ITEM = "/integrations/meego/work-items/space/story/17"
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
CORS = {"Access-Control-Allow-Origin": HOST, "Access-Control-Allow-Headers": "Authorization,Content-Type", "Access-Control-Allow-Methods": "GET,POST,OPTIONS"}

# Install the SDK in the plugin shell only. The hosted page has no direct access to Feishu.
SDK = """
  window.codes = 0; window.watchers = []; window.toasts = [];
  window.hostContext = window.hostContext || { spaceId: 'space', workObjectId: 'story', workItemId: 17 };
  // A slow host answers after window.contextDelay milliseconds of the page's clock.
  const later = ms => new Promise(resolve => setTimeout(resolve, ms || 0));
  const watch = async (options, callback) => {
    const watcher = { keys: options.watchKeys.map(k => k.key), callback };
    window.watchers.push(watcher);
    return () => { window.watchers = window.watchers.filter(active => active !== watcher); };
  };
  const toast = kind => async text => { window.toasts.push([kind, typeof text === 'string' ? text : text.content]); return 'toast'; };
  window.JSSDK = {
    utils: { getAuthCode: async () => ({ code: 'code-' + (++window.codes) }) },
    control: { getContext: async () => { await later(window.contextDelay); return window.hostContext; }, onWorkItemFormValueChanged: watch },
    tab: { getContext: async () => window.hostContext, onWorkItemFormValueChanged: watch },
    modal: { open: async ({entry, context, afterClose}) => {
      const modal = document.createElement('iframe');
      const url = new URL(location.href);
      url.searchParams.set('modal', entry);
      modal.src = url.href;
      modal.title = entry;
      modal.reading = structuredClone(context);
      document.body.appendChild(modal);
      window.closeReader = () => { modal.remove(); afterClose(); };
      return { close: window.closeReader };
    } },
    toast: { success: toast('success'), error: toast('error'), warning: toast('warning') },
    configuration: { getContext: async () => ({ spaceId: 'space' }) },
    Context: { load: async () => ({
      colorScheme: 'light', loginUser: { id: window.viewer || 'supplier' },
      getCustomContext: async () => window.frameElement?.reading,
      watch: callback => {
        window.contextListeners ??= new Set();
        window.contextListeners.add(callback);
        return () => window.contextListeners.delete(callback);
      },
    }) },
  };
  if (new URLSearchParams(location.search).get('entry') === 'tab') delete window.JSSDK.control;
  else delete window.JSSDK.tab;
"""


@pytest.fixture(scope="module")
def dist(tmp_path_factory):
    build = tmp_path_factory.mktemp("meego-plugin")
    output, hosted = build / "shell", build / "ui"
    vite = PLUGIN.parent / "web/node_modules/.bin/vite"
    subprocess.run(["node", "build-hosted.mjs", str(hosted)], cwd=PLUGIN, check=True)
    subprocess.run([str(vite), "build", "tests/host", "--base", "./", "--target", "esnext", "--minify", "false", "--outDir", str(output)], cwd=PLUGIN, check=True)
    return output, (hosted / "index.html").read_bytes()


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        chrome = playwright.chromium.launch(executable_path=shutil.which("google-chrome") or shutil.which("chromium"))
        yield chrome
        chrome.close()


def host_page(browser, width):
    mobile = width < 600
    return browser.new_page(
        viewport={"width": width, "height": 720},
        is_mobile=mobile,
        has_touch=mobile,
        **({"user_agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1 Mobile/15E148 Safari/604.1"} if mobile else {}),
    )


def completed_round(**extra):
    return {"id": "round-2", "number": 2, "state": "completed", "outcome": "complete", "supplier_items": 3, "missing_items": 0, "settled": True} | extra


def running_round(number):
    return completed_round(id=f"round-{number}", number=number, state="running", supplier_items=None, settled=False)


def submission(request_id, state, **extra):
    return {"request_id": request_id, "state": state, "reason_code": None, "reason": None} | extra


def eventually(page, check, timeout_ms=5000):
    """Wait for something the simulated PPAP saw; the page's own clock may be paused."""
    for _ in range(timeout_ms // 50):
        if check():
            return
        page.wait_for_timeout(50)
    assert check()


class Host:
    """One plugin page with the PPAP API it talks to. Handlers answer (status, body); 'abort' loses the receipt."""

    def __init__(self, page, dist, context=None):
        self.page = page
        self.dist, self.hosted = dist
        self.calls, self.queries, self.sessions, self.posts, self.unexpected, self.errors = [], [], [], [], [], []
        self.summary = {
            "node_id": None,
            "available_nodes": [],
            "materials": {"count": 3},
            "watch_field_keys": ["field_trace"],
            "standard": None,
            "submission": None,
            "round": completed_round(missing_items=1),
            "audit_conclusion": "不符合",
            "audited_count": 3,
            "reference_count": 0,
            "submission_basis": "shown-selection",
            "can_submit": False,
            "block": {"code": "audit_current", "message": None},
            "work_item": {"ended": False},
            "writeback": "done",
            "estimate": None,
            "items_round": "round-2",
        }
        self.items = items_of("round-2", 2)
        self.submissions = {}
        self.handlers = []
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.route("**/*", self.response)
        page.add_init_script(f"if (location.origin === '{HOST}') {{ window.hostContext = {context or 'undefined'}; {SDK} }}")

    def default(self, method, path, body):
        if method == "GET" and path == ITEM + "/summary":
            return 200, self.summary
        if method == "GET" and path == ITEM + "/items":
            return 200, self.items
        if method == "POST" and path == ITEM + "/submissions":
            self.posts.append(body)
            return self.submit(body["request_id"])
        if method == "GET" and path.startswith(ITEM + "/submissions/"):
            known = self.submissions.get(path.rsplit("/", 1)[1])
            return (200, {"submission": known}) if known else (404, {"code": "submission_not_found", "message": "没有这次提交。"})
        return None

    def submit(self, request_id):
        self.submissions[request_id] = submission(request_id, "preparing")
        self.summary.update(submission=self.submissions[request_id], can_submit=False)
        return 202, {"submission": self.submissions[request_id]}

    def fresh_audit(self, **extra):
        self.summary.update(round=None, audit_conclusion=None, items_round=None, writeback=None, can_submit=True, block=None)
        self.summary.update(extra)

    def response(self, route):
        req = route.request
        url = urlsplit(req.url)
        if req.url == HOSTED and req.method == "GET" and req.resource_type == "document":
            return route.fulfill(body=self.hosted, content_type="text/html; charset=utf-8")
        if req.url.startswith(HOST + PACKAGE):
            relative = url.path.removeprefix(PACKAGE)
            file = self.dist / (relative or "index.html")
            if file.is_file() and self.dist in file.resolve().parents:
                return route.fulfill(body=file.read_bytes(), content_type=mimetypes.guess_type(str(file))[0] or "application/octet-stream")
        if req.url.startswith("https://ppap.icoastline.com/ppap/") and req.frame.url.startswith(HOST + PACKAGE):
            if req.method == "OPTIONS":
                return route.fulfill(status=204, headers=CORS)
            path = url.path.removeprefix("/ppap")
            body = req.post_data_json if req.post_data else None
            self.calls.append((req.method, path))
            self.queries.append((req.method, path, url.query))
            if req.method == "POST" and path == "/integrations/meego/session":
                self.sessions.append(body)
                return route.fulfill(json={"status": "connected", "token": "fixture", "expires_at": "2026-12-11T00:00:00Z", "identity": "meego", "user": {"name": "供应商张三"}}, headers=CORS)
            authorized = req.headers.get("authorization") == "Bearer fixture" or path == "/integrations/meego/configuration"
            for handler in [*self.handlers, self.default] if authorized else []:
                reply = handler(req.method, path, body)
                if reply is None:
                    continue
                status, data = reply
                if data == "abort":
                    return route.abort("failed")
                if status == 204:
                    return route.fulfill(status=204, headers=CORS)
                if isinstance(data, bytes):
                    return route.fulfill(status=status, body=data, content_type="application/pdf", headers=CORS)
                return route.fulfill(status=status, json=data, headers=CORS)
        self.unexpected.append((req.method, url.hostname, url.path))
        return route.abort()

    def open(self, entry=None):
        """The audit control loads the resource the host would: the mobile one on a phone, the web one otherwise."""
        if entry is None:
            entry = "mobile" if self.page.viewport_size["width"] < 600 else "control"
        self.page.goto(f"{HOST}{PACKAGE}?entry={entry}")

    def count(self, method, path):
        return self.calls.count((method, path))

    def check_summary_query(self, path=ITEM, *, since=0):
        queries = [query for method, url, query in self.queries[since:] if method == "GET" and url == path + "/summary"]
        assert queries and all(not query for query in queries), queries

    def toasts(self):
        return [tuple(row) for row in self.page.evaluate("window.toasts")]

    def fits(self):
        assert self.page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert ui(self.page).locator("html").evaluate("root => root.scrollWidth <= window.innerWidth")

    def checked(self):
        assert not self.unexpected, self.unexpected
        assert not self.errors, self.errors


# --- The submit control ---------------------------------------------------------------------------------

WORKING = "正在审核 3 份文件。"
NOT_MET = re.compile(r"(?=.*第 2 轮)(?=.*3 份文件)(?=.*需修改 2 处)(?=.*需补交 1 份)")
# The group's own file is not named again; another file's places follow its name.
LONG_PLACE = "工作表「控制计划」" + "、".join(f"C{row}" for row in range(12, 90, 2)) + "；PFMEA-A100.xlsx 工作表「PFMEA」F8"


def items_of(round_id, number):
    """GET …/items as PPAP kept the round's items: one group per file, an item spanning two files numbered once."""
    k = number

    def item(n, location, problem, fix, basis):
        return {"kind": "item", "number": f"{k}-{n}", "location": location, "problem": problem, "fix": fix, "basis": basis}

    return {
        "state": "shown",
        "checks_state": "none",
        "round": {"id": round_id, "number": number},
        "groups": [
            {
                "key": "g1",
                "kind": "file",
                "document": "过程流程图",
                "file": "PFD-A100.pdf",
                "count": 1,
                "rows": [
                    item(1, "第 1 页", "未见异常处理的工序、标注或书面说明", "需要：有异常处理的工序或标注。", "《过程流程图》第 4 条"),
                ],
            },
            {
                "key": "g2",
                "kind": "file",
                "document": "控制计划",
                "file": "CP-A100.xlsx",
                "count": 1,
                "rows": [
                    item(2, LONG_PLACE, "孔径 Φ8 的特殊特性符号不一致：PFMEA 为「★」，控制计划为「无」", "核对PFMEA和控制计划，改成一致。", "《控制计划》第 5 条"),
                ],
            },
            {
                "key": "g3",
                "kind": "file",
                "document": "PFMEA",
                "file": "PFMEA-A100.xlsx",
                "count": 0,
                "rows": [
                    {"kind": "see_also", "number": f"{k}-2", "target": "g2", "target_document": "控制计划"},
                ],
            },
            {
                "key": "missing",
                "kind": "missing",
                "document": "缺少的文件",
                "file": None,
                "count": 1,
                "rows": [
                    item(3, "", "缺少《图纸》（《控制计划》要用到）", "补交。", ""),
                ],
            },
        ],
    }


PREPARING = "正在准备审核。"
CHANGED = "资料已变更，可以发起新审核。"
EMPTY = "没有可审核的文件。请在表单的附件栏上传文件。"


def ui(page):
    return page.frame_locator(f'iframe[src="{HOSTED}"]')


def control(page):
    return ui(page).get_by_role("region", name="PPAP 审核")


def submit_button(card):
    return card.get_by_role("button", name="发起审核", exact=True)


def audit_summary(card):
    return card.get_by_role("status", name="审核摘要", exact=True)


def actions(card):
    return card.get_by_role("button", name=re.compile(r"^(发起审核|重试提交|重试|刷新|查看详情)$"))


def test_the_host_can_clip_the_control_without_resizing_its_iframe(browser, dist):
    page = browser.new_page(viewport={"width": 980, "height": 780})
    try:
        case = Host(page, dist)
        case.summary["pending"] = 1
        page.set_content(f'<iframe style="width:900px;height:690px;border:0" src="{HOST}{PACKAGE}?entry=control"></iframe>')
        card = control(page.frame_locator("iframe"))
        action = card.get_by_text("不符合", exact=True)
        expect(action).to_be_in_viewport(ratio=1)
        expect(items_box(card)).to_be_visible()
        page.set_viewport_size({"width": 375, "height": 780})
        expect(action).to_be_in_viewport(ratio=1)
        expect(card.get_by_text("PFD-A100.pdf", exact=False).first).to_be_in_viewport(ratio=1)
        page.set_viewport_size({"width": 980, "height": 780})
        frame = page.frame(url=HOSTED)
        frame.wait_for_function(
            """() => {
            const panel = document.querySelector('[aria-label="PPAP 审核"]');
            return panel.getBoundingClientRect().right >= document.documentElement.clientWidth - 1;
        }""",
            timeout=3000,
        )
        assert case.count("GET", ITEM + "/items") == 1
        assert not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("width", [320, 1280])
def test_first_paint_reads_the_current_work_item_result_without_writing(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        case.open()
        card = control(page)
        expect(card.get_by_text("不符合", exact=True)).to_be_visible()
        expect(audit_summary(card)).to_have_text(NOT_MET)
        expect(actions(card)).to_have_count(0)

        assert case.sessions == [{"code": "code-1", "plugin_id": "MII_DEMO"}]
        case.check_summary_query()
        expect(items_box(card)).to_contain_text("PFD-A100.pdf")
        assert ("GET", ITEM + "/items", "round_id=round-2") in case.queries
        expect(card.get_by_role("button", name="查看详情")).to_have_count(0)
        assert Counter(case.calls) == Counter([("POST", "/integrations/meego/session"), ("GET", ITEM + "/summary"), ("GET", ITEM + "/items")])
        # Nothing leads away to PPAP's own pages.
        expect(ui(page).locator('a[href]:not([href^="#"])')).to_have_count(0)
        case.fits()
        case.checked()
    finally:
        page.close()


def change_field(page, field):
    page.wait_for_function("key => window.watchers.some(w => w.keys.includes(key))", arg=field)
    page.evaluate("key => window.watchers.find(w => w.keys.includes(key)).callback({ [key]: [] })", field)


def test_standalone_hosted_ui_has_no_work_item_or_session(browser, dist):
    page = host_page(browser, 900)
    try:
        case = Host(page, dist)
        page.goto(HOSTED)
        expect(page.locator("body")).to_contain_text("飞书项目")
        expect(page.get_by_role("button")).to_have_count(0)
        assert not case.calls
        case.checked()
    finally:
        page.close()


def test_hosted_ui_reloads_in_the_same_tab_without_resubmitting(browser, dist):
    page = host_page(browser, 900)
    try:
        case = Host(page, dist)
        case.fresh_audit(audit_points=1500)
        case.open("tab")
        card = control(page)
        submit_button(card).click()
        expect(audit_summary(card)).to_have_text(PREPARING)
        [command] = case.posts
        started = page.evaluate("performance.timeOrigin")
        child = page.frame(url=HOSTED)
        assert child.evaluate("typeof window.JSSDK === 'undefined'")
        case.summary.update(
            submission=submission(command["request_id"], "accepted"),
            round=completed_round(),
            audit_conclusion="不符合",
            items_round="round-2",
            writeback="done",
        )
        child.goto(HOSTED)
        expect(items_box(card)).to_contain_text("PFD-A100.pdf")
        assert page.evaluate("performance.timeOrigin") == started
        case.summary.update(materials={"count": 4, "changed": True}, can_submit=True, submission_basis="next-selection")
        change_field(page, "field_trace")
        expect(audit_summary(card)).to_contain_text(CHANGED)
        assert case.posts == [command]
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("entry,round_changed", [("control", False), ("tab", True)])
def test_full_screen_rereads_only_the_selected_round(browser, dist, entry, round_changed):
    page = host_page(browser, 900)
    try:
        case = Host(page, dist)
        case.open(entry)
        expect(items_box(control(page))).to_be_visible()
        if round_changed:
            case.summary.update(round=completed_round(id="round-3", number=3), items_round="round-3")
            case.items = items_of("round-3", 3)
        control(page).get_by_role("button", name="全屏阅读").click()
        reader = page.frame_locator('iframe[title="AuditReader"]')
        if round_changed:
            expect(ui(reader).get_by_role("alert")).to_be_visible()
            assert case.count("GET", ITEM + "/items") == 1
        else:
            expect(items_box(control(reader))).to_contain_text("PFD-A100.pdf")
            expect(submit_button(control(reader))).to_have_count(0)
            assert case.count("GET", ITEM + "/items") == 2
            with page.expect_response("**/summary*"):
                change_field(page, "field_trace")
            expect(items_box(control(reader))).to_contain_text("PFD-A100.pdf")
            case.summary.update(materials={"count": 4, "changed": True}, can_submit=True, submission_basis="replaced")
            change_field(page, "field_trace")
            expect(page.locator('iframe[title="AuditReader"]')).to_have_count(0)
        assert len(case.sessions) == 2
        assert not case.posts
        case.checked()
    finally:
        page.close()


def test_offline_hosted_ui_can_retry_without_submitting(browser, dist):
    page = host_page(browser, 900)
    try:
        page.clock.install()
        case = Host(page, dist)
        page.route(HOSTED, lambda route: route.abort(), times=1)
        with page.expect_event("requestfailed", lambda request: request.url == HOSTED, timeout=5000):
            case.open()
        page.clock.run_for(16000)
        expect(page.get_by_role("alert")).to_be_visible()
        assert not case.calls
        page.get_by_role("button", name="重新加载").click()
        expect(items_box(control(page))).to_be_visible()
        assert not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("in_flight", [False, True])
def test_files_changed_after_the_round_ask_for_a_new_submission(browser, dist, in_flight):
    page = host_page(browser, 320)
    try:
        case = Host(page, dist)
        case.summary.update(materials={"count": 4, "changed": True}, can_submit=True, block=None)
        if in_flight:
            # A submission made since carries the files as they are now.
            case.summary["submission"] = submission("q-2", "preparing")
        case.open()
        card = control(page)
        # A conclusion about replaced files is not shown as the current one.
        expect(card.get_by_text(re.compile(r"^(符合|不符合|尚有未确定项)$"))).to_have_count(0)
        if in_flight:
            expect(audit_summary(card)).to_have_text(PREPARING)
            expect(actions(card)).to_have_count(0)
        else:
            expect(audit_summary(card)).to_contain_text(CHANGED)
            expect(submit_button(card)).to_be_enabled()
        case.fits()
        case.checked()
    finally:
        page.close()


def test_a_round_that_did_not_finish_asks_for_a_new_submission(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        case.summary.update(round=completed_round(outcome="incomplete"), audit_conclusion=None, can_submit=True, block=None)
        case.open()
        card = control(page)
        expect(audit_summary(card)).to_contain_text("第 2 轮未审完。")
        expect(submit_button(card)).to_be_enabled()
        case.checked()
    finally:
        page.close()


def test_a_form_of_a_work_item_not_yet_created_asks_to_create_it_first(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist, context="{ spaceId: 'space', workObjectId: 'story' }")
        case.open()
        expect(ui(page).get_by_text("工作项创建后才能发起审核。")).to_be_visible()
        assert not any("/work-items/" in path for _, path in case.calls)
        case.checked()
    finally:
        page.close()


def test_submission_sends_only_one_id_and_the_shown_selection(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        case.fresh_audit(audit_points=1500)
        case.open()
        card = control(page)
        expect(card.get_by_text(re.compile(r"最多.*1,?500\s*点"))).to_be_visible()
        submit_button(card).click()
        expect(audit_summary(card)).to_have_text(PREPARING)
        [command] = case.posts
        assert UUID.match(command["request_id"]) and command == {"request_id": command["request_id"], "expected_basis": "shown-selection"}
        assert case.toasts() == [("success", "已收到本次提交")]
        # A received submission must not offer to send it again.
        eventually(page, lambda: case.count("GET", ITEM + "/summary") == 2)
        expect(actions(card)).to_have_count(0)
        expect(card.get_by_text(re.compile(r"^(符合|不符合|尚有未确定项)$"))).to_have_count(0)
        assert not any(path.startswith(ITEM + "/submissions/") for _method, path in case.calls)
        case.checked()
    finally:
        page.close()


def test_stale_selection_updates_the_quote_without_resubmitting(browser, dist):
    page = host_page(browser, 900)
    try:
        case = Host(page, dist)
        case.fresh_audit(materials={"count": 1}, audit_points=500)
        reason = "审核资料已有变化，请核对最新资料及用点。"

        def stale(method, path, body):
            if (method, path) != ("POST", ITEM + "/submissions"):
                return None
            case.posts.append(body)
            case.summary.update(submission_basis="current-selection", materials={"count": 2}, audit_points=1000)
            return 409, {"error": "submission_changed", "message": reason}

        case.handlers.append(stale)
        case.open()
        card = control(page)
        expect(card.get_by_text(re.compile(r"最多.*500\s*点"))).to_be_visible()
        submit_button(card).click()
        expect(card.get_by_text(re.compile(r"最多.*1,?000\s*点"))).to_be_visible()
        assert case.toasts() == [("error", reason)]
        assert len(case.posts) == 1 and case.posts[0]["expected_basis"] == "shown-selection"
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("received", [True, False])
def test_an_unknown_receipt_is_read_back_never_blindly_sent_again(browser, dist, received):
    page = host_page(browser, 375)
    case = None

    def lose(method, path, body):
        if method == "POST" and path == ITEM + "/submissions":
            case.posts.append(body)
            if received or len(case.posts) > 1:
                request_id = body["request_id"]
                case.submissions[request_id] = submission(request_id, "accepted")
                case.summary.update(submission=case.submissions[request_id], round=running_round(3), audit_conclusion=None)
                return (202, {"submission": case.submissions[request_id]}) if len(case.posts) > 1 else (0, "abort")
            return 0, "abort"
        return None

    try:
        case = Host(page, dist, {"spaceId": "space", "workObjectId": "story", "workItemId": 17, "nodeId": "trial"})
        case.fresh_audit(node_id="trial", available_nodes=[{"node_id": "trial", "name": "试装"}])
        case.handlers.append(lose)
        case.open()
        card = control(page)
        submit_button(card).click()
        if received:
            expect(audit_summary(card)).to_have_text(WORKING)
            request_id = case.posts[0]["request_id"]
            assert len(case.posts) == 1
            assert case.count("GET", f"{ITEM}/submissions/{request_id}") == 1
        else:
            expect(audit_summary(card)).to_contain_text("暂未确认提交结果")
            request_id = case.posts[0]["request_id"]
            assert case.toasts() == []
            # The next click checks that same request first, then sends it under the same id.
            card.get_by_role("button", name="重试提交").click()
            expect(audit_summary(card)).to_have_text(WORKING)
            assert len(case.posts) == 2 and case.posts[0] == case.posts[1]
            assert case.posts[0]["request_id"] == request_id
            assert case.count("GET", f"{ITEM}/submissions/{request_id}") == 2
        assert case.toasts() == [("success", "已收到本次提交")]
        assert all(parse_qs(query).get("node_id") == ["trial"] for _, path, query in case.queries if path.startswith(ITEM))
        case.checked()
    finally:
        page.close()


def test_tab_switch_during_receipt_lookup_preserves_the_original_request_and_other_node_can_submit(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        nodes = [{"node_id": "supplier", "name": "供应商递交"}, {"node_id": "trial", "name": "试装"}]
        case.fresh_audit(node_id="supplier", available_nodes=nodes, submission_basis="supplier-files")
        case.open("tab")
        card = control(page)
        held = []
        page.route("**/submissions/*?node_id=supplier", lambda route: held.append(route), times=1)

        def lose_first(method, path, body):
            if method == "POST" and path == ITEM + "/submissions" and not case.posts:
                case.posts.append(body)
                return 0, "abort"

        case.handlers.append(lose_first)
        submit_button(card).click()
        eventually(page, lambda: bool(held))
        [original] = case.posts
        case.summary.update(node_id="trial", submission_basis="trial-files")
        ui(page).get_by_text("试装", exact=True).click()
        expect(submit_button(card)).to_be_enabled()
        held.pop().fallback()
        submit_button(card).click()
        expect(audit_summary(card)).to_have_text(PREPARING)
        assert case.posts[1]["expected_basis"] == "trial-files"
        assert case.posts[1]["request_id"] != original["request_id"]

        case.fresh_audit(node_id="supplier", submission=None, submission_basis="supplier-files")
        ui(page).get_by_text("供应商递交", exact=True).click()
        card.get_by_role("button", name="重试提交").click()
        expect(audit_summary(card)).to_have_text(PREPARING)
        assert len(case.posts) == 3 and case.posts[2] == original
        lookups = [parse_qs(q)["node_id"] for _, path, q in case.queries if path == f"{ITEM}/submissions/{original['request_id']}"]
        assert lookups == [["supplier"], ["supplier"]]
        case.checked()
    finally:
        page.close()


def test_tab_reads_only_the_selected_node_after_switching_and_closes_it_when_access_ends(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        nodes = [{"node_id": "supplier", "name": "供应商递交"}, {"node_id": "trial/2", "name": "联电特定要求确认与试装单核对"}]
        case.summary.update(node_id="supplier", available_nodes=nodes, report_available=True)
        case.handlers.append(lambda method, path, body: (200, b"%PDF-1.6 trial") if path == ITEM + "/report" else None)
        case.open("tab")
        card = control(page)
        expect(items_box(card)).to_contain_text("PFD-A100.pdf")
        assert ("GET", ITEM + "/summary", "node_id=") in case.queries
        assert any(parse_qs(q).get("node_id") == ["supplier"] for _, path, q in case.queries if path == ITEM + "/items")
        before = len(case.queries)
        pending = []
        page.route("**/summary?*", lambda route: pending.append(route), times=1)
        ui(page).get_by_text(nodes[1]["name"], exact=True).click()
        eventually(page, lambda: bool(pending))
        expect(card).not_to_contain_text("PFD-A100.pdf")
        expect(card.get_by_role("button", name=re.compile("下载"))).to_have_count(0)
        case.summary.update(node_id="trial/2", round=completed_round(id="third", number=3), items_round="third")
        case.items = items_of("third", 3)
        case.items["groups"][0]["file"] = "签署试装单.pdf"
        pending.pop().fallback()
        expect(items_box(card, 3)).to_contain_text("签署试装单.pdf")
        expect(card).not_to_contain_text("PFD-A100.pdf")
        with page.expect_download() as downloaded:
            card.get_by_role("button", name=re.compile("下载.*3.*节点报告")).click()
        assert downloaded.value.path().read_bytes() == b"%PDF-1.6 trial"
        case.fits()
        card.get_by_role("button", name="全屏阅读").click()
        reader = page.frame_locator('iframe[title="AuditReader"]')
        expect(control(reader)).to_contain_text(nodes[1]["name"])
        expect(items_box(control(reader), 3)).to_contain_text("签署试装单.pdf")
        assert all(parse_qs(query).get("node_id") == ["trial/2"] for _, path, query in case.queries[before:] if path.startswith(ITEM))
        case.handlers.append(lambda method, path, body: (403, {"error": "meego_access_denied"}) if path == ITEM + "/summary" else None)
        change_field(page, "field_trace")
        expect(card.get_by_role("alert")).to_be_visible()
        expect(page.locator('iframe[title="AuditReader"]')).to_have_count(0)
        expect(card).not_to_contain_text("签署试装单.pdf")
        expect(ui(page).get_by_text(nodes[1]["name"])).to_have_count(0)
        assert not case.posts
        case.checked()
    finally:
        page.close()


def test_a_lost_receipt_is_settled_once_the_control_shows_the_submission(browser, dist):
    """PPAP took the submission but its receipt and the read-back were lost. Once the control shows it, a later click
    submits the files as they are then; it does not read the old submission back."""
    page = host_page(browser, 375)
    case = None
    lost = []

    def lose(method, path, body):
        if method == "POST" and path == ITEM + "/submissions" and not case.posts:
            case.posts.append(body)
            case.submit(body["request_id"])
            return 0, "abort"
        if method == "GET" and path.startswith(ITEM + "/submissions/") and not lost:
            lost.append(path)
            return 0, "abort"
        return None

    try:
        case = Host(page, dist)
        case.fresh_audit()
        case.handlers.append(lose)
        case.open()
        card = control(page)
        submit_button(card).click()
        expect(audit_summary(card)).to_have_text(PREPARING)
        first = case.posts[0]["request_id"]
        assert lost == [f"{ITEM}/submissions/{first}"]
        # The round ends and the supplier adds a file. A new selection requires a new request.
        case.summary.update(
            submission=submission(first, "accepted"),
            round=completed_round(),
            materials={"count": 4, "changed": True},
            can_submit=True,
            submission_basis="next-selection",
            audit_points=2000,
        )
        change_field(page, "field_trace")
        expect(audit_summary(card)).to_contain_text(CHANGED)
        submit_button(card).click()
        eventually(page, lambda: len(case.posts) == 2)
        second = case.posts[1]["request_id"]
        assert second != first and UUID.match(second)
        assert case.summary["submission"]["request_id"] == second
        assert case.posts[1]["expected_basis"] == "next-selection"
        expect(audit_summary(card)).to_have_text(PREPARING)
        assert case.count("GET", f"{ITEM}/submissions/{first}") == 1
        assert not any(path == f"{ITEM}/submissions/{second}" for _method, path in case.calls)
        case.checked()
    finally:
        page.close()


def test_polling_follows_audit_progress_and_confirms_writeback(browser, dist):
    page = host_page(browser, 375)
    try:
        page.clock.install()
        case = Host(page, dist)
        estimate = {"per_file_seconds": {"low": 60.0, "high": 100.0}}
        case.fresh_audit(submission=submission("q-1", "preparing"), estimate=estimate, materials={"count": 4})
        case.open()
        card = control(page)
        status = audit_summary(card)
        expect(status).to_have_text("正在准备审核。")
        expect(actions(card)).to_have_count(0)

        case.summary.update(submission=submission("q-1", "accepted"), round=running_round(1), audited_count=3, charged_points=1500)
        page.clock.run_for(5000)
        expect(status).to_contain_text("正在审核 3 份文件，约 5 分钟")
        expect(status).to_contain_text(re.compile(r"已扣 1,?500 点"))

        case.summary.update(round=completed_round(id="round-1", number=1, supplier_items=0, settled=False))
        page.clock.run_for(5000)
        expect(status).to_contain_text("正在整理审核结果")
        expect(status).to_contain_text(re.compile(r"已扣 1,?500 点"))
        expect(card.get_by_text(re.compile(r"^(符合|不符合|尚有未确定项)$"))).to_have_count(0)

        case.summary.update(
            round=completed_round(id="round-1", number=1, supplier_items=0),
            audit_conclusion="尚有未确定项",
            writeback="pending",
            audited_count=3,
            pending=1,
            customer_pending=1,
            technical_pending=0,
            items_round="round-1",
        )
        case.items = dict(items_of("round-1", 1), groups=[], checks_state="unavailable")
        page.clock.run_for(5000)
        expect(status).to_contain_text("正在将结果写入飞书。")
        expect(card.get_by_text("尚有未确定项", exact=True)).to_be_visible()
        expect(actions(card)).to_have_count(0)

        case.summary["writeback"] = "done"
        case.items.update(checks_state="native", checks="核对控制计划")
        page.clock.run_for(5000)
        expect(status).to_contain_text("第 1 轮")
        expect(status).to_contain_text("待客户裁决 1 项")
        expect(status).to_contain_text("无需整改")
        expect(card.get_by_role("region", name="PPAP 核对项")).to_contain_text("核对控制计划")
        reads = case.count("GET", ITEM + "/summary")
        page.clock.run_for(20000)
        assert case.count("GET", ITEM + "/summary") == reads
        case.checked()
    finally:
        page.close()


def test_a_control_in_a_space_not_registered_sends_members_to_their_space_admin(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        case.handlers.append(lambda method, path, body: (403, {"error": "meego_space_not_registered"}) if path == ITEM + "/summary" else None)
        case.open()
        # Registering a space is PPAP's to do, but a member reaches PPAP through the space admin.
        expect(ui(page).get_by_role("alert")).to_have_text("这个空间还没开通 PPAP，请空间管理员联系 PPAP 开通。")
        expect(ui(page).get_by_role("button")).to_have_count(0)
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize(
    ("block", "text"),
    [
        ({"code": "meego_space_not_configured", "message": "空间管理员还没有为这类工作项设置 PPAP 审核，请联系空间管理员。"}, "空间管理员还没有为这类工作项设置 PPAP 审核，请联系空间管理员。"),
        ({"code": "no_bound_fields", "message": "这类工作项还没有设置哪种文件传到哪个栏，请联系空间管理员。"}, "这类工作项还没有设置哪种文件传到哪个栏，请联系空间管理员。"),
        ({"code": "materials_empty", "message": "要审核的栏里还没有文件。"}, EMPTY),
        ({"code": "work_item_ended", "message": "工作项已结束，不能再提交。"}, "工作项已结束。"),
    ],
)
def test_a_block_says_why_and_nothing_is_sent(browser, dist, block, text):
    page = host_page(browser, 320)
    try:
        case = Host(page, dist)
        case.fresh_audit(can_submit=False, block=block)
        if block["code"] == "materials_empty":
            case.summary["materials"] = {"count": 0}
        case.open()
        card = control(page)
        expect(audit_summary(card)).to_have_text(text)
        expect(actions(card)).to_have_count(0)

        assert not case.posts
        case.fits()
        case.checked()
    finally:
        page.close()


def test_a_refused_submission_shows_the_reason_and_a_refused_click_is_a_toast(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        case.fresh_audit()
        reason = "这批资料正在审核，请等结果出来后再提交。"
        case.submit = lambda request_id: (409, {"error": "audit_in_progress", "message": reason})
        blocked = submission("q-0", "blocked", reason_code="points_insufficient", reason="企业的 PPAP 点数不足，这次没有开始审核，请联系空间管理员。")
        case.summary["submission"] = blocked
        case.open()
        card = control(page)
        expect(audit_summary(card)).to_contain_text("企业的 PPAP 点数不足")

        submit_button(card).click()
        # PPAP's own sentence, not a second wording of the same reason.
        eventually(page, lambda: case.toasts() == [("error", reason)])
        assert len(case.posts) == 1
        assert not any(path.startswith(ITEM + "/submissions/") for _method, path in case.calls)
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("width", [320, 768, 1280])
def test_unsupported_attachments_block_the_control_at_open_and_on_change_until_corrected(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)

        def reject(name):
            problem = f"「控制计划」里的《{name}》不支持压缩包。请先解压，再将原件分放到对应附件栏，移除压缩包。"
            case.fresh_audit(can_submit=False, materials={"count": 2, "changed": True}, block={"code": "unsupported_attachment_format", "message": problem})

        reject("补充资料.rar")
        case.open()
        card = control(page)
        for detail in ("控制计划", "补充资料.rar", "解压", "分放"):
            expect(audit_summary(card)).to_contain_text(detail)
        expect(submit_button(card)).to_have_count(0)
        case.fits()
        reject("同前缀" * 12 + "补充资料.ZIP")
        change_field(page, "field_trace")
        expect(audit_summary(card)).to_contain_text("补充资料.ZIP")
        expect(audit_summary(card)).not_to_contain_text("补充资料.rar")
        expect(audit_summary(card)).to_contain_text("解压")
        expect(submit_button(card)).to_have_count(0)
        case.fits()
        assert not case.posts
        case.fresh_audit(materials={"count": 2}, audit_points=1000, submission_basis="corrected")
        change_field(page, "field_trace")
        expect(card.get_by_text(re.compile(r"最多.*1,?000\s*点"))).to_be_visible()
        submit_button(card).click()
        eventually(page, lambda: len(case.posts) == 1)
        assert case.posts[0]["expected_basis"] == "corrected"
        case.checked()
    finally:
        page.close()


def test_new_attachments_refresh_the_control_where_the_host_reports_them(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        case.fresh_audit()
        case.open()
        card = control(page)
        expect(audit_summary(card)).to_have_text("将审核 3 份文件。")
        expect(submit_button(card)).to_be_enabled()
        # The host only reports changes to the attachment keys in this scope.
        # Files only compared against are read with the round but are not audited themselves.
        case.summary["materials"] = {"count": 4, "references": 2}
        change_field(page, "field_trace")
        expect(audit_summary(card)).to_have_text(re.compile(r"审核\s*4\s*份.*2\s*份.*比对"))
        case.checked()
    finally:
        page.close()


# --- The round's items ----------------------------------------------------------------------------------


def items_box(card, number=2):
    return card.get_by_role("group", name=f"第 {number} 轮要改的地方")


@pytest.mark.parametrize("width", [1440, 900])
def test_a_round_to_fix_lists_items_by_file_in_the_work_item(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        case.items["groups"][1]["field_name"] = "7. 控制计划"
        case.open()
        card = control(page)
        expect(audit_summary(card)).to_have_text(NOT_MET)
        expect(actions(card)).to_have_count(0)
        box = items_box(card)
        for title in ("PFD-A100.pdf", "CP-A100.xlsx", "附件栏「7. 控制计划」", "PFMEA-A100.xlsx", "缺少的文件"):
            expect(box).to_contain_text(title)
        expect(box.get_by_text("2-1", exact=True)).to_be_visible()
        expect(box.get_by_text("另见 2-2（控制计划）", exact=True)).to_be_visible()
        problem = box.get_by_role("listitem").filter(has_text="孔径 Φ8")
        expect(problem).to_contain_text(LONG_PLACE)
        for value in ("2-2", "核对PFMEA和控制计划，改成一致。", "《控制计划》第 5 条"):
            expect(problem).to_contain_text(value)
        link = box.get_by_role("link", name="2-2", exact=True)
        link.press("Enter")
        expect(problem.get_by_text("2-2", exact=True)).to_be_focused()
        expect(problem.get_by_text("2-2", exact=True)).to_be_in_viewport()
        problem.get_by_role("link", name="返回引用处").click()
        expect(link).to_be_focused()
        expect(link).to_be_in_viewport()
        # The missing reference must not inherit a location or clause from the preceding file.
        missing = box.get_by_role("listitem").filter(has_text="缺少《图纸》（《控制计划》要用到）")
        expect(missing).to_contain_text("2-3")
        expect(missing).to_contain_text("补交。")
        expect(missing).not_to_contain_text("第 5 条")
        assert case.count("GET", ITEM + "/items") == 1
        case.fits()
        case.checked()
    finally:
        page.close()


def large_items(groups=9):
    items = items_of("round-2", 2)
    row = {"kind": "item", "location": "第 1 页", "fix": "补上。", "basis": "《控制计划》第 1 条"}
    items["groups"] = [
        {"key": f"g{g}", "kind": "file", "document": "控制计划", "file": f"CP-{g}.xlsx", "count": 1, "rows": [{**row, "number": f"2-{g}", "problem": f"问题 {g}"}]} for g in range(1, groups + 1)
    ]
    return items


@pytest.mark.parametrize("width", [900, 390])
def test_a_large_round_shows_its_opinions_by_file_without_individually_opening_them(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        case.items = large_items()
        count = len(case.items["groups"])
        case.summary.update(round=completed_round(supplier_items=count), audited_count=count)
        case.open()
        card = control(page)
        expect(audit_summary(card)).to_contain_text(f"需修改 {count} 处")
        box = items_box(card)
        expect(box.get_by_text("问题 1", exact=True)).to_be_visible()
        seen = box.get_by_role("listitem").all_inner_texts()
        assert len(seen) == len(case.items["groups"])
        for group, text in zip(case.items["groups"], seen, strict=True):
            row = group["rows"][0]
            assert all(row[key] in text for key in ("number", "problem", "location", "fix", "basis"))
        expect(box).to_contain_text("CP-9.xlsx")
        assert case.count("GET", ITEM + "/items") == 1
        case.fits()
        case.checked()
    finally:
        page.close()


def test_file_directory_links_to_the_correct_round_items_and_back(browser, dist):
    page = host_page(browser, 900)
    try:
        case = Host(page, dist)
        first, second, related, _missing = case.items["groups"]
        first.update(source_key="a", file="原件.xlsx", field_name="流程图")
        second.update(source_key="b", file="原件.xlsx", field_name="控制计划")
        related.update(source_key="c", field_name="PFMEA")
        entries = [{"name": group["file"], "field_name": group["field_name"], "source_key": group["source_key"], "reference": False} for group in (second, first, related)]
        entries[2:2] = [{"name": f"原件-{n}-自动装配线关键工序测量系统分析记录与零件检验标准客户确认版.xlsx", "field_name": "其他资料", "reference": False} for n in range(16)]
        case.summary.update(materials={"count": len(entries), "entries": entries}, audited_count=len(entries), pending=1)
        check = {"kind": "check", "number": "2-S1", "location": "第 9 页", "check": "核对控制计划"}
        case.items.update(checks_state="shown", check_groups=[dict(second, key="c1", kind="check", rows=[check])])
        case.open("tab")
        card = control(page)
        rows = card.get_by_role("region", name="已保存的资料").get_by_role("listitem")
        checks = card.get_by_role("region", name="PPAP 核对项")
        fixes = items_box(card)
        for action, section, number in (("整改 1 处", fixes, "2-2"), ("核对 1 项", checks, "2-S1")):
            source = rows.filter(has_text="控制计划").get_by_role("link", name=action)
            source.press("Enter")
            heading = section.get_by_role("heading", name=re.compile("控制计划"))
            expect(heading).to_be_focused()
            expect(heading).to_be_in_viewport()
            expect(section.get_by_text(number, exact=True).first).to_be_in_viewport()
            previous = card.bounding_box()["width"]
            page.set_viewport_size({"width": 375 if number == "2-2" else 900, "height": 720})
            eventually(page, lambda: card.bounding_box()["width"] != previous)
            expect(heading).to_be_in_viewport()
            expect(section.get_by_text(number, exact=True).first).to_be_in_viewport()
            heading.get_by_role("link", name="返回文件目录").click()
            expect(source).to_be_focused()
        expect(rows.filter(has_text="流程图").get_by_role("link", name=re.compile("核对"))).to_have_count(0)
        fixes.get_by_role("heading", name=re.compile("PFMEA")).get_by_role("link", name="返回文件目录").click()
        related_link = rows.filter(has_text="PFMEA").get_by_role("link", name="关联意见")
        expect(related_link).to_be_focused()
        expect(related_link).to_be_in_viewport()
        assert not case.posts
        case.fits()
        case.checked()
    finally:
        page.close()


def test_reader_distinguishes_identical_file_names_in_different_fields(browser, dist):
    page = host_page(browser, 900)
    try:
        case = Host(page, dist)
        case.items = large_items()
        fields = ("首件控制计划", "量产控制计划")
        for group, field in zip(case.items["groups"][:2], fields, strict=True):
            group.update(file="原件.xlsx", field_name=field)
        case.open("tab")
        control(page).get_by_role("button", name="全屏阅读").click()
        reader = control(page.frame_locator('iframe[title="AuditReader"]'))
        menu = reader.get_by_role("navigation", name="文件目录")
        for field in fields:
            expect(menu.get_by_role("link", name=re.compile(rf"原件\.xlsx.*{field}"))).to_be_visible()
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("entry,width", [("tab", 1237), ("mobile", 375)])
def test_long_checks_start_at_the_first_item_and_keep_the_reading_position_when_refreshed(browser, dist, entry, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        checks = [
            {
                "key": f"check-{i}",
                "kind": "check",
                "document": "追溯说明",
                "file": f"资料{i}.pdf",
                "count": 1,
                "rows": [{"kind": "check", "number": f"2-S{i}", "location": "第 3 页", "check": f"请核对第 {i} 份资料。" + "签章信息。" * 20}],
            }
            for i in range(1, 25)
        ]
        case.summary.update(pending=len(checks), round=completed_round(supplier_items=9), audited_count=9)
        case.items = dict(large_items(), checks_state="shown", check_groups=checks)
        case.open(entry)
        card = control(page)
        audit_summary(card).get_by_role("link", name="核对项 24 项").click()
        region = card.get_by_role("region", name="PPAP 核对项")
        expect(region.get_by_text("2-S1", exact=True)).to_be_in_viewport()
        marker = region.get_by_text("2-S17", exact=True)
        marker.scroll_into_view_if_needed()
        held = []
        page.route("**/items?*", lambda route: held.append(route), times=1)
        page.evaluate("window.contextListeners.forEach(cb=>cb({colorScheme:'light'}))")
        expect(card.get_by_role("status", name="读取核对项")).to_be_visible()
        expect(marker).to_have_count(0)
        eventually(page, lambda: len(held) == 1)
        held[0].fallback()
        expect(marker).to_be_in_viewport()
        expect(region.get_by_role("heading", name="核对项")).to_be_focused()
        assert not case.posts
        case.checked()
    finally:
        page.close()


def test_same_round_refresh_rechecks_native_text_without_losing_the_current_fixes(browser, dist):
    page = host_page(browser, 900)
    try:
        case = Host(page, dist)
        case.summary.update(pending=1, round=completed_round(supplier_items=9), audited_count=9)
        case.items = dict(large_items(), checks_state="native", checks="请核对原件日期。")
        case.open("tab")
        card = control(page)
        box = items_box(card)
        checks = card.get_by_role("region", name="PPAP 核对项")
        expect(checks).to_contain_text("请核对原件日期。")
        audit_summary(card).get_by_role("link", name="核对项 1 项").press("Enter")
        expect(checks).to_be_in_viewport()
        expect(checks.get_by_role("heading", name="核对项")).to_be_focused()
        checks.get_by_role("link", name="返回摘要").click()
        expect(audit_summary(card)).to_be_in_viewport()
        audit_summary(card).get_by_role("link", name="需修改 9 处").click()
        expect(box.get_by_text("问题 1", exact=True)).to_be_in_viewport()
        last = box.get_by_text("问题 9", exact=True)
        last.scroll_into_view_if_needed()
        case.items["checks"] = "请核对签章。"
        change_field(page, "field_trace")
        expect(checks).to_contain_text("请核对签章。")
        expect(checks).not_to_contain_text("请核对原件日期。")
        expect(last).to_be_in_viewport()
        case.items.update(checks_state="unavailable", checks=None)
        change_field(page, "field_trace")
        expect(checks).to_contain_text("当前无法查看核对项")
        expect(checks).not_to_contain_text("请核对签章。")
        expect(audit_summary(card).get_by_role("link", name="核对项 1 项")).to_have_count(0)
        assert not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("width", [1440, 900])
def test_long_round_reaches_the_last_item_and_returns_to_its_summary(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        case.summary["pending"] = 1
        items = items_of("round-2", 2)
        row = {"kind": "item", "location": "工作表「控制计划」C12", "fix": "补上。", "basis": "《控制计划》第 1 条"}
        items["groups"] = [
            {
                "key": f"g{g}",
                "kind": "file",
                "document": "控制计划",
                "file": f"CP-{g}.xlsx",
                "count": 4,
                "rows": [{**row, "number": f"2-{4 * g + n - 3}", "problem": f"问题 {g}-{n}，" + "说明" * 40} for n in range(4)],
            }
            for g in range(1, 6)
        ]
        case.items = items
        page.set_viewport_size({"width": width, "height": 690})
        case.open()
        card = control(page)
        expect(audit_summary(card)).to_contain_text("核对项 1 项")
        box = items_box(card)
        expect(box.get_by_text("2-20", exact=True)).to_be_attached()
        box.get_by_text("补上。", exact=True).last.scroll_into_view_if_needed()
        expect(box.get_by_text("2-20", exact=True)).to_be_in_viewport()
        expect(box.get_by_text("补上。", exact=True).last).to_be_in_viewport()
        audit_summary(card).scroll_into_view_if_needed()
        expect(audit_summary(card)).to_be_in_viewport()
        case.fits()
        case.checked()
    finally:
        page.close()


def test_short_round_needs_no_inner_scrolling(browser, dist):
    page = host_page(browser, 1440)
    try:
        case = Host(page, dist)
        case.open()
        box = items_box(control(page))
        expect(box.get_by_text("2-3", exact=True)).to_be_visible()
        assert box.evaluate("box => box.scrollHeight <= box.clientHeight")
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize(
    "entry,progress,terminal,reason",
    [("control", "recovering", "configuration", "绑定"), ("tab", "partial", "partial_failed", "其余字段")],
)
def test_writeback_recovery_keeps_the_result_and_only_directs_terminal_failures_to_an_admin(browser, dist, entry, progress, terminal, reason):
    page = host_page(browser, 820)
    try:
        case = Host(page, dist)
        case.summary.update(writeback=progress, charged_points=0)
        case.open(entry)
        card = control(page)
        status = audit_summary(card)
        expect(status).to_contain_text(re.compile("自动恢复.*无需.*重新送审"))
        expect(status).not_to_contain_text("管理员")
        if progress == "partial":
            expect(status).to_contain_text("部分结果已写入")
        expect(status).to_contain_text("未扣点")
        expect(items_box(card)).to_contain_text("孔径 Φ8")
        expect(actions(card)).to_have_count(0)
        case.summary["writeback"] = terminal
        change_field(page, "field_trace")
        expect(status).to_contain_text(re.compile(f"管理员.*{reason}"))
        expect(status).not_to_contain_text("自动恢复")
        expect(items_box(card)).to_contain_text("孔径 Φ8")
        expect(actions(card)).to_have_count(0)
        assert not case.posts
        case.checked()
    finally:
        page.close()


def test_items_are_read_once_per_round_during_writeback(browser, dist):
    page = host_page(browser, 1280)
    try:
        page.clock.install()
        case = Host(page, dist)
        case.summary["writeback"] = "pending"
        case.open()
        card = control(page)
        expect(audit_summary(card)).to_contain_text("正在将结果写入飞书")
        expect(items_box(card)).to_be_visible()
        page.clock.run_for(5000)
        eventually(page, lambda: case.count("GET", ITEM + "/summary") == 2)
        page.clock.run_for(6000)
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.clock.run_for(1000)
        eventually(page, lambda: case.count("GET", ITEM + "/summary") >= 3)
        assert case.count("GET", ITEM + "/items") == 1
        # The next round is written: its items are read once.
        case.items = items_of("round-3", 3)
        case.summary.update(submission=submission("q-3", "accepted"), round=completed_round(id="round-3", number=3), items_round="round-3", writeback="done")
        with page.expect_response("**/summary*"):
            page.clock.run_for(10000)
        expect(items_box(card, 3)).to_be_visible()
        expect(audit_summary(card)).to_have_text(re.compile(r"(?=.*第 3 轮)(?=.*3 份文件)(?=.*需修改 3 处)"))
        reads = case.count("GET", ITEM + "/summary")
        page.clock.run_for(20000)
        assert case.count("GET", ITEM + "/summary") == reads
        assert case.count("GET", ITEM + "/items") == 2
        case.checked()
    finally:
        page.close()


def test_items_not_readable_now_say_so_and_are_read_again_on_request(browser, dist):
    page = host_page(browser, 1280)
    failing = [True]
    try:
        case = Host(page, dist)
        case.handlers.append(lambda method, path, body: (500, {"error": "internal"}) if path == ITEM + "/items" and failing[0] else None)
        case.open()
        card = control(page)
        expect(audit_summary(card)).to_have_text(NOT_MET)
        expect(card.get_by_text("暂时无法读取审核明细。")).to_be_visible()
        failing[0] = False
        card.get_by_role("button", name="重试").click()
        expect(items_box(card)).to_be_visible()
        expect(card.get_by_text("暂时无法读取审核明细", exact=False)).to_have_count(0)
        assert case.count("GET", ITEM + "/items") == 2
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("scenario", ["summary-only", "both", "new-round", "summary-down", "items-down", "double-click", "held-enter"])
def test_supplier_refresh_recovers_current_items_after_summary_failure(browser, dist, scenario):
    page = host_page(browser, 960)
    try:
        case = Host(page, dist, context="{ spaceId: 'space', workObjectId: 'story', workItemId: 17, nodeId: 'supplier' }")
        case.summary.update(node_id="supplier", round=completed_round(outcome="incomplete", missing_items=1), audit_conclusion=None, block=None, can_submit=True, audit_points=1500)
        failing = set() if scenario == "summary-only" else {ITEM + "/items"}
        case.handlers.append(lambda method, path, body: (500, {"error": "internal"}) if path in failing else None)
        case.open()
        card = control(page)
        summary = audit_summary(card)
        failure = card.get_by_text("暂时无法读取审核明细")
        stale = summary.get_by_text("上次")
        retry = card.get_by_role("button", name="重试", exact=True)
        refresh = card.get_by_role("button", name="刷新", exact=True)
        expect(summary).to_contain_text("第 2 轮未审完")
        expect(failure if failing else items_box(card)).to_be_visible()
        failing.add(ITEM + "/summary")
        page.evaluate("window.contextListeners.forEach(cb=>cb({colorScheme:'light'}))")
        expect(stale).to_be_visible()
        expect(items_box(card)).to_be_hidden()
        expect(retry).to_be_hidden()
        expect(submit_button(card)).to_be_hidden()

        number = 3 if scenario == "new-round" else 2
        if number == 3:
            case.summary["round"].update(id="round-3", number=3)
            case.summary["items_round"] = "round-3"
            case.items = items_of("round-3", 3)
        failing.clear()
        if scenario in ("summary-down", "items-down"):
            failing.add(f"{ITEM}/{scenario.removesuffix('-down')}")
            with page.expect_response(lambda response: response.status == 500):
                refresh.click()
            failing.clear()
            expect(items_box(card)).to_be_hidden()
            if scenario == "summary-down":
                expect(stale).to_be_visible()
                expect(retry).to_be_hidden()
                refresh.click()
            else:
                expect(stale).to_be_hidden()
                expect(failure).to_be_visible()
                retry.click()
        elif scenario == "double-click":
            refresh.dblclick(delay=100)
        elif scenario == "held-enter":
            refresh.focus()
            page.keyboard.down("Enter")
            expect(submit_button(card)).to_be_visible()
            page.keyboard.down("Enter")
            page.keyboard.up("Enter")
        else:
            refresh.click()

        expect(items_box(card, number).get_by_text(f"{number}-1", exact=True)).to_be_visible()
        expect(summary).to_contain_text(f"第 {number} 轮未审完")
        expect(stale).to_be_hidden()
        expect(submit_button(card)).to_be_enabled()
        expect(failure).to_be_hidden()
        if number == 3:
            expect(items_box(card, 2)).to_be_hidden()
        assert not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("unavailable", ["items", "fields"])
def test_repeated_refresh_cannot_submit_when_materials_become_readable(browser, dist, unavailable):
    page = host_page(browser, 960)
    try:
        case = Host(page, dist)
        if unavailable == "items":
            case.items = {"state": "unavailable"}
        else:
            case.summary.update(block={"code": "audit_fields_unavailable"})
        case.open()
        card = control(page)
        refresh = card.get_by_role("button", name="刷新", exact=True)
        expect(refresh).to_be_visible()
        case.fresh_audit(audit_points=1500)
        refresh.dblclick(delay=100)
        expect(submit_button(card)).to_be_enabled()
        assert not case.posts
        case.checked()
    finally:
        page.close()


def test_items_of_another_round_than_the_summary_names_are_not_drawn(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        case.items = items_of("round-3", 3)
        case.open()
        card = control(page)
        expect(card.get_by_text("无法确认本轮审核明细。")).to_be_visible()
        expect(card.get_by_role("group")).to_have_count(0)
        expect(audit_summary(card)).to_have_count(0)
        expect(card.get_by_role("button", name=re.compile("全屏阅读|整包报告"))).to_have_count(0)
        case.summary.update(round=completed_round(id="round-3", number=3), items_round="round-3")
        card.get_by_role("button", name="刷新").click()
        expect(items_box(card, 3)).to_be_visible()
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("field", ["field_trace", "role_owners"])
def test_a_refreshed_control_drops_historical_evidence_and_reads_it_again_after_access_returns(browser, dist, field):
    page = host_page(browser, 1280)
    try:
        page.clock.install()
        case = Host(page, dist)
        original = dict(case.summary)
        case.open()
        card = control(page)
        expect(items_box(card)).to_be_visible()
        page.clock.run_for(6000)
        case.summary.update(evidence_limited=True, round=None, items_round=None, audit_conclusion=None, can_submit=False)
        pending = []
        page.route("**/summary", lambda route: pending.append(route), times=1)
        change_field(page, field)
        page.clock.run_for(1000)
        eventually(page, lambda: bool(pending))
        expect(card.get_by_role("region", name="整改意见")).to_have_count(0)
        expect(card.get_by_text("2-1", exact=True)).to_have_count(0)
        if field == "field_trace":
            pending.pop().abort()
            expect(card.get_by_role("alert")).to_be_visible()
            expect(card.get_by_text("不符合", exact=True)).to_have_count(0)
            expect(submit_button(card)).to_have_count(0)
            card.get_by_role("button", name="刷新").click()
        else:
            pending.pop().fallback()
        expect(audit_summary(card)).to_contain_text("无法核对")
        expect(card.get_by_text("2-1", exact=True)).to_have_count(0)
        case.summary = original
        card.get_by_role("button", name="刷新").click()
        expect(items_box(card)).to_be_visible()
        assert case.count("GET", ITEM + "/items") == 2
        assert not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize(("status", "code"), [(403, "meego_access_denied"), (404, "meego_work_item_not_found")])
def test_refresh_after_access_ends_removes_previous_round_and_actions(browser, dist, status, code):
    page = host_page(browser, 1280)
    try:
        page.clock.install()
        case = Host(page, dist)
        case.open()
        expect(items_box(control(page))).to_be_visible()
        case.handlers.append(lambda method, path, body: (status, {"error": code}) if path == ITEM + "/summary" else None)
        page.clock.run_for(6000)
        change_field(page, "field_trace")
        page.clock.run_for(1000)
        expect(ui(page).get_by_role("alert")).to_be_visible()
        expect(ui(page).get_by_role("button")).to_have_count(0)
        expect(items_box(control(page))).to_have_count(0)
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("change", ["work_item", "viewer", "node"])
def test_reused_control_drops_previous_items_and_reenters_as_current_viewer(browser, dist, change):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        case.open()
        expect(items_box(control(page))).to_be_visible()
        before_switch = len(case.queries)
        target = ITEM.rsplit("/", 1)[0] + "/18" if change == "work_item" else ITEM
        case.handlers.append(lambda method, path, body: (403, {"error": "meego_access_denied"}) if path == target + "/summary" else None)
        page.evaluate(
            """async change => {
            if (change === 'work_item') window.hostContext.workItemId = 18;
            if (change === 'viewer') window.viewer = 'someone-else';
            if (change === 'node') window.hostContext.nodeId = 'trial';
            const next = await window.JSSDK.Context.load();
            for (const listener of window.contextListeners) listener(next);
        }""",
            change,
        )
        expect(ui(page).get_by_role("alert")).to_have_text("你的账号不能访问这个工作项，请联系空间管理员。")
        expect(items_box(control(page))).to_have_count(0)
        expect(ui(page).get_by_role("button")).to_have_count(0)
        assert len(case.sessions) == 2
        if change == "node":
            assert ("GET", ITEM + "/summary", "node_id=trial") in case.queries[before_switch:]
        else:
            case.check_summary_query(target, since=before_switch)
        case.checked()
    finally:
        page.close()


def test_a_host_without_node_context_cannot_keep_a_single_node_result_after_a_second_node_is_enabled(browser, dist):
    page = host_page(browser, 960)
    try:
        case = Host(page, dist)
        case.open()
        expect(items_box(control(page))).to_be_visible()
        failure = {"error": "meego_node_required", "message": "请更新插件并选择送审节点。"}
        case.handlers.append(lambda method, path, body: (409, failure) if path == ITEM + "/summary" else None)
        page.evaluate("async () => { for (const fn of window.contextListeners) fn(await window.JSSDK.Context.load()); }")
        expect(ui(page).get_by_role("alert")).to_have_text(failure["message"])
        expect(items_box(control(page))).to_have_count(0)
        expect(submit_button(control(page))).to_have_count(0)
        assert not case.posts
        case.checked()
    finally:
        page.close()


def test_session_renewal_does_not_resend_a_submission_after_viewer_changes(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        case.fresh_audit()
        case.open()
        expect(submit_button(control(page))).to_be_enabled()
        page.evaluate("""() => {
            const auth = window.JSSDK.utils.getAuthCode;
            window.JSSDK.utils.getAuthCode = () => { window.viewer = 'new'; return auth(); };
        }""")

        def expired(method, path, body):
            if path == ITEM + "/submissions":
                return 401, {"error": "expired"}
            if path == ITEM + "/summary":
                return 403, {"error": "meego_access_denied"}

        case.handlers.append(expired)
        submit_button(control(page)).click()
        expect(ui(page).get_by_role("alert")).to_have_text("你的账号不能访问这个工作项，请联系空间管理员。")
        assert case.count("POST", ITEM + "/submissions") == 1
        expect(items_box(control(page))).to_have_count(0)
        case.checked()
    finally:
        page.close()


def test_items_refused_end_the_control_like_a_refused_summary(browser, dist):
    page = host_page(browser, 1280)
    try:
        page.clock.install()
        case = Host(page, dist)
        case.handlers.append(lambda method, path, body: (403, {"error": "meego_access_denied"}) if path == ITEM + "/items" else None)
        case.open()
        expect(ui(page).get_by_role("alert")).to_have_text("你的账号不能访问这个工作项，请联系空间管理员。")
        expect(ui(page).get_by_role("button")).to_have_count(0)
        # Returning preserves the denial.
        page.clock.run_for(6000)
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.clock.run_for(1000)
        assert case.count("GET", ITEM + "/summary") == 1
        page.clock.run_for(1000)
        expect(ui(page).get_by_role("alert")).to_have_text("你的账号不能访问这个工作项，请联系空间管理员。")
        assert case.count("GET", ITEM + "/items") == 1
        case.checked()
    finally:
        page.close()


def test_a_tablet_browser_on_the_web_resource_gets_the_web_control(browser, dist):
    # A tablet's browser says Android (or, on iPadOS, Mac with touch), yet the host loads the web resource there.
    tablet = "Mozilla/5.0 (Linux; Android 14; SM-X710) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    page = browser.new_page(viewport={"width": 1024, "height": 720}, has_touch=True, user_agent=tablet)
    try:
        case = Host(page, dist)
        case.open()
        card = control(page)
        expect(audit_summary(card)).to_have_text(NOT_MET)
        expect(items_box(card)).to_contain_text("PFD-A100.pdf")
        expect(actions(card)).to_have_count(0)
        case.checked()
    finally:
        page.close()


def test_the_phone_keeps_the_failure_and_retry_visible_together(browser, dist):
    page = host_page(browser, 390)
    try:
        case = Host(page, dist)
        case.handlers.append(lambda method, path, body: (500, {"error": "unavailable"}) if path == ITEM + "/summary" else None)
        case.open()
        card = control(page)
        alert = card.get_by_role("alert")
        expect(alert).to_be_visible()
        retry = card.get_by_role("button", name="刷新")
        expect(alert).to_be_in_viewport(ratio=1)
        expect(retry).to_be_in_viewport(ratio=1)
        retry.click(trial=True)
        case.fits()
        case.checked()
    finally:
        page.close()


def test_the_phone_page_lists_the_items_by_file_and_submits_at_the_bottom(browser, dist):
    page = host_page(browser, 390)
    try:
        case = Host(page, dist)
        case.summary["pending"] = 1
        case.items["groups"][1]["field_name"] = "7. 控制计划"
        # A place can list hundreds of cells.
        many = "、".join(f"工作表「控制计划」C{row}" for row in range(12, 40))
        case.items["groups"][1]["rows"][0]["location"] = many
        # Enough items that the list is longer than the screen whatever the fonts.
        more = {"kind": "item", "problem": "重复性和再现性的结论没有填写", "fix": "补上结论。", "basis": "《测量系统分析》第 2 条"}
        rows = [more | {"number": f"2-{n}", "location": f"工作表「GRR」B{n}"} for n in range(4, 9)]
        case.items["groups"].insert(2, {"key": "g2b", "kind": "file", "document": "测量系统分析", "file": "MSA-A100.xlsx", "count": len(rows), "rows": rows})
        case.open()
        card = control(page)
        expect(audit_summary(card)).to_contain_text("核对项 1 项")

        box = items_box(card)
        for text in ("PFD-A100.pdf", "CP-A100.xlsx", "附件栏「7. 控制计划」"):
            expect(box).to_contain_text(text)
        first = box.get_by_role("listitem").filter(has_text="2-1")
        for value in ("第 1 页", "未见异常处理的工序、标注或书面说明"):
            expect(first).to_contain_text(value)
        expect(box).to_contain_text("需要：有异常处理的工序或标注。")
        expect(box).to_contain_text("另见 2-2（控制计划）")
        expect(box).to_contain_text("缺少的文件")
        expect(box.get_by_role("listitem").filter(has_text="2-3")).to_contain_text("缺少《图纸》（《控制计划》要用到）")
        expect(box).to_contain_text("《控制计划》第 5 条")
        expect(box).to_contain_text(many)
        last = box.get_by_text("缺少《图纸》", exact=False)
        last.scroll_into_view_if_needed()
        expect(last).to_be_in_viewport(ratio=1)
        entries = [{"name": f"新资料-{i}-" + "同名前缀" * 12 + ".xlsx", "field_name": "控制计划", "reference": False} for i in range(3)]
        case.summary.update(materials={"count": 3, "changed": True, "entries": entries}, can_submit=True, block=None, audit_points=1500)
        change_field(page, "field_trace")
        price = card.get_by_text(re.compile(r"最多.*1,?500\s*点"))
        expect(price).to_be_in_viewport(ratio=1)
        card.get_by_text(entries[-1]["name"], exact=True).scroll_into_view_if_needed()
        expect(price).to_be_in_viewport(ratio=1)
        button = submit_button(card)
        expect(button).to_be_in_viewport(ratio=1)
        button.click()
        expect(audit_summary(card)).to_have_text(PREPARING)
        assert len(case.posts) == 1 and case.posts[0]["expected_basis"] == "shown-selection"
        assert case.count("GET", ITEM + "/items") == 1
        case.fits()
        case.checked()
    finally:
        page.close()


# --- Recovery and audit delivery -------------------------------------------------------------------------


@pytest.mark.parametrize("worded", [True, False])
def test_a_submit_ppap_answers_it_could_not_take_says_ppaps_sentence_not_a_doubt(browser, dist, worded):
    page = host_page(browser, 1280)
    case = None
    # PPAP's own sentence; without one, the control's words for the code.
    sentence = "暂时读不到飞书项目，这次没有提交，请稍后再点。" if worded else "暂时读不到飞书项目，请稍后再点。"

    def unreadable(method, path, body):
        if method != "POST" or path != ITEM + "/submissions" or case.posts:
            return None
        case.posts.append(body)
        return 502, {"error": "meego_unavailable"} | ({"message": sentence} if worded else {})

    try:
        case = Host(page, dist)
        case.handlers.append(unreadable)
        case.fresh_audit()
        case.open()
        card = control(page)
        submit_button(card).click()
        # PPAP holds no submission under this id and said why: its sentence, and the line stays what it was.
        eventually(page, lambda: case.toasts() == [("error", sentence)])
        expect(audit_summary(card)).to_have_text("将审核 3 份文件。")
        expect(card).not_to_contain_text("暂未确认提交结果")
        submit_button(card).click()
        expect(audit_summary(card)).to_have_text(PREPARING)
        assert len(case.posts) == 2 and case.posts[0]["request_id"] != case.posts[1]["request_id"]
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize(("entry", "width", "guidance"), [("control", 1280, "请联系空间管理员。"), ("tab", 375, "请核对「测量系统分析」的附件栏及查看权限。")])
def test_unreadable_audit_fields_only_offer_a_refresh(browser, dist, entry, width, guidance):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        case.fresh_audit(unaudited_fields=[{"name": "其他证明", "count": 2}])
        normal = case.summary
        # PPAP could not read all the attachments.
        case.summary = normal | {"can_submit": False, "block": {"code": "audit_fields_unavailable", "message": guidance}}
        case.open(entry)
        card = control(page)
        expect(audit_summary(card)).to_have_text(guidance)
        expect(card).not_to_contain_text("将审核")
        expect(actions(card)).to_have_text(["刷新"])
        reads = case.count("GET", ITEM + "/summary")
        outside = card.get_by_role("region", name="未纳入审核的附件")
        expect(outside).to_contain_text("其他证明")
        expect(outside).to_contain_text("不影响送审")
        card.get_by_role("button", name="刷新").click()
        eventually(page, lambda: case.count("GET", ITEM + "/summary") == reads + 1)
        expect(audit_summary(card)).to_have_text(guidance)
        case.summary = normal
        card.get_by_role("button", name="刷新").press("Enter")
        expect(outside).to_contain_text("其他证明")
        expect(outside).to_contain_text("无需删除")
        case.fits()
        expect(audit_summary(card)).to_contain_text("3 份文件")
        expect(actions(card)).to_have_text(["发起审核"])
        assert not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize(
    ("status", "code", "own"),
    [
        (400, "invalid_submission_request", "这次提交没有发出去，请刷新页面后再发起审核。"),
        (404, "meego_work_item_not_found", "找不到这个工作项，可能已被删除，或者你看不到它。"),
    ],
)
def test_a_refusal_is_said_in_ppaps_sentence_and_in_the_controls_own_words_only_without_one(browser, dist, status, code, own):
    page = host_page(browser, 1280)
    sent = []
    theirs = "PPAP 自己给的一句话。"

    def refuse(method, path, body):
        if method != "POST" or path != ITEM + "/submissions":
            return None
        sent.append(path)
        return status, {"error": code} | ({"message": theirs} if len(sent) > 1 else {})

    try:
        case = Host(page, dist)
        case.fresh_audit()
        case.handlers.append(refuse)
        case.open()
        card = control(page)
        button = submit_button(card)
        button.click()
        if code == "meego_work_item_not_found":
            expect(ui(page).get_by_role("alert")).to_have_text(own)
            expect(ui(page).get_by_role("button")).to_have_count(0)
            case.checked()
            return
        eventually(page, lambda: case.toasts() == [("error", own)])
        expect(button).to_be_enabled()
        button.click()
        eventually(page, lambda: case.toasts() == [("error", own), ("error", theirs)])
        # Refused is refused: nothing is read back as if it might have gone through, and no code is shown.
        assert not any(path.startswith(ITEM + "/submissions/") for _method, path in case.calls)
        expect(card).not_to_contain_text(code)
        expect(audit_summary(card)).to_have_text("将审核 3 份文件。")
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("can_submit", [True, False])
def test_audit_delivers_a_current_result_and_checks_permission_after_replacement(browser, dist, can_submit):
    page = host_page(browser, 900)
    try:
        case = Host(page, dist)
        case.summary.update(
            audit_conclusion="不符合",
            can_submit=False,
            block={"code": "audit_current", "message": None},
            standard="联合汽车电子",
            pending=1,
            audited_count=2,
            reference_count=1,
            writeback="pending",
            unaudited_fields=[{"name": "附加证明", "count": 2}],
        )
        case.items.update(
            checks_state="shown",
            check_groups=[
                {
                    "key": "c1",
                    "kind": "check",
                    "document": "控制计划",
                    "file": "CP-A100.xlsx",
                    "count": 1,
                    "rows": [{"kind": "check", "number": "2-S1", "location": "第 9 页", "check": "核对控制计划"}],
                }
            ],
        )
        case.open("tab")
        card = control(page)
        expect(card.get_by_text("不符合", exact=True)).to_be_visible()
        expect(audit_summary(card)).to_contain_text("核对项 1 项")
        expect(audit_summary(card)).to_contain_text(re.compile(r"2 份文件.*1 份仅用于比对"))
        expect(audit_summary(card)).to_contain_text("正在将结果写入飞书")
        expect(card.get_by_role("region", name="PPAP 核对项")).to_contain_text("核对控制计划")
        expect(card.get_by_role("region", name="PPAP 核对项")).to_contain_text("第 9 页")
        expect(audit_summary(card)).to_contain_text("联合汽车电子")
        expect(card.get_by_role("region", name="未纳入审核的附件")).to_contain_text(re.compile(r"附加证明.*2 份"))
        expect(card.get_by_text("第 1 页", exact=True)).to_be_visible()
        expect(actions(card)).to_have_count(0)

        case.summary["materials"]["changed"] = True
        case.summary.update(audit_conclusion=None, pending=None, items_round=None, block=None, can_submit=can_submit, audit_points=1500)
        change_field(page, "field_trace")
        expect(audit_summary(card)).to_contain_text("资料已变更")
        expect(card.get_by_text("不符合", exact=True)).to_have_count(0)
        expect(card.get_by_text("第 1 页", exact=True)).to_have_count(0)
        expect(card.get_by_text("核对控制计划", exact=True)).to_have_count(0)
        if can_submit:
            expect(card.get_by_text(re.compile(r"最多.*1,?500\s*点"))).to_be_visible()
            card.get_by_role("button", name="发起审核").click()
            expect(audit_summary(card)).to_contain_text(PREPARING)
            assert len(case.posts) == 1 and case.posts[0]["expected_basis"] == "shown-selection"
        else:
            expect(actions(card)).to_have_count(0)
            assert not case.posts
        case.checked()
    finally:
        page.close()


# --- The configuration page ----------------------------------------------------------------------------

CUSTOMERS = [
    {"code": "uaes", "name": "联合汽车电子", "types": [{"code": "T11", "name": "控制计划"}], "reference_kinds": [{"code": "图纸", "name": "零件图纸"}]},
    {"code": "nio", "name": "蔚来", "types": [{"code": "T11", "name": "控制计划"}, {"code": "T01a", "name": "测量报告"}], "reference_kinds": []},
    {"code": "li", "name": "理想", "types": [{"code": "T11", "name": "控制计划"}, {"code": "T01", "name": "全功能检验报告"}], "reference_kinds": []},
]
CATALOG = [
    {"field_key": "selected", "name": "项目控制文件", "type": "attachment"},
    {"field_key": "homonym", "name": "控制计划", "type": "attachment"},
]
OUTPUTS = {
    "conclusion": {"field_key": "review", "options": {"PASS": "ok", "NG": "no", "UNKNOWN": "check"}},
    "opinion": "supplier",
    "checks": "quality",
    "feedback": {},
}
DESTINATIONS = [
    {"field_key": "review", "type": "select", "name": "预审结论", "options": [{"key": "ok", "name": "符合"}, {"key": "no", "name": "不符合"}, {"key": "check", "name": "待审核"}]},
    {"field_key": "supplier", "type": "multi_text", "name": "供应商意见"},
    {"field_key": "quality", "type": "multi_text", "name": "评审依据"},
    {"field_key": "feedback", "type": "multi_text", "name": "就地整改"},
]
NODE = {"kind": "node", "template_id": "mechanical", "node_id": "upload"}


class Configuration:
    def __init__(self, *, lost=None, remaining=97500, sibling=False):
        self.remaining = remaining
        self.sibling = sibling
        self.requests = []
        self.saved = None
        self.lost = lost

    def __call__(self, method, path, body):
        if (method, path) != ("POST", "/integrations/meego/configuration"):
            return None
        self.requests.append(body)
        operation, scope = body["operation"], body.get("scope")
        if operation == "save":
            self.saved = body["settings"] | {"scope": scope, "revision": body["expected_revision"] + 1}
        if operation == "disable":
            self.saved = None
            scope = None
        if self.lost == operation:
            return 0, "abort"
        template = (scope or {}).get("template_id")
        scopes = [{key: self.saved[key] for key in ("scope", "customer", "revision")}] if self.saved else []
        nodes = [{"key": "upload", "name": "资料递交"}]
        if self.sibling and body.get("work_item_type_key"):
            scopes.insert(0, {"scope": NODE | {"node_id": "trial"}, "customer": "uaes", "revision": 7})
            nodes.append({"key": "trial", "name": "试装确认"})
        return 200, {
            "space": {"name": "样板间", "points": {"remaining": self.remaining}},
            "work_item_types": [{"key": "parts", "name": "零件送审"}],
            "work_item_type_key": body.get("work_item_type_key"),
            "customers": CUSTOMERS,
            "templates": [{"key": "mechanical", "name": "机械件"}] if (scope or {}).get("kind") == "node" else [],
            "nodes": nodes if template == "mechanical" else [],
            "configured_scopes": scopes,
            "catalog": CATALOG if scope in (NODE, {"kind": "work_item"}) else [],
            "output_catalog": DESTINATIONS,
            "settings": self.saved if self.saved and self.saved["scope"] == scope else None,
        }


def chosen(page, combobox):
    return ui(page).get_by_role("combobox", name=combobox, exact=True)


def pick(page, combobox, option):
    expect(ui(page).get_by_role("option")).to_have_count(0)
    chosen(page, combobox).click()
    ui(page).get_by_role("option", name=option).click()
    expect(ui(page).get_by_role("option")).to_have_count(0)


def choose_source(page, *, node=False):
    pick(page, "工作项类型", "零件送审")
    bind_source(page, node=node)


def bind_source(page, *, node):
    pick(page, "资料范围", "指定节点" if node else "工作项")
    if node:
        pick(page, "流程模板", "机械件")
        pick(page, "资料节点", "资料递交")
    pick(page, "审核标准", "联合汽车电子")
    ui(page).get_by_role("button", name="添加资料").click()
    pick(page, "原生附件栏", "项目控制文件")
    pick(page, "资料用途", "控制计划")


def test_admin_can_read_and_select_the_distinguishing_end_of_a_long_option(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        api = Configuration()
        prefix = "采购件前期质量策划 AQP " + "审核资料递交与审核结果汇总" * 2
        target = prefix + "（机械件）"

        def catalog(method, path, body):
            reply = api(method, path, body)
            if reply:
                reply[1]["work_item_types"] = [{"key": "other", "name": prefix + "（电子件）"}, {"key": "parts", "name": target}]
            return reply

        case.handlers.append(catalog)
        case.open("configuration")
        chosen(page, "工作项类型").click()
        option = ui(page).get_by_role("option", name=target)
        expect(option).to_be_in_viewport(ratio=1)
        assert option.evaluate("o => o.scrollWidth <= o.clientWidth")
        option.click()
        expect(chosen(page, "资料范围")).to_be_visible()
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("node", [True, False])
def test_admin_selects_one_source_and_maps_outputs_before_enabling(browser, dist, node):
    page = host_page(browser, 1000)
    try:
        case = Host(page, dist)
        api = Configuration(lost="save", sibling=node)
        case.handlers.append(api)
        case.open("configuration")
        expect(chosen(page, "工作项类型")).to_be_visible()
        assert len(api.requests) == 1 and "work_item_type_key" not in api.requests[0]
        choose_source(page, node=node)
        if node:
            expect(ui(page).get_by_role("button", name=re.compile("试装确认"))).to_be_visible()
        pick(page, "附件旁反馈（可选）", "就地整改")
        save = ui(page).get_by_role("button", name="保存并启用")
        expect(save).to_be_disabled()
        pick(page, "审核结论", "预审结论")
        pick(page, "「符合」写为", re.compile("(?<!不)符合"))
        pick(page, "「不符合」写为", "不符合")
        pick(page, "「尚有未确定项」写为", "待审核")
        pick(page, "审核意见", "供应商意见")
        pick(page, "核对项", "评审依据")
        expect(save).to_be_enabled()
        assert not api.saved
        save.click()
        # The receipt was lost. Only the configuration read back from PPAP may appear as active.
        expect(ui(page).get_by_role("button", name="修改配置")).to_be_visible()
        assert [request["operation"] for request in api.requests if request["operation"] != "read"] == ["save"]
        assert api.requests[-1]["operation"] == "read"
        assert api.requests[-2]["expected_revision"] == 0
        assert api.saved == {
            "scope": NODE if node else {"kind": "work_item"},
            "customer": "uaes",
            "revision": 1,
            "type_fields": [{"field_key": "selected", "type_code": "T11", "reference": False}],
            "outputs": OUTPUTS | {"feedback": {"selected": "feedback"}},
        }
        for label in ("项目控制文件", "送审 · 控制计划", "预审结论", "评审依据", "供应商意见", "就地整改"):
            expect(ui(page).get_by_text(label, exact=True)).to_be_visible()
        ui(page).get_by_role("button", name="停用", exact=True).click()
        ui(page).get_by_role("button", name="确认停用").click()
        expect(ui(page).get_by_role("button", name="停用", exact=True)).to_have_count(0)
        assert [r["expected_revision"] for r in api.requests if r["operation"] == "disable"] == [1] and api.saved is None
        if node:
            assert all(r["scope"] == NODE for r in api.requests if r["operation"] != "read")
            expect(ui(page).get_by_role("button", name=re.compile("已启用.*1.*节点"))).to_be_visible()
        bind_source(page, node=node)
        expect(chosen(page, "原生附件栏")).to_contain_text("项目控制文件")
        assert len({request["code"] for request in api.requests}) == len(api.requests)
        assert not case.sessions
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("missing", ["template", "node"])
def test_an_unlisted_binding_can_be_disabled_without_opening_its_missing_form(browser, dist, missing):
    page = host_page(browser, 560)
    try:
        case = Host(page, dist)
        api = Configuration(sibling=True, lost="disable")
        scope = NODE | {"node_id": "removed", "template_id": "retired" if missing == "template" else "mechanical"}
        api.saved = {"scope": scope, "revision": 3, "customer": "uaes"}
        case.handlers.append(api)
        case.open("configuration")
        pick(page, "工作项类型", "零件送审")
        pick(page, "资料范围", "工作项")
        ui(page).get_by_role("button", name=re.compile("已启用.*资料节点")).click()
        if missing == "node":
            pick(page, "流程模板", "机械件")
            expect(ui(page).get_by_role("button", name=re.compile("试装确认"))).to_be_visible()
        for action in ("取消", "确认停用"):
            ui(page).get_by_role("button", name="停用此绑定").click()
            expect(ui(page).get_by_text(re.compile(f"停用后.*{scope['template_id']}.*removed"))).to_be_visible()
            case.fits()
            assert not any(r["operation"] != "read" for r in api.requests)
            ui(page).get_by_role("button", name=action, exact=True).click()
        expect(ui(page).get_by_role("button", name="已启用 1 个资料节点", exact=True)).to_be_visible()
        assert [(r["scope"], r["expected_revision"]) for r in api.requests if r["operation"] == "disable"] == [(scope, 3)]
        assert api.requests[-1]["operation"] == "read" and "scope" not in api.requests[-1]
        assert not any(r.get("scope") == scope and r["operation"] == "read" for r in api.requests)
        case.checked()
    finally:
        page.close()


def test_admin_can_change_just_the_opinion_field_for_future_rounds(browser, dist):
    page = host_page(browser, 920)
    try:
        case = Host(page, dist)
        api = Configuration()
        api.saved = {
            "scope": {"kind": "work_item"},
            "customer": "uaes",
            "revision": 2,
            "type_fields": [{"field_key": "selected", "type_code": "T11", "reference": False}],
            "outputs": OUTPUTS,
        }
        case.handlers.append(api)
        case.open("configuration")
        pick(page, "工作项类型", "零件送审")
        pick(page, "资料范围", "工作项")
        edit = ui(page).get_by_role("button", name="修改配置")
        edit.click()
        save = ui(page).get_by_role("button", name="保存并启用")
        expect(save).to_be_disabled()
        pick(page, "审核意见", "就地整改")
        save.click()
        expect(edit).to_be_visible()
        assert api.saved["revision"] == 3
        assert api.saved["outputs"] == OUTPUTS | {"opinion": "feedback"}
        expect(ui(page).get_by_text("就地整改", exact=True)).to_be_visible()
        case.checked()
    finally:
        page.close()


def test_changing_standards_does_not_reuse_matching_input_names_or_writeback_fields(browser, dist):
    page = host_page(browser, 720)
    try:
        case = Host(page, dist)
        api = Configuration()
        case.handlers.append(api)
        case.open("configuration")
        choose_source(page)
        pick(page, "审核结论", "预审结论")
        for customer in ("蔚来", "理想"):
            pick(page, "审核标准", customer)
            expect(ui(page).get_by_role("button", name="保存并启用")).to_be_disabled()
            unused = ui(page).get_by_role("region", name="未接入的附件栏")
            expect(unused.get_by_text("项目控制文件", exact=True)).to_be_visible()
            expect(chosen(page, "原生附件栏").filter(has_text="项目控制文件")).to_have_count(0)
            expect(ui(page).get_by_text("预审结论", exact=True)).to_be_hidden()
        assert all(r["operation"] == "read" for r in api.requests)
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize(
    ("code", "text"),
    [
        ("meego_space_admin_required", "只有本空间管理员可以修改 PPAP 设置。"),
        # Registering a space is PPAP's to do; its admins cannot.
        ("meego_space_not_registered", "这个空间还没开通 PPAP，请联系 PPAP 开通。"),
    ],
)
def test_configuration_is_for_space_admins_of_registered_spaces_only(browser, dist, code, text):
    page = host_page(browser, 1280)
    requests = []

    def denied(method, path, body):
        if path != "/integrations/meego/configuration":
            return None
        requests.append(body)
        return 403, {"code": code, "message": "没有权限。"}

    try:
        case = Host(page, dist)
        case.handlers.append(denied)
        case.open("configuration")
        expect(ui(page).get_by_role("alert")).to_have_text(text)
        expect(ui(page).get_by_role("button")).to_have_count(0)
        assert len(requests) == 1 and requests[0]["operation"] == "read" and not case.sessions
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("view", ["control", "configuration"])
def test_resize_inside_the_same_web_host_keeps_record_access(browser, dist, view):
    page = host_page(browser, 1440)
    try:
        case = Host(page, dist)
        if view == "configuration":
            case.handlers.append(Configuration())
        case.open(view)
        if view == "configuration":
            choose_source(page)
            target = chosen(page, "原生附件栏")
        else:
            target = ui(page).get_by_text("2-1", exact=True)
        expect(target).to_be_visible()
        for width in (1440, 760, 375, 320, 900, 1440):
            page.set_viewport_size({"width": width, "height": 800})
            case.fits()
            # Check all visible records for clipping, including their scroll containers.
            records = ui(page).get_by_role("listitem").or_(target)
            overflow = records.evaluate_all("""elements => {
                const seen = new Set();
                for (const element of elements) {
                    for (let node = element; node && !seen.has(node); node = node.parentElement) {
                        seen.add(node);
                        if (node.clientWidth > 1 && node.scrollWidth > node.clientWidth + 1)
                            return [node.tagName, node.clientWidth, node.scrollWidth];
                    }
                }
                return null;
            }""")
            assert not overflow, (view, width, overflow)
        assert not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("width", [320, 960])
def test_native_node_discloses_saved_inputs_and_the_charge_for_audited_files_only(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        case.fresh_audit(
            audit_points=500,
            standard="联合汽车电子",
            materials={
                "count": 1,
                "references": 1,
                "entries": [
                    {"field_name": "过程控制", "name": "方案.xlsx", "reference": False, "purpose": "控制计划", "max_points": 500},
                    {"field_name": "技术图纸", "name": "A100-v1.2-主轴技术参数和要求.pdf", "reference": True, "purpose": "零件图纸与气泡图", "max_points": 0},
                ],
            },
            watch_field_keys=["audit", "drawing"],
        )
        case.open()
        card = control(page)
        expect(submit_button(card)).to_be_enabled()
        expect(card.get_by_text(re.compile(r"最多.*500\s*点"))).to_be_visible()
        expect(audit_summary(card)).to_contain_text("联合汽车电子")
        files = card.get_by_role("listitem")
        paid = files.filter(has_text="方案.xlsx")
        reference = files.filter(has_text="主轴技术参数")
        for value in ("过程控制", "控制计划", "500 点"):
            expect(paid.get_by_text(value)).to_be_visible()
        for value in ("技术图纸", "零件图纸与气泡图", "仅比对", re.compile(r"(?<!\d)0\s*点")):
            expect(reference.get_by_text(value)).to_be_visible()
        case.fits()
        assert not case.posts
        submit_button(card).click()
        eventually(page, lambda: len(case.posts) == 1)
        assert case.posts[0]["expected_basis"] == "shown-selection"
        case.checked()
    finally:
        page.close()


def test_saved_file_labels_and_position_survive_a_same_basis_refresh(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        entries = [{"name": "原件.xlsx", "field_name": "控制计划", "reference": False, "display_name": f"原件.xlsx · 提交时栏内第 {i} 份"} for i in range(1, 21)]
        case.summary.update(materials={"count": len(entries), "entries": entries})
        case.open("tab")
        files = control(page).get_by_role("region", name="已保存的资料")
        expect(files.get_by_text(entries[0]["display_name"], exact=True)).to_be_visible()
        files.get_by_role("button", name=re.compile("继续查看")).click()
        current = files.get_by_role("listitem").first.inner_text()
        assert entries[0]["display_name"] not in current
        advance = files.get_by_role("button", name=re.compile("Next|下一页"))
        advance.focus()
        with page.expect_response("**/summary*"):
            change_field(page, "field_trace")
        expect(files.get_by_role("listitem").first).to_have_text(current, use_inner_text=True)
        expect(advance).to_be_focused()
        page.keyboard.press("Enter")
        expect(files.get_by_role("listitem").first).not_to_have_text(current, use_inner_text=True)
        assert not case.posts
        case.checked()
    finally:
        page.close()


def test_tab_keeps_every_saved_file_with_its_source_and_use_until_replacement(browser, dist):
    page = browser.new_page(viewport={"width": 375, "height": 800})
    try:
        case = Host(page, dist)
        originals = [{"name": f"控制计划-{i}.xlsx", "field_name": "控制计划", "reference": False} for i in range(19)]
        drawing = {"name": "图纸-A100.pdf", "field_name": "技术图纸", "reference": True}
        entries = [*originals, drawing]
        case.summary.update(
            round=completed_round(supplier_items=0),
            audit_conclusion="符合",
            items_round=None,
            report_available=True,
            audited_count=len(originals),
            reference_count=1,
            materials={"count": len(originals), "references": 1, "entries": entries},
        )
        case.open("tab")
        card = control(page)
        expect(audit_summary(card)).to_contain_text("符合")
        files = card.get_by_role("region", name="已保存的资料")
        rows = files.get_by_role("listitem")
        expect(rows.first).to_be_visible()
        seen = []
        for _ in entries:
            seen.extend(rows.all_inner_texts())
            case.fits()
            more = files.get_by_role("button", name=re.compile("Next|下一页"))
            if not more.count() or more.is_disabled():
                break
            more.press("Enter")
        assert len(seen) == len(entries)
        for entry, text in zip(entries, seen, strict=True):
            assert entry["name"] in text and entry["field_name"] in text
            assert ("仅比对" if entry["reference"] else "送审") in text
        report = card.get_by_role("button", name=re.compile("整包报告"))
        expect(report).to_be_visible()
        case.fresh_audit(
            materials={"count": 1, "changed": True, "entries": originals[:1]},
            submission_basis="replacement",
            voided={"cause": "materials"},
            evidence_limited=True,
            unaudited_fields=[{"name": "本次附加文件", "count": 1}],
        )
        change_field(page, "field_trace")
        expect(submit_button(card)).to_be_visible()
        expect(report).to_have_count(0)
        expect(rows).to_have_count(1)
        expect(rows.first).to_contain_text(originals[0]["name"])
        expect(card.get_by_role("region", name="未纳入审核的附件")).to_contain_text("本次附加文件")
        assert not case.posts
        case.checked()
    finally:
        page.close()


def file_reports(case):
    source = {"field_name": "过程控制", "name": "控制计划.xlsx", "reference": False, "purpose": "控制计划", "max_points": 500}
    reports = [
        source
        | {
            "display_name": "控制计划.xlsx · 提交时栏内第 1 份",
            "result": {"conclusion": "NG", "rating": "有条件通过", "ng": 2, "pending": 1},
            "report_id": "82eece55-76f4-4d18-80f9-38671ef88885",
        },
        source
        | {
            "display_name": "控制计划.xlsx · 提交时栏内第 2 份",
            "result": {"conclusion": "PASS", "rating": "通过", "ng": 0, "pending": 0},
            "report_id": "180fcb3b-680e-4323-bf77-f8a3c22cd1d9",
        },
    ]
    drawing = {"name": "图纸-A100.pdf", "field_name": "技术图纸", "reference": True, "max_points": 0}
    case.summary.update(
        materials={"count": 2, "references": 1, "entries": [*reports, drawing]},
        audited_count=2,
        reference_count=1,
        pending=2,
        customer_pending=1,
        technical_pending=1,
        file_counts={"passed": 1, "conditional": 1, "failed": 0, "pending": 0, "incomplete": 0},
        report_available=True,
        bundle_available=True,
    )
    case.items.update(checks_state="native", checks="请核对原件日期。")
    return reports


def test_file_list_separates_excluded_and_ambiguous_sources_from_billed_results(browser, dist):
    page = host_page(browser, 760)
    try:
        case = Host(page, dist)
        file_reports(case)
        extra = {"name": "补充证明.pdf", "field_name": "证明附件", "purpose": "检验证明", "reference": False}
        repeated = {"name": "原件.xlsx", "field_name": "过程控制", "reference": False, "purpose": "控制计划", "in_round": None}
        entries = case.summary["materials"]["entries"]
        entries.extend([dict(extra, in_round=False), repeated, repeated])
        case.summary["materials"]["count"] = 5
        case.summary.update(audited_count=3, charged_points=1500, audit_points=2500)
        case.summary["file_counts"].update(pending=1)
        case.open("tab")
        card = control(page)
        summary = audit_summary(card)
        expect(summary).to_contain_text("已检查 3 份文件")
        expect(summary).to_contain_text(re.compile(r"已扣 1,?500 点"))
        expect(summary).not_to_contain_text(re.compile(r"2,?500|无需整改"))
        rows = card.get_by_role("region", name="已保存的资料").get_by_role("listitem")
        excluded = rows.filter(has_text=extra["name"])
        for value in (extra["purpose"], "未计入本轮"):
            expect(excluded).to_contain_text(value)
        expect(excluded.get_by_role("button")).to_have_count(0)
        ambiguous = rows.filter(has_text=repeated["name"])
        expect(ambiguous).to_have_count(2)
        expect(ambiguous.get_by_role("button")).to_have_count(0)
        for row in ambiguous.all():
            expect(row).to_contain_text(repeated["purpose"])
            expect(row).to_contain_text("无法逐份对应本轮结果")
            expect(row).not_to_contain_text(re.compile("未计入本轮|通过|不符合|待判断"))
        expect(rows.first.get_by_role("button", name=re.compile("PDF"))).to_be_visible()
        assert not case.posts
        case.fits()
        case.checked()
    finally:
        page.close()


def test_completed_node_keeps_corrections_in_place_and_opens_the_full_review(browser, dist):
    page = host_page(browser, 800)
    try:
        case = Host(page, dist)
        file_reports(case)
        case.open("control")
        card = control(page)
        expect(items_box(card)).to_contain_text("孔径 Φ8")
        expect(audit_summary(card)).not_to_contain_text(re.compile("已扣|未扣"))
        for value in ("待客户裁决 1 项", "技术原因未完成 1 项"):
            expect(audit_summary(card)).to_contain_text(value)
        expect(card.get_by_role("region", name="已保存的资料")).to_have_count(0)
        expect(card.get_by_role("region", name="PPAP 核对项")).to_have_count(0)
        expect(card.get_by_role("button", name=re.compile("下载|PDF|ZIP"))).to_have_count(0)
        card.get_by_role("button", name="全屏阅读").click()
        reader = control(page.frame_locator('iframe[title="AuditReader"]'))
        expect(reader.get_by_role("region", name="PPAP 核对项")).to_contain_text("请核对原件日期。")
        assert not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("width,legacy", [(320, False), (1200, False), (800, True)])
def test_file_results_and_downloads_belong_to_the_displayed_version(browser, dist, width, legacy):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        if legacy:
            # The original shell sent the same handshake without the downloads capability.
            page.add_init_script("window.addEventListener('message', e => { if (e.data?.protocol && e.ports.length) delete e.data.downloads; });")
        reports = file_reports(case)
        documents = {row["report_id"]: (f"第{i}份.pdf", f"%PDF-1.6 original {i}".encode()) for i, row in enumerate(reports, 1)}
        documents.update({"bundle": ("本轮报告集.zip", b"PK\x03\x04reports"), None: ("整包报告.pdf", b"%PDF-1.6 package")})

        def respond(route):
            query = parse_qs(urlsplit(route.request.url).query)
            assert route.request.method == "GET" and query["round_id"] == ["round-2"]
            report_id = query.get("report_id", [None])[0]
            name, content = documents[report_id]
            headers = CORS | {"Access-Control-Expose-Headers": "Content-Disposition", "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"}
            route.fulfill(body=content, content_type="application/zip" if report_id == "bundle" else "application/pdf", headers=headers)

        page.route("**/report?*", respond)
        case.open("tab")
        card = control(page)
        summary = audit_summary(card)
        for value in ("有条件通过 1 份", "待客户裁决 1 项", "技术原因未完成 1 项"):
            expect(summary).to_contain_text(value)
        files = card.get_by_role("region", name="已保存的资料")
        expect(files).not_to_contain_text("用点上限")
        rows = files.get_by_role("listitem")
        for value in ("有条件通过", "NG", "不符合 2 条", "待判断 1 条"):
            expect(rows.first).to_contain_text(value)
        expect(rows.nth(1).get_by_text("通过", exact=True)).to_be_visible()
        expect(rows.last).to_contain_text("仅比对")
        expect(rows.last.get_by_role("button")).to_have_count(0)
        summary.get_by_role("link", name=re.compile("需修改")).press("Enter")
        expect(card.get_by_role("heading", name="整改意见")).to_be_focused()
        archive = card.get_by_role("button", name=re.compile("ZIP"))
        if legacy:
            expect(archive).to_have_count(0)
            expect(files.get_by_role("button")).to_have_count(0)
        else:
            first = rows.filter(has_text=reports[0]["display_name"]).get_by_role("button", name=re.compile("PDF"))
            first.focus()
            case.summary["materials"]["entries"][:2] = reversed(reports)
            with page.expect_response("**/summary*"):
                change_field(page, "field_trace")
            expect(first).to_be_focused()
            for row in reports:
                button = rows.filter(has_text=row["display_name"]).get_by_role("button", name=re.compile("PDF"))
                with page.expect_download() as downloaded:
                    button.press("Enter")
                name, content = documents[row["report_id"]]
                assert downloaded.value.suggested_filename == name and downloaded.value.path().read_bytes() == content
            with page.expect_download() as downloaded:
                archive.click()
            assert downloaded.value.suggested_filename.endswith(".zip") and downloaded.value.path().read_bytes() == documents["bundle"][1]
        with page.expect_download() as downloaded:
            card.get_by_role("button", name=re.compile("整包报告")).click()
        assert downloaded.value.path().read_bytes() == documents[None][1]
        case.fits()
        case.summary["materials"]["changed"] = True
        case.summary.update(block=None, can_submit=True)
        change_field(page, "field_trace")
        expect(submit_button(card)).to_be_visible()
        expect(card.get_by_role("button", name=re.compile("下载"))).to_have_count(0)
        expect(card).not_to_contain_text("有条件通过")
        expect(files).not_to_contain_text("NG")
        assert not case.posts
        case.checked()
    finally:
        page.close()


def test_incomplete_round_keeps_partial_results_and_quote_but_no_reports(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        first, second = file_reports(case)
        second.update(result={"conclusion": "审核未完成"})
        case.summary.update(
            round=completed_round(outcome="incomplete"),
            audit_conclusion=None,
            block=None,
            can_submit=True,
            audit_points=1000,
            file_counts={"passed": 0, "conditional": 1, "failed": 0, "pending": 0, "incomplete": 1},
        )
        case.open("tab")
        card = control(page)
        expect(audit_summary(card)).to_contain_text("未审完")
        expect(audit_summary(card)).to_contain_text("未取得完整结果 1 份")
        expect(card.get_by_text(re.compile(r"最多.*1,?000\s*点"))).to_be_visible()
        expect(submit_button(card)).to_be_enabled()
        expect(card.get_by_role("button", name=re.compile("下载"))).to_have_count(0)
        files = card.get_by_role("region", name="已保存的资料")
        expect(files.get_by_role("listitem").filter(has_text=first["display_name"])).to_contain_text("有条件通过")
        incomplete = files.get_by_role("listitem").filter(has_text=second["display_name"])
        expect(incomplete).to_contain_text("审核未完成")
        expect(incomplete).not_to_contain_text(re.compile("通过|不符合|NG"))
        expect(incomplete).to_contain_text("500 点")
        expect(items_box(card)).to_be_visible()
        case.fits()
        assert not case.posts
        case.checked()
    finally:
        page.close()


def incomplete_checks(case):
    originals = [{"field_name": "送审原件", "name": f"资料-{i}.xlsx", "reference": False, "purpose": "控制计划", "max_points": 500} for i in range(17)]
    drawing = {"field_name": "技术图纸", "name": "零件图纸.pdf", "reference": True, "purpose": "零件图纸与气泡图", "max_points": 0}
    case.summary.update(
        round=completed_round(outcome="incomplete", missing_items=1),
        materials={"count": 17, "references": 1, "entries": [*originals, drawing]},
        audited_count=17,
        reference_count=1,
        charged_points=8500,
        audit_conclusion=None,
        block=None,
        can_submit=True,
        audit_points=8500,
        pending=620,
        customer_pending=619,
        technical_pending=1,
    )
    rows = [{"kind": "check", "number": f"2-S{i}", "category": "technical" if i == 619 else "customer", "location": f"第 {i} 页", "check": f"审核记录 {i}"} for i in range(1, 621)]
    checks = {
        "key": "c1",
        "kind": "check",
        "document": "控制计划",
        "file": "控制计划零部件_供应商控制计划_初期量产过程和出厂检验计划_客户确认版.xlsx",
        "field_name": "过程控制计划（含流程图、检查工艺表及其他工艺相关资料）",
        "count": len(rows),
        "rows": rows,
    }
    case.items.update(checks_state="shown", check_groups=[checks])


def open_node_with_reader(page, case):
    case.open("control")
    page.add_style_tag(content='iframe[title="AuditReader"] { position: fixed; inset: 0; width: 100%; height: 100%; border: 0; }')
    return audit_summary(control(page)), control(page.frame_locator('iframe[title="AuditReader"]'))


def test_node_counts_direct_to_the_tab_when_host_has_no_reader(browser, dist, monkeypatch):
    page = host_page(browser, 820)
    try:
        monkeypatch.setitem(globals(), "SDK", SDK + "\ndelete window.JSSDK.modal.open;")
        case = Host(page, dist)
        incomplete_checks(case)
        case.open("control")
        card = control(page)
        expect(audit_summary(card)).to_contain_text("待客户裁决 619 项")
        expect(card.get_by_text(re.compile("PPAP 审核.*页签.*核对"))).to_be_visible()
        expect(card.get_by_role("button", name=re.compile("全屏|待客户裁决|技术原因"))).to_have_count(0)
        assert not case.posts
        case.checked()
    finally:
        page.close()


def test_node_counts_open_the_first_matching_check_and_return_to_the_trigger(browser, dist):
    page = host_page(browser, 1263)
    try:
        case = Host(page, dist, {"spaceId": "space", "workObjectId": "story", "workItemId": 17, "nodeId": "supplier"})
        incomplete_checks(case)
        case.summary.update(node_id="supplier", round=completed_round(outcome="incomplete", supplier_items=108, missing_items=6))
        groups = []
        for group, start, count in [(case.items["groups"][1], 1, 102), (case.items["groups"][-1], 103, 6)]:
            rows = [dict(group["rows"][0], number=f"2-{i}", problem=f"问题 {i}") for i in range(start, start + count)]
            groups.append(dict(group, count=count, rows=rows))
        case.items.update(groups=groups)
        # Who can end each check: the customer for this part, the rule owner for the wording, PPAP for what it did not read.
        case.summary.update(customer_pending=5, rule_pending=614, technical_pending=1)
        for row in case.items["check_groups"][0]["rows"][5:]:
            row["category"] = "technical" if row["number"] == "2-S619" else "rule"
        status, reader = open_node_with_reader(page, case)
        expect(status).to_contain_text(re.compile("第 2 轮未审完.*17 份.*1 份.*比对"))
        for name, first in [("需修改 102 处", "问题 1"), ("需补交 6 份", "问题 103")]:
            status.get_by_role("link", name=name).click()
            expect(items_box(control(page)).get_by_text(first, exact=True)).to_be_in_viewport()
        expect(control(page).get_by_role("region", name="PPAP 核对项")).to_have_count(0)
        checks = reader.get_by_role("region", name="PPAP 核对项")
        for name, number in [("待客户裁决 5 项", 1), ("规则待澄清 614 项", 6), ("技术原因未完成 1 项", 619)]:
            trigger = status.get_by_role("button", name=name)
            if number == 1:
                trigger.click()
            else:
                trigger.press("Enter")
            marker = checks.get_by_text(f"2-S{number}", exact=True)
            expect(marker).to_be_focused()
            expect(marker).to_be_in_viewport()
            expect(checks.get_by_text(f"审核记录 {number}", exact=True)).to_be_in_viewport()
            expect(checks.get_by_role("listitem")).to_have_count(620)
            expect(submit_button(reader)).to_have_count(0)
            if number == 619:
                with page.expect_response("**/items?*"):
                    page.frame_locator('iframe[title="AuditReader"]').locator("body").evaluate("() => window.contextListeners.forEach(cb => cb({colorScheme:'light'}))")
                expect(marker).to_be_focused()
                expect(marker).to_be_in_viewport()
                with page.expect_response("**/summary*"):
                    change_field(page, "field_trace")
                expect(trigger).to_be_visible()
            page.evaluate("window.closeReader()")
            expect(trigger).to_be_focused()
            expect(trigger).to_be_in_viewport()
        details = [parse_qs(q) for _, path, q in case.queries if path == ITEM + "/items"]
        assert details and all(q.get("node_id") == ["supplier"] and q.get("round_id") == ["round-2"] for q in details)
        assert not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("retry_needed", [False, True])
def test_node_single_check_without_corrections_closes_on_identity_change(browser, dist, retry_needed):
    page = host_page(browser, 900)
    try:
        case = Host(page, dist)
        case.summary.update(round=completed_round(supplier_items=0), audit_conclusion="尚有未确定项", pending=1, customer_pending=1, technical_pending=0)
        row = {"kind": "check", "number": "2-S1", "category": "customer", "location": "第 1 页", "check": "核对签章"}
        group = {"key": "c1", "kind": "check", "document": "控制计划", "file": "控制计划.xlsx", "count": 1, "rows": [row]}
        case.items.update(groups=[], checks_state="shown", check_groups=[group])
        status, reader = open_node_with_reader(page, case)
        trigger = status.get_by_role("button", name="待客户裁决 1 项")
        expect(status).to_contain_text("无需整改")
        if retry_needed:
            page.evaluate("() => { window.openReader = JSSDK.modal.open; JSSDK.modal.open = async () => null }")
            trigger.click()
            eventually(page, lambda: any("全屏" in message and "PPAP 审核" in message for _, message in case.toasts()))
            page.evaluate("() => { JSSDK.modal.open = window.openReader }")
            page.route("**/items?*", lambda route: route.fulfill(status=500, json={"error": "internal"}, headers=CORS), times=1)
        trigger.click()
        if retry_needed:
            reader.get_by_role("button", name="重试").click()
        expect(reader.get_by_text("2-S1", exact=True)).to_be_focused()
        expect(reader.get_by_text("核对签章", exact=True)).to_be_in_viewport()
        case.handlers.append(lambda method, path, body: (403, {"error": "meego_access_denied"}) if path == ITEM + "/summary" else None)
        page.evaluate("window.viewer = 'other'; window.contextListeners.forEach(cb => cb({colorScheme:'light'}))")
        expect(ui(page).get_by_role("alert")).to_be_visible()
        expect(page.locator('iframe[title="AuditReader"]')).to_have_count(0)
        expect(trigger).to_have_count(0)
        assert not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("during_reload", [False, True])
def test_node_count_returns_on_keyboard_reentry_without_taking_focus_from_the_host(browser, dist, during_reload):
    page = host_page(browser, 950)
    try:
        case = Host(page, dist)
        incomplete_checks(case)
        status, reader = open_node_with_reader(page, case)
        trigger = status.get_by_role("button", name="技术原因未完成 1 项")
        trigger.press("Enter")
        expect(reader.get_by_text("2-S619", exact=True)).to_be_in_viewport()
        held = []
        if during_reload:
            page.route("**/summary*", lambda route: held.append(route), times=1)
        page.evaluate("window.closeReader()")
        if during_reload:
            eventually(page, lambda: bool(held))
        else:
            expect(trigger).to_be_focused()
        # Host focus can move before or after the form has been read again.
        page.evaluate("""() => {
            const host = document.createElement('button');
            host.textContent = '原生节点操作';
            document.body.prepend(host);
            host.focus();
        }""")
        if during_reload:
            held.pop().fallback()
            expect(trigger).to_be_visible()
        expect(page.get_by_role("button", name="原生节点操作")).to_be_focused()
        page.keyboard.press("Tab")
        expect(trigger).to_be_focused()
        page.keyboard.press("Tab")
        expect(control(page).get_by_role("button", name="全屏阅读")).to_be_focused()
        assert not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("state", ["native", "unavailable", "new-round", "denied", "summary-denied"])
def test_node_count_uses_only_current_authorized_checks(browser, dist, state):
    page = host_page(browser, 900)
    try:
        case = Host(page, dist)
        file_reports(case)
        status, reader = open_node_with_reader(page, case)
        expect(items_box(control(page))).to_be_visible()
        old = case.items["checks"]
        if state == "new-round":
            case.summary.update(round=completed_round(id="third", number=3), items_round="third")
            case.items = items_of("third", 3)
        elif state == "native":
            case.items.update(checks="核对最新签章说明。")
        elif state in ("denied", "summary-denied"):
            refused = ITEM + ("/items" if state == "denied" else "/summary")
            case.handlers.append(lambda method, path, body: (403, {"error": "meego_access_denied"}) if path == refused else None)
        else:
            case.items.update(checks_state="unavailable", checks=None)
        status.get_by_role("button", name="技术原因未完成 1 项").press("Enter")
        checks = reader.get_by_role("region", name="PPAP 核对项")
        if state in ("new-round", "denied", "summary-denied"):
            message = re.compile("关闭|刷新") if state == "new-round" else re.compile("管理员|权限")
            expect(ui(page.frame_locator('iframe[title="AuditReader"]')).get_by_role("alert")).to_contain_text(message)
            expect(checks).to_have_count(0)
        elif state == "native":
            expect(checks).to_contain_text("原文")
            expect(checks.get_by_text(case.items["checks"])).to_be_in_viewport()
        else:
            expect(checks).to_contain_text(re.compile("无法查看.*(重新|重试|刷新)"))
            expect(checks).to_be_in_viewport()
        expect(reader.get_by_text(old)).to_have_count(0)
        page.evaluate("window.closeReader()")
        if state == "new-round":
            expect(items_box(control(page), 3)).to_be_visible()
        elif state in ("denied", "summary-denied"):
            expect(ui(page).get_by_role("alert")).to_be_visible()
        if state in ("new-round", "denied", "summary-denied"):
            expect(control(page).get_by_text("2-1", exact=True)).to_have_count(0)
        assert not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("entry,width", [("tab", 875), ("mobile", 375)])
def test_categorized_checks_on_an_incomplete_round_remain_readable_without_downloading_or_resubmitting(browser, dist, entry, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        incomplete_checks(case)
        case.open(entry)
        card = control(page)
        status = audit_summary(card)
        status.get_by_role("link", name=re.compile("补交.*1 份")).click()
        expect(items_box(card).get_by_text("缺少的文件", exact=True)).to_be_in_viewport()
        status.get_by_role("link", name=re.compile("客户.*619 项")).click()
        region = card.get_by_role("region", name="PPAP 核对项")
        expect(region.get_by_text("2-S1", exact=True)).to_be_in_viewport()
        status.get_by_role("link", name=re.compile("技术.*1 项")).press("Enter")
        row = region.get_by_role("listitem").filter(has_text="2-S619")
        for value in ("2-S619", "技术原因", "第 619 页", "审核记录 619"):
            text = row.get_by_text(value)
            expect(text).to_be_in_viewport()
            assert text.evaluate("el => { const r = el.getBoundingClientRect(); return el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)) }")
        expect(region.get_by_role("listitem")).to_have_count(case.summary["pending"])
        with page.expect_response("**/items?*"):
            page.evaluate("window.contextListeners.forEach(cb=>cb({colorScheme:'light'}))")
        marker = row.get_by_text("2-S619", exact=True)
        expect(marker).to_be_focused()
        expect(marker).to_be_in_viewport()
        if entry == "tab":
            page.set_viewport_size({"width": 375, "height": 720})
            expect(marker).to_be_in_viewport()
            card.get_by_role("button", name="全屏阅读").click()
            reader = control(page.frame_locator('iframe[title="AuditReader"]'))
            expect(reader.get_by_text("2-S620", exact=True)).to_be_visible()
            expect(reader.get_by_role("button", name=re.compile("下载|发起审核"))).to_have_count(0)
            expect(reader).not_to_contain_text("扣除")
        assert not case.posts
        case.fits()
        case.checked()
    finally:
        page.close()


def test_file_report_generation_and_loss_of_access(browser, dist):
    page = host_page(browser, 820)
    try:
        page.clock.install()
        case = Host(page, dist)
        first, second = file_reports(case)
        first_id = first.pop("report_id")
        second.pop("report_id")
        first.update(report_state="pending")
        second.update(report_state="failed")
        second["result"]["pending"] = 1
        case.summary["file_counts"].update(passed=0, pending=1)
        # A third, duplicate attachment has no separate result in the frozen round.
        duplicate = {"name": first["name"], "field_name": first["field_name"], "display_name": "控制计划.xlsx · 提交时栏内第 3 份", "reference": False}
        case.summary["materials"]["entries"].insert(2, duplicate)
        case.summary["materials"]["count"] = 3
        case.summary.update(report_pending=False, bundle_available=False)
        case.open("tab")
        card = control(page)
        rows = card.get_by_role("region", name="已保存的资料").get_by_role("listitem")
        expect(rows.first).to_contain_text("生成中")
        expect(card.get_by_role("button", name=re.compile("整包报告"))).to_be_visible()
        expect(audit_summary(card)).not_to_contain_text("生成整包报告")
        expect(rows.nth(1)).to_contain_text("生成失败")
        expect(rows.nth(1)).to_contain_text("计入待判断")
        expect(audit_summary(card)).to_contain_text("待判断 1 份")
        expect(rows.nth(2)).to_contain_text("未单列结果")
        expect(rows.get_by_role("button")).to_have_count(0)
        expect(card.get_by_role("button", name=re.compile("ZIP"))).to_have_count(0)
        first.pop("report_state")
        first.update(report_id=first_id)
        second.update(report_state="unavailable")
        page.clock.run_for(10000)
        expect(rows.nth(1)).to_contain_text("本轮无可下载的单件报告")
        rows.nth(1).get_by_role("link", name=re.compile("整包")).press("Enter")
        expect(card.get_by_role("button", name=re.compile("整包报告"))).to_be_focused()
        case.handlers.append(lambda method, path, body: (403, {"error": "meego_access_denied"}) if path == ITEM + "/report" else None)
        rows.first.get_by_role("button", name=re.compile("PDF")).click()
        expect(card.get_by_role("alert")).to_be_visible()
        expect(card).not_to_contain_text("有条件通过")
        expect(card.get_by_role("button", name=re.compile("下载"))).to_have_count(0)
        assert not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("disposition", ['attachment; filename="PPAP-2.pdf"', "attachment; filename*=UTF-8''PPAP-2.pdf"])
def test_a_package_pdf_cannot_be_saved_as_a_single_file_report(browser, dist, disposition):
    page = host_page(browser, 900)
    try:
        case = Host(page, dist)
        file_reports(case)
        downloads = []
        headers = CORS | {"Access-Control-Expose-Headers": "Content-Disposition", "Content-Disposition": disposition}
        page.route("**/report?*", lambda route: route.fulfill(body=b"%PDF-1.6 package", content_type="application/pdf", headers=headers))
        page.on("download", lambda file: downloads.append(file))
        case.open("tab")
        card = control(page)
        card.get_by_role("button", name=re.compile("PDF")).first.click()
        expect(card.get_by_role("alert")).to_be_visible()
        assert not downloads and not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("refusal", ["summary", "items", "report"])
def test_a_late_download_is_discarded_after_loss_of_access(browser, dist, refusal):
    page = host_page(browser, 900)
    try:
        case = Host(page, dist)
        file_reports(case)
        held, downloads = [], []
        page.route("**/report?*", lambda route: held.append(route), times=1)
        page.on("download", lambda file: downloads.append(file))
        case.open("tab")
        card = control(page)
        expect(card.get_by_text(case.items["checks"])).to_be_visible()
        card.get_by_role("button", name=re.compile("PDF")).first.click()
        eventually(page, lambda: len(held) == 1)
        case.handlers.append(lambda method, path, body: (403, {"error": "meego_access_denied"}) if path == f"{ITEM}/{refusal}" else None)
        if refusal == "report":
            card.get_by_role("button", name=re.compile("整包报告")).click()
        else:
            page.evaluate("for (const listener of window.contextListeners) listener({colorScheme:'light'});")
        expect(card.get_by_role("alert")).to_be_visible()
        headers = CORS | {"Access-Control-Expose-Headers": "Content-Disposition", "Content-Disposition": "attachment; filename*=UTF-8''single.pdf"}
        held[0].fulfill(body=b"%PDF-1.6 original", content_type="application/pdf", headers=headers)
        page.wait_for_load_state("networkidle")
        assert not downloads and not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("late_pdf", [False, True])
def test_only_the_authorized_current_round_offers_a_report(browser, dist, late_pdf):
    page = host_page(browser, 820)
    try:
        page.clock.install()
        case = Host(page, dist)
        case.summary.update(report_available=not late_pdf, report_pending=late_pdf, writeback="done" if late_pdf else "pending")
        case.handlers.append(lambda method, path, body: (200, b"%PDF-1.6") if (method, path) == ("GET", ITEM + "/report") else None)
        case.open("tab")
        card = control(page)
        expect(audit_summary(card)).to_contain_text("不符合")
        download = card.get_by_role("button", name=re.compile("整包报告"))
        if late_pdf:
            expect(download).to_have_count(0)
            expect(audit_summary(card)).to_contain_text("生成整包报告")
            # PDF generation does not change a field or the host context.
            case.summary.update(report_available=True, report_pending=False)
            page.clock.run_for(10000)
        else:
            expect(download).to_be_visible()
            case.summary.update(writeback="done")
            change_field(page, "field_trace")
            expect(audit_summary(card)).not_to_contain_text("正在将结果写入飞书")
        expect(download).to_contain_text("第 2 轮")
        expect(audit_summary(card)).not_to_contain_text("生成整包报告")
        with page.expect_download() as downloaded:
            download.click()
        assert downloaded.value.path().read_bytes() == b"%PDF-1.6"
        assert ("GET", ITEM + "/report", "round_id=round-2") in case.queries
        reads = case.count("GET", ITEM + "/summary")
        page.clock.run_for(20000)
        assert case.count("GET", ITEM + "/summary") == reads
        case.summary.update(materials={"count": 4, "changed": True}, can_submit=True, block=None)
        change_field(page, "field_trace")
        expect(submit_button(card)).to_be_visible()
        expect(download).to_have_count(0)
        assert not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("changed", [False, True])
def test_report_refusal_refreshes_the_tab_without_resubmitting(browser, dist, changed):
    page = host_page(browser, 820)
    try:
        case = Host(page, dist)
        case.summary.update(report_available=True)
        case.open("tab")
        card = control(page)
        download = card.get_by_role("button", name=re.compile("整包报告"))
        expect(download).to_be_visible()
        case.summary.update(report_available=False)
        if changed:
            case.summary.update(materials={"count": 4, "changed": True}, can_submit=True, block=None)
        status, code, reason = (409, "submission_changed", "当前轮次已变化。") if changed else (403, "report_unavailable", "无权读取报告。")
        case.handlers.append(lambda method, path, body: (status, {"error": code, "message": reason}) if (method, path) == ("GET", ITEM + "/report") else None)
        download.click()
        expect(download).to_have_count(0)
        if changed:
            expect(submit_button(card)).to_be_visible()
        else:
            expect(audit_summary(card)).to_contain_text("不符合")
        assert ("error", reason) in case.toasts()
        assert case.count("GET", ITEM + "/report") == 1 and not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("access_revoked", [False, True])
def test_report_unavailable_after_generation_stops_refreshing(browser, dist, access_revoked):
    page = host_page(browser, 375)
    try:
        page.clock.install()
        case = Host(page, dist)
        case.summary.update(report_available=False, report_pending=True, pending=1)
        case.items.update(checks_state="native", checks="请核对原件日期。")
        case.open("tab")
        card = control(page)
        expect(card.get_by_text("请核对原件日期。")).to_be_visible()
        case.items.update(checks_state="unavailable", checks=None)
        if access_revoked:
            case.handlers.append(lambda method, path, body: (403, {"error": "meego_access_denied"}) if path == ITEM + "/summary" else None)
        else:
            case.summary.update(report_pending=False)
        with page.expect_response("**/summary*"):
            page.clock.run_for(10000)
        if access_revoked:
            expect(card.get_by_role("alert")).to_be_visible()
        else:
            expect(audit_summary(card)).to_contain_text("不符合")
            expect(card.get_by_text("当前无法查看核对项。")).to_be_visible()
        expect(card.get_by_text("请核对原件日期。")).to_have_count(0)
        reads = case.count("GET", ITEM + "/summary")
        page.clock.run_for(20000)
        assert case.count("GET", ITEM + "/summary") == reads
        expect(card.get_by_role("button", name=re.compile("整包报告"))).to_have_count(0)
        assert not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("width", [320, 960])
def test_insufficient_balance_keeps_the_reason_and_allows_a_fresh_submission(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        case.fresh_audit(audit_points=1000, materials={"count": 2})
        reason = "本次需 1,000 点，企业点数不足。未开始审核，未扣点。请联系管理员补足后重新提交。"

        def refused(request_id):
            receipt = submission(request_id, "blocked", reason_code="points_insufficient", reason=reason)
            case.summary["submission"] = receipt
            return 202, {"submission": receipt}

        case.submit = refused
        case.open()
        card = control(page)
        expect(card.get_by_text(re.compile(r"最多.*1,?000\s*点"))).to_be_visible()
        case.fits()
        submit_button(card).click()
        expect(audit_summary(card)).to_contain_text(reason)
        expect(submit_button(card)).to_be_enabled()
        assert len(case.posts) == 1
        case.fits()
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize(("remaining", "shown"), [(97500, "97,500 点"), (0, "0 点"), (None, "待确认")])
def test_admin_can_read_the_company_balance_before_choosing_an_item_type(browser, dist, remaining, shown):
    page = host_page(browser, 960)
    try:
        case = Host(page, dist)
        config = Configuration(remaining=remaining)
        case.handlers.append(config)
        case.open("configuration")
        expect(ui(page).get_by_text(re.compile(r"企业余额\s*" + re.escape(shown)))).to_be_visible()
        assert [request["operation"] for request in config.requests] == ["read"]
        case.fits()
        case.checked()
    finally:
        page.close()
