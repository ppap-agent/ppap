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
  const watch = async (options, callback) => { window.watchers.push({ keys: options.watchKeys.map(k => k.key), callback }); return () => {}; };
  const toast = kind => async text => { window.toasts.push([kind, typeof text === 'string' ? text : text.content]); return 'toast'; };
  window.JSSDK = {
    utils: { getAuthCode: async () => ({ code: 'code-' + (++window.codes) }) },
    control: { getContext: async () => window.hostContext, onWorkItemFormValueChanged: watch },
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
    return {"id": "round-2", "number": 2, "state": "completed", "outcome": None, "supplier_items": 3, "finished_at": "2026-12-09T08:00:00Z", "settled": True} | extra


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
        }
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

    def open(self, entry="control"):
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

WORKING = "正在审核 3 份文件，结果会写进「PPAP 审核意见」。"
WAITING = "已提交，等待空间管理员批准后开始审核。"
CHANGED = "资料改过，重新提交预审后才能完成本节点。"


def control(page):
    return page.get_by_role("region", name="PPAP 预审")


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
        expect(card.get_by_role("status")).to_have_text("需修改 3 处，见「PPAP 审核意见」，改好替换文件后重新提交。")
        expect(card.get_by_role("button")).to_have_count(1)
        expect(card.get_by_role("button", name="重新提交预审")).to_be_enabled()
        assert case.sessions == [{"code": "code-1", "plugin_id": "MII_DEMO"}]
        assert case.calls == [("POST", "/integrations/meego/session"), ("GET", ITEM + "/summary")]
        assert case.queries[-1] == ("GET", ITEM + "/summary", "node_id=node_supply")
        # Nothing leads away to PPAP's own pages.
        expect(page.locator("a")).to_have_count(0)
        assert card.bounding_box()["height"] <= (100 if width < 400 else 40)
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
        expect(card.get_by_role("button")).to_have_count(0)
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
        expect(card.get_by_role("button")).to_have_count(0)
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
            expect(card.get_by_role("button")).to_have_count(0)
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
        expect(card.get_by_role("status")).to_have_text("上一轮没有审完，请重新提交预审。")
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
        expect(card.get_by_role("button")).to_have_count(0)
        expect(card.locator(".semi-tag")).to_have_count(0)
        assert not any(path.startswith(ITEM + "/submissions/") for _method, path in case.calls)
        case.checked()
    finally:
        page.close()


def test_submitting_again_with_a_file_the_last_round_raised_unchanged_asks_first(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        case.summary.update(materials={"count": 4, "changed": True, "unfixed": {"names": ["控制计划_v2.xlsx"], "missing": 0}})
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text("上一轮要改的 1 份文件还没替换，见「PPAP 审核意见」。")
        page.evaluate("window.confirmAnswer = false")
        card.get_by_role("button", name="重新提交预审").click()
        eventually(page, lambda: len(case.confirms()) == 1)
        assert case.confirms()[0]["content"] == "《控制计划_v2.xlsx》还是上一轮的文件。重新提交会审核全部 4 份文件并扣点。"
        assert case.confirms()[0]["confirmText"] == "仍然提交"
        expect(card.get_by_role("button", name="重新提交预审")).to_be_enabled()
        assert not case.posts
        page.evaluate("window.confirmAnswer = true")
        card.get_by_role("button", name="重新提交预审").click()
        expect(card.get_by_role("status")).to_have_text(WAITING)
        assert len(case.posts) == 1 and len(case.confirms()) == 2
        case.fits()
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
        expect(status).to_have_text("正在审核 3 份文件，约 5 分钟，结果会写进「PPAP 审核意见」。")
        expect(card.locator(".semi-spin")).to_have_count(1)
        expect(card.get_by_role("button")).to_have_count(0)
        case.summary.update(submission=submission("q-1", "accepted"), round=running_round(1))
        page.clock.run_for(5000)
        eventually(page, lambda: case.count("GET", ITEM + "/summary") == 2)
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
            expect(card.get_by_role("button")).to_have_count(0)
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
]
CUSTOMERS = [
    {"key": "uaes", "name": "联合汽车电子", "types": [{"code": "T01", "name": "零件提交保证书"}, {"code": "T04", "name": "控制计划"}, {"code": "T05", "name": "过程流程图"}]},
    {"key": "nio", "name": "蔚来", "types": [{"code": "N01", "name": "零件提交保证书"}]},
]
MANUAL = (
    "在供应商交资料的节点表单里，依次放「PPAP 资料」字段、「PPAP 预审」控件和「PPAP 审核意见」字段。",
    "给这个节点设完成条件：「PPAP 审核结论」为 符合、待审核 或 人工放行。",
    "「PPAP 审核结论」只给 SQE 和空间管理员编辑，供应商只读。",
    "在 SQE 审批节点的「节点流转 → 节点必填字段」里选「整体完成结论」。",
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
        expect(fields).to_contain_text("缺少「PPAP 审核意见」。")
        expect(fields).to_contain_text("「PPAP 审核结论」缺少选项「人工放行」。")
        expect(page.locator("body")).not_to_contain_text("意见表")
        expect(page.locator("body")).not_to_contain_text("轮次")
        fields.get_by_role("button", name="补齐字段").click()
        if lose_apply:
            expect(page.get_by_text("不确定字段是否已补齐，已重新读取，请核对。")).to_be_visible()
        expect(fields).to_contain_text("「PPAP 资料」「PPAP 审核结论」「PPAP 审核意见」已就绪。")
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
        expect(page.locator(".semi-tag").filter(has_text="需手动")).to_have_count(4)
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
