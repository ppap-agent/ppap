"""Offline Chromium journeys on built plugin entries. Only the host SDK and PPAP's replies (spec 1.1-1.5) are simulated."""

import copy
import mimetypes
import re
import shutil
import subprocess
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
  window.codes = 0; window.watchers = []; window.toasts = []; window.confirms = [];
  window.hostContext = window.hostContext || { spaceId: 'space', workObjectId: 'story', workItemId: 17, nodeId: 'node_supply' };
  // A slow host answers after window.contextDelay milliseconds of the page's clock.
  const later = ms => new Promise(resolve => setTimeout(resolve, ms || 0));
  const watch = async (options, callback) => { window.watchers.push({ keys: options.watchKeys.map(k => k.key), callback }); return () => {}; };
  const toast = kind => async text => { window.toasts.push([kind, typeof text === 'string' ? text : text.content]); return 'toast'; };
  window.JSSDK = {
    utils: { getAuthCode: async () => ({ code: 'code-' + (++window.codes) }) },
    control: { getContext: async () => { await later(window.contextDelay); return window.hostContext; }, onWorkItemFormValueChanged: watch },
    toast: { success: toast('success'), error: toast('error'), warning: toast('warning'), info: toast('info') },
    // Answers as the person would: confirmed unless a test sets window.confirmAnswer = false.
    modal: { confirm: async (options, callback) => {
      window.confirms.push(options);
      const yes = window.confirmAnswer !== false;
      setTimeout(() => callback({ confirmed: yes, canceled: !yes }), 0);
    } },
    configuration: { getContext: async () => ({ spaceId: 'space' }) },
    page: { getContext: async () => ({ spaceId: 'space' }) },
    WorkObject: { load: async () => ({ fieldList: [
      { id: 'field_material', name: 'PPAP 资料', type: 'multi_file' },
      { id: 'field_conclusion', name: 'PPAP 审核结论', type: 'select' },
      { id: 'field_note', name: '说明', type: 'text' },
    ] }) },
    Context: { load: async () => ({ colorScheme: 'light', watch: () => () => {} }) },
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
            "configured": True,
            "materials": {"count": 3},
            "submission": None,
            "round": completed_round(),
            "field_conclusion": "不符合",
            "field_conclusion_color": "red-1",
            "field_stale": False,
            "can_submit": True,
            "block": None,
            "node": {"id": "node_supply", "state": "in_progress"},
            "work_item": {"ended": False},
            "writeback": "done",
            "estimate": None,
            "required_documents": REQUIRED,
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
            return (200, {"submission": known}) if known else (404, {"code": "not_found", "message": "没有这次提交。"})
        return None

    def submit(self, request_id):
        """By default the space's approval is still missing: the submission waits."""
        self.submissions[request_id] = submission(request_id, "waiting")
        self.summary["submission"] = self.submissions[request_id]
        return 202, {"submission": self.submissions[request_id]}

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
        """The node control loads the resource the host would: the mobile one on a phone, the web one otherwise."""
        if entry is None:
            entry = "mobile" if self.page.viewport_size["width"] < 600 else "control"
        self.page.goto(f"{HOST}/pkg/MII_DEMO/?entry={entry}")

    def count(self, method, path):
        return self.calls.count((method, path))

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

WORKING = "正在审核 3 份文件，结果出来后列在这里。"
NOT_MET = "第 2 轮需修改 3 处，改好后更新「PPAP 资料」，再提交预审。"
REQUIRED = [
    "零件提交保证书",
    "设计记录",
    "工程变更文件",
    "设计 FMEA",
    "过程流程图",
    "过程 FMEA",
    "控制计划",
    "测量系统分析",
    "尺寸结果",
    "材料性能试验结果",
    "初始过程研究",
    "实验室资质文件",
    "外观批准报告",
    "样品",
    "标准样品",
    "检具",
    "顾客特殊要求",
    "材料质保书",
]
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
                    item(3, "", "材料质保书：本次没有提交", "补交。", ""),
                ],
            },
        ],
    }


WAITING = "已提交，等待空间管理员批准后开始审核。"
NOT_STARTED = "本节点还没开始，现在上传的文件不会保存。等节点开始后再上传资料、提交预审。"
CHANGED = "资料改过，重新提交预审后才能完成本节点。"


def control(page):
    return page.get_by_role("region", name="PPAP 预审")


def actions(card):
    """The control's own actions; a long item's 展开 is not one."""
    return card.get_by_role("button", name=re.compile(r"提交预审|重试|查看详情"))


@pytest.mark.parametrize("width", [320, 1280])
def test_first_paint_reads_only_the_session_and_the_summary_of_this_node(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        case.open()
        card = control(page)
        # One line like a field value: the field's value in its own option colour, one sentence, one action.
        tag = card.locator(".semi-tag")
        expect(tag).to_have_text("不符合")
        expect(tag).to_have_class(re.compile(r"semi-tag-red-light"))
        expect(card.get_by_role("status")).to_have_text(NOT_MET)
        expect(card.get_by_role("button", name="重新提交预审")).to_be_enabled()
        assert case.sessions == [{"code": "code-1", "plugin_id": "MII_DEMO"}]
        assert case.queries[1] == ("GET", ITEM + "/summary", "node_id=node_supply")
        # A phone is always the whole page the host's 「查看详情」 opens: the items by file as a list, never an overview.
        expect(card.get_by_role("group", name="第 2 轮要改的地方")).to_be_visible()
        expect(card.locator(".ppap-item-list" if width < 400 else ".ppap-items")).to_be_visible()
        expect(card.get_by_role("button", name="查看详情")).to_have_count(0)
        assert case.calls == [("POST", "/integrations/meego/session"), ("GET", ITEM + "/summary"), ("GET", ITEM + "/items")]
        # Nothing leads away to PPAP's own pages.
        expect(page.locator("a[href]")).to_have_count(0)
        case.fits()
        case.checked()
    finally:
        page.close()


def test_the_field_is_the_only_conclusion_and_focus_rereads_it(browser, dist):
    page = host_page(browser, 375)
    try:
        page.clock.install()
        case = Host(page, dist)
        case.open()
        card = control(page)
        expect(card.locator(".semi-tag")).to_have_text("不符合")
        case.summary.update(field_conclusion="人工放行", field_conclusion_color="blue-3")
        # Every click in the node form focuses the control's frame: within five seconds of a read it is not read again.
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.clock.run_for(1000)
        assert case.count("GET", ITEM + "/summary") == 1
        page.clock.run_for(5000)
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.clock.run_for(1000)
        expect(card.locator(".semi-tag")).to_have_text("人工放行")
        expect(card.locator(".semi-tag")).to_have_class(re.compile(r"semi-tag-blue-solid"))
        expect(card.get_by_role("status")).to_have_text("可以完成本节点。")
        expect(actions(card)).to_have_count(0)
        assert case.count("GET", ITEM + "/summary") == 2
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("state", ["node", "work_item"])
def test_a_completed_node_or_an_ended_work_item_is_read_only(browser, dist, state):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        case.summary.update(field_conclusion="符合", field_conclusion_color="green-1")
        if state == "node":
            case.summary["node"] = {"id": "node_supply", "state": "done"}
        else:
            case.summary["work_item"] = {"ended": True}
        case.open()
        card = control(page)
        expect(card.locator(".semi-tag")).to_have_class(re.compile(r"semi-tag-green-light"))
        expect(card.get_by_role("status")).to_have_text("本节点已完成。" if state == "node" else "工作项已结束。")
        expect(actions(card)).to_have_count(0)
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("in_flight", [False, True])
def test_files_changed_after_the_round_ask_for_a_new_submission(browser, dist, in_flight):
    page = host_page(browser, 320)
    try:
        case = Host(page, dist)
        case.summary.update(materials={"count": 4, "changed": True}, field_conclusion="符合", field_conclusion_color="green-1")
        if in_flight:
            # A submission made since carries the files as they are now.
            case.summary["submission"] = submission("q-2", "waiting")
        case.open()
        card = control(page)
        # A conclusion about replaced files is not shown as the current one.
        expect(card.locator(".semi-tag")).to_have_count(0)
        if in_flight:
            expect(card.get_by_role("status")).to_have_text(WAITING)
            expect(actions(card)).to_have_count(0)
        else:
            expect(card.get_by_role("status")).to_have_text(CHANGED)
            expect(card.get_by_role("button", name="重新提交预审")).to_be_enabled()
        case.fits()
        case.checked()
    finally:
        page.close()


def test_a_conclusion_field_left_from_earlier_files_asks_for_a_new_submission(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        case.summary.update(field_conclusion="人工放行", field_conclusion_color="blue-1", field_stale=True)
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text(CHANGED)
        expect(card).not_to_contain_text("人工放行")
        case.checked()
    finally:
        page.close()


def test_a_round_that_did_not_finish_asks_for_a_new_submission(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        case.summary.update(round=completed_round(outcome="incomplete"), field_conclusion=None, field_conclusion_color=None)
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text("第 2 轮没有审完，请重新提交预审。")
        expect(card.locator(".semi-typography-warning")).to_have_count(1)
        expect(card.get_by_role("button", name="重新提交预审")).to_have_class(re.compile(r"semi-button-primary"))
        case.checked()
    finally:
        page.close()


def test_a_form_of_a_work_item_not_yet_created_asks_to_create_it_first(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist, context="{ spaceId: 'space', workObjectId: 'story' }")
        case.open()
        expect(page.get_by_text("工作项创建后才能提交预审。")).to_be_visible()
        assert case.calls == [("POST", "/integrations/meego/session")]
        case.checked()
    finally:
        page.close()


def test_submitting_sends_one_request_id_with_the_node_and_shows_the_wait_for_approval(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        case.open()
        card = control(page)
        card.get_by_role("button", name="重新提交预审").click()
        expect(card.get_by_role("status")).to_have_text(WAITING)
        assert len(case.posts) == 1 and set(case.posts[0]) == {"request_id", "node_id"} and UUID.match(case.posts[0]["request_id"])
        assert case.posts[0]["node_id"] == "node_supply"
        assert case.toasts() == [("success", "已提交预审")]
        # The control reads the work item again after the command; waiting for approval needs nothing from the supplier.
        eventually(page, lambda: case.count("GET", ITEM + "/summary") == 2)
        expect(actions(card)).to_have_count(0)
        expect(card.locator(".semi-tag")).to_have_count(0)
        assert not any(path.startswith(ITEM + "/submissions/") for _method, path in case.calls)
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
                case.summary.update(submission=case.submissions[request_id], round=running_round(3), field_conclusion=None, field_conclusion_color=None)
                return (202, {"submission": case.submissions[request_id]}) if len(case.posts) > 1 else (0, "abort")
            return 0, "abort"
        return None

    try:
        case = Host(page, dist)
        case.handlers.append(lose)
        case.open()
        card = control(page)
        card.get_by_role("button", name="重新提交预审").click()
        if received:
            expect(card.get_by_role("status")).to_have_text(WORKING)
            request_id = case.posts[0]["request_id"]
            assert len(case.posts) == 1
            assert case.count("GET", f"{ITEM}/submissions/{request_id}") == 1
        else:
            expect(card.get_by_role("status")).to_have_text("没有确认 PPAP 收到这次提交，请再点一次。")
            request_id = case.posts[0]["request_id"]
            assert case.toasts() == []
            # The next click checks that same request first, then sends it under the same id.
            card.get_by_role("button", name="重新提交预审").click()
            expect(card.get_by_role("status")).to_have_text(WORKING)
            assert [post["request_id"] for post in case.posts] == [request_id, request_id]
            assert case.count("GET", f"{ITEM}/submissions/{request_id}") == 2
        assert case.toasts() == [("success", "已提交预审")]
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
        case.handlers.append(lose)
        case.open()
        card = control(page)
        card.get_by_role("button", name="重新提交预审").click()
        expect(card.get_by_role("status")).to_have_text(WAITING)
        first = case.posts[0]["request_id"]
        assert lost == [f"{ITEM}/submissions/{first}"]
        # The supplier adds a missing file: the submission that waits will not start, a new one is needed.
        case.summary["materials"] = {"count": 4, "submission_changed": True}
        page.wait_for_function("window.watchers.length === 1")
        page.evaluate("window.watchers[0].callback({ field_material: [] })")
        expect(card.get_by_role("status")).to_have_text(CHANGED)
        card.get_by_role("button", name="重新提交预审").click()
        eventually(page, lambda: len(case.posts) == 2)
        second = case.posts[1]["request_id"]
        assert second != first and UUID.match(second)
        assert case.summary["submission"]["request_id"] == second
        case.summary["materials"] = {"count": 4}
        page.evaluate("window.watchers[0].callback({ field_material: [] })")
        expect(card.get_by_role("status")).to_have_text(WAITING)
        assert case.count("GET", f"{ITEM}/submissions/{first}") == 1
        assert not any(path == f"{ITEM}/submissions/{second}" for _method, path in case.calls)
        case.checked()
    finally:
        page.close()


def test_polling_follows_the_submission_until_the_field_has_the_conclusion(browser, dist):
    page = host_page(browser, 375)
    try:
        page.clock.install()
        case = Host(page, dist)
        estimate = {"per_file_seconds": {"low": 60.0, "high": 100.0}}
        case.summary.update(submission=submission("q-1", "preparing"), round=None, field_conclusion=None, field_conclusion_color=None, estimate=estimate)
        case.open()
        card = control(page)
        status = card.get_by_role("status")
        # Until PPAP knows whether the space admin must approve it, the submission is not called an audit.
        expect(status).to_have_text("已提交，正在准备审核 3 份文件。")
        expect(card.locator(".semi-spin")).to_have_count(1)
        expect(actions(card)).to_have_count(0)
        case.summary.update(submission=submission("q-1", "accepted"), round=running_round(1))
        page.clock.run_for(5000)
        eventually(page, lambda: case.count("GET", ITEM + "/summary") == 2)
        expect(status).to_have_text("正在审核 3 份文件，约 5 分钟，结果出来后列在这里。")
        # Finished, but its result is not written yet: the control keeps reading and shows no conclusion.
        case.summary.update(round=completed_round(id="round-1", number=1, supplier_items=0, settled=False))
        page.clock.run_for(5000)
        eventually(page, lambda: case.count("GET", ITEM + "/summary") == 3)
        expect(card.locator(".semi-tag")).to_have_count(0)
        expect(status).to_contain_text("正在审核")
        # Its opinion is kept and the rest is still being written into the work item: still the audit, never 「请联系」.
        case.summary.update(round=completed_round(id="round-1", number=1, supplier_items=0), writeback="pending")
        page.clock.run_for(5000)
        eventually(page, lambda: case.count("GET", ITEM + "/summary") == 4)
        expect(status).to_contain_text("正在审核")
        expect(card.locator(".semi-spin")).to_have_count(1)
        case.summary.update(writeback="done", field_conclusion="待审核", field_conclusion_color="orange-1")
        page.clock.run_for(5000)
        expect(status).to_have_text("可以完成本节点。")
        expect(card.locator(".semi-tag")).to_have_text("待审核")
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
    ("block", "text", "button"),
    [
        ({"code": "meego_space_not_configured", "message": "空间管理员还没有为这类工作项设置 PPAP 预审，请联系空间管理员。"}, "空间管理员还没有为这类工作项设置 PPAP 预审，请联系空间管理员。", None),
        ({"code": "material_field_missing", "message": "这个工作项没有「PPAP 资料」字段，请联系空间管理员。"}, "这个工作项没有「PPAP 资料」字段，请联系空间管理员。", None),
        ({"code": "materials_empty", "message": "「PPAP 资料」里还没有文件，请先上传应交文件。"}, "把应交文件上传到「PPAP 资料」，再提交预审。", "提交预审"),
        ({"code": "work_item_ended", "message": "工作项已结束，不能再提交预审。"}, "工作项已结束。", None),
        # Files put into a node not yet started are not kept: PPAP's own sentence, nothing to click.
        ({"code": "node_not_started", "message": NOT_STARTED}, NOT_STARTED, None),
    ],
)
def test_a_block_says_why_and_nothing_is_sent(browser, dist, block, text, button):
    page = host_page(browser, 320)
    try:
        case = Host(page, dist)
        case.summary.update(can_submit=False, block=block, configured=block["code"] != "meego_space_not_configured")
        if block["code"] == "materials_empty":
            case.summary["materials"] = {"count": 0, "changed": True}
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text(text)
        if button:
            expect(card.get_by_role("button", name=button)).to_be_disabled()
        else:
            expect(actions(card)).to_have_count(0)
        assert not case.posts
        case.fits()
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("width", [1440, 900, 390])
def test_a_node_not_yet_started_offers_no_submission_and_says_why_in_one_line(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        # The server holds the submission up until the node starts, whatever an earlier round left.
        case.summary.update(node={"id": "node_supply", "state": "unreached"}, can_submit=False, block={"code": "node_not_started", "message": NOT_STARTED})
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text(NOT_STARTED)
        expect(actions(card)).to_have_count(0)
        # The phone page has no bar at the bottom without an action.
        expect(page.locator(".ppap-full-action")).to_have_count(0)
        assert not case.posts
        case.fits()
        case.checked()
    finally:
        page.close()


def test_a_refused_submission_shows_the_reason_and_a_refused_click_is_a_toast(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        case.submit = lambda request_id: (409, {"error": "work_item_audit_in_progress", "message": "这个工作项正在审核，请等结果出来后再提交。"})
        blocked = submission("q-0", "blocked", reason_code="points_insufficient", reason="企业的 PPAP 点数不足，这次没有开始审核，请联系空间管理员。")
        case.summary["submission"] = blocked
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text("企业的 PPAP 点数不足，这次没有开始审核，请联系空间管理员。")
        expect(card.locator(".semi-typography-danger")).to_have_count(1)
        card.get_by_role("button", name="重新提交预审").click()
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
        case.summary.update(round=None, field_conclusion=None, field_conclusion_color=None)
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text("将审核「PPAP 资料」里的 3 份文件。")
        expect(card.get_by_role("button", name="提交预审")).to_be_enabled()
        page.wait_for_function("window.watchers.length === 1")
        assert page.evaluate("window.watchers[0].keys") == ["field_material", "field_conclusion"]
        case.summary["materials"] = {"count": 4}
        page.evaluate("window.watchers[0].callback({ field_material: [] })")
        expect(card.get_by_role("status")).to_have_text("将审核「PPAP 资料」里的 4 份文件。")
        case.checked()
    finally:
        page.close()


# --- The round's items ----------------------------------------------------------------------------------


def items_box(card, number=2):
    return card.get_by_role("group", name=f"第 {number} 轮要改的地方")


def group_row(box, title):
    return box.get_by_role("row").filter(has_text=title)


@pytest.mark.parametrize("width", [1440, 900])
def test_a_round_to_fix_lists_its_items_by_file_in_the_node_form(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text(NOT_MET)
        # #389: submitting again is the secondary action while the round's items are to be fixed.
        expect(card.get_by_role("button", name="重新提交预审")).to_have_class(re.compile(r"semi-button-tertiary"))
        # A clause may need a document the space did not list: the line says where those are.
        # After the list, so a one-line ellipsis cuts the note and keeps the type names.
        required = card.locator(".semi-typography-paragraph").filter(has_text="应交 18 类文件：零件提交保证书、")
        expect(required).to_be_visible()
        if width < 1000:
            # As wide as the node form gives the control (about 888px), the list takes one line that opens.
            expect(required).not_to_contain_text("材料质保书")
            required.get_by_role("button", name="展开").click()
            expect(required).to_contain_text("、顾客特殊要求、材料质保书。审核发现还缺的文件列在表末「缺少的文件」")
            expect(required.get_by_role("button", name="收起")).to_be_visible()

        box = items_box(card)
        # One group per file in PPAP's order, titled as in the record; a group with only a pointer has no count.
        headers = box.get_by_role("row").filter(has=page.get_by_role("button", name="Expand this row"))
        expect(headers).to_have_text(["过程流程图（PFD-A100.pdf）· 1 处", "控制计划（CP-A100.xlsx）· 1 处", "PFMEA（PFMEA-A100.xlsx）", "缺少的文件 · 1 份"])
        # The group row lays its parts out side by side, dropping an ordinary leading space: the count keeps its own.
        assert group_row(box, "缺少的文件").locator(".semi-typography-tertiary").text_content() == "\u00a0· 1 份"
        expect(box.get_by_role("gridcell", name="2-1", exact=True)).to_be_visible()
        # Place, problem and fix share evenly what the fixed ones leave, and the table fills the control.
        number, place, problem, fix, basis = box.locator("thead th").evaluate_all("cells => cells.map(cell => cell.getBoundingClientRect().width)")
        assert (round(number), round(basis)) == (72, 136) and abs(problem - fix) <= 1 and abs(place - fix) <= 1 and place >= 190
        assert abs(box.get_by_role("treegrid").bounding_box()["width"] - box.bounding_box()["width"]) <= 2
        # The round line is said only for items shown closed: this line already names the round.
        expect(card.get_by_text("以下是第", exact=False)).to_have_count(0)
        # Clicking a file's header closes and opens it.
        group_row(box, "过程流程图（PFD-A100.pdf）").click()
        expect(box.get_by_role("gridcell", name="2-1", exact=True)).to_be_hidden()
        group_row(box, "过程流程图（PFD-A100.pdf）").click()
        expect(box.get_by_role("gridcell", name="2-1", exact=True)).to_be_visible()
        # An item about two files is numbered once; the other file's group points to it across the whole row.
        pointer = box.get_by_role("gridcell", name="另见 2-2（控制计划）")
        expect(pointer).to_have_attribute("colspan", "5")
        expect(group_row(box, "另见 2-2（控制计划）").get_by_role("gridcell")).to_have_count(1)
        # A long place opens in its cell.
        place = group_row(box, "孔径 Φ8").get_by_role("gridcell").nth(1)
        expect(place).not_to_contain_text("PFMEA-A100.xlsx 工作表「PFMEA」F8")
        place.get_by_role("button", name="展开").click()
        expect(place).to_contain_text(LONG_PLACE)
        # A missing file has no place and no basis.
        missing = group_row(box, "材料质保书：本次没有提交").get_by_role("gridcell")
        expect(missing).to_have_count(5)
        expect(missing.nth(1)).to_have_text("")
        expect(missing.nth(3)).to_have_text("补交。")
        expect(missing.nth(4)).to_have_text("")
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
def test_a_long_round_keeps_the_control_within_640px_and_scrolls_only_the_table_box(browser, dist, width):
    """Feishu Project grows the control's frame with its body up to 800px and scrolls the whole frame beyond that; a
    900px-high window shows about 690px of the node form, so the control stops at 640px."""
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        items = items_of("round-2", 2)
        row = {"kind": "item", "location": "工作表「控制计划」C12", "fix": "补上。", "basis": "《控制计划》第 1 条"}
        # 5 files and 20 items: few enough that the groups start open, more than 800px tall.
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
        page.set_viewport_size({"width": width, "height": 1000})
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text(NOT_MET)
        box = items_box(card)
        expect(box.get_by_role("gridcell", name="2-20", exact=True)).to_be_attached()
        # The body the host measures is the control: never above 640px, so the frame never scrolls and the line and
        # the table's bottom edge fit in what a 900px-high window shows of the node form.
        height = page.evaluate("document.body.getBoundingClientRect().height")
        assert 600 <= height <= 640
        assert page.evaluate("[box => box.scrollHeight > box.clientHeight + 100][0](document.querySelector('.ppap-items'))")
        # The box's end does not hand the wheel on to the host page.
        assert box.evaluate("box => getComputedStyle(box).overscrollBehaviorY") == "contain"
        # Scrolling the box keeps the line, its action and the column titles in view.
        box.evaluate("box => { box.scrollTop = box.scrollHeight; }")
        expect(box.get_by_role("gridcell", name="2-20", exact=True)).to_be_in_viewport()
        assert box.evaluate("box => box.scrollTop") > 0
        assert page.evaluate("document.scrollingElement.scrollTop") == 0
        top = box.bounding_box()["y"]
        assert abs(box.get_by_role("columnheader", name="原件上是什么").bounding_box()["y"] - top) <= 2
        expect(card.get_by_role("status")).to_be_in_viewport()
        expect(card.get_by_role("button", name="重新提交预审")).to_be_in_viewport()
        case.fits()
        case.checked()
    finally:
        page.close()


def test_a_short_round_draws_its_table_at_its_own_height(browser, dist):
    page = host_page(browser, 1440)
    try:
        case = Host(page, dist)
        case.open()
        box = items_box(control(page))
        expect(box.get_by_role("gridcell", name="2-3", exact=True)).to_be_visible()
        assert box.evaluate("box => box.scrollHeight <= box.clientHeight")
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("state", ["node_done", "waiting", "changed", "released"])
def test_items_of_an_earlier_moment_are_shown_closed_under_the_round_they_came_from(browser, dist, state):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        if state == "node_done":
            case.summary.update(node={"id": "node_supply", "state": "done"}, field_conclusion="符合", field_conclusion_color="green-1")
        elif state == "waiting":
            case.summary["submission"] = submission("q-2", "waiting")
        elif state == "changed":
            case.summary["materials"] = {"count": 4, "changed": True}
        else:
            case.summary.update(field_conclusion="人工放行", field_conclusion_color="blue-1")
        case.open()
        card = control(page)
        text = {"node_done": "本节点已完成。", "waiting": WAITING, "changed": CHANGED, "released": "可以完成本节点。"}[state]
        expect(card.get_by_role("status")).to_have_text(text)
        expect(card.get_by_text("以下是第 2 轮的意见")).to_be_visible()
        box = items_box(card)
        expect(group_row(box, "过程流程图（PFD-A100.pdf）")).to_be_visible()
        expect(box.get_by_role("gridcell", name="2-1", exact=True)).to_be_hidden()
        group_row(box, "过程流程图（PFD-A100.pdf）").click()
        expect(box.get_by_role("gridcell", name="2-1", exact=True)).to_be_visible()
        # The required documents go with an action only.
        expect(card.get_by_text("应交 18 类文件", exact=False)).to_have_count(1 if state == "changed" else 0)
        case.checked()
    finally:
        page.close()


def test_a_conclusion_set_by_a_person_without_items_draws_no_table(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        case.summary["round"] = completed_round(supplier_items=0)
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text("结论为不符合，原因见评论和「PPAP 审核意见」，改好后更新「PPAP 资料」，再提交预审。")
        expect(card.get_by_role("button", name="重新提交预审")).to_be_visible()
        expect(card.get_by_role("group")).to_have_count(0)
        assert case.count("GET", ITEM + "/items") == 0
        case.checked()
    finally:
        page.close()


def test_a_round_written_before_its_items_were_kept_points_to_the_record(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        case.summary["items_round"] = None
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text(NOT_MET)
        expect(card.get_by_text("这一轮的条目见「PPAP 审核意见」。")).to_be_visible()
        expect(card.get_by_role("group")).to_have_count(0)
        assert case.count("GET", ITEM + "/items") == 0
        case.checked()
    finally:
        page.close()


def test_items_are_read_once_per_round_not_on_polls_or_returns(browser, dist):
    page = host_page(browser, 1280)
    try:
        page.clock.install()
        case = Host(page, dist)
        case.summary["submission"] = submission("q-3", "waiting")
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text(WAITING)
        expect(card.get_by_text("以下是第 2 轮的意见")).to_be_visible()
        page.clock.run_for(5000)
        eventually(page, lambda: case.count("GET", ITEM + "/summary") == 2)
        page.clock.run_for(6000)
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.clock.run_for(1000)
        eventually(page, lambda: case.count("GET", ITEM + "/summary") >= 3)
        assert case.count("GET", ITEM + "/items") == 1
        # The next round is written: its items are read once.
        case.items = items_of("round-3", 3)
        case.summary.update(submission=submission("q-3", "accepted"), round=completed_round(id="round-3", number=3), items_round="round-3")
        page.clock.run_for(5000)
        expect(items_box(card, 3)).to_be_visible()
        expect(card.get_by_role("status")).to_have_text("第 3 轮需修改 3 处，改好后更新「PPAP 资料」，再提交预审。")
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
        expect(card.get_by_text("条目暂时读不到，全文见详情页「PPAP 审核意见」。")).to_be_visible()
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
        expect(card.get_by_text("条目暂时读不到", exact=False)).to_have_count(0)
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
        # A summary read again on return does not bring the items back to be refused once more.
        page.clock.run_for(6000)
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.clock.run_for(1000)
        eventually(page, lambda: case.count("GET", ITEM + "/summary") >= 2)
        page.clock.run_for(1000)
        expect(page.get_by_role("alert")).to_have_text("你的账号不能访问这个工作项，请联系空间管理员。")
        assert case.count("GET", ITEM + "/items") == 1
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("width", [900, 390])
def test_the_required_line_without_missing_documents_cut_to_one_line(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        case.items["groups"] = [group for group in case.items["groups"] if group["kind"] != "missing"]
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text(NOT_MET)
        # The cut line is measured from its text: nothing else, such as a stray "false", gets in.
        required = card.locator(".semi-typography-paragraph").filter(has_text="应交 18 类文件")
        expect(required).to_have_text(re.compile(r"^应交 18 类文件：零件提交保证书、.*展开$"))
        expect(required).not_to_contain_text("材料质保书")
        required.get_by_role("button", name="展开").click()
        expect(required).to_contain_text("、顾客特殊要求、材料质保书")
        expect(required).not_to_contain_text("false")
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("state", ["node_done", "changed"])
def test_the_phone_page_shows_items_of_an_earlier_moment_closed_as_the_web_table_does(browser, dist, state):
    page = host_page(browser, 390)
    try:
        case = Host(page, dist)
        if state == "node_done":
            case.summary.update(node={"id": "node_supply", "state": "done"}, field_conclusion="符合", field_conclusion_color="green-1")
        else:
            case.summary["materials"] = {"count": 4, "changed": True}
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text({"node_done": "本节点已完成。", "changed": CHANGED}[state])
        expect(card.get_by_text("以下是第 2 轮的意见")).to_be_visible()
        # A small round too: the titles show, the items open from them.
        box = items_box(card)
        expect(box).to_contain_text("过程流程图（PFD-A100.pdf）· 1 处")
        expect(box.get_by_text("2-1）第 1 页：", exact=True)).to_be_hidden()
        box.get_by_text("过程流程图（PFD-A100.pdf）", exact=True).click()
        expect(box.get_by_text("2-1）第 1 页：", exact=True)).to_be_visible()
        # With an action the page says what to hand in, as the web control does.
        expect(card.get_by_text("应交 18 类文件", exact=False)).to_have_count(1 if state == "changed" else 0)
        case.fits()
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
        expect(card.locator(".ppap-items")).to_be_visible()
        expect(card.locator(".ppap-full")).to_have_count(0)
        case.checked()
    finally:
        page.close()


def test_the_phone_page_keeps_its_margins_when_it_cannot_read_the_work_item(browser, dist):
    page = host_page(browser, 390)
    try:
        case = Host(page, dist)
        case.handlers.append(lambda method, path, body: (500, {"error": "unavailable"}) if path == ITEM + "/summary" else None)
        case.open()
        card = control(page)
        alert = card.get_by_role("alert")
        expect(alert).to_be_visible()
        retry = card.get_by_role("button", name="重试")
        # The sentence and the action share the page's left edge, the action as wide as the page's other actions.
        assert alert.bounding_box()["x"] == retry.bounding_box()["x"] >= 16
        assert abs(retry.bounding_box()["width"] - (390 - 32)) <= 1
        case.fits()
        case.checked()
    finally:
        page.close()


def test_the_phone_page_lists_the_items_by_file_and_submits_at_the_bottom(browser, dist):
    page = host_page(browser, 390)
    try:
        case = Host(page, dist)
        # A place can list hundreds of cells.
        many = "、".join(f"工作表「控制计划」C{row}" for row in range(12, 40))
        case.items["groups"][1]["rows"][0]["location"] = many
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text(NOT_MET)
        # With an action the page says what to hand in, on one line that opens, as the web control does.
        required = card.locator(".semi-typography-paragraph").filter(has_text="应交 18 类文件")
        expect(required).not_to_contain_text("材料质保书")
        required.get_by_role("button", name="展开").click()
        # The phone has no table: the missing documents are the last group.
        expect(required).to_contain_text("应交 18 类文件：零件提交保证书、")
        expect(required).to_contain_text("、顾客特殊要求、材料质保书。审核发现还缺的文件列在最后「缺少的文件」")
        box = items_box(card)
        expect(box).to_contain_text("过程流程图（PFD-A100.pdf）· 1 处")
        expect(box).to_contain_text("2-1）第 1 页：未见异常处理的工序、标注或书面说明")
        expect(box).to_contain_text("需要：有异常处理的工序或标注。")
        expect(box).to_contain_text("另见 2-2（控制计划）")
        expect(box).to_contain_text("缺少的文件 · 1 份")
        expect(box).to_contain_text("2-3）材料质保书：本次没有提交")
        expect(box).not_to_contain_text("2-3）：")
        # A place listing many cells opens in place, as in the web table.
        long = box.locator(".ppap-item").filter(has_text="2-2）")
        expect(long).not_to_contain_text("C39")
        # A cut place still ends with its colon, so the problem below does not read as more of the place.
        expect(long.locator(".semi-typography-paragraph").first).to_have_text(re.compile(r"：\s*展开$"))
        long.get_by_role("button", name="展开").first.click()
        expect(long).to_contain_text(many)
        # The action stays at the bottom of the screen however long the list, and ends the page below the last item.
        button = card.get_by_role("button", name="重新提交预审")
        last = box.get_by_text("2-3）材料质保书", exact=False)
        page.evaluate("window.scrollTo(0, 0)")
        place = button.bounding_box()
        assert place["y"] + place["height"] <= 720 and place["y"] < last.bounding_box()["y"]
        page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
        assert button.bounding_box()["y"] > last.bounding_box()["y"]
        button.click()
        expect(card.get_by_role("status")).to_have_text(WAITING)
        assert len(case.posts) == 1 and case.posts[0]["node_id"] == "node_supply"
        assert case.count("GET", ITEM + "/items") == 1
        case.fits()
        case.checked()
    finally:
        page.close()


# --- The approval plan ---------------------------------------------------------------------------------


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
        assert case.calls == [("POST", "/integrations/meego/session"), ("GET", PLAN)]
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
        first = waiting.locator("tbody tr").first
        for words in ("支架总成 PPAP", "供应商张三", "2026-12-09 00:30", "2 份 · 1,000 点"):
            expect(first).to_contain_text(words)
        expect(first).not_to_contain_text("次提交")
        expect(page.locator("body")).not_to_contain_text("不符合")
        waiting.get_by_text("支架总成 PPAP").click()
        assert page.evaluate("window.lastDetail") == {"spaceId": "space", "workObjectId": "story", "workItemId": 17}

        own = page.get_by_role("region", name="本空间批准")
        expect(own).to_contain_text("批准后，本空间的提交直接开始审核，每份文件扣 500 点。剩余 97,500 点。")
        expect(page.get_by_role("button", name="批准本空间")).to_have_class(re.compile(r"semi-button-primary"))
        cap = own.get_by_role("spinbutton", name="上限（点）")
        expect(cap).to_have_value("50,000")
        cap.fill("30000")
        own.get_by_role("button", name="批准本空间").click()
        eventually(page, lambda: plan.sent == [{"scope": "space", "max_points": 30000}])
        assert case.confirms() == [
            {"title": "批准本空间", "content": "上限 30,000 点（约 60 份文件）。批准后供应商的提交直接开始审核，每份文件扣 500 点。", "confirmText": "批准", "cancelText": "取消", "showCancel": True}
        ]
        eventually(page, lambda: case.toasts() == [("success", "已批准，2 条提交开始审核")])
        expect(waiting).to_have_count(0)
        expect(page.get_by_role("region", name="没写进工作项的结果")).to_have_count(0)
        expect(own).to_contain_text("已用 2,000 / 30,000 点")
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
        assert case.confirms()[-1]["content"] == "改为不设上限？已用的 2,000 点照算。"
        eventually(page, lambda: case.toasts()[-1:] == [("success", "已修改上限")])
        expect(own).to_contain_text("已用 2,000 点 · 不设上限")
        expect(own.get_by_role("spinbutton")).to_have_count(0)

        own.get_by_role("button", name="撤回").click()
        eventually(page, lambda: case.count("DELETE", PLAN + "/approval-1") == 1)
        assert case.confirms()[-1]["content"] == "撤回本空间的批准？已开始的审核不受影响，之后的提交要重新批准。"
        eventually(page, lambda: case.toasts()[-1:] == [("success", "已撤回")])
        expect(own.get_by_role("button", name="批准本空间")).to_be_visible()
        # Nothing to reload by hand: the page reads again when the admin comes back to it.
        expect(page.get_by_role("button", name="刷新")).to_have_count(0)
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
        case.handlers.append(plan)
        case.open("page")
        waiting = page.get_by_role("region", name="等待批准")
        # On a narrow page the table scrolls sideways, but the action column stays pinned in view.
        expect(waiting.get_by_role("button", name="只批准这一次").first).to_be_visible()
        box = waiting.get_by_role("button", name="只批准这一次").first.bounding_box()
        assert box and box["x"] >= 0 and box["x"] + box["width"] <= 375
        # Cancelled in the host's confirmation: nothing is sent.
        page.evaluate("window.confirmAnswer = false")
        waiting.get_by_role("button", name="只批准这一次").first.click()
        eventually(page, lambda: len(case.confirms()) == 1)
        assert case.confirms()[0]["content"] == "「支架总成 PPAP」这次提交 2 份文件，扣 1,000 点。"
        assert case.confirms()[0]["confirmText"] == "批准并扣 1,000 点"
        page.wait_for_timeout(100)
        assert plan.sent == []
        page.evaluate("window.confirmAnswer = true")
        waiting.get_by_role("button", name="只批准这一次").first.click()
        eventually(page, lambda: plan.sent == [{"scope": "submission", "target": "submission-17", "max_points": None}])
        eventually(page, lambda: case.toasts() == [("success", "已批准，1 条提交开始审核")])
        expect(waiting.locator("tbody tr")).to_have_count(1)

        # The receipt of the next approval is lost: the plan is read again, the approval is not sent twice.
        plan.lose_next = True
        waiting.get_by_role("button", name="批准这个工作项").click()
        eventually(page, lambda: len(plan.sent) == 2)
        assert case.confirms()[-1]["content"] == "「壳体 PPAP」这次提交 2 份文件，现在扣 1,000 点；之后的提交都直接审核，上限 50,000 点，可在下方修改。"
        assert case.confirms()[-1]["confirmText"] == "批准并扣 1,000 点"
        assert plan.sent[-1] == {"scope": "work_item", "target": "space/story/18", "max_points": 50000}
        expect(page.locator(".semi-banner-warning")).to_contain_text("不确定是否已批准，已重新读取，请核对。")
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
        cells = waiting.locator("tbody tr").first.locator("td")
        expect(cells).to_have_count(4)
        expect(cells.nth(1)).to_have_text("供应商张三2026-12-09 00:30")
        files = cells.nth(2)
        expect(files).to_have_text("14 份 · 70,000 点")
        right = files.bounding_box()["x"] + files.bounding_box()["width"]
        text = files.locator("span").bounding_box()
        assert text["x"] + text["width"] <= right
        for name in ("只批准这一次", "批准这个工作项"):
            button = waiting.get_by_role("button", name=name).bounding_box()
            assert button["x"] >= right and button["x"] + button["width"] <= width
        assert waiting.locator(".semi-table-body").evaluate("body => body.scrollWidth <= body.clientWidth")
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
        expect(waiting.locator("tbody tr")).to_have_count(1)
        expect(waiting).to_contain_text("端盖 PPAP")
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
        assert case.confirms()[-1]["content"] == "上限改为 3,000 点？已用的 2,000 点照算。"
        eventually(page, lambda: case.toasts() == [("warning", "已修改上限，1 条提交开始审核，1 条仍在等待")])
        expect(own).to_contain_text("已用 3,000 / 3,000 点")
        assert [a["id"] for a in plan.plan["approvals"]] == ["approval-0"]
        expect(page.get_by_role("region", name="等待批准").locator("tbody tr")).to_have_count(1)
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
        rows = page.get_by_role("region", name="等待批准").locator("tbody tr")
        expect(rows.nth(0).get_by_role("button", name="只批准这一次")).to_be_visible()
        expect(rows.nth(1)).to_contain_text("即将开始审核")
        expect(rows.nth(1).get_by_role("button")).to_have_count(0)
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
        rows = unwritten.locator("tbody tr")
        expect(rows).to_have_count(2)
        expect(rows.nth(0)).to_contain_text("支架总成 PPAP")
        expect(rows.nth(0)).to_contain_text("第 2 轮")
        expect(rows.nth(0).locator(".semi-tag-orange-light")).to_have_text("等待写入")
        expect(rows.nth(0)).to_contain_text("批准人和其他空间管理员都不能编辑「PPAP 审核结论」")
        expect(rows.nth(1)).to_contain_text("第 1 轮")
        expect(rows.nth(1).locator(".semi-tag-red-light")).to_have_text("没写进去")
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
        expect(page.get_by_role("region", name="等待批准").locator("tbody tr")).to_have_count(1)
        page.clock.run_for(60000)
        assert case.count("GET", PLAN) == 2
        case.checked()
    finally:
        page.close()


# --- The configuration page ----------------------------------------------------------------------------

FIELDS = [
    {"key": "ppap_files", "name": "PPAP 资料", "state": "ready", "detail": "已核实飞书中的字段定义。"},
    {"key": "ppap_conclusion", "name": "PPAP 审核结论", "state": "options_missing", "detail": "缺少选项「人工放行」。"},
    {"key": "ppap_opinion", "name": "PPAP 审核意见", "state": "missing", "detail": "还没有此字段。"},
    {"key": "ppap_checks", "name": "PPAP 核对项", "state": "missing", "detail": "还没有此字段。"},
]
CUSTOMERS = [
    {"key": "uaes", "name": "联合汽车电子", "types": [{"code": "T01", "name": "零件提交保证书"}, {"code": "T04", "name": "控制计划"}, {"code": "T05", "name": "过程流程图"}]},
    {"key": "nio", "name": "蔚来", "types": [{"code": "N01", "name": "零件提交保证书"}]},
]
MANUAL = (
    "在供应商交资料的节点表单里，依次放「PPAP 资料」字段和「PPAP 预审」控件。不放「PPAP 审核意见」和「PPAP 审核结论」。",
    "给这个节点加一个到达事件，把「PPAP 资料」的编辑权限放开给供应商角色和空间管理员。",
    "给这个节点设完成条件，只加一条：「PPAP 审核结论」同时选中 符合、待审核、人工放行 三项（几条条件要同时成立，拆成三条就永远完成不了）。",
    "失败提示写：「PPAP 审核结论」为符合、待审核或人工放行时才能完成。请在「PPAP 预审」里提交预审，按列出的各项改好后再提交。",
    "「PPAP 审核结论」只给 SQE 和空间管理员编辑，供应商只读。",
    "节点表单依次放「PPAP 审核结论」「PPAP 核对项」「PPAP 资料」。",
    "「节点流转 → 节点必填字段」里选「整体完成结论」。",
    "SQE 在整体完成意见里写逐项核对结论。这是 SQE 的做法，飞书项目不强制：节点设置里的「需填写整体完成意见」拦不住不写意见就完成。",
    "加一个到达事件，把「PPAP 资料」限制为只有空间管理员能改。",
    "工作项详情的 PPAP 分组改为单栏，依次放「PPAP 审核结论」「PPAP 审核意见」，不放「PPAP 资料」。",
)


class Configuration:
    """The configuration endpoint: each request carries its own auth code; apply supplements, settings are saved per type."""

    def __init__(self, types, *, lose_apply=False, fields=None):
        self.types, self.lose_apply = types, lose_apply
        self.requests, self.fields, self.settings = [], copy.deepcopy(fields or FIELDS), {}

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
            # 2026-12-10 00:00 in Beijing.
            self.settings[chosen] = body["settings"] | {"updated_by": "空间管理员王五", "updated_at": "2026-12-09T16:00:00Z"}
        reply = {
            "space": {"name": "质量空间"},
            "work_item_types": self.types,
            "work_item_type_key": chosen,
            "configured_types": list(self.settings),
            "fields": self.fields if chosen else [],
            "customers": CUSTOMERS,
            "settings": self.settings.get(chosen) if chosen else None,
        }
        return 200, reply


def item(page, title):
    return page.locator(".semi-list-item").filter(has=page.get_by_text(title, exact=True))


def choose(page, combobox, option):
    page.get_by_role("combobox", name=combobox).click()
    page.get_by_role("option", name=option).click()


@pytest.mark.parametrize("lose_apply", [False, True])
def test_configuration_supplements_fields_and_saves_the_customer_and_required_files(browser, dist, lose_apply):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        endpoint = Configuration([{"key": "parts", "name": "零件送审"}, {"key": "story", "name": "需求"}], lose_apply=lose_apply)
        case.handlers.append(endpoint)
        case.open("configuration")
        expect(page.get_by_role("heading", name="PPAP 预审设置")).to_be_visible()
        # Nothing set up yet: the first type is shown, never an empty choice.
        expect(page.get_by_role("combobox", name="工作项类型")).to_contain_text("零件送审")
        assert [r.get("work_item_type_key") for r in endpoint.requests] == [None, "parts"]

        fields = item(page, "字段")
        expect(fields.locator(".semi-tag")).to_have_text("待处理")
        expect(fields).to_contain_text("缺少「PPAP 审核意见」「PPAP 核对项」。")
        expect(fields).to_contain_text("「PPAP 审核结论」缺少选项「人工放行」。")
        expect(page.locator("body")).not_to_contain_text("意见表")
        expect(page.locator("body")).not_to_contain_text("轮次")
        fields.get_by_role("button", name="补齐字段").click()
        if lose_apply:
            expect(page.get_by_text("不确定字段是否已补齐，已重新读取，请核对。")).to_be_visible()
        expect(fields).to_contain_text("「PPAP 资料」「PPAP 审核结论」「PPAP 审核意见」「PPAP 核对项」已就绪。")
        expect(fields.locator(".semi-tag")).to_have_text("已完成")
        expect(page.get_by_role("button", name="补齐字段")).to_have_count(0)
        assert [bool(r.get("apply")) for r in endpoint.requests] == [False, False, True] + ([False] if lose_apply else [])
        assert case.toasts() == ([] if lose_apply else [("success", "字段已补齐")])
        if lose_apply:
            # Coming back to the page reads again; the note asking to check stays until the next write.
            page.wait_for_timeout(5100)
            page.evaluate("window.dispatchEvent(new Event('focus'))")
            eventually(page, lambda: len(endpoint.requests) == 5)
            expect(page.get_by_text("不确定字段是否已补齐，已重新读取，请核对。")).to_be_visible()

        rules = item(page, "规则与应交文件")
        expect(rules).to_contain_text("选客户和供应商要交的文件。")
        rules.get_by_role("button", name="设置").click()
        expect(rules.get_by_role("button", name="保存")).to_be_disabled()
        choose(page, "客户", "联合汽车电子")
        # Every type of the customer's list is expected until the admin narrows it down.
        for name in ("零件提交保证书", "控制计划", "过程流程图"):
            expect(rules.get_by_role("checkbox", name=name)).to_be_checked()
        rules.get_by_text("过程流程图", exact=True).click()
        expect(rules.get_by_role("checkbox", name="过程流程图")).not_to_be_checked()
        expect(rules).to_contain_text("全选（2 / 3）")
        rules.get_by_role("button", name="保存").click()
        eventually(page, lambda: case.toasts()[-1:] == [("success", "已保存")])
        expect(rules).to_contain_text("联合汽车电子 · 应交 2 类文件")
        expect(rules.get_by_role("button", name="修改")).to_be_visible()
        expect(rules.get_by_role("checkbox")).to_have_count(0)
        assert endpoint.requests[-1]["settings"] == {"customer": "uaes", "required_types": ["T01", "T04"]}
        assert endpoint.requests[-1]["work_item_type_key"] == "parts"
        expect(page.get_by_text("不确定字段是否已补齐", exact=False)).to_have_count(0)

        codes = [r["code"] for r in endpoint.requests]
        assert len(set(codes)) == len(codes), "every request carries a fresh auth code"
        assert all(r["project_key"] == "space" and r["plugin_id"] == "MII_DEMO" for r in endpoint.requests)
        assert not case.sessions
        case.fits()
        case.checked()
    finally:
        page.close()


def test_configuration_opens_the_type_already_set_up_and_lists_what_is_left_to_do_in_feishu(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        ready = [field | {"state": "ready"} for field in FIELDS]
        endpoint = Configuration([{"key": "parts", "name": "零件送审"}, {"key": "story", "name": "需求"}], fields=ready)
        endpoint.settings["story"] = {"customer": "nio", "required_types": ["N01"], "updated_by": "空间管理员王五", "updated_at": "2026-12-09T10:00:00Z"}
        case.handlers.append(endpoint)
        case.open("configuration")
        expect(page.get_by_role("combobox", name="工作项类型")).to_contain_text("需求")
        assert [r.get("work_item_type_key") for r in endpoint.requests] == [None, "story"]
        rules = item(page, "规则与应交文件")
        expect(rules).to_contain_text("蔚来 · 应交 1 类文件")
        expect(rules.locator(".semi-tag")).to_have_text("已完成")
        expect(item(page, "字段").locator(".semi-tag")).to_have_text("已完成")
        expect(page.get_by_role("button", name="补齐字段")).to_have_count(0)
        for text in MANUAL:
            expect(page.locator(".semi-list")).to_contain_text(text)
        expect(page.locator(".semi-tag").filter(has_text="需手动")).to_have_count(5)
        expect(page.locator(".semi-list")).not_to_contain_text("意见表")
        # The saved choice fills the form; cancelling leaves it as it was.
        rules.get_by_role("button", name="修改").click()
        expect(rules.get_by_role("checkbox", name="零件提交保证书")).to_be_checked()
        rules.get_by_role("button", name="取消").click()
        expect(rules.get_by_role("checkbox")).to_have_count(0)
        expect(page.get_by_role("button", name="重新检查")).to_have_count(0)
        assert not any(r.get("apply") or "settings" in r for r in endpoint.requests)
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
