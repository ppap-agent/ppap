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
  window.codes = 0; window.watchers = []; window.toasts = []; window.modalClosed = 0;
  window.hostContext = window.hostContext || { spaceId: 'space', workObjectId: 'story', workItemId: 17 };
  const watch = async (options, callback) => { window.watchers.push({ keys: options.watchKeys.map(k => k.key), callback }); return () => {}; };
  window.JSSDK = {
    utils: { getAuthCode: async () => ({ code: 'code-' + (++window.codes) }) },
    control: { getContext: async () => window.hostContext, onWorkItemFormValueChanged: watch },
    button: { getContext: async () => window.hostContext, onWorkItemFormValueChanged: watch },
    containerModal: { close: async () => { window.modalClosed += 1; } },
    toast: { success: async text => { window.toasts.push(text); return 'toast'; } },
    configuration: { getContext: async () => ({ spaceId: 'space' }) },
    page: { getContext: async () => ({ spaceId: 'space' }) },
    WorkObject: { load: async () => ({ fieldList: [
      { id: 'field_material', name: 'PPAP 资料', type: 'multi_file' },
      { id: 'field_conclusion', name: 'PPAP 审核结论', type: 'select' },
      { id: 'field_note', name: '说明', type: 'text' },
    ] }) },
    Context: { load: async () => ({ colorScheme: 'light', watch: () => () => {} }) },
    navigation: { open: async url => { window.lastNavigation = url; } },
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
    return {"id": "round-2", "number": 2, "state": "completed", "conclusion": "不符合", "supplier_items": 3, "customer_items": 1, "finished_at": "2026-12-09T08:00:00Z"} | extra


def running_round(number):
    return completed_round(id=f"round-{number}", number=number, state="running", conclusion=None, supplier_items=None, customer_items=None)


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
        self.calls, self.sessions, self.posts, self.unexpected, self.errors = [], [], [], [], []
        self.summary = {
            "configured": True,
            "materials": {"count": 3},
            "submission": None,
            "round": completed_round(),
            "field_conclusion": "不符合",
            "can_submit": True,
            "block": None,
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

    def fits(self):
        assert self.page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    def checked(self):
        assert not self.unexpected, self.unexpected
        assert not self.errors, self.errors


# --- The submit control ---------------------------------------------------------------------------------


@pytest.mark.parametrize(("entry", "width"), [("control", 320), ("control", 1280), ("button", 375)])
def test_first_paint_reads_only_the_session_and_the_summary(browser, dist, entry, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        case.open(entry)
        card = page.get_by_role("region", name="PPAP 预审")
        expect(card).to_contain_text("不符合")
        expect(card).to_contain_text("资料 3 份 · 第 2 轮")
        expect(card).to_contain_text("需修改 3 处 · 需客户判断 1 处")
        expect(card.get_by_role("status")).to_have_text("已完成")
        expect(card.get_by_role("button", name="提交预审")).to_be_enabled()
        assert case.sessions == [{"code": "code-1", "plugin_id": "MII_DEMO"}]
        assert case.calls == [("POST", "/integrations/meego/session"), ("GET", ITEM + "/summary")]
        # Nothing leads away to PPAP's own pages.
        expect(page.locator("a")).to_have_count(0)
        case.fits()
        case.checked()
    finally:
        page.close()


def test_a_release_in_the_field_is_the_latest_conclusion_and_focus_rereads_it(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        case.open()
        card = page.get_by_role("region", name="PPAP 预审")
        expect(card).to_contain_text("不符合")
        case.summary["field_conclusion"] = "人工放行"
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(card).to_contain_text("人工放行")
        expect(card).not_to_contain_text("不符合")
        assert case.count("GET", ITEM + "/summary") == 2
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("in_flight", [False, True])
def test_files_changed_after_the_round_ask_for_a_new_submission(browser, dist, in_flight):
    page = host_page(browser, 320)
    try:
        case = Host(page, dist)
        case.summary.update(materials={"count": 4, "changed": True}, round=completed_round(conclusion="符合", supplier_items=0, customer_items=0), field_conclusion="符合", field_stale=False)
        if in_flight:
            # A submission made since carries the files as they are now.
            case.summary["submission"] = submission("q-2", "waiting")
        case.open()
        card = page.get_by_role("region", name="PPAP 预审")
        tag = card.locator(".semi-tag")
        expect(tag).to_have_text("符合")
        if in_flight:
            expect(card.get_by_role("status")).to_have_text("等待空间管理员批准")
            expect(card).not_to_contain_text("资料在上次预审后有改动")
            expect(card).to_contain_text("显示的是资料改动前那一轮的结论。")
        else:
            expect(card).to_contain_text("资料在上次预审后有改动，请重新提交预审。")
            expect(card).not_to_contain_text("显示的是资料改动前那一轮的结论。")
        # The last round's conclusion stays readable but does not look like the current files' result, also while
        # a newer submission waits.
        expect(tag).to_have_class(re.compile(r"semi-tag-grey"))
        expect(card).not_to_contain_text("「PPAP 审核结论」里还是上一版资料的结果。")
        case.fits()
        case.checked()
    finally:
        page.close()


def test_a_conclusion_field_left_from_earlier_files_is_not_this_rounds_conclusion(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        case.summary.update(materials={"count": 3, "changed": False}, field_conclusion="人工放行", field_stale=True)
        case.open()
        card = page.get_by_role("region", name="PPAP 预审")
        expect(card.locator(".semi-tag")).to_have_text("不符合")
        expect(card).not_to_contain_text("人工放行")
        expect(card).to_contain_text("「PPAP 审核结论」里还是上一版资料的结果。")
        expect(card).not_to_contain_text("资料在上次预审后有改动")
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


def test_submitting_sends_one_request_id_and_shows_the_wait_for_approval(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        case.open()
        card = page.get_by_role("region", name="PPAP 预审")
        card.get_by_role("button", name="提交预审").click()
        expect(card.get_by_role("status")).to_have_text("等待空间管理员批准")
        assert len(case.posts) == 1 and set(case.posts[0]) == {"request_id"} and UUID.match(case.posts[0]["request_id"])
        # The card reads the work item again after the command; the last round's conclusion still shows.
        eventually(page, lambda: case.count("GET", ITEM + "/summary") == 2)
        expect(card).to_contain_text("不符合")
        # Waiting may be replaced by a new submission: the action stays available.
        expect(card.get_by_role("button", name="提交预审")).to_be_enabled()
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
                case.summary.update(submission=case.submissions[request_id], round=running_round(3), field_conclusion=None)
                return (202, {"submission": case.submissions[request_id]}) if len(case.posts) > 1 else (0, "abort")
            return 0, "abort"
        return None

    try:
        case = Host(page, dist)
        case.handlers.append(lose)
        case.open()
        card = page.get_by_role("region", name="PPAP 预审")
        card.get_by_role("button", name="提交预审").click()
        request_id = None
        if received:
            expect(card.get_by_role("status")).to_have_text("审核中")
            request_id = case.posts[0]["request_id"]
            assert len(case.posts) == 1
            assert case.count("GET", f"{ITEM}/submissions/{request_id}") == 1
            expect(card).to_contain_text("资料 3 份 · 第 3 轮")
        else:
            expect(card.get_by_role("alert")).to_have_text("没有确认 PPAP 收到这次提交，请再点一次「提交预审」。")
            request_id = case.posts[0]["request_id"]
            # The next click checks that same request first, then sends it under the same id.
            card.get_by_role("button", name="提交预审").click()
            expect(card.get_by_role("status")).to_have_text("审核中")
            assert [post["request_id"] for post in case.posts] == [request_id, request_id]
            assert case.count("GET", f"{ITEM}/submissions/{request_id}") == 2
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("entry", ["control", "button"])
def test_a_lost_receipt_is_settled_once_the_card_shows_the_submission(browser, dist, entry):
    """PPAP took the submission but its receipt and the read-back were lost. Once the card shows it, a later click
    submits the files as they are then; it does not read the old submission back. A modal closes as for a receipt."""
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
        case.open(entry)
        card = page.get_by_role("region", name="PPAP 预审")
        card.get_by_role("button", name="提交预审").click()
        expect(card.get_by_role("status")).to_have_text("等待空间管理员批准")
        first = case.posts[0]["request_id"]
        assert lost == [f"{ITEM}/submissions/{first}"]
        expect(card.get_by_role("alert")).to_have_count(0)
        if entry == "button":
            eventually(page, lambda: page.evaluate("window.modalClosed") == 1)
            assert page.evaluate("window.toasts") == ["已提交，等待空间管理员批准。"]
        else:
            # The supplier adds the missing file and submits again: a new submission, not the one that waits.
            case.summary["materials"] = {"count": 4}
            page.wait_for_function("window.watchers.length === 1")
            page.evaluate("window.watchers[0].callback({ field_material: [] })")
            expect(card).to_contain_text("资料 4 份")
            card.get_by_role("button", name="提交预审").click()
            eventually(page, lambda: len(case.posts) == 2)
            second = case.posts[1]["request_id"]
            assert second != first and UUID.match(second)
            expect(card.get_by_role("status")).to_have_text("等待空间管理员批准")
            assert case.summary["submission"]["request_id"] == second
            assert case.count("GET", f"{ITEM}/submissions/{first}") == 1
            assert not any(path == f"{ITEM}/submissions/{second}" for _method, path in case.calls)
            expect(card.get_by_role("alert")).to_have_count(0)
        case.checked()
    finally:
        page.close()


def test_polling_follows_the_submission_until_the_round_is_done(browser, dist):
    page = host_page(browser, 375)
    try:
        page.clock.install()
        case = Host(page, dist)
        case.summary.update(submission=submission("q-1", "preparing"), round=None, field_conclusion=None)
        case.open()
        card = page.get_by_role("region", name="PPAP 预审")
        status = card.get_by_role("status")
        expect(status).to_have_text("准备中：正在读取资料并核对")
        case.summary.update(submission=submission("q-1", "accepted"), round=running_round(1))
        page.clock.run_for(5000)
        expect(status).to_have_text("审核中")
        # Finished, but its result is not stored yet: the card keeps reading. PPAP already sends the machine's first
        # figures then; they may still change, so neither a conclusion nor counts are shown.
        case.summary.update(round=completed_round(id="round-1", number=1, conclusion="符合", supplier_items=0, customer_items=0, settled=False))
        page.clock.run_for(5000)
        expect(status).to_have_text("审核完成，正在整理意见表")
        expect(card.locator(".semi-tag")).to_have_count(0)
        expect(card).not_to_contain_text("需修改")
        case.summary.update(round=completed_round(id="round-1", number=1, conclusion="待审核", supplier_items=0, customer_items=2, settled=True), field_conclusion="待审核")
        page.clock.run_for(5000)
        expect(status).to_have_text("已完成")
        expect(card.locator(".semi-tag")).to_have_text("待审核")
        expect(card).to_contain_text("需修改 0 处 · 需客户判断 2 处")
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
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize(
    ("block", "text"),
    [
        ({"code": "meego_space_not_configured", "message": None}, "空间管理员还没有为这类工作项设置 PPAP 预审。"),
        ({"code": "materials_empty", "message": "「PPAP 资料」里还没有文件，请先上传后再提交。"}, "「PPAP 资料」里还没有文件，请先上传后再提交。"),
        ({"code": "material_field_missing", "message": None}, "这个工作项没有「PPAP 资料」字段，请联系空间管理员。"),
        ({"code": "work_item_audit_in_progress", "message": "本轮正在审核，结束后再提交。"}, "本轮正在审核，结束后再提交。"),
    ],
)
def test_a_block_says_why_and_nothing_is_sent(browser, dist, block, text):
    page = host_page(browser, 320)
    try:
        case = Host(page, dist)
        case.summary.update(can_submit=False, block=block, configured=block["code"] != "meego_space_not_configured")
        if block["code"] == "materials_empty":
            case.summary["materials"] = {"count": 0}
        case.open()
        card = page.get_by_role("region", name="PPAP 预审")
        expect(card.get_by_role("button", name="提交预审")).to_be_disabled()
        expect(card).to_contain_text(text)
        assert not case.posts
        case.fits()
        case.checked()
    finally:
        page.close()


def test_a_refused_submission_shows_the_reason_and_is_not_read_back(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        case.submit = lambda request_id: (409, {"code": "work_item_audit_in_progress", "message": "本轮正在审核，结束后再提交。"})
        blocked = submission("q-0", "blocked", reason_code="points_insufficient", reason="企业的 PPAP 点数不足，本次未受理，请联系空间管理员")
        case.summary["submission"] = blocked
        case.open()
        card = page.get_by_role("region", name="PPAP 预审")
        expect(card.get_by_role("status")).to_have_text("未受理：企业的 PPAP 点数不足，本次未受理，请联系空间管理员")
        card.get_by_role("button", name="提交预审").click()
        expect(card.get_by_role("alert")).to_have_text("本轮正在审核，结束后再提交。")
        assert len(case.posts) == 1
        assert not any(path.startswith(ITEM + "/submissions/") for _method, path in case.calls)
        case.checked()
    finally:
        page.close()


def test_new_attachments_refresh_the_card_where_the_host_reports_them(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        case.open()
        card = page.get_by_role("region", name="PPAP 预审")
        expect(card).to_contain_text("资料 3 份")
        page.wait_for_function("window.watchers.length === 1")
        assert page.evaluate("window.watchers[0].keys") == ["field_material", "field_conclusion"]
        case.summary["materials"] = {"count": 4}
        page.evaluate("window.watchers[0].callback({ field_material: [] })")
        expect(card).to_contain_text("资料 4 份")
        case.checked()
    finally:
        page.close()


def test_the_button_closes_its_modal_once_the_submission_is_handed_over(browser, dist):
    page = host_page(browser, 375)
    try:
        page.clock.install()
        case = Host(page, dist)

        def preparing(request_id):
            case.submissions[request_id] = submission(request_id, "preparing")
            case.summary["submission"] = case.submissions[request_id]
            return 202, {"submission": case.submissions[request_id]}

        case.submit = preparing
        case.open("button")
        card = page.get_by_role("region", name="PPAP 预审")
        card.get_by_role("button", name="提交预审").click()
        expect(card.get_by_role("status")).to_have_text("准备中：正在读取资料并核对")
        assert page.evaluate("window.modalClosed") == 0
        request_id = case.posts[0]["request_id"]
        case.summary["submission"] = submission(request_id, "waiting")
        page.clock.run_for(5000)
        eventually(page, lambda: page.evaluate("window.modalClosed") == 1)
        assert page.evaluate("window.toasts") == ["已提交，等待空间管理员批准。"]
        case.checked()
    finally:
        page.close()


# --- The approval plan ---------------------------------------------------------------------------------


def waiting_row(ident, name, attempt, previous):
    return {
        "submission_id": "submission-" + ident,
        "work_item": {"ref": "space/story/" + ident, "name": name, "url": "https://project.feishu.cn/space/story/detail/" + ident},
        "target_count": 2,
        "points": 1000,
        "submitted_by": "供应商张三",
        # 2026-12-09 00:30 in Beijing.
        "submitted_at": "2026-12-08T16:30:00Z",
        "attempt": attempt,
        "previous_conclusion": previous,
    }


def approval(ident, scope, target="", *, max_audits=20, used=0, work_item=None):
    return {
        "id": ident,
        "scope": scope,
        "target": target,
        "work_item": work_item,
        "max_audits": max_audits,
        "used": used,
        "approved_by": "空间管理员李四",
        # 2026-12-10 07:30 in Beijing.
        "approved_at": "2026-12-09T23:30:00Z",
    }


class Plan:
    """The approvals of one space as PPAP keeps them. Approving a scope that has an approval in force only changes its
    limit: the approval keeps its id and what was audited under it still counts. What the approval covers and waited is
    then taken oldest first while its limit has room; submissions in `refuse` end not taken. An approval of one
    submission is no longer listed once that submission stops waiting."""

    def __init__(self, case):
        self.case, self.sent, self.lose_next, self.refuse = case, [], False, set()
        self.plan = {
            "waiting": [waiting_row("17", "支架总成 PPAP", 2, "不符合"), waiting_row("18", "壳体 PPAP", 1, None)],
            "waiting_points": 2000,
            "approvals": [],
            "points": {"total": 100000, "used": 2500, "remaining": 97500},
            "suggested_max_audits": 20,
            "writebacks": [],
        }

    def __call__(self, method, path, body):
        if not path.startswith(PLAN):
            return None
        if method == "GET" and path == PLAN:
            return 200, self.plan
        if method == "POST" and path == PLAN:
            self.sent.append(body)
            scope, target = body["scope"], body.get("target", "")
            covered = [row for row in self.plan["waiting"] if scope == "space" or target in (row["submission_id"], row["work_item"]["ref"])]
            current = next((a for a in self.plan["approvals"] if (a["scope"], a["target"]) == (scope, target)), None)
            if current is None:
                item = None if scope == "space" else covered[0]["work_item"] if covered else None
                current = approval(f"approval-{len(self.sent)}", scope, target, work_item=item and {"name": item["name"], "url": item["url"]})
                self.plan["approvals"].append(current)
            current["max_audits"] = body["max_audits"]
            settled = {"accepted": 0, "waiting": 0, "not_accepted": 0}
            for row in covered:
                if row["submission_id"] in self.refuse:
                    settled["not_accepted"] += 1
                elif current["max_audits"] is None or current["used"] < current["max_audits"]:
                    current["used"] += 1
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
            return 201, {"approval": copy.deepcopy(current), "settled": settled, **copy.deepcopy(self.plan)}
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
        assert case.calls == [("POST", "/integrations/meego/session"), ("GET", PLAN)]
        case.checked()
    finally:
        page.close()


def test_a_space_admin_approves_the_whole_space_with_a_limit_changes_it_and_withdraws_it(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        plan = Plan(case)
        case.handlers.append(plan)
        case.open("page")
        points = page.get_by_role("region", name="PPAP 点数")
        expect(points).to_contain_text("100,000")
        expect(points).to_contain_text("2,500")
        expect(points).to_contain_text("97,500")
        waiting = page.get_by_role("region", name="等待批准")
        expect(waiting.get_by_role("heading")).to_have_text("等待批准（2 条，共 2,000 点）")
        expect(waiting).to_contain_text("第 2 轮 · 上一轮不符合")
        expect(waiting).to_contain_text("此前未审核")
        expect(waiting).to_contain_text("供应商张三 · 2026-12-09")
        waiting.get_by_text("支架总成 PPAP").click()
        assert page.evaluate("window.lastNavigation") == "https://project.feishu.cn/space/story/detail/17"

        form = page.get_by_role("region", name="批准整个空间")
        cap = form.get_by_role("spinbutton", name="最多审核次数")
        expect(cap).to_have_value("20")
        cap.fill("30")
        form.get_by_role("button", name="批准整个空间").click()
        expect(page.get_by_text("已批准整个空间。2 份开始审核。", exact=True)).to_be_visible()
        assert plan.sent == [{"scope": "space", "max_audits": 30}]
        expect(page.get_by_role("region", name="没写进工作项的结果")).to_have_count(0)
        in_force = page.get_by_role("region", name="生效中的批准")
        expect(in_force).to_contain_text("整个空间")
        expect(in_force).to_contain_text("已审核 2 / 30 次")
        expect(in_force).to_contain_text("空间管理员李四 于 2026-12-10 批准")
        expect(form).to_have_count(0)
        expect(waiting).to_contain_text("没有等待批准的提交。")

        # A new limit is the same scope approved again: what was audited under it still counts. Cleared means no limit.
        in_force.get_by_role("button", name="修改上限").click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_contain_text("只改次数上限，已审核的次数照算；要从零算起，先撤回再批准。")
        dialog_cap = dialog.get_by_role("spinbutton", name="最多审核次数")
        expect(dialog_cap).to_have_value("30")
        dialog_cap.fill("")
        dialog.get_by_role("button", name="确认").click()
        expect(page.get_by_text("已修改次数上限。", exact=True)).to_be_visible()
        assert plan.sent[-1] == {"scope": "space", "max_audits": None}
        expect(in_force).to_contain_text("已审核 2 次，不设上限")

        in_force.get_by_role("button", name="撤回").click()
        expect(page.get_by_role("dialog")).to_contain_text("撤回「整个空间」的批准？")
        page.get_by_role("dialog").get_by_role("button", name="撤回").click()
        expect(page.get_by_text("已撤回。已经开始的审核不受影响，之后的提交要重新批准。")).to_be_visible()
        expect(in_force).to_contain_text("还没有批准。")
        assert case.count("DELETE", PLAN + "/approval-1") == 1
        expect(page.get_by_role("region", name="批准整个空间")).to_be_visible()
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
        waiting.get_by_role("button", name="批准").first.click()
        dialog = page.get_by_role("dialog")
        box = dialog.bounding_box()
        assert box and box["x"] >= 0 and box["x"] + box["width"] <= 375
        # The suggested decision is the whole space with the suggested limit.
        expect(dialog.get_by_role("radio", name="整个空间：所有工作项的提交都直接审核")).to_be_checked()
        expect(dialog.get_by_role("spinbutton", name="最多审核次数")).to_have_value("20")
        dialog.get_by_role("radio", name="这一次（1,000 点）").check()
        expect(dialog.get_by_role("spinbutton")).to_have_count(0)
        dialog.get_by_role("button", name="确认").click()
        expect(page.get_by_text("已批准。1 份开始审核。", exact=True)).to_be_visible()
        assert plan.sent == [{"scope": "submission", "target": "submission-17", "max_audits": None}]
        expect(waiting.get_by_role("listitem")).to_have_count(1)

        # The receipt of the next approval is lost: the plan is read again, the approval is not sent twice.
        plan.lose_next = True
        waiting.get_by_role("button", name="批准").click()
        dialog.get_by_role("radio", name="这个工作项：之后的提交也直接审核").check()
        dialog.get_by_role("spinbutton", name="最多审核次数").fill("3")
        dialog.get_by_role("button", name="确认").click()
        expect(page.get_by_role("alert")).to_contain_text("没有收到批准的回执，已重新读取批准计划")
        assert plan.sent[-1] == {"scope": "work_item", "target": "space/story/18", "max_audits": 3} and len(plan.sent) == 2
        in_force = page.get_by_role("region", name="生效中的批准")
        expect(in_force).to_contain_text("壳体 PPAP")
        expect(in_force).to_contain_text("已审核 1 / 3 次")
        expect(waiting).to_contain_text("没有等待批准的提交。")
        case.fits()
        case.checked()
    finally:
        page.close()


def test_an_approval_says_what_it_started_what_was_not_taken_and_what_still_waits(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        plan = Plan(case)
        plan.plan["waiting"].append(waiting_row("19", "端盖 PPAP", 1, None))
        # The points do not cover the oldest one: it ends not taken and leaves the waiting list all the same.
        plan.refuse = {"submission-17"}
        case.handlers.append(plan)
        case.open("page")
        form = page.get_by_role("region", name="批准整个空间")
        form.get_by_role("spinbutton", name="最多审核次数").fill("1")
        form.get_by_role("button", name="批准整个空间").click()
        notice = page.locator(".semi-banner-warning")
        expect(notice).to_have_text("已批准整个空间。1 份开始审核，1 份仍在等待，1 份未受理（原因见对应工作项的「PPAP 预审」）。")
        expect(page.locator(".semi-banner-success")).to_have_count(0)
        waiting = page.get_by_role("region", name="等待批准")
        expect(waiting.get_by_role("listitem")).to_have_count(1)
        expect(waiting).to_contain_text("端盖 PPAP")
        case.fits()
        case.checked()
    finally:
        page.close()


def test_with_the_whole_space_approved_a_row_is_approved_once_and_the_space_only_gets_a_new_limit(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        plan = Plan(case)
        plan.plan["approvals"] = [approval("approval-0", "space", max_audits=2, used=2)]
        case.handlers.append(plan)
        case.open("page")
        in_force = page.get_by_role("region", name="生效中的批准")
        expect(in_force).to_contain_text("已审核 2 / 2 次")
        expect(page.get_by_role("region", name="批准整个空间")).to_have_count(0)
        waiting = page.get_by_role("region", name="等待批准")
        waiting.get_by_role("button", name="批准").first.click()
        dialog = page.get_by_role("dialog")
        expect(dialog.get_by_role("radio", name="这一次（1,000 点）")).to_be_checked()
        expect(dialog.get_by_role("spinbutton")).to_have_count(0)
        # The whole space again is its limit raised: the form starts from the limit in force and says the count stands.
        dialog.get_by_role("radio", name="整个空间：所有工作项的提交都直接审核").check()
        expect(dialog).to_contain_text("这个范围已经批准过，已审核 2 / 2 次。确认后只改次数上限，已审核的次数照算；要从零算起，先撤回再批准。")
        cap = dialog.get_by_role("spinbutton", name="最多审核次数")
        expect(cap).to_have_value("2")
        cap.fill("3")
        dialog.get_by_role("button", name="确认").click()
        expect(page.locator(".semi-banner-warning")).to_have_text("已批准。1 份开始审核，1 份仍在等待。")
        assert plan.sent == [{"scope": "space", "max_audits": 3}]
        expect(in_force.get_by_role("listitem")).to_have_count(1)
        expect(in_force).to_contain_text("已审核 3 / 3 次")
        assert [a["id"] for a in plan.plan["approvals"]] == ["approval-0"]
        expect(waiting.get_by_role("listitem")).to_have_count(1)
        case.fits()
        case.checked()
    finally:
        page.close()


def test_results_not_written_into_their_work_items_are_listed(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        plan = Plan(case)
        plan.plan["writebacks"] = [
            {
                "work_item": {"name": "支架总成 PPAP", "url": "https://project.feishu.cn/space/story/detail/17"},
                "round_number": 2,
                "state": "waiting",
                "reason": "批准人和其他空间管理员都不能编辑「PPAP 审核结论」，打开本页时会再试一次。",
            },
            {"work_item": {"name": "壳体 PPAP", "url": ""}, "round_number": 1, "state": "failed", "reason": "飞书项目拒绝了写入：「PPAP 审核结论」缺少选项「待审核」。"},
        ]
        case.handlers.append(plan)
        case.open("page")
        unwritten = page.get_by_role("region", name="没写进工作项的结果")
        rows = unwritten.get_by_role("listitem")
        expect(rows).to_have_count(2)
        expect(rows.nth(0)).to_contain_text("支架总成 PPAP")
        expect(rows.nth(0)).to_contain_text("第 2 轮")
        expect(rows.nth(0)).to_contain_text("等待写入")
        expect(rows.nth(0)).to_contain_text("批准人和其他空间管理员都不能编辑「PPAP 审核结论」，打开本页时会再试一次。")
        expect(rows.nth(1)).to_contain_text("第 1 轮")
        expect(rows.nth(1)).to_contain_text("已停止")
        unwritten.get_by_text("支架总成 PPAP").click()
        assert page.evaluate("window.lastNavigation") == "https://project.feishu.cn/space/story/detail/17"
        case.fits()
        page.set_viewport_size({"width": 320, "height": 720})
        case.fits()
        case.checked()
    finally:
        page.close()


# --- The configuration page ----------------------------------------------------------------------------

FIELDS = [
    {"key": "ppap_files", "name": "PPAP 资料", "state": "ready", "detail": "已核实飞书中的字段定义。"},
    {"key": "ppap_conclusion", "name": "PPAP 审核结论", "state": "options_missing", "detail": "缺少选项「人工放行」。"},
    {"key": "ppap_opinion", "name": "PPAP 审核意见", "state": "missing", "detail": "还没有此字段。"},
    {"key": "ppap_opinion_sheet", "name": "PPAP 意见表", "state": "missing", "detail": "还没有此字段。"},
    {"key": "ppap_round", "name": "PPAP 轮次", "state": "missing", "detail": "还没有此字段。"},
]
CUSTOMERS = [
    {"key": "uaes", "name": "联合汽车电子", "types": [{"code": "T01", "name": "零件提交保证书"}, {"code": "T04", "name": "控制计划"}, {"code": "T05", "name": "过程流程图"}]},
    {"key": "nio", "name": "蔚来", "types": [{"code": "N01", "name": "零件提交保证书"}]},
]


class Configuration:
    """The configuration endpoint: each request carries its own auth code; apply supplements, settings are saved."""

    def __init__(self, types, *, lose_apply=False):
        self.types, self.lose_apply = types, lose_apply
        self.requests, self.fields, self.settings = [], copy.deepcopy(FIELDS), None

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
            self.settings = body["settings"] | {"updated_by": "空间管理员王五", "updated_at": "2026-12-09T16:00:00Z"}
        reply = {
            "space": {"name": "质量空间"},
            "work_item_types": self.types,
            "work_item_type_key": chosen,
            "fields": self.fields if chosen else [],
            "customers": CUSTOMERS,
            "settings": self.settings if chosen else None,
        }
        return 200, reply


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
        expect(page.get_by_text("质量空间")).to_be_visible()
        assert len(endpoint.requests) == 1 and "work_item_type_key" not in endpoint.requests[0]
        expect(page.get_by_role("button", name="补齐字段")).to_have_count(0)
        expect(page.get_by_role("region", name="客户与应交文件")).to_have_count(0)
        choose(page, "工作项类型", "零件送审")
        fields = page.get_by_role("region", name="字段")
        expect(fields).to_contain_text("待补选项")
        expect(fields).to_contain_text("PPAP 意见表")
        expect(fields).to_contain_text("PPAP 轮次")
        fields.get_by_role("button", name="补齐字段").click()
        if lose_apply:
            expect(page.get_by_text("没有收到补齐字段的回执，已重新读取，请核对下面的结果。")).to_be_visible()
        expect(fields.get_by_text("已就绪")).to_have_count(5)
        expect(page.get_by_role("button", name="补齐字段")).to_have_count(0)
        assert [bool(r.get("apply")) for r in endpoint.requests] == [False, False, True] + ([False] if lose_apply else [])

        settings = page.get_by_role("region", name="客户与应交文件")
        expect(settings.get_by_role("button", name="保存")).to_be_disabled()
        choose(page, "客户", "联合汽车电子")
        # Every type of the customer's list is expected until the admin narrows it down.
        for name in ("零件提交保证书", "控制计划", "过程流程图"):
            expect(settings.get_by_role("checkbox", name=name)).to_be_checked()
        settings.get_by_text("过程流程图", exact=True).click()
        expect(settings.get_by_role("checkbox", name="过程流程图")).not_to_be_checked()
        expect(settings).to_contain_text("应交文件（2 / 3）")
        settings.get_by_role("button", name="保存").click()
        expect(page.get_by_text("已保存。")).to_be_visible()
        expect(settings).to_contain_text("上次由空间管理员王五于 2026-12-10 保存")
        assert endpoint.requests[-1]["settings"] == {"customer": "uaes", "required_types": ["T01", "T04"]}
        assert endpoint.requests[-1]["work_item_type_key"] == "parts"

        codes = [r["code"] for r in endpoint.requests]
        assert len(set(codes)) == len(codes), "every request carries a fresh auth code"
        assert all(r["project_key"] == "space" and r["plugin_id"] == "MII_DEMO" for r in endpoint.requests)
        assert not case.sessions
        case.fits()
        case.checked()
    finally:
        page.close()


def test_configuration_of_a_single_type_reads_it_and_explains_the_space_setup(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        endpoint = Configuration([{"key": "parts", "name": "零件送审"}])
        endpoint.settings = {"customer": "nio", "required_types": ["N01"], "updated_by": "空间管理员王五", "updated_at": "2026-12-09T10:00:00Z"}
        case.handlers.append(endpoint)
        case.open("configuration")
        settings = page.get_by_role("region", name="客户与应交文件")
        expect(settings.get_by_role("checkbox", name="零件提交保证书")).to_be_checked()
        expect(page.get_by_role("combobox", name="工作项类型")).to_have_count(0)
        assert [r.get("work_item_type_key") for r in endpoint.requests] == [None, "parts"]
        steps = page.get_by_role("region", name="使用说明")
        for words in (
            "「PPAP 审核意见」「PPAP 意见表」「PPAP 轮次」五个字段",
            "「PPAP 预审」控件",
            "符合、待审核 或 人工放行",
            "编辑权限只给 SQE 角色和空间管理员",
            "以批准人或其他空间管理员的身份写入审核结果",
            "SQE 审批节点",
            "「PPAP 批准计划」",
            "分组的视图",
            "按「PPAP 轮次」建一个视图或图表",
        ):
            expect(steps).to_contain_text(words)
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
        expect(page.get_by_role("button", name="补齐字段")).to_have_count(0)
        expect(page.get_by_role("button", name="保存")).to_have_count(0)
        assert len(requests) == 1 and not requests[0].get("apply") and not case.sessions
        case.checked()
    finally:
        page.close()
