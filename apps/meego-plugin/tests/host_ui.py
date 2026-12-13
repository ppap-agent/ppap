"""Offline Chromium journeys on built plugin entries. Only the host SDK and PPAP's replies (the plugin API) are simulated."""

import copy
import mimetypes
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

PLUGIN = Path(__file__).resolve().parents[1]
HOST = "https://fixture.invalid"
ITEM = "/integrations/meego/work-items/space/story/17"
PLAN = "/integrations/meego/spaces/space/approvals"
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
CORS = {"Access-Control-Allow-Origin": HOST, "Access-Control-Allow-Headers": "Authorization,Content-Type", "Access-Control-Allow-Methods": "GET,POST,DELETE,OPTIONS"}

# The host SDK as each entry meets it. Desktop-only shared modules and theme setup are deliberately absent.
SDK = """
  window.codes = 0; window.watchers = []; window.toasts = []; window.confirms = []; window.answers = 0;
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
    toast: { success: toast('success'), error: toast('error'), warning: toast('warning'), info: toast('info') },
    // Answers as the administrator would, unless a test sets window.confirmAnswer = false.
    modal: { confirm: async (options, callback) => {
      window.confirms.push(options);
      const yes = window.confirmAnswer !== false;
      setTimeout(() => { callback({ confirmed: yes, canceled: !yes }); window.answers++; }, 0);
    } },
    configuration: { getContext: async () => ({ spaceId: 'space' }) },
    page: { getContext: async () => ({ spaceId: 'space' }) },
    WorkObject: { load: async () => ({ fieldList: [
      { id: 'field_trace', name: '17.5 供应商零件追溯说明', type: 'multi_file' },
      { id: 'field_note', name: '说明', type: 'text' },
    ] }) },
    Context: { load: async () => ({
      colorScheme: 'light', loginUser: { id: window.viewer || 'supplier' },
      watch: callback => {
        window.contextListeners ??= new Set();
        window.contextListeners.add(callback);
        return () => window.contextListeners.delete(callback);
      },
    }) },
    navigation: {
      open: async url => { window.lastNavigation = url; },
      openWorkItemDetailPage: async options => { window.lastDetail = options; },
    },
  };
"""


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


def host_page(browser, width):
    mobile = width < 600
    return browser.new_page(
        viewport={"width": width, "height": 720},
        is_mobile=mobile,
        has_touch=mobile,
        **({"user_agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1 Mobile/15E148 Safari/604.1"} if mobile else {}),
    )


def completed_round(**extra):
    return {"id": "round-2", "number": 2, "state": "completed", "outcome": "complete", "supplier_items": 3, "check_items": 0, "finished_at": "2026-12-09T08:00:00Z", "settled": True} | extra


def running_round(number):
    return completed_round(id=f"round-{number}", number=number, state="running", supplier_items=None, finished_at=None, settled=False)


def submission(request_id, state, **extra):
    return {"request_id": request_id, "state": state, "reason_code": None, "reason": None, "submitted_at": "2026-12-10T08:00:00Z", "submitted_by": "供应商张三"} | extra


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
        self.page, self.dist = page, dist
        self.calls, self.queries, self.sessions, self.posts, self.unexpected, self.errors = [], [], [], [], [], []
        self.summary = {
            "materials": {"count": 3},
            "submission": None,
            "round": completed_round(),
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
        if context is not None:
            page.add_init_script(f"window.hostContext = {context};")
        page.add_init_script(SDK)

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
        """By default the space's approval is still missing: the submission waits."""
        self.submissions[request_id] = submission(request_id, "waiting")
        self.summary["submission"] = self.submissions[request_id]
        return 202, {"submission": self.submissions[request_id]}

    def fresh_audit(self, **extra):
        self.summary.update(round=None, audit_conclusion=None, items_round=None, writeback=None, can_submit=True, block=None)
        self.summary.update(extra)

    def response(self, route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname == "fixture.invalid":
            relative = url.path.removeprefix("/pkg/MII_DEMO/").lstrip("/")
            file = self.dist / (relative or "index.html")
            if file.is_file() and self.dist in file.resolve().parents:
                return route.fulfill(body=file.read_bytes(), content_type=mimetypes.guess_type(str(file))[0] or "application/octet-stream")
        if url.hostname == "ppap.icoastline.com" and url.path.startswith("/ppap/"):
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
                return route.fulfill(status=status, json=data, headers=CORS)
        self.unexpected.append((req.method, req.url))
        return route.abort()

    def open(self, entry=None):
        """The audit control loads the resource the host would: the mobile one on a phone, the web one otherwise."""
        if entry is None:
            entry = "mobile" if self.page.viewport_size["width"] < 600 else "control"
        self.page.goto(f"{HOST}/pkg/MII_DEMO/?entry={entry}")

    def count(self, method, path):
        return self.calls.count((method, path))

    def check_summary_query(self, path=ITEM, *, since=0):
        queries = [query for method, url, query in self.queries[since:] if method == "GET" and url == path + "/summary"]
        assert queries and all(not query for query in queries), queries

    def toasts(self):
        return [tuple(row) for row in self.page.evaluate("window.toasts")]

    def confirms(self):
        return self.page.evaluate("window.confirms")

    def fits(self):
        assert self.page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    def checked(self):
        assert not self.unexpected, self.unexpected
        assert not self.errors, self.errors


# --- The submit control ---------------------------------------------------------------------------------

WORKING = "正在审核 3 份文件。"
NOT_MET = re.compile(r"第 2 轮.*3 份文件.*需修改 3 处")
# The group's own file is not named again; another file's places follow its name.
LONG_PLACE = "工作表「控制计划」" + "、".join(f"C{row}" for row in range(12, 90, 2)) + "；PFMEA-A100.xlsx 工作表「PFMEA」F8"


def items_of(round_id, number):
    """GET …/items as PPAP kept the round's items: one group per file, an item spanning two files numbered once."""
    k = number

    def item(n, location, problem, fix, basis):
        return {"kind": "item", "number": f"{k}-{n}", "location": location, "problem": problem, "fix": fix, "basis": basis}

    return {
        "state": "shown",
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


WAITING = "审核申请等待空间管理员批准。"
CHANGED = "资料已变更，可以发起新审核。"
EMPTY = "没有可审核的文件。请在表单的附件栏上传文件。"


def control(page):
    return page.get_by_role("region", name="PPAP 审核")


def submit_button(card):
    return card.get_by_role("button", name="发起审核", exact=True)


def actions(card):
    """The control's own actions; a long item's 展开 is not one."""
    return card.get_by_role("button", name=re.compile(r"^(发起审核|重试审核申请|重试|刷新|查看详情)$"))


def test_the_host_can_clip_the_control_without_resizing_its_iframe(browser, dist):
    page = browser.new_page(viewport={"width": 980, "height": 780})
    try:
        case = Host(page, dist)
        case.summary["pending"] = 1
        page.set_content(f'<iframe style="width:900px;height:690px;border:0" src="{HOST}/pkg/MII_DEMO/?entry=control"></iframe>')
        card = control(page.frame_locator("iframe"))
        action = card.get_by_role("button", name="刷新")
        expect(action).to_be_in_viewport(ratio=1)
        expect(items_box(card)).to_be_visible()
        page.set_viewport_size({"width": 375, "height": 780})
        expect(action).to_be_in_viewport(ratio=1)
        expect(card.get_by_text("PFD-A100.pdf", exact=False).first).to_be_in_viewport(ratio=1)
        page.set_viewport_size({"width": 980, "height": 780})
        frame = page.frames[-1]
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
        expect(card.get_by_role("status")).to_have_text(NOT_MET)
        expect(actions(card)).to_have_count(0)

        assert case.sessions == [{"code": "code-1", "plugin_id": "MII_DEMO"}]
        case.check_summary_query()
        expect(items_box(card)).to_contain_text("PFD-A100.pdf")
        expect(card.get_by_role("button", name="查看详情")).to_have_count(0)
        assert Counter(case.calls) == Counter([("POST", "/integrations/meego/session"), ("GET", ITEM + "/summary"), ("GET", ITEM + "/items")])
        # Nothing leads away to PPAP's own pages.
        expect(page.locator("a[href]")).to_have_count(0)
        case.fits()
        case.checked()
    finally:
        page.close()


def change_field(page, field):
    page.wait_for_function("key => window.watchers.some(w => w.keys.includes(key))", arg=field)
    page.evaluate("key => window.watchers.find(w => w.keys.includes(key)).callback({ [key]: [] })", field)


@pytest.mark.parametrize("in_flight", [False, True])
def test_files_changed_after_the_round_ask_for_a_new_submission(browser, dist, in_flight):
    page = host_page(browser, 320)
    try:
        case = Host(page, dist)
        case.summary.update(materials={"count": 4, "changed": True}, can_submit=True, block=None)
        if in_flight:
            # A submission made since carries the files as they are now.
            case.summary["submission"] = submission("q-2", "waiting")
        case.open()
        card = control(page)
        # A conclusion about replaced files is not shown as the current one.
        expect(card.get_by_text(re.compile(r"^(符合|不符合|待审核)$"))).to_have_count(0)
        if in_flight:
            expect(card.get_by_role("status")).to_have_text(WAITING)
            expect(actions(card)).to_have_count(0)
        else:
            expect(card.get_by_role("status")).to_have_text(CHANGED)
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
        expect(card.get_by_role("status")).to_have_text("第 2 轮未审完。")
        expect(submit_button(card)).to_be_enabled()
        case.checked()
    finally:
        page.close()


def test_a_form_of_a_work_item_not_yet_created_asks_to_create_it_first(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist, context="{ spaceId: 'space', workObjectId: 'story' }")
        case.open()
        expect(page.get_by_text("工作项创建后才能发起审核。")).to_be_visible()
        assert case.calls == [("POST", "/integrations/meego/session")]
        case.checked()
    finally:
        page.close()


def test_audit_application_sends_only_one_id_and_the_shown_selection(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        case.fresh_audit(audit_points=1500)
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_contain_text("受理时最多计 1500 点。")
        submit_button(card).click()
        expect(card.get_by_role("status")).to_have_text(WAITING)
        [command] = case.posts
        assert UUID.match(command["request_id"]) and command == {"request_id": command["request_id"], "expected_basis": "shown-selection"}
        assert case.toasts() == [("success", "已收到审核申请")]
        # The control reads the work item again after the command; waiting for approval needs nothing from the supplier.
        eventually(page, lambda: case.count("GET", ITEM + "/summary") == 2)
        expect(actions(card)).to_have_count(0)
        expect(card.get_by_text(re.compile(r"^(符合|不符合|待审核)$"))).to_have_count(0)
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
        expect(card.get_by_role("status")).to_contain_text("受理时最多计 500 点")
        submit_button(card).click()
        expect(card.get_by_role("status")).to_contain_text("受理时最多计 1000 点")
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
        case = Host(page, dist)
        case.fresh_audit()
        case.handlers.append(lose)
        case.open()
        card = control(page)
        submit_button(card).click()
        if received:
            expect(card.get_by_role("status")).to_have_text(WORKING)
            request_id = case.posts[0]["request_id"]
            assert len(case.posts) == 1
            assert case.count("GET", f"{ITEM}/submissions/{request_id}") == 1
        else:
            expect(card.get_by_role("status")).to_have_text("暂未确认是否收到审核申请。重试会先核对此次申请。")
            request_id = case.posts[0]["request_id"]
            assert case.toasts() == []
            # The next click checks that same request first, then sends it under the same id.
            card.get_by_role("button", name="重试审核申请").click()
            expect(card.get_by_role("status")).to_have_text(WORKING)
            assert len(case.posts) == 2 and case.posts[0] == case.posts[1]
            assert case.posts[0]["request_id"] == request_id
            assert case.count("GET", f"{ITEM}/submissions/{request_id}") == 2
        assert case.toasts() == [("success", "已收到审核申请")]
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
        expect(card.get_by_role("status")).to_have_text(WAITING)
        first = case.posts[0]["request_id"]
        assert lost == [f"{ITEM}/submissions/{first}"]
        # The supplier adds a missing file: the submission that waits will not start, a new one is needed.
        case.summary["materials"] = {"count": 4, "submission_changed": True}
        change_field(page, "field_trace")
        expect(card.get_by_role("status")).to_have_text(CHANGED)
        submit_button(card).click()
        eventually(page, lambda: len(case.posts) == 2)
        second = case.posts[1]["request_id"]
        assert second != first and UUID.match(second)
        assert case.summary["submission"]["request_id"] == second
        case.summary["materials"] = {"count": 4}
        change_field(page, "field_trace")
        expect(card.get_by_role("status")).to_have_text(WAITING)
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
        case.fresh_audit(submission=submission("q-1", "preparing"), estimate=estimate)
        case.open()
        card = control(page)
        status = card.get_by_role("status")
        expect(status).to_have_text("正在准备审核。")
        expect(actions(card)).to_have_count(0)

        case.summary.update(submission=submission("q-1", "accepted"), round=running_round(1))
        page.clock.run_for(5000)
        expect(status).to_have_text("正在审核 3 份文件，约 5 分钟。")

        case.summary.update(round=completed_round(id="round-1", number=1, supplier_items=0, settled=False))
        page.clock.run_for(5000)
        expect(status).to_have_text("正在整理审核结果。")
        expect(card.get_by_text(re.compile(r"^(符合|不符合|待审核)$"))).to_have_count(0)

        case.summary.update(
            round=completed_round(id="round-1", number=1, supplier_items=0, check_items=1), audit_conclusion="待审核", writeback="pending", audited_count=3, pending=1, checks="核对控制计划"
        )
        page.clock.run_for(5000)
        expect(status).to_contain_text("正在将结果写入飞书。")
        expect(card.get_by_text("待审核", exact=True)).to_be_visible()
        expect(actions(card)).to_have_count(0)

        case.summary["writeback"] = "done"
        page.clock.run_for(5000)
        expect(status).to_have_text(re.compile(r"第 1 轮.*3 份文件.*1 项.*判断"))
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
        expect(page.get_by_role("alert")).to_have_text("这个空间还没开通 PPAP，请空间管理员联系 PPAP 开通。")
        expect(page.get_by_role("button")).to_have_count(0)
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize(
    ("block", "text"),
    [
        ({"code": "meego_space_not_configured", "message": "空间管理员还没有为这类工作项设置 PPAP 审核，请联系空间管理员。"}, "空间管理员还没有为这类工作项设置 PPAP 审核，请联系空间管理员。"),
        ({"code": "no_bound_fields", "message": "这类工作项还没有设置哪种文件传到哪个栏，请联系空间管理员。"}, "这类工作项还没有设置哪种文件传到哪个栏，请联系空间管理员。"),
        # Sent without PPAP's own sentence, the control has its own for it.
        ({"code": "no_bound_fields", "message": None}, "这类工作项还没有设置哪种文件传到哪个栏，请联系空间管理员。"),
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
        expect(card.get_by_role("status")).to_have_text(text)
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
        case.submit = lambda request_id: (409, {"error": "work_item_audit_in_progress", "message": "这个工作项正在审核，请等结果出来后再提交。"})
        blocked = submission("q-0", "blocked", reason_code="points_insufficient", reason="企业的 PPAP 点数不足，这次没有开始审核，请联系空间管理员。")
        case.summary["submission"] = blocked
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text("企业的 PPAP 点数不足，这次没有开始审核，请联系空间管理员。")

        submit_button(card).click()
        # PPAP's own sentence, not a second wording of the same reason.
        eventually(page, lambda: case.toasts() == [("error", "这个工作项正在审核，请等结果出来后再提交。")])
        assert len(case.posts) == 1
        assert not any(path.startswith(ITEM + "/submissions/") for _method, path in case.calls)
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
        expect(card.get_by_role("status")).to_have_text("将审核 3 份文件。")
        expect(submit_button(card)).to_be_enabled()
        # Every attachment field is watched: the files are in the form's own fields, whichever the space bound.
        # Files only compared against are read with the round but are not audited themselves.
        case.summary["materials"] = {"count": 4, "references": 2}
        change_field(page, "field_trace")
        expect(card.get_by_role("status")).to_have_text("将审核 4 份文件，另有 2 份只用来比对。")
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
        expect(card.get_by_role("status")).to_have_text(NOT_MET)
        expect(actions(card)).to_have_count(0)
        box = items_box(card)
        for title in ("PFD-A100.pdf", "CP-A100.xlsx", "附件栏「7. 控制计划」", "PFMEA-A100.xlsx", "缺少的文件"):
            expect(box).to_contain_text(title)
        expect(box.get_by_text("2-1", exact=True)).to_be_visible()
        # Clicking a file's header closes and opens it.
        box.get_by_text("过程流程图（PFD-A100.pdf）", exact=True).click()
        expect(box.get_by_text("2-1", exact=True)).to_be_hidden()
        box.get_by_text("过程流程图（PFD-A100.pdf）", exact=True).click()
        expect(box.get_by_text("2-1", exact=True)).to_be_visible()
        expect(box.get_by_text("另见 2-2（控制计划）", exact=True)).to_be_visible()
        problem = box.get_by_role("listitem").filter(has_text="孔径 Φ8")
        expand = problem.get_by_role("button", name="展开")
        if expand.is_visible():
            expand.click()
        expect(problem).to_contain_text(LONG_PLACE)
        for value in ("2-2", "核对PFMEA和控制计划，改成一致。", "《控制计划》第 5 条"):
            expect(problem).to_contain_text(value)
        # The missing reference must not inherit a location or clause from the preceding file.
        missing = box.get_by_role("listitem").filter(has_text="缺少《图纸》（《控制计划》要用到）")
        expect(missing).to_have_text(re.compile(r"^2-3\s*缺少《图纸》（《控制计划》要用到）\s*补交。$"))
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
def test_a_large_round_starts_with_its_groups_closed_as_a_contents_list(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        case.items = large_items()
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text(NOT_MET)
        box = items_box(card)
        expect(box).to_contain_text("控制计划（CP-9.xlsx）· 1 处")
        expect(box.get_by_text("问题 1", exact=True)).to_be_hidden()
        # A title opens its group.
        box.get_by_text("控制计划（CP-1.xlsx）", exact=True).click()
        expect(box.get_by_text("问题 1", exact=True)).to_be_visible()
        expect(box.get_by_text("问题 2", exact=True)).to_be_hidden()
        case.fits()
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("width", [1440, 900])
def test_long_round_keeps_the_current_action_visible_while_reading_the_last_item(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        case.summary["pending"] = 1
        items = items_of("round-2", 2)
        row = {"kind": "item", "location": "工作表「控制计划」C12", "fix": "补上。", "basis": "《控制计划》第 1 条"}
        # Enough feedback to scroll while keeping the current action available.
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
        expect(card.get_by_role("status")).to_contain_text(re.compile(r"1 项.*判断"))
        box = items_box(card)
        expect(box.get_by_text("2-20", exact=True)).to_be_attached()
        # Reading the final instruction must not take the current action out of view.
        box.get_by_text("补上。", exact=True).last.scroll_into_view_if_needed()
        expect(box.get_by_text("2-20", exact=True)).to_be_in_viewport()
        expect(box.get_by_text("补上。", exact=True).last).to_be_in_viewport()
        expect(card.get_by_role("status")).to_be_in_viewport()
        expect(card.get_by_role("button", name="刷新")).to_be_in_viewport()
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


def test_items_are_read_once_per_round_during_writeback(browser, dist):
    page = host_page(browser, 1280)
    try:
        page.clock.install()
        case = Host(page, dist)
        case.summary["writeback"] = "pending"
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_contain_text("正在将结果写入飞书")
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
        page.clock.run_for(5000)
        expect(items_box(card, 3)).to_be_visible()
        expect(card.get_by_role("status")).to_have_text(re.compile(r"第 3 轮.*3 份文件.*需修改 3 处"))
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
        expect(card.get_by_role("status")).to_have_text(NOT_MET)
        expect(card.get_by_text("条目暂时读不到。可在飞书查看已写入的「PPAP 审核意见」。")).to_be_visible()
        failing[0] = False
        card.get_by_role("button", name="重试").click()
        expect(items_box(card)).to_be_visible()
        expect(card.get_by_text("条目暂时读不到", exact=False)).to_have_count(0)
        assert case.count("GET", ITEM + "/items") == 2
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
        expect(card.get_by_role("status")).to_have_text(NOT_MET)
        eventually(page, lambda: case.count("GET", ITEM + "/items") == 1)
        expect(card.get_by_role("group")).to_have_count(0)
        expect(card.get_by_text("当前未读到整改明细。")).to_be_visible()
        case.summary.update(round=completed_round(id="round-3", number=3), items_round="round-3")
        card.get_by_role("button", name="刷新").click()
        expect(items_box(card, 3)).to_be_visible()
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("loss", ["source", "role"])
def test_a_refreshed_control_drops_historical_evidence_and_reads_it_again_after_access_returns(browser, dist, loss):
    page = host_page(browser, 1280)
    try:
        page.clock.install()
        case = Host(page, dist)
        original = dict(case.summary)
        case.open()
        card = control(page)
        expect(items_box(card)).to_be_visible()
        page.clock.run_for(6000)
        if loss == "source":
            case.summary.update(evidence_limited=True, round=None, items_round=None, audit_conclusion=None, can_submit=False)
            change_field(page, "field_trace")
            page.clock.run_for(1000)
            expect(card.get_by_role("status")).to_contain_text("无法核对")
        else:
            change_field(page, "role_owners")
            expect(card.get_by_role("alert")).to_contain_text("工作项角色已变更")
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
        expect(page.get_by_role("alert")).to_be_visible()
        expect(page.get_by_role("button")).to_have_count(0)
        expect(items_box(control(page))).to_have_count(0)
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("change", ["work_item", "viewer"])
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
            const next = await window.JSSDK.Context.load();
            for (const listener of window.contextListeners) listener(next);
        }""",
            change,
        )
        expect(page.get_by_role("alert")).to_have_text("你的账号不能访问这个工作项，请联系空间管理员。")
        expect(items_box(control(page))).to_have_count(0)
        expect(page.get_by_role("button")).to_have_count(0)
        assert len(case.sessions) == 2
        case.check_summary_query(target, since=before_switch)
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
        expect(page.get_by_role("alert")).to_have_text("你的账号不能访问这个工作项，请联系空间管理员。")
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
        expect(page.get_by_role("alert")).to_have_text("你的账号不能访问这个工作项，请联系空间管理员。")
        expect(page.get_by_role("button")).to_have_count(0)
        # Returning preserves the denial.
        page.clock.run_for(6000)
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.clock.run_for(1000)
        assert case.count("GET", ITEM + "/summary") == 1
        page.clock.run_for(1000)
        expect(page.get_by_role("alert")).to_have_text("你的账号不能访问这个工作项，请联系空间管理员。")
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
        expect(card.get_by_role("status")).to_have_text(NOT_MET)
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
        expect(card.get_by_role("status")).to_contain_text(re.compile(r"1 项.*判断"))

        box = items_box(card)
        expect(box).to_contain_text("过程流程图（PFD-A100.pdf）· 1 处")
        expect(box).to_contain_text("控制计划（CP-A100.xlsx）· 1 处 · 附件栏「7. 控制计划」")
        first = box.get_by_role("listitem").filter(has_text="2-1")
        for value in ("第 1 页", "未见异常处理的工序、标注或书面说明"):
            expect(first).to_contain_text(value)
        expect(box).to_contain_text("需要：有异常处理的工序或标注。")
        expect(box).to_contain_text("另见 2-2（控制计划）")
        expect(box).to_contain_text("缺少的文件 · 1 份")
        expect(box.get_by_role("listitem").filter(has_text="2-3")).to_contain_text("缺少《图纸》（《控制计划》要用到）")
        expect(box).to_contain_text("《控制计划》第 5 条")
        # A place listing many cells opens in place.
        expand = box.get_by_role("listitem").filter(has_text="2-2").get_by_role("button", name="展开", exact=True)
        if expand.is_visible():
            expand.click()
        expect(box).to_contain_text(many)
        # The action stays at the bottom of the screen however long the list, and ends the page below the last item.
        refresh = card.get_by_role("button", name="刷新")
        last = box.get_by_text("缺少《图纸》", exact=False)
        page.evaluate("window.scrollTo(0, 0)")
        expect(refresh).to_be_in_viewport(ratio=1)
        page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
        expect(last).to_be_in_viewport(ratio=1)
        expect(refresh).to_be_in_viewport(ratio=1)
        assert last.bounding_box()["y"] + last.bounding_box()["height"] <= refresh.bounding_box()["y"]
        case.summary.update(materials={"count": 3, "changed": True}, can_submit=True, block=None, audit_points=1500)
        change_field(page, "field_trace")
        expect(card.get_by_role("status")).to_contain_text("受理时最多计 1500 点")
        button = submit_button(card)
        expect(button).to_be_in_viewport(ratio=1)
        button.click()
        expect(card.get_by_role("status")).to_have_text(WAITING)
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
        expect(card.get_by_role("status")).to_have_text("将审核 3 份文件。")
        expect(card).not_to_contain_text("暂未确认是否收到审核申请")
        submit_button(card).click()
        expect(card.get_by_role("status")).to_have_text(WAITING)
        assert len(case.posts) == 2 and case.posts[0]["request_id"] != case.posts[1]["request_id"]
        case.checked()
    finally:
        page.close()


UNREADABLE = "暂时读不到飞书项目，请稍后再点。"


def test_feishu_project_not_readable_just_now_is_said_and_only_reading_again_is_offered(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        case.fresh_audit()
        normal = copy.deepcopy(case.summary)
        # PPAP could not read the work item: it does not say a new submission can be made.
        case.summary = normal | {"can_submit": False, "block": {"code": "meego_unavailable", "message": UNREADABLE}}
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text(UNREADABLE)
        expect(card).not_to_contain_text("将审核")
        expect(actions(card)).to_have_text(["刷新"])
        reads = case.count("GET", ITEM + "/summary")
        # Still not readable: the same sentence, read again once per click.
        card.get_by_role("button", name="刷新").click()
        eventually(page, lambda: case.count("GET", ITEM + "/summary") == reads + 1)
        expect(card.get_by_role("status")).to_have_text(UNREADABLE)
        case.summary = normal
        card.get_by_role("button", name="刷新").click()
        expect(card.get_by_role("status")).to_have_text("将审核 3 份文件。")
        expect(actions(card)).to_have_text(["发起审核"])
        assert not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize(
    ("status", "code", "own"),
    [
        (409, "work_item_busy", "这个工作项正在处理另一次操作，请稍等几秒再点。"),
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
            expect(page.get_by_role("alert")).to_have_text(own)
            expect(page.get_by_role("button")).to_have_count(0)
            case.checked()
            return
        eventually(page, lambda: case.toasts() == [("error", own)])
        expect(button).to_be_enabled()
        button.click()
        eventually(page, lambda: case.toasts() == [("error", own), ("error", theirs)])
        # Refused is refused: nothing is read back as if it might have gone through, and no code is shown.
        assert not any(path.startswith(ITEM + "/submissions/") for _method, path in case.calls)
        expect(card).not_to_contain_text(code)
        expect(card.get_by_role("status")).to_have_text("将审核 3 份文件。")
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
            checks="核对控制计划",
            pending=1,
            audited_count=2,
            reference_count=1,
            writeback="pending",
            unaudited_fields=[{"name": "附加证明", "count": 2}],
        )
        case.open()
        card = control(page)
        expect(card.get_by_text("不符合", exact=True)).to_be_visible()
        expect(card.get_by_role("status")).to_contain_text("人工判断")
        expect(card.get_by_role("status")).to_contain_text(re.compile(r"2 份文件.*1 份仅用于比对"))
        expect(card.get_by_role("status")).to_contain_text("正在将结果写入飞书")
        expect(card.get_by_role("region", name="PPAP 核对项")).to_contain_text("核对控制计划")
        expect(card.get_by_role("region", name="未纳入审核的附件")).to_contain_text("附加证明 · 2 份")
        expect(card.get_by_text("第 1 页", exact=True)).to_be_visible()
        expect(actions(card)).to_have_count(0)

        case.summary["materials"]["changed"] = True
        case.summary.update(audit_conclusion=None, checks=None, pending=None, items_round=None, block=None, can_submit=can_submit, audit_points=1500)
        change_field(page, "field_trace")
        expect(card.get_by_role("status")).to_contain_text("资料已变更")
        expect(card.get_by_text("不符合", exact=True)).to_have_count(0)
        expect(card.get_by_text("第 1 页", exact=True)).to_have_count(0)
        expect(card.get_by_text("核对控制计划", exact=True)).to_have_count(0)
        if can_submit:
            expect(card.get_by_role("status")).to_contain_text("1500 点")
            card.get_by_role("button", name="发起审核").click()
            expect(card.get_by_role("status")).to_contain_text("等待空间管理员批准")
            assert len(case.posts) == 1 and case.posts[0]["expected_basis"] == "shown-selection"
        else:
            expect(actions(card)).to_have_count(0)
            assert not case.posts
        case.checked()
    finally:
        page.close()


# --- The space approval plan ---------------------------------------------------------------------------


def waiting_row(ident, name):
    return {
        "submission_id": "submission-" + ident,
        "work_item": {
            "ref": "space/story/" + ident,
            "name": name,
            "url": "https://project.feishu.cn/space/story/detail/" + ident,
            "project_key": "space",
            "work_item_type_key": "story",
            "work_item_id": ident,
        },
        "target_count": 2,
        "points": 1000,
        "submitted_by": "供应商张三",
        # 2026-12-09 00:30 in Beijing.
        "submitted_at": "2026-12-08T16:30:00Z",
        "covered": False,
        "reason": None,
    }


def approval(ident, scope, target="", *, max_points=10000, used_points=0, work_item=None):
    return {
        "id": ident,
        "scope": scope,
        "target": target,
        "work_item": work_item,
        "max_points": max_points,
        "used_points": used_points,
        "approved_by": "空间管理员李四",
        # 2026-12-10 07:30 in Beijing.
        "approved_at": "2026-12-09T23:30:00Z",
    }


def approval_for(region, name):
    return approval_rows(region).filter(has=region.page.get_by_text(name, exact=True))


def approval_rows(region):
    return region.get_by_role("row").filter(has=region.page.get_by_role("gridcell"))


class Plan:
    """The approvals of one space as PPAP keeps them, limited in points. Approving a scope that has an approval in
    force only changes its limit: the approval keeps its id and the points used under it still count. What the
    approval covers and waited is then taken oldest first while its limit has room for the submission's points;
    submissions in `refuse` end without starting. An approval of one submission is no longer listed once that
    submission stops waiting."""

    def __init__(self, case):
        self.case, self.sent, self.lose_next, self.refuse = case, [], False, set()
        self.plan = {
            "waiting": [waiting_row("17", "支架总成 PPAP"), waiting_row("18", "壳体 PPAP")],
            "waiting_points": 2000,
            "approvals": [],
            "points": {"total": 100000, "used": 2500, "remaining": 97500},
            "points_per_file": 500,
            "suggested_max_points": 50000,
            "writebacks": [],
        }

    def reply(self):
        for a in self.plan["approvals"]:
            a["exhausted"] = a["max_points"] is not None and a["used_points"] >= a["max_points"]
        return copy.deepcopy(self.plan)

    def __call__(self, method, path, body):
        if not path.startswith(PLAN):
            return None
        if method == "GET" and path == PLAN:
            return 200, self.reply()
        if method == "POST" and path == PLAN:
            self.sent.append(body)
            scope, target = body["scope"], body.get("target", "")
            covered = [row for row in self.plan["waiting"] if scope == "space" or target in (row["submission_id"], row["work_item"]["ref"])]
            current = next((a for a in self.plan["approvals"] if (a["scope"], a["target"]) == (scope, target)), None)
            if current is None:
                item = None if scope == "space" else covered[0]["work_item"] if covered else None
                current = approval(f"approval-{len(self.sent)}", scope, target, work_item=item and copy.deepcopy(item))
                self.plan["approvals"].append(current)
            current["max_points"] = body["max_points"]
            settled = {"accepted": 0, "waiting": 0, "not_accepted": 0}
            for row in covered:
                if row["submission_id"] in self.refuse:
                    settled["not_accepted"] += 1
                elif current["max_points"] is None or current["used_points"] + row["points"] <= current["max_points"]:
                    current["used_points"] += row["points"]
                    settled["accepted"] += 1
                else:
                    settled["waiting"] += 1
                    continue
                self.plan["waiting"].remove(row)
            waiting_ids = {row["submission_id"] for row in self.plan["waiting"]}
            self.plan["approvals"] = [a for a in self.plan["approvals"] if a["scope"] != "submission" or a["target"] in waiting_ids]
            self.plan["waiting_points"] = sum(row["points"] for row in self.plan["waiting"])
            if self.lose_next:
                self.lose_next = False
                return 0, "abort"
            return 201, {"approval": copy.deepcopy(current), "settled": settled, **self.reply()}
        if method == "DELETE":
            self.plan = {**self.plan, "approvals": [a for a in self.plan["approvals"] if path != f"{PLAN}/{a['id']}"]}
            return 204, None
        return None


def test_the_approval_plan_is_shown_to_space_admins_only(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        case.handlers.append(lambda method, path, body: (403, {"code": "meego_space_admin_required", "message": "只有空间管理员可以查看。"}) if path.startswith(PLAN) else None)
        case.open("page")
        expect(page.get_by_role("heading", name="PPAP 批准计划")).to_be_visible()
        expect(page.get_by_text("只有本空间管理员可以查看和批准。")).to_be_visible()
        expect(page.locator("body")).not_to_contain_text("等待批准")
        expect(page.get_by_role("region")).to_have_count(0)
        expect(page.get_by_role("button")).to_have_count(0)
        assert Counter(case.calls) == Counter([("POST", "/integrations/meego/session"), ("GET", PLAN)])
        case.checked()
    finally:
        page.close()


def test_a_space_admin_approves_the_space_with_a_point_limit_changes_it_and_withdraws_it(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        plan = Plan(case)
        case.handlers.append(plan)
        case.open("page")
        waiting = page.get_by_role("region", name="等待批准")
        expect(waiting).to_contain_text("等待批准 · 2 条提交，共 2,000 点")
        bracket = approval_for(waiting, "支架总成 PPAP")
        for words in ("支架总成 PPAP", "供应商张三", "2026-12-09 00:30", "2 份 · 1,000 点"):
            expect(bracket).to_contain_text(words)
        expect(page.locator("body")).not_to_contain_text("不符合")
        bracket.get_by_text("支架总成 PPAP").click()
        assert page.evaluate("window.lastDetail") == {"spaceId": "space", "workObjectId": "story", "workItemId": 17}

        own = page.get_by_role("region", name="本空间批准")
        expect(own).to_contain_text("批准后，本空间的提交直接开始审核，每份文件扣 500 点。剩余 97,500 点。")
        expect(own.get_by_role("button", name="批准本空间")).to_be_enabled()
        cap = own.get_by_role("spinbutton", name="上限（点）")
        expect(cap).to_have_value("50,000")
        cap.fill("30000")
        own.get_by_role("button", name="批准本空间").click()
        eventually(page, lambda: plan.sent == [{"scope": "space", "max_points": 30000}])
        assert len(case.confirms()) == 1
        assert "30,000 点" in case.confirms()[0]["content"] and case.confirms()[0]["showCancel"]
        eventually(page, lambda: case.toasts() == [("success", "已批准，2 条提交开始审核")])
        expect(waiting).to_have_count(0)
        expect(page.get_by_role("region", name="没写进工作项的结果")).to_have_count(0)
        expect(own).to_contain_text("已用 2,000 / 30,000 点")
        expect(own).to_contain_text("企业可用点数")
        expect(own).to_contain_text("97,500 点")
        expect(own).to_contain_text("本空间批准剩余")
        expect(own).to_contain_text("28,000 点")
        expect(own).to_contain_text("空间管理员李四 2026-12-10")
        expect(page.get_by_role("region", name="其他批准")).to_have_count(0)

        # A limit that is not a multiple of a file's points is not sent.
        own.get_by_role("button", name="修改上限").click()
        field = own.get_by_role("spinbutton", name="上限（点）")
        expect(field).to_have_value("30,000")
        field.fill("1200")
        own.get_by_role("button", name="保存").click()
        expect(own.get_by_role("alert")).to_have_text("上限请填 500 的整数倍，或清空表示不设上限。")
        assert len(case.confirms()) == 1
        # Cleared means no limit; the points used still count.
        field.fill("")
        own.get_by_role("button", name="保存").click()
        eventually(page, lambda: plan.sent[-1] == {"scope": "space", "max_points": None})
        assert all(fact in case.confirms()[-1]["content"] for fact in ("不设上限", "已用的 2,000 点照算"))
        eventually(page, lambda: case.toasts()[-1:] == [("success", "已修改上限")])
        expect(own).to_contain_text("已用 2,000 点 · 不设上限")
        expect(own.get_by_role("spinbutton")).to_have_count(0)

        own.get_by_role("button", name="撤回").click()
        eventually(page, lambda: case.count("DELETE", PLAN + "/approval-1") == 1)
        assert all(fact in case.confirms()[-1]["content"] for fact in ("撤回本空间", "已开始的审核不受影响", "重新批准"))
        eventually(page, lambda: case.toasts()[-1:] == [("success", "已撤回")])
        expect(own.get_by_role("button", name="批准本空间")).to_be_visible()
        case.fits()
        page.set_viewport_size({"width": 375, "height": 720})
        case.fits()
        case.checked()
    finally:
        page.close()


def test_a_waiting_submission_is_approved_once_or_for_its_work_item(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        plan = Plan(case)
        plan.plan["waiting"].reverse()
        case.handlers.append(plan)
        case.open("page")
        waiting = page.get_by_role("region", name="等待批准")
        # The action stays with the submission and fits without horizontal scrolling.
        once = approval_for(waiting, "支架总成 PPAP").get_by_role("button", name="只批准这一次")
        expect(once).to_be_in_viewport(ratio=1)
        # Cancelled in the host's confirmation: nothing is sent.
        page.evaluate("window.confirmAnswer = false")
        once.click()
        eventually(page, lambda: len(case.confirms()) == 1)
        prompt = case.confirms()[0]
        assert "这一次" in prompt["title"] and "直接审核" not in prompt["content"]
        assert all(fact in prompt["content"] for fact in ("支架总成 PPAP", "2 份", "扣 1,000 点"))
        assert "扣 1,000 点" in prompt["confirmText"]
        page.wait_for_function("window.answers === 1")
        expect(once).to_be_enabled()
        assert plan.sent == []
        page.evaluate("window.confirmAnswer = true")
        once.click()
        eventually(page, lambda: plan.sent == [{"scope": "submission", "target": "submission-17", "max_points": None}])
        eventually(page, lambda: case.toasts() == [("success", "已批准，1 条提交开始审核")])
        expect(approval_for(waiting, "支架总成 PPAP")).to_have_count(0)
        expect(approval_for(waiting, "壳体 PPAP")).to_be_visible()

        # The receipt of the next approval is lost: the plan is read again, the approval is not sent twice.
        plan.lose_next = True
        approval_for(waiting, "壳体 PPAP").get_by_role("button", name="批准这个工作项").click()
        eventually(page, lambda: len(plan.sent) == 2)
        prompt = case.confirms()[-1]
        assert "工作项" in prompt["title"] and "之后的提交" in prompt["content"]
        assert all(fact in prompt["content"] for fact in ("壳体 PPAP", "2 份", "扣 1,000 点", "直接审核", "上限 50,000 点"))
        assert "扣 1,000 点" in prompt["confirmText"]
        assert plan.sent[-1] == {"scope": "work_item", "target": "space/story/18", "max_points": 50000}
        expect(page.get_by_text("不确定是否已批准，已重新读取，请核对。")).to_be_visible()
        others = page.get_by_role("region", name="其他批准")
        expect(others).to_contain_text("壳体 PPAP")
        expect(others).to_contain_text("1,000 / 50,000 点")
        expect(waiting).to_have_count(0)
        assert len(plan.sent) == 2
        case.fits()
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("width", [900, 1160])
def test_a_waiting_row_keeps_its_files_and_its_actions_apart_beside_feishu_navigation(browser, dist, width):
    """The page beside Feishu Project's navigation in a 1200 and a 1440 window: no sideways scroll, nothing overlaps."""
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        plan = Plan(case)
        row = waiting_row("17", "PPAP 多文件验收 · F01R10Y776 机加壳体")
        row.update(target_count=14, points=70000)
        plan.plan["waiting"] = [row]
        case.handlers.append(plan)
        case.open("page")
        waiting = page.get_by_role("region", name="等待批准")
        for text in ("供应商张三", "2026-12-09 00:30", "14 份 · 70,000 点"):
            expect(waiting.get_by_text(text, exact=True)).to_be_in_viewport(ratio=1)
        files = waiting.get_by_text("14 份 · 70,000 点", exact=True).bounding_box()
        for name in ("只批准这一次", "批准这个工作项"):
            action = waiting.get_by_role("button", name=name)
            expect(action).to_be_in_viewport(ratio=1)
            action.click(trial=True)
            button = action.bounding_box()
            assert any(a[axis] + a[size] <= b[axis] for a, b in ((files, button), (button, files)) for axis, size in (("x", "width"), ("y", "height")))
        case.fits()
        case.checked()
    finally:
        page.close()


def test_an_approval_says_what_it_started_what_did_not_start_and_what_still_waits(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        plan = Plan(case)
        plan.plan["waiting"].append(waiting_row("19", "端盖 PPAP"))
        # The enterprise's points do not cover the oldest one: it ends without starting and leaves the list all the same.
        plan.refuse = {"submission-17"}
        case.handlers.append(plan)
        case.open("page")
        own = page.get_by_role("region", name="本空间批准")
        own.get_by_role("spinbutton", name="上限（点）").fill("1000")
        own.get_by_role("button", name="批准本空间").click()
        eventually(page, lambda: case.toasts() == [("warning", "已批准，1 条提交开始审核，1 条仍在等待，1 条没有开始，原因见工作项")])
        waiting = page.get_by_role("region", name="等待批准")
        expect(approval_for(waiting, "支架总成 PPAP")).to_have_count(0)
        expect(approval_for(waiting, "壳体 PPAP")).to_have_count(0)
        expect(approval_for(waiting, "端盖 PPAP")).to_be_visible()
        case.fits()
        case.checked()
    finally:
        page.close()


def test_a_used_up_space_approval_asks_to_raise_its_limit_in_place(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        plan = Plan(case)
        plan.plan["approvals"] = [approval("approval-0", "space", max_points=2000, used_points=2000)]
        plan.plan["waiting"][0]["reason"] = "批准的点数上限不够：还剩 0 点，这次需要 1,000 点。请提高上限，或只批准这一次。"
        case.handlers.append(plan)
        case.open("page")
        own = page.get_by_role("region", name="本空间批准")
        expect(own).to_contain_text("已用 2,000 / 2,000 点")
        expect(own.get_by_role("button", name="修改上限")).to_have_count(0)
        expect(page.get_by_role("region", name="等待批准")).to_contain_text("批准的点数上限不够：还剩 0 点，这次需要 1,000 点。")
        own.get_by_role("button", name="提高上限").click()
        field = own.get_by_role("spinbutton", name="上限（点）")
        expect(field).to_have_value("2,000")
        field.fill("3000")
        own.get_by_role("button", name="保存").click()
        eventually(page, lambda: plan.sent == [{"scope": "space", "max_points": 3000}])
        assert all(fact in case.confirms()[-1]["content"] for fact in ("上限改为 3,000 点", "已用的 2,000 点照算"))
        eventually(page, lambda: case.toasts() == [("warning", "已修改上限，1 条提交开始审核，1 条仍在等待")])
        expect(own).to_contain_text("已用 3,000 / 3,000 点")
        assert [a["id"] for a in plan.plan["approvals"]] == ["approval-0"]
        expect(approval_rows(page.get_by_role("region", name="等待批准"))).to_have_count(1)
        case.fits()
        case.checked()
    finally:
        page.close()


def test_a_submission_an_approval_already_covers_offers_nothing_to_decide(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        plan = Plan(case)
        plan.plan["waiting"][1]["covered"] = True
        case.handlers.append(plan)
        case.open("page")
        waiting = page.get_by_role("region", name="等待批准")
        expect(approval_for(waiting, "支架总成 PPAP").get_by_role("button", name="只批准这一次")).to_be_visible()
        covered = approval_for(waiting, "壳体 PPAP")
        expect(covered).to_contain_text("即将开始审核")
        for action in ("只批准这一次", "批准这个工作项"):
            expect(covered.get_by_role("button", name=action)).to_have_count(0)
        case.checked()
    finally:
        page.close()


def test_results_not_written_into_their_work_items_come_first(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        plan = Plan(case)
        plan.plan["waiting"] = []
        plan.plan["waiting_points"] = 0
        plan.plan["writebacks"] = [
            {
                "work_item": {
                    "ref": "space/story/17",
                    "name": "支架总成 PPAP",
                    "url": "https://project.feishu.cn/space/story/detail/17",
                    "project_key": "space",
                    "work_item_type_key": "story",
                    "work_item_id": "17",
                },
                "round_number": 2,
                "state": "waiting",
                "reason": "批准人和其他空间管理员都不能编辑「PPAP 审核结论」，打开本页时会再试一次。",
            },
            {"work_item": {"name": "壳体 PPAP", "url": "https://project.feishu.cn/space/story/detail/18"}, "round_number": 1, "state": "failed", "reason": "「PPAP 审核结论」缺少选项「待审核」。"},
        ]
        case.handlers.append(plan)
        case.open("page")
        unwritten = page.get_by_role("region", name="没写进工作项的结果")
        rows = approval_rows(unwritten)
        expect(rows).to_have_count(2)
        pending = approval_for(unwritten, "支架总成 PPAP")
        failed = approval_for(unwritten, "壳体 PPAP")
        expect(pending).to_contain_text("第 2 轮")
        expect(pending).to_contain_text("等待写入")
        expect(pending).to_contain_text("批准人和其他空间管理员都不能编辑「PPAP 审核结论」")
        expect(failed).to_contain_text("第 1 轮")
        expect(failed).to_contain_text("没写进去")
        # What needs the admin comes before the space's own approval.
        assert page.evaluate("""() => {
            const [a, b] = ['没写进工作项的结果', '本空间批准'].map(name => document.querySelector(`section[aria-label="${name}"]`));
            return Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
        }""")
        unwritten.get_by_text("支架总成 PPAP").click()
        assert page.evaluate("window.lastDetail") == {"spaceId": "space", "workObjectId": "story", "workItemId": 17}
        # Without its ids the work item opens by its link.
        unwritten.get_by_text("壳体 PPAP").click()
        assert page.evaluate("window.lastNavigation") == "https://project.feishu.cn/space/story/detail/18"
        case.fits()
        page.set_viewport_size({"width": 320, "height": 720})
        case.fits()
        case.checked()
    finally:
        page.close()


def test_the_plan_reads_again_when_the_admin_comes_back_but_not_on_every_event(browser, dist):
    page = host_page(browser, 1280)
    try:
        page.clock.install()
        case = Host(page, dist)
        plan = Plan(case)
        case.handlers.append(plan)
        case.open("page")
        expect(page.get_by_role("region", name="等待批准")).to_be_visible()
        assert case.count("GET", PLAN) == 1
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.clock.run_for(1000)
        assert case.count("GET", PLAN) == 1
        plan.plan["waiting"] = plan.plan["waiting"][:1]
        page.clock.run_for(5000)
        page.evaluate("window.dispatchEvent(new Event('focus')); document.dispatchEvent(new Event('visibilitychange'))")
        page.clock.run_for(1000)
        eventually(page, lambda: case.count("GET", PLAN) == 2)
        expect(approval_rows(page.get_by_role("region", name="等待批准"))).to_have_count(1)
        page.clock.run_for(60000)
        assert case.count("GET", PLAN) == 2
        case.checked()
    finally:
        page.close()


# --- The configuration page ----------------------------------------------------------------------------

FIELDS = [
    {"key": "ppap_conclusion", "name": "PPAP 审核结论", "state": "options_missing", "detail": "缺少选项「待审核」。"},
    {"key": "ppap_opinion", "name": "PPAP 审核意见", "state": "missing", "detail": "还没有此字段。"},
    {"key": "ppap_checks", "name": "PPAP 核对项", "state": "missing", "detail": "还没有此字段。"},
]
CUSTOMERS = [
    {"code": "UAES", "name": "联合汽车电子", "types": [{"code": "U01", "name": "零件提交保证书"}, {"code": "U04", "name": "控制计划"}, {"code": "U05", "name": "过程流程图"}]},
    {"code": "NIO", "name": "蔚来", "types": [{"code": "N01", "name": "零件提交保证书"}, {"code": "N02", "name": "控制计划"}]},
]
KINDS = [{"code": "图纸", "name": "图纸"}]
CATALOG = [
    {"field_key": "att_psw", "name": "18. 零件提交保证书", "type": "attachment"},
    {"field_key": "att_pfd", "name": "5. 过程流程图", "type": "attachment"},
    {"field_key": "att_cp", "name": "7. 控制计划", "type": "attachment"},
    {"field_key": "att_design", "name": "1. 设计记录", "type": "attachment"},
    {"field_key": "att_change", "name": "2.1 工程更改附件", "type": "attachment"},
]
# PPAP's guess by field name: 控制计划 is left for the admin, and 蔚来's guess differs from what the tests save for it.
SUGGESTED = {
    "type_fields": {
        "UAES": [
            {"field_key": "att_psw", "type_code": "U01", "reference": False},
            {"field_key": "att_pfd", "type_code": "U05", "reference": False},
            {"field_key": "att_design", "type_code": "图纸", "reference": True},
        ],
        "NIO": [{"field_key": "att_psw", "type_code": "N01", "reference": False}],
    },
}
UAES_SETTINGS = {
    "customer": "UAES",
    "type_fields": [
        {"field_key": "att_psw", "type_code": "U01", "reference": False},
        {"field_key": "att_cp", "type_code": "U04", "reference": False},
        {"field_key": "att_pfd", "type_code": "U05", "reference": False},
        {"field_key": "att_design", "type_code": "图纸", "reference": True},
    ],
}
PREFILLED = re.compile("预填.*保存后生效")


class Configuration:
    """The configuration endpoint: each request carries its own auth code; field updates and mappings are scoped to one work item type."""

    def __init__(self, types, *, lose_apply=False, fields=None):
        self.types, self.lose_apply = types, lose_apply
        self.requests, self.fields, self.settings = [], copy.deepcopy(fields or FIELDS), {}
        self.allowance = None
        # One save refused with this reply; one save whose receipt is lost, having arrived ("after") or not ("before").
        self.refuse, self.lose = None, None

    def saves(self):
        return [request["settings"] for request in self.requests if "settings" in request]

    def __call__(self, method, path, body):
        if (method, path) != ("POST", "/integrations/meego/configuration"):
            return None
        self.requests.append(body)
        chosen = body.get("work_item_type_key")
        if body.get("apply"):
            for field in self.fields:
                field.update(state="ready", detail="已从飞书读回。")
            if self.lose_apply:
                return 0, "abort"
        if "settings" in body:
            if self.refuse:
                refusal, self.refuse = self.refuse, None
                return refusal
            lost, self.lose = self.lose, None
            if lost != "before":
                # 2026-12-10 00:00 in Beijing.
                self.settings[chosen] = body["settings"] | {"updated_by": "空间管理员王五", "updated_at": "2026-12-09T16:00:00Z"}
            if lost:
                return 0, "abort"
        reply = {
            "space": {"name": "质量空间", **({"allowance": self.allowance} if self.allowance else {})},
            "work_item_types": self.types,
            "work_item_type_key": chosen,
            "configured_types": list(self.settings),
            "fields": self.fields if chosen else [],
            "customers": CUSTOMERS,
            "reference_kinds": KINDS,
            "catalog": CATALOG if chosen else [],
            "settings": self.settings.get(chosen) if chosen else None,
            "suggested": SUGGESTED if chosen else {"type_fields": {}},
        }
        return 200, reply


def item(page, title):
    return page.get_by_role("listitem").filter(has=page.get_by_text(title, exact=True))


def pick(page, combobox, option):
    """Choose in one of the page's lists, once the list of the choice before it has closed."""
    expect(page.get_by_role("option")).to_have_count(0)
    page.get_by_role("combobox", name=combobox, exact=True).click()
    # An option's name starts with its tick, so it is not matched exactly.
    page.get_by_role("option", name=option).click()
    expect(page.get_by_role("option")).to_have_count(0)


def chosen(page, combobox):
    return page.get_by_role("combobox", name=combobox, exact=True)


def check_mapping_access(page, *, editing):
    for field in ("控制计划的栏", "零件提交保证书的栏"):
        control = chosen(page, field)
        if editing:
            expect(control).to_be_visible()
        else:
            expect(control).to_have_count(0)


def local_problems(page):
    return page.locator('.configuration-lines[role="alert"]')


@pytest.mark.parametrize("lose_apply", [False, True])
def test_configuration_supplements_fields_and_saves_attachment_bindings(browser, dist, lose_apply):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        endpoint = Configuration([{"key": "parts", "name": "零件送审"}, {"key": "story", "name": "需求"}], lose_apply=lose_apply)
        case.handlers.append(endpoint)
        case.open("configuration")
        expect(page.get_by_role("heading", name="PPAP 审核设置")).to_be_visible()
        # Nothing set up yet: the first type is shown, never an empty choice.
        expect(chosen(page, "工作项类型")).to_contain_text("零件送审")
        assert [r.get("work_item_type_key") for r in endpoint.requests] == [None, "parts"]

        fields = item(page, "字段")
        expect(fields.get_by_text("待处理", exact=True)).to_be_visible()
        missing = fields.get_by_text("缺少「PPAP", exact=False)
        for field in ("PPAP 审核意见", "PPAP 核对项"):
            expect(missing).to_contain_text(field)
        expect(fields).to_contain_text("缺少选项「待审核」")
        fields.get_by_role("button", name="补齐字段").click()
        # No field of PPAP's own holds the files: they stay in the form's fields.
        for field in ("PPAP 审核结论", "PPAP 审核意见", "PPAP 核对项"):
            expect(fields).to_contain_text(field)
        expect(fields.get_by_text("已完成", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="补齐字段")).to_have_count(0)
        assert [bool(r.get("apply")) for r in endpoint.requests] == [False, False, True] + ([False] if lose_apply else [])
        assert case.toasts() == [("success", "字段已补齐")]
        expect(page.get_by_text("不确定字段是否已补齐，已重新读取，请核对。")).to_have_count(0)

        # Customer selection determines which mappings are available.
        mapping = item(page, "审核标准与字段")
        expect(mapping.get_by_text("待处理", exact=True)).to_be_visible()

        check_mapping_access(page, editing=False)
        expect(mapping.get_by_role("button", name="保存")).to_be_disabled()
        pick(page, "审核标准", "联合汽车电子")
        check_mapping_access(page, editing=True)

        # Guessed from the fields' names and said so; the type nothing was guessed for is named.
        expect(page.get_by_text(PREFILLED)).to_be_visible()
        expect(mapping).to_contain_text("2 种已有栏")
        expect(mapping.get_by_role("group", name="零件提交保证书")).to_contain_text("预填")
        expect(mapping.get_by_role("group", name="控制计划")).to_contain_text("还没有栏")
        expect(chosen(page, "零件提交保证书的栏")).to_contain_text("18. 零件提交保证书")
        expect(chosen(page, "过程流程图的栏")).to_contain_text("5. 过程流程图")
        expect(chosen(page, "控制计划的栏")).to_contain_text("不送审")
        expect(chosen(page, "图纸（只用来比对）的栏")).to_contain_text("1. 设计记录")
        # A field in no row is not read, and is listed as such.
        for name in ("2.1 工程更改附件", "7. 控制计划"):
            expect(mapping.get_by_text("2 个附件栏不读")).to_contain_text(name)

        # One field for two kinds of file: said at once with both names, and nothing can be saved.
        pick(page, "控制计划的栏", "5. 过程流程图（已选给过程流程图）")
        for fact in ("「5. 过程流程图」", "「控制计划」", "「过程流程图」", "只能选一次"):
            expect(local_problems(page)).to_contain_text(fact)
        expect(mapping.get_by_role("button", name="保存")).to_be_disabled()
        assert not endpoint.saves()
        pick(page, "控制计划的栏", "7. 控制计划")
        expect(local_problems(page)).to_have_count(0)
        expect(mapping).to_contain_text("3 种已有栏")
        expect(mapping.get_by_role("group", name="控制计划")).not_to_contain_text("预填")
        expect(mapping.get_by_role("group", name="控制计划")).not_to_contain_text("还没有栏")
        expect(mapping).to_contain_text("其余 1 个附件栏不读：2.1 工程更改附件")
        mapping.get_by_role("button", name="保存").click()
        eventually(page, lambda: case.toasts()[-1:] == [("success", "已保存")])
        # Audited rows, then the ones only compared against; the field in no row is not sent.
        assert endpoint.saves() == [UAES_SETTINGS]
        assert endpoint.requests[-1]["work_item_type_key"] == "parts"
        # Saved: closed, with what is saved in a few words.
        check_mapping_access(page, editing=False)
        expect(mapping.get_by_text("已配置", exact=True)).to_be_visible()
        for fact in ("联合汽车电子", "3 种文件", "3 种已有栏", "1 个栏只用来比对"):
            expect(mapping).to_contain_text(fact)
        expect(page.get_by_text("不确定字段是否已补齐", exact=False)).to_have_count(0)
        # Opened again it is what was saved, no guess, and there is nothing to save.
        mapping.get_by_role("button", name="修改").click()
        check_mapping_access(page, editing=True)
        expect(page.get_by_text(PREFILLED)).to_have_count(0)
        expect(page.get_by_text("预填", exact=True)).to_have_count(0)
        expect(chosen(page, "控制计划的栏")).to_contain_text("7. 控制计划")
        expect(mapping.get_by_role("button", name="保存")).to_be_disabled()

        codes = [r["code"] for r in endpoint.requests]
        assert len(set(codes)) == len(codes), "every request carries a fresh auth code"
        assert all(r["project_key"] == "space" and r["plugin_id"] == "MII_DEMO" for r in endpoint.requests)
        assert not case.sessions
        case.fits()
        case.checked()
    finally:
        page.close()


def test_configuration_reads_back_partial_field_setup_after_an_unknown_write(browser, dist):
    page = host_page(browser, 900)
    try:
        case = Host(page, dist)
        endpoint = Configuration([{"key": "parts", "name": "零件送审"}], lose_apply=True)

        def partial(method, path, body):
            reply = endpoint(method, path, body)
            if reply and body.get("apply"):
                endpoint.fields[-1].update(state="missing")
            return reply

        case.handlers.append(partial)
        case.open("configuration")
        fields = item(page, "字段")
        fields.get_by_role("button", name="补齐字段").click()
        expect(fields).to_contain_text("缺少「PPAP 核对项」。")
        expect(fields.get_by_text("待处理", exact=True)).to_be_visible()
        assert case.toasts() == [("warning", "有字段没有补齐，原因见「字段」一项")]
        assert [bool(request.get("apply")) for request in endpoint.requests] == [False, False, True, False]
        case.checked()
    finally:
        page.close()


def test_configuration_opens_the_saved_type_and_lists_unmapped_documents(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        ready = [field | {"state": "ready"} for field in FIELDS]
        endpoint = Configuration([{"key": "parts", "name": "零件送审"}, {"key": "story", "name": "需求"}], fields=ready)
        endpoint.settings["story"] = {
            "customer": "NIO",
            "type_fields": [{"field_key": "att_cp", "type_code": "N02", "reference": False}, {"field_key": "att_change", "type_code": "图纸", "reference": True}],
            "updated_by": "空间管理员王五",
            "updated_at": "2026-12-09T10:00:00Z",
        }
        case.handlers.append(endpoint)
        case.open("configuration")
        expect(chosen(page, "工作项类型")).to_contain_text("需求")
        assert [r.get("work_item_type_key") for r in endpoint.requests] == [None, "story"]
        mapping = item(page, "审核标准与字段")
        # Closed, saying which kinds of file still have no field without opening it.
        check_mapping_access(page, editing=False)
        for fact in ("蔚来", "2 种文件", "1 种已有栏", "1 个栏只用来比对"):
            expect(mapping).to_contain_text(fact)
        mapping.get_by_text(re.compile("查看未送审")).click()
        expect(mapping.get_by_text("零件提交保证书", exact=True)).to_be_visible()
        expect(mapping.get_by_text("已配置", exact=True)).to_be_visible()
        expect(item(page, "字段").get_by_text("已完成", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="补齐字段")).to_have_count(0)
        native = page.get_by_role("region", name="审核入口与权限")
        expect(native).to_contain_text("将审核控件放在附件栏附近。")

        # Saved mappings take precedence over suggestions and survive cancellation.
        mapping.get_by_role("button", name="修改").click()
        check_mapping_access(page, editing=True)
        expect(page.get_by_text(PREFILLED)).to_have_count(0)
        expect(page.get_by_text("预填", exact=True)).to_have_count(0)
        expect(chosen(page, "控制计划的栏")).to_contain_text("7. 控制计划")
        expect(chosen(page, "零件提交保证书的栏")).not_to_contain_text("18. 零件提交保证书")
        expect(chosen(page, "图纸（只用来比对）的栏")).to_contain_text("2.1 工程更改附件")
        expect(mapping.get_by_role("button", name="保存")).to_be_disabled()
        # Another customer has nothing saved: its rows are the guess, marked; back on the saved one they are not.
        pick(page, "审核标准", "联合汽车电子")
        expect(page.get_by_text(PREFILLED)).to_be_visible()
        expect(chosen(page, "零件提交保证书的栏")).to_contain_text("18. 零件提交保证书")
        pick(page, "审核标准", "蔚来")
        expect(page.get_by_text("预填", exact=True)).to_have_count(0)
        expect(mapping.get_by_role("button", name="保存")).to_be_disabled()
        mapping.get_by_role("button", name="取消").click()
        check_mapping_access(page, editing=False)

        assert not any(r.get("apply") or "settings" in r for r in endpoint.requests)
        case.checked()
    finally:
        page.close()


def test_configuration_keeps_unavailable_mappings_until_the_admin_corrects_them(browser, dist):
    page = host_page(browser, 900)
    try:
        case = Host(page, dist)
        endpoint = Configuration([{"key": "parts", "name": "零件送审"}])
        saved = copy.deepcopy(UAES_SETTINGS)
        saved["type_fields"][0]["field_key"] = "missing"
        endpoint.settings["parts"] = saved
        case.handlers.append(endpoint)
        case.open("configuration")
        mapping = item(page, "审核标准与字段")
        expect(mapping.get_by_text("待处理", exact=True)).to_be_visible()
        mapping.get_by_role("button", name="修改").click()
        expect(local_problems(page)).to_contain_text("当前可选栏里没有原来选的栏")
        expect(mapping.get_by_role("button", name="保存")).to_be_disabled()
        mapping.get_by_role("button", name="取消").click()
        assert not endpoint.saves()
        mapping.get_by_role("button", name="修改").click()
        pick(page, "零件提交保证书的栏", "18. 零件提交保证书")
        mapping.get_by_role("button", name="保存").click()
        expect(mapping.get_by_role("button", name="修改")).to_be_visible()
        expect(mapping.get_by_text("已配置", exact=True)).to_be_visible()
        case.open("configuration")
        expect(mapping.get_by_text("已配置", exact=True)).to_be_visible()
        assert endpoint.saves() == [UAES_SETTINGS]
        case.fits()
        case.checked()
    finally:
        page.close()


def test_configuration_recovers_a_failed_refresh_without_losing_the_draft(browser, dist):
    page = host_page(browser, 1440)
    try:
        page.clock.install()
        case = Host(page, dist)
        endpoint = Configuration([{"key": "parts", "name": "零件送审"}])
        endpoint.allowance = "available"
        endpoint.settings["parts"] = copy.deepcopy(UAES_SETTINGS)
        case.handlers.append(endpoint)
        case.open("configuration")
        expect(page.get_by_text("整空间已批准用点。", exact=False)).to_be_visible()
        mapping = item(page, "审核标准与字段")
        mapping.get_by_role("button", name="修改").click()
        pick(page, "控制计划的栏", "不选（不审这类文件）")
        case.handlers.insert(0, lambda method, path, body: (503, {"error": "temporarily_unavailable"}))
        page.clock.fast_forward(5100)
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(page.get_by_role("button", name="重试")).to_be_visible()
        expect(mapping).to_be_hidden()
        expect(page.get_by_text("整空间已批准用点。", exact=False)).to_be_hidden()
        expect(page.get_by_text("尚未批准整空间用点。", exact=False)).to_have_count(0)
        endpoint.allowance = "exhausted"
        case.handlers.pop(0)
        page.get_by_role("button", name="重试").click()
        expect(page.get_by_text("整空间批准的点数已用完。", exact=False)).to_be_visible()
        expect(mapping.get_by_role("button", name="保存")).to_be_enabled()
        endpoint.allowance = "none"
        page.clock.fast_forward(5100)
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(page.get_by_text("尚未批准整空间用点。", exact=False)).to_be_visible()
        expect(chosen(page, "控制计划的栏")).to_contain_text("不送审")
        assert not endpoint.saves()
        case.checked()
    finally:
        page.close()


def test_customer_alone_does_not_authorize_reading_suggested_fields(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        ready = [field | {"state": "ready"} for field in FIELDS]
        endpoint = Configuration([{"key": "story", "name": "需求"}], fields=ready)
        endpoint.settings["story"] = {"customer": "UAES", "type_fields": [], "updated_by": "空间管理员王五", "updated_at": "2026-12-09T10:00:00Z"}
        case.handlers.append(endpoint)
        case.open("configuration")
        mapping = item(page, "审核标准与字段")
        expect(mapping.get_by_text("待处理", exact=True)).to_be_visible()
        check_mapping_access(page, editing=True)
        expect(chosen(page, "审核标准")).to_contain_text("联合汽车电子")
        expect(page.get_by_text(PREFILLED)).to_be_visible()
        expect(chosen(page, "零件提交保证书的栏")).to_contain_text("18. 零件提交保证书")
        expect(chosen(page, "图纸（只用来比对）的栏")).to_contain_text("1. 设计记录")
        expect(page.get_by_text("预填", exact=True)).not_to_have_count(0)
        expect(mapping.get_by_role("button", name="取消")).to_have_count(0)
        case.checked()
    finally:
        page.close()


def test_configuration_keeps_attachment_bindings_after_a_refused_save(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        ready = [field | {"state": "ready"} for field in FIELDS]
        endpoint = Configuration([{"key": "parts", "name": "零件送审"}], fields=ready)
        case.handlers.append(endpoint)
        case.open("configuration")
        mapping = item(page, "审核标准与字段")
        pick(page, "审核标准", "联合汽车电子")
        pick(page, "控制计划的栏", "7. 控制计划")
        save = mapping.get_by_role("button", name="保存")
        # PPAP's sentence names the field: shown whole in the form, which stays as it was filled in.
        refusal = "「7. 控制计划」被选了两次，一个栏只能对应一种文件。"
        endpoint.refuse = (409, {"error": "field_bound_twice", "message": refusal})
        save.click()
        expect(page.get_by_text(refusal, exact=True)).to_be_visible()
        check_mapping_access(page, editing=True)
        expect(chosen(page, "控制计划的栏")).to_contain_text("7. 控制计划")
        assert case.toasts() == [] and endpoint.settings == {}
        # Without a sentence from PPAP the page has its own.
        endpoint.refuse = (409, {"error": "field_not_attachment"})
        save.click()
        refusal_message = page.get_by_text("「文件放在哪个栏」里只能选附件栏，请重新选。")
        expect(refusal_message).to_be_visible()
        pick(page, "控制计划的栏", "不选（不审这类文件）")
        expect(refusal_message).to_have_count(0)
        pick(page, "控制计划的栏", "7. 控制计划")
        save.click()
        eventually(page, lambda: case.toasts() == [("success", "已保存")])
        assert len(endpoint.saves()) == 3
        assert endpoint.saves()[-1] == UAES_SETTINGS
        check_mapping_access(page, editing=False)
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("arrived", [True, False])
def test_configuration_reads_back_a_save_whose_receipt_was_lost_and_never_sends_it_again(browser, dist, arrived):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        ready = [field | {"state": "ready"} for field in FIELDS]
        endpoint = Configuration([{"key": "parts", "name": "零件送审"}], fields=ready)
        case.handlers.append(endpoint)
        case.open("configuration")
        mapping = item(page, "审核标准与字段")
        pick(page, "审核标准", "联合汽车电子")
        pick(page, "控制计划的栏", "7. 控制计划")
        endpoint.lose = "after" if arrived else "before"
        mapping.get_by_role("button", name="保存").click()
        if arrived:
            # What is there now is what was sent: saved.
            eventually(page, lambda: case.toasts() == [("success", "已保存")])
            check_mapping_access(page, editing=False)
            for fact in ("联合汽车电子", "3 种文件", "3 种已有栏", "1 个栏只用来比对"):
                expect(mapping).to_contain_text(fact)
        else:
            expect(page.get_by_text("没有确认保存成功：重新读取到的还不是刚才的内容，请再保存一次。")).to_be_visible()
            check_mapping_access(page, editing=True)
            expect(chosen(page, "控制计划的栏")).to_contain_text("7. 控制计划")
            expect(mapping.get_by_role("button", name="保存")).to_be_enabled()
            assert case.toasts() == []
        assert endpoint.saves() == [UAES_SETTINGS]
        assert "settings" not in endpoint.requests[-1]
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize(
    ("code", "text"),
    [
        ("meego_access_denied", "只有本空间管理员可以修改 PPAP 设置。"),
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
        expect(page.get_by_role("alert")).to_have_text(text)
        expect(page.get_by_role("button")).to_have_count(0)
        assert len(requests) == 1 and not requests[0].get("apply") and not case.sessions
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("view", ["submit", "page", "configuration"])
def test_resize_inside_the_same_web_host_keeps_record_access(browser, dist, view):
    page = host_page(browser, 1440)
    try:
        case = Host(page, dist)
        if view == "page":
            plan = Plan(case)
            case.handlers.append(plan)
        if view == "configuration":
            case.handlers.append(Configuration([{"key": "parts", "name": "零件送审"}]))
        case.open(view if view in ("page", "configuration") else "control")
        if view == "configuration":
            pick(page, "审核标准", "联合汽车电子")
        target = {
            "submit": page.get_by_text("2-1", exact=True),
            "configuration": chosen(page, "控制计划的栏"),
            "page": approval_for(page.get_by_role("region", name="等待批准"), "支架总成 PPAP").get_by_role("button", name="只批准这一次"),
        }[view]
        expect(target).to_be_visible()
        for width in (1440, 760, 375, 320, 900, 1440):
            page.set_viewport_size({"width": width, "height": 800})
            case.fits()
            # Check all visible records for clipping, including their scroll containers.
            records = page.get_by_role("row").or_(page.get_by_role("gridcell")).or_(target)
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
        if view == "page":
            assert not plan.sent
        assert not case.posts
        case.checked()
    finally:
        page.close()
