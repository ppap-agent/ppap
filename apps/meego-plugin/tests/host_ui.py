"""Offline Chromium journeys on built plugin entries. Only the host SDK and PPAP's replies (spec 1.1-1.5) are simulated."""

import copy
import mimetypes
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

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
  window.hostContext = window.hostContext || { spaceId: 'space', workObjectId: 'story', workItemId: 17, nodeId: 'node_supply' };
  // A slow host answers after window.contextDelay milliseconds of the page's clock.
  const later = ms => new Promise(resolve => setTimeout(resolve, ms || 0));
  const watch = async (options, callback) => { window.watchers.push({ keys: options.watchKeys.map(k => k.key), callback }); return () => {}; };
  const toast = kind => async text => { window.toasts.push([kind, typeof text === 'string' ? text : text.content]); return 'toast'; };
  window.JSSDK = {
    utils: { getAuthCode: async () => ({ code: 'code-' + (++window.codes) }) },
    control: { getContext: async () => { await later(window.contextDelay); return window.hostContext; }, onWorkItemFormValueChanged: watch },
    toast: { success: toast('success'), error: toast('error'), warning: toast('warning'), info: toast('info') },
    // Answers as the person would: confirmed unless a test sets window.confirmAnswer = false. With window.confirmHeld
    // the question stays open until the test calls window.confirmRelease().
    modal: { confirm: async (options, callback) => {
      window.confirms.push(options);
      if (window.confirmHeld) await new Promise(resolve => { window.confirmRelease = resolve; });
      const yes = window.confirmAnswer !== false;
      setTimeout(() => { callback({ confirmed: yes, canceled: !yes }); window.answers++; }, 0);
    } },
    configuration: { getContext: async () => ({ spaceId: 'space' }) },
    page: { getContext: async () => ({ spaceId: 'space' }) },
    WorkObject: { load: async () => ({ fieldList: [
      { id: 'field_trace', name: '17.5 供应商零件追溯说明', type: 'multi_file' },
      { id: 'field_conclusion', name: 'PPAP 审核结论', type: 'select' },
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
            "configured": True,
            "materials": {"count": 3},
            "submission": None,
            "round": completed_round(),
            "field_conclusion": "不符合",
            "field_conclusion_color": "red-1",
            "field_stale": False,
            "submission_basis": "shown-selection",
            "can_submit": True,
            "block": None,
            "node": {"id": "node_supply", "state": "in_progress"},
            "work_item": {"ended": False},
            "writeback": "done",
            "estimate": None,
            "items_round": "round-2",
            # The node the files are handed in from, for a supplier: nothing handed in, sent back or let through yet.
            "mode": "submit",
            "handin": None,
            "can_complete": False,
            "can_release": False,
            "voided": None,
            "returned": None,
            "review": {"pending": 0, "decision": None, "state": None},
        }
        self.items = items_of("round-2", 2)
        self.submissions = {}
        # GET …/review for the review node's owner; None answers as to anyone else.
        self.review = None
        self.confirmations, self.releases = [], []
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
        if method == "GET" and path == ITEM + "/review":
            return (200, self.review) if self.review else (403, {"error": "review_not_owner", "message": "只有本节点的负责人可以确认。"})
        if method == "POST" and path == ITEM + "/review":
            self.confirmations.append(body)
            return self.confirm(body)
        if method == "POST" and path == ITEM + "/release":
            self.releases.append(body)
            return self.release(body)
        return None

    def submit(self, request_id):
        """By default the space's approval is still missing: the submission waits."""
        self.submissions[request_id] = submission(request_id, "waiting")
        self.summary["submission"] = self.submissions[request_id]
        return 202, {"submission": self.submissions[request_id]}

    def handed_in(self, **extra):
        """PPAP completed the node the files were submitted from: the round is with the review node's owner."""
        self.summary.update(node={"id": "node_supply", "state": "done"}, can_submit=False, can_complete=False, can_release=False, block={"code": "node_done", "message": "本节点已完成。"})
        self.summary["handin"] = {"state": "done", "reason": None, "node": {"key": "state_supply", "name": "PPAP资料递交"}}
        self.summary.update(extra)

    def confirm(self, body):
        """By default the review is written and the review node completed; the node then only shows the result."""
        decision = "approved"
        self.summary.update(mode="readonly", node={"id": "node_review", "state": "done"}, review={"pending": 0, "decision": decision, "state": "done"})
        return 200, {"review": {"decision": decision, "state": "done", "reason": None}}

    def release(self, body):
        """By default the conclusion becomes 人工放行 and the node is completed in the reviewer's name."""
        self.summary.update(field_conclusion="人工放行", field_conclusion_color="blue-1", review={"pending": 3, "decision": None, "state": None})
        self.handed_in()
        return 200, {"handin": self.summary["handin"]}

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

    def check_node(self, path, node, *, since=0):
        nodes = [parse_qs(query).get("node_id") for method, url, query in self.queries[since:] if method == "GET" and url == path]
        assert nodes and all(ids == [node] for ids in nodes), nodes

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
NOT_MET = "第 2 轮需修改 3 处，改好后在对应的栏里换上新文件，再点「提交」。"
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


WAITING = "已提交，等待空间管理员批准后开始审核。"
# PPAP's own sentence for a node not yet started; the control shows it as it comes.
NOT_STARTED = "本节点还没开始，现在上传的文件不会保存。等节点开始后再上传文件、提交。"
CHANGED = "文件改过，请重新提交，通过后才能递交。"
REOPENED = "本节点被退回，上一轮的结论已作废，请重新提交。"
EMPTY = "表单里还没有要审核的文件，上传后再点「提交」。"
HANDED_IN = "已递交。"


def control(page):
    return page.get_by_role("region", name="PPAP 预审")


def submit_button(card):
    return card.get_by_role("button", name="提交", exact=True)


def actions(card):
    """The control's own actions; a long item's 展开 is not one."""
    return card.get_by_role("button", name=re.compile(r"^(提交|完成递交|放行|确认(?:评审|完全认可|条件认可|退回供应商)|再试一次|补一项|重试|刷新|查看详情)$"))


def test_the_host_can_clip_the_node_without_resizing_its_iframe(browser, dist):
    page = browser.new_page(viewport={"width": 980, "height": 780})
    try:
        case = Host(page, dist)
        page.set_content(f'<iframe style="width:900px;height:690px;border:0" src="{HOST}/pkg/MII_DEMO/?entry=control"></iframe>')
        card = control(page.frame_locator("iframe"))
        action = submit_button(card)
        expect(action).to_be_in_viewport(ratio=1)
        expect(items_box(card)).to_be_visible()
        page.set_viewport_size({"width": 375, "height": 780})
        expect(action).to_be_in_viewport(ratio=1)
        expect(card.get_by_text("PFD-A100.pdf", exact=False).first).to_be_in_viewport(ratio=1)
        page.set_viewport_size({"width": 980, "height": 780})
        frame = page.frames[-1]
        frame.wait_for_function(
            """() => {
            const panel = document.querySelector('[aria-label="PPAP 预审"]');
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
def test_first_paint_reads_only_the_session_and_the_summary_of_this_node(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        case.open()
        card = control(page)
        expect(card.get_by_text("不符合", exact=True)).to_be_visible()
        expect(card.get_by_role("status")).to_have_text(NOT_MET)
        # The one action is 「提交」, whatever came before it; a supplier is offered nothing else.
        expect(submit_button(card)).to_be_enabled()
        expect(actions(card)).to_have_text(["提交"])

        assert case.sessions == [{"code": "code-1", "plugin_id": "MII_DEMO"}]
        case.check_node(ITEM + "/summary", "node_supply")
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


def test_field_notifications_update_the_conclusion_without_focus_queries(browser, dist):
    page = host_page(browser, 375)
    try:
        page.clock.install()
        case = Host(page, dist)
        case.open()
        card = control(page)
        expect(card.get_by_text("不符合", exact=True)).to_be_visible()
        # A person set the field to 人工放行 on the work item: the node is then theirs to complete.
        case.summary.update(field_conclusion="人工放行", field_conclusion_color="blue-3", can_complete=True)
        page.clock.run_for(6000)
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.clock.run_for(1000)
        assert case.count("GET", ITEM + "/summary") == 1
        change_field(page, "field_conclusion")
        page.clock.run_for(1000)
        expect(card.get_by_text("人工放行", exact=True)).to_be_visible()

        expect(card.get_by_role("status")).to_have_text("已放行，本节点还没完成。点「完成递交」，不会重新审核。")
        expect(actions(card)).to_have_text(["完成递交"])
        assert case.count("GET", ITEM + "/summary") == 2
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("state", ["node", "work_item"])
def test_a_node_handed_in_or_an_ended_work_item_is_read_only(browser, dist, state):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        case.summary.update(field_conclusion="符合", field_conclusion_color="green-1")
        if state == "node":
            case.handed_in()
        else:
            case.summary["work_item"] = {"ended": True}
        case.open()
        card = control(page)
        expect(card.get_by_text("符合", exact=True)).to_be_visible()
        expect(card.get_by_role("status")).to_have_text(HANDED_IN if state == "node" else "工作项已结束。")
        expect(actions(card)).to_have_count(0)
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize(
    ("state", "message"),
    [
        ("node_pending", "已递交。SQE 的评审结果：完全认可。评审节点尚未完成。"),
        ("done", "已递交。SQE 的评审结果：完全认可。评审节点已完成。"),
        ("completion_unverified", "飞书中的评审节点已完成。本轮 SQE 决定已保存，尚无法确认这次节点完成对应本轮决定。"),
        ("visit_unverified", "本轮 SQE 决定已保存，无法核对当前节点是否对应这次决定。请在飞书查看节点进度。"),
        ("review_reopened", "飞书已重新开始评审节点。本轮 SQE 原决定已保存，请按当前节点办理评审。"),
        ("awaiting_node", "本轮 SQE 决定为完全认可。飞书已记录 SQE 签字，评审节点仍在进行中。"),
        ("signature_unverified", "本轮 SQE 决定已保存，暂时无法核对对应的飞书签字。请在飞书查看会签进度。"),
    ],
)
def test_supplier_reads_the_saved_decision_and_native_completion_without_signing(browser, dist, state, message):
    page = host_page(browser, 900)
    try:
        case = Host(page, dist)
        case.handed_in(field_conclusion="待审核", review={"pending": 0, "decision": "approved", "state": state})
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text(message)
        if state == "done":
            expect(card).to_contain_text(re.compile("完全认可.*评审节点已完成。.*预审结论.*待审核", re.S))
        else:
            expect(card.get_by_text("预审结论", exact=True)).to_have_count(0)
        expect(actions(card)).to_have_count(0)
        assert not case.confirmations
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
        expect(card.get_by_text(re.compile(r"^(符合|不符合|待审核|人工放行)$"))).to_have_count(0)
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
        expect(card.get_by_role("status")).to_have_text("第 2 轮没有审完，请重新提交。")
        expect(submit_button(card)).to_be_enabled()
        case.checked()
    finally:
        page.close()


def test_a_form_of_a_work_item_not_yet_created_asks_to_create_it_first(browser, dist):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist, context="{ spaceId: 'space', workObjectId: 'story' }")
        case.open()
        expect(page.get_by_text("工作项创建后才能提交。")).to_be_visible()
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
        submit_button(card).click()
        expect(card.get_by_role("status")).to_have_text(WAITING)
        [command] = case.posts
        assert UUID.match(command["request_id"]) and command == {"request_id": command["request_id"], "node_id": "node_supply", "intent": "audit", "expected_basis": "shown-selection"}
        assert case.toasts() == [("success", "已提交")]
        # The control reads the work item again after the command; waiting for approval needs nothing from the supplier.
        eventually(page, lambda: case.count("GET", ITEM + "/summary") == 2)
        expect(actions(card)).to_have_count(0)
        expect(card.get_by_text(re.compile(r"^(符合|不符合|待审核|人工放行)$"))).to_have_count(0)
        assert not any(path.startswith(ITEM + "/submissions/") for _method, path in case.calls)
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("was_completion", [False, True])
def test_stale_submit_keeps_the_intent_drawn_on_the_button(browser, dist, was_completion):
    page = host_page(browser, 900)
    try:
        case = Host(page, dist)
        case.summary.update(field_conclusion="符合" if was_completion else None, can_complete=was_completion, audit_points=500)
        reason = "递交状态或资料已有变化。这次操作没有执行，请核对最新状态后再决定。"

        def stale(method, path, body):
            if method != "POST" or path != ITEM + "/submissions":
                return None
            case.posts.append(body)
            case.summary.update(submission_basis="current-selection", can_complete=not was_completion, field_conclusion=None if was_completion else "符合")
            return 409, {"error": "submission_changed", "message": reason}

        case.handlers.append(stale)
        case.open()
        card = control(page)
        before, after = ("不会重新审核", "受理时最多计 500 点") if was_completion else ("受理时最多计 500 点", "不会重新审核")
        expect(card.get_by_role("status")).to_contain_text(before)
        card.get_by_role("button", name="完成递交" if was_completion else "提交", exact=True).click()
        expect(card.get_by_role("status")).to_contain_text(after)
        assert case.toasts() == [("error", reason)]
        assert len(case.posts) == 1 and case.posts[0]["expected_basis"] == "shown-selection"
        assert case.posts[0]["intent"] == ("complete_node" if was_completion else "audit")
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
        submit_button(card).click()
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
            submit_button(card).click()
            expect(card.get_by_role("status")).to_have_text(WORKING)
            assert len(case.posts) == 2 and case.posts[0] == case.posts[1]
            assert case.posts[0]["request_id"] == request_id
            assert case.count("GET", f"{ITEM}/submissions/{request_id}") == 2
        assert case.toasts() == [("success", "已提交")]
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

        expect(actions(card)).to_have_count(0)
        case.summary.update(submission=submission("q-1", "accepted"), round=running_round(1))
        page.clock.run_for(5000)
        eventually(page, lambda: case.count("GET", ITEM + "/summary") == 2)
        expect(status).to_have_text("正在审核 3 份文件，约 5 分钟，结果出来后列在这里。")
        # Finished, but its result is not written yet: the control keeps reading and shows no conclusion.
        case.summary.update(round=completed_round(id="round-1", number=1, supplier_items=0, settled=False))
        page.clock.run_for(5000)
        eventually(page, lambda: case.count("GET", ITEM + "/summary") == 3)
        expect(card.get_by_text(re.compile(r"^(符合|不符合|待审核|人工放行)$"))).to_have_count(0)
        expect(status).to_contain_text("正在审核")
        # Its opinion is kept and the rest is still being written into the work item: still the audit, never 「请联系」.
        case.summary.update(round=completed_round(id="round-1", number=1, supplier_items=0), writeback="pending")
        page.clock.run_for(5000)
        eventually(page, lambda: case.count("GET", ITEM + "/summary") == 4)
        expect(status).to_contain_text("正在审核")

        # The round passed and PPAP asked Feishu Project to complete the node; what became of it is not known yet.
        case.summary.update(writeback="done", field_conclusion="待审核", field_conclusion_color="orange-1")
        case.summary["handin"] = {"state": "unknown", "reason": None, "node": {"key": "state_supply", "name": "PPAP资料递交"}}
        page.clock.run_for(5000)
        expect(status).to_have_text("预审已通过，正在完成本节点。")

        expect(actions(card)).to_have_count(0)
        # Completed in the submitter's name: handed in, nothing left to click; what waits for SQE is only a number.
        case.handed_in(review={"pending": 1, "decision": None, "state": None})
        page.clock.run_for(5000)
        expect(status).to_have_text("已递交，有 1 项待 SQE 判断。")
        expect(card.get_by_text("待审核", exact=True)).to_be_visible()

        expect(actions(card)).to_have_count(0)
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
        ({"code": "no_bound_fields", "message": "这类工作项还没有设置哪种文件传到哪个栏，请联系空间管理员。"}, "这类工作项还没有设置哪种文件传到哪个栏，请联系空间管理员。", None),
        # Sent without PPAP's own sentence, the control has its own for it.
        ({"code": "no_bound_fields", "message": None}, "这类工作项还没有设置哪种文件传到哪个栏，请联系空间管理员。", None),
        ({"code": "materials_empty", "message": "要审核的栏里还没有文件。"}, EMPTY, "提交"),
        ({"code": "work_item_ended", "message": "工作项已结束，不能再提交。"}, "工作项已结束。", None),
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
            expect(card.get_by_role("button", name=button, exact=True)).to_be_disabled()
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
        case.summary.update(round=None, field_conclusion=None, field_conclusion_color=None)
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
def test_a_round_to_fix_lists_its_items_by_file_in_the_node_form(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        case.items["groups"][1]["field_name"] = "7. 控制计划"
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text(NOT_MET)
        expect(submit_button(card)).to_be_enabled()
        box = items_box(card)
        for title in ("PFD-A100.pdf", "CP-A100.xlsx", "附件栏「7. 控制计划」", "PFMEA-A100.xlsx", "缺少的文件"):
            expect(box).to_contain_text(title)
        expect(box.get_by_text("2-1", exact=True)).to_be_visible()
        # The round line is said only for items shown closed: this line already names the round.
        expect(card.get_by_text("以下是第", exact=False)).to_have_count(0)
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
        expect(card.get_by_role("status")).to_have_text(NOT_MET)
        box = items_box(card)
        expect(box.get_by_text("2-20", exact=True)).to_be_attached()
        # Reading the final instruction must not take the current action out of view.
        box.get_by_text("补上。", exact=True).last.scroll_into_view_if_needed()
        expect(box.get_by_text("2-20", exact=True)).to_be_in_viewport()
        expect(box.get_by_text("补上。", exact=True).last).to_be_in_viewport()
        expect(card.get_by_role("status")).to_be_in_viewport()
        expect(submit_button(card)).to_be_in_viewport()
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


@pytest.mark.parametrize("state", ["node_done", "waiting", "changed", "released"])
def test_items_of_an_earlier_moment_are_shown_closed_under_the_round_they_came_from(browser, dist, state):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        if state == "node_done":
            case.summary.update(field_conclusion="人工放行", field_conclusion_color="blue-1")
            case.handed_in()
        elif state == "waiting":
            case.summary["submission"] = submission("q-2", "waiting")
        elif state == "changed":
            case.summary["materials"] = {"count": 4, "changed": True}
        else:
            case.summary.update(field_conclusion="人工放行", field_conclusion_color="blue-1", can_complete=True)
        case.open()
        card = control(page)
        text = {"node_done": HANDED_IN, "waiting": WAITING, "changed": CHANGED, "released": "已放行，本节点还没完成。点「完成递交」，不会重新审核。"}[state]
        expect(card.get_by_role("status")).to_have_text(text)
        expect(card.get_by_text("以下是第 2 轮的意见")).to_be_visible()
        box = items_box(card)
        expect(box.get_by_text("过程流程图（PFD-A100.pdf）", exact=True)).to_be_visible()
        expect(box.get_by_text("2-1", exact=True)).to_be_hidden()
        box.get_by_text("过程流程图（PFD-A100.pdf）", exact=True).click()
        expect(box.get_by_text("2-1", exact=True)).to_be_visible()

        case.checked()
    finally:
        page.close()


def test_manual_conclusion_without_items_does_not_request_details(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        case.summary["round"] = completed_round(supplier_items=0)
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text("结论为不符合，原因见评论和「PPAP 审核意见」，改好后再点「提交」。")
        expect(submit_button(card)).to_be_visible()
        expect(card.get_by_role("group")).to_have_count(0)
        assert case.count("GET", ITEM + "/items") == 0
        case.checked()
    finally:
        page.close()


def test_handed_in_round_without_supplier_findings_needs_only_the_summary(browser, dist):
    page = host_page(browser, 900)
    try:
        case = Host(page, dist)
        case.handed_in(round=completed_round(supplier_items=0, check_items=1), field_conclusion="待审核", review={"pending": 0, "decision": "approved", "state": "done"})
        case.handlers.append(lambda method, path, body: (503, {}) if path == ITEM + "/items" else None)
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text("已递交。SQE 的评审结果：完全认可。评审节点已完成。")
        expect(card.get_by_role("group", name=re.compile("轮要改的地方"))).to_have_count(0)
        expect(card.get_by_role("button")).to_have_count(0)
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
        expect(card.get_by_role("status")).to_have_text("第 3 轮需修改 3 处，改好后在对应的栏里换上新文件，再点「提交」。")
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


@pytest.mark.parametrize("mode", ["submit", "confirm"])
def test_a_refreshed_node_drops_historical_evidence_and_reads_it_again_after_access_returns(browser, dist, mode):
    page = host_page(browser, 1280)
    try:
        page.clock.install()
        case = at_review(page, dist) if mode == "confirm" else Host(page, dist)
        original = dict(case.summary)
        case.open()
        card = control(page)
        if mode == "confirm":
            stance(card, "2-S1", "认可")
            expect(card.get_by_role("radio", checked=True)).to_have_count(1)
        else:
            expect(items_box(card)).to_be_visible()
        case.summary.update(
            mode="readonly" if mode == "confirm" else "submit",
            evidence_limited=True,
            round=None,
            items_round=None,
            field_conclusion=None,
            returned=None,
            handin=None,
            review=None,
            can_submit=False,
            can_release=False,
            can_complete=False,
        )
        page.clock.run_for(6000)
        change_field(page, "field_trace")
        page.clock.run_for(1000)
        expect(card.get_by_role("status")).to_have_text("当前账号无法核对历史意见所依据的全部资料。")
        expect(card.get_by_role("group")).to_have_count(0)
        expect(card.get_by_role("radio")).to_have_count(0)
        expect(card.get_by_role("button")).to_have_count(1)
        case.summary = original
        card.get_by_role("button", name="刷新").click()
        if mode == "confirm":
            check_open_decisions(card, case.review["items"])
        else:
            expect(items_box(card)).to_be_visible()
        path = ITEM + ("/review" if mode == "confirm" else "/items")
        assert case.count("GET", path) == 2 and case.count("POST", ITEM + "/review") == 0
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


@pytest.mark.parametrize("change", ["work_item", "node", "viewer"])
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
            if (change === 'node') window.hostContext.nodeId = 'node_review';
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
        case.check_node(target + "/summary", "node_review" if change == "node" else "node_supply", since=before_switch)
        case.checked()
    finally:
        page.close()


def test_session_renewal_does_not_resend_a_submission_after_viewer_changes(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        case.open()
        expect(items_box(control(page))).to_be_visible()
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


def test_previous_confirmation_cannot_release_after_switching_nodes(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        case.summary["can_release"] = True
        page.add_init_script("window.confirmHeld = true;")
        case.open()
        control(page).get_by_role("button", name="放行").click()
        eventually(page, lambda: len(case.confirms()) == 1)
        case.handlers.append(lambda method, path, body: (403, {"error": "meego_access_denied"}) if path == ITEM + "/summary" else None)
        before_switch = len(case.queries)
        page.evaluate("window.hostContext.nodeId = 'node_review'; window.confirmRelease()")
        expect(page.get_by_role("alert")).to_be_visible()
        assert not case.releases and not case.posts
        case.check_node(ITEM + "/summary", "node_review", since=before_switch)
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


@pytest.mark.parametrize("state", ["node_done", "changed"])
def test_previous_round_feedback_is_distinct_from_the_current_round_on_mobile(browser, dist, state):
    page = host_page(browser, 390)
    try:
        case = Host(page, dist)
        if state == "node_done":
            case.summary.update(field_conclusion="符合", field_conclusion_color="green-1")
            case.handed_in()
        else:
            case.summary["materials"] = {"count": 4, "changed": True}
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text({"node_done": HANDED_IN, "changed": CHANGED}[state])
        expect(card.get_by_text("以下是第 2 轮的意见")).to_be_visible()
        # A small round too: the titles show, the items open from them.
        box = items_box(card)
        expect(box).to_contain_text("过程流程图（PFD-A100.pdf）· 1 处")
        expect(box.get_by_role("listitem").filter(has_text="2-1").filter(has_text="第 1 页")).to_be_hidden()
        box.get_by_text("过程流程图（PFD-A100.pdf）", exact=True).click()
        expect(box.get_by_role("listitem").filter(has_text="2-1").filter(has_text="第 1 页")).to_be_visible()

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
        expect(items_box(card)).to_contain_text("PFD-A100.pdf")
        expect(submit_button(card)).to_be_enabled()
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
        assert abs(alert.bounding_box()["x"] - retry.bounding_box()["x"]) < 1
        case.fits()
        case.checked()
    finally:
        page.close()


def test_the_phone_page_lists_the_items_by_file_and_submits_at_the_bottom(browser, dist):
    page = host_page(browser, 390)
    try:
        case = Host(page, dist)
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
        expect(card.get_by_role("status")).to_have_text(NOT_MET)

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
        button = submit_button(card)
        last = box.get_by_text("缺少《图纸》", exact=False)
        page.evaluate("window.scrollTo(0, 0)")
        expect(button).to_be_in_viewport(ratio=1)
        page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
        expect(last).to_be_in_viewport(ratio=1)
        expect(button).to_be_in_viewport(ratio=1)
        assert last.bounding_box()["y"] + last.bounding_box()["height"] <= button.bounding_box()["y"]
        button.click()
        expect(card.get_by_role("status")).to_have_text(WAITING)
        assert len(case.posts) == 1 and case.posts[0]["node_id"] == "node_supply"
        assert case.count("GET", ITEM + "/items") == 1
        case.fits()
        case.checked()
    finally:
        page.close()


# --- After the audit: the hand-in, what SQE sent back, letting a round through --------------------------------

REFUSED = {"code": "required", "message": "必填的「2.1 工程更改附件」还没填"}
HELD = "预审已通过，但本节点还没完成：必填的「2.1 工程更改附件」还没填。补好后点「完成递交」，不会重新审核。"


def refused_handin(reason=REFUSED):
    return {"state": "refused", "reason": reason, "node": {"key": "state_supply", "name": "PPAP资料递交"}}


@pytest.mark.parametrize("width", [1280, 390])
def test_a_round_that_passed_with_the_node_not_completed_says_why_and_submit_only_completes_it(browser, dist, width):
    page = host_page(browser, width)
    case = None
    answers = [refused_handin(), None]

    def complete(method, path, body):
        if method != "POST" or path != ITEM + "/submissions":
            return None
        case.posts.append(body)
        answer = answers.pop(0)
        if answer is None:
            case.handed_in()
            answer = case.summary["handin"]
        return 200, {"handin": answer}

    try:
        case = Host(page, dist)
        case.handlers.append(complete)
        case.summary.update(round=completed_round(supplier_items=0), items_round=None, field_conclusion="符合", field_conclusion_color="green-1", can_complete=True, handin=refused_handin())
        case.open()
        card = control(page)
        # The pre-audit passed; the form still lacks a required field. The action completes the node.
        expect(card.get_by_text("符合", exact=True)).to_be_visible()
        expect(card.get_by_role("status")).to_have_text(HELD)
        expect(actions(card)).to_have_text(["完成递交"])
        # Still not filled in: Feishu Project refuses again, and says so again.
        card.get_by_role("button", name="完成递交", exact=True).click()
        eventually(page, lambda: case.toasts() == [("error", "必填的「2.1 工程更改附件」还没填")])
        expect(card.get_by_role("status")).to_have_text(HELD)
        # Filled in: the click only completes the node. No submission is made, so none is followed or read back.
        card.get_by_role("button", name="完成递交", exact=True).click()
        expect(card.get_by_role("status")).to_have_text(HANDED_IN)
        expect(actions(card)).to_have_count(0)
        assert case.toasts()[-1] == ("success", "本节点已完成，资料已递交")
        assert len(case.posts) == 2 and all(post == {"request_id": post["request_id"], "node_id": "node_supply", "intent": "complete_node", "expected_basis": "shown-selection"} for post in case.posts)
        assert case.posts[0]["request_id"] != case.posts[1]["request_id"]
        assert not any(path.startswith(ITEM + "/submissions/") for _method, path in case.calls)
        assert case.summary["submission"] is None
        case.fits()
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("width", [1440, 900, 390])
def test_one_whole_return_keeps_the_reviewers_own_words_beside_the_price(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        note = "递交后文件有改动，请重新提交"
        case.summary.update(round=completed_round(supplier_items=0, check_items=1), field_conclusion=None, field_conclusion_color=None, audit_points=1000)
        case.summary.update(voided={"cause": "returned"}, returned={"items": [{"field_name": None, "file": None, "words": note}]})
        case.open()
        card = control(page)
        expect(card.get_by_text("SQE 退回", exact=True)).to_be_visible()
        expect(card.get_by_text(note, exact=True)).to_have_count(1)
        expect(card.get_by_role("status")).to_contain_text(note)
        expect(card).to_contain_text(f"将审核 {case.summary['materials']['count']} 份文件")
        expect(card).to_contain_text("最多计 1000 点")
        expect(card).not_to_contain_text("退回的 1 项")
        expect(card).not_to_contain_text("改好后")
        expect(actions(card)).to_have_text(["提交"])
        assert not case.posts
        case.fits()
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("width", [1440, 900, 390])
def test_what_sqe_sent_back_is_listed_by_field_with_the_words_written_to_the_supplier(browser, dist, width):
    page = host_page(browser, width)
    try:
        page.clock.install()
        case = Host(page, dist)
        prefix = "TRACE-供应商零件追溯说明-" + "P123456789" * 7
        first, second = prefix + "-01.pdf", prefix + "-02.pdf"
        sent_back = [
            {"field_name": "17.5 供应商零件追溯说明", "file": first, "words": "请在交付追溯一栏补上文字说明后重新提交"},
            {"field_name": "17.5 供应商零件追溯说明", "file": second, "words": "请补充交付日期"},
            {"field_name": None, "file": "有文件无栏.pdf", "words": "请补充说明"},
            # SQE's own item may name a field without a file; one about the files as a whole names neither.
            {"field_name": "7. 控制计划", "file": None, "words": "反应计划补上责任人"},
            {"field_name": None, "file": None, "words": "递交后文件有改动，请重新提交"},
        ]
        case.summary.update(round=completed_round(supplier_items=0, check_items=1), field_conclusion=None, field_conclusion_color=None)
        case.summary.update(voided={"cause": "returned"}, returned=None, review={"pending": 1, "decision": "rejected", "state": "writing"})
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text("SQE 已决定退回，系统正在核对递交节点。")
        expect(actions(card)).to_have_count(0)
        assert not case.posts
        case.summary.update(returned={"items": sent_back}, review={"pending": 1, "decision": "rejected", "state": "returned"})
        page.clock.run_for(5100)
        expect(card.get_by_role("status")).to_have_text("SQE 退回了 5 项，改好后再点「提交」。")
        expect(card.get_by_text(re.compile(r"^(符合|不符合|待审核|人工放行)$"))).to_have_count(0)
        box = card.get_by_role("group", name="退回的 5 项")
        rows = box.get_by_role("listitem")
        expect(rows).to_have_text(
            [
                first + "17.5 供应商零件追溯说明请在交付追溯一栏补上文字说明后重新提交",
                second + "17.5 供应商零件追溯说明请补充交付日期",
                "有文件无栏.pdf请补充说明",
                "7. 控制计划反应计划补上责任人",
                "递交后文件有改动，请重新提交",
            ]
        )
        # Same prefix, different suffix. Neither filename may be clipped or share a row with its neighbour.
        names = [box.get_by_text(name, exact=True) for name in (first, second)]
        for name in names:
            expect(name).to_be_visible()
            assert name.evaluate("el => el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight")
        one, two = (name.bounding_box() for name in names)
        assert two["y"] >= one["y"] + one["height"]
        case.fits()
        assert case.count("GET", ITEM + "/items") == 0
        # The supplier submits again from here; nothing lets the round through.
        expect(actions(card)).to_have_text(["提交"])
        expect(submit_button(card)).to_be_enabled()
        submit_button(card).click()
        expect(card.get_by_role("status")).to_have_text(WAITING)
        assert len(case.posts) == 1
        case.fits()
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("cause", ["reopened", "materials"])
def test_a_node_reopened_by_other_means_or_files_changed_ask_to_submit_again_without_items_sent_back(browser, dist, cause):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        case.summary.update(round=completed_round(supplier_items=0), items_round=None, field_conclusion=None, field_conclusion_color=None, voided={"cause": cause}, returned=None)
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text(REOPENED if cause == "reopened" else CHANGED)
        expect(card).not_to_contain_text("退回的")
        expect(card.get_by_role("group")).to_have_count(0)
        expect(actions(card)).to_have_text(["提交"])
        expect(submit_button(card)).to_be_enabled()
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("completed", [True, False])
def test_the_review_nodes_owner_lets_a_round_through_only_after_confirming(browser, dist, completed):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        case.summary["can_release"] = True
        if not completed:
            # The conclusion is set, but this person may not complete the node: it stays for someone who may.
            def release(body):
                case.summary.update(field_conclusion="人工放行", field_conclusion_color="blue-1", can_release=False, can_complete=True)
                case.summary["handin"] = refused_handin({"code": "permission", "message": "你没有完成本节点的权限"})
                return 200, {"handin": case.summary["handin"]}

            case.release = release
        case.open()
        card = control(page)
        # Besides the items by file and 「提交」, the review node's owner is told how much did not pass and may let it through.
        expect(card.get_by_role("status")).to_have_text(NOT_MET)
        expect(items_box(card)).to_be_visible()
        expect(card).to_contain_text("预审没过，有 3 处要改。你是评审节点的负责人，可以放行")
        expect(actions(card)).to_have_text(["提交", "放行"])
        # Asked first; declined, nothing is sent.
        page.evaluate("window.confirmAnswer = false")
        card.get_by_role("button", name="放行").click()
        eventually(page, lambda: len(case.confirms()) == 1)
        asked = case.confirms()[0]
        assert asked["title"] == "放行这一轮资料？" and "预审没过，有 3 处要改" in asked["content"] and asked["confirmText"] == "放行"
        page.wait_for_function("window.answers === 1")
        expect(card.get_by_role("button", name="放行")).to_be_enabled()
        assert not case.releases
        page.evaluate("window.confirmAnswer = true")
        card.get_by_role("button", name="放行").click()
        eventually(page, lambda: len(case.releases) == 1)
        assert case.releases[0]["expected_basis"] == "shown-selection"
        assert case.releases[0]["expected_round_id"] == "round-2" and UUID.match(case.releases[0]["request_id"]) and case.releases[0]["node_id"] == "node_supply"
        expect(card.get_by_text("人工放行", exact=True)).to_be_visible()
        if completed:
            expect(card.get_by_role("status")).to_have_text("已递交，有 3 项待 SQE 判断。")
            expect(actions(card)).to_have_count(0)
            assert case.toasts() == [("success", "已放行，资料已递交")]
        else:
            expect(card.get_by_role("status")).to_have_text("已放行，但本节点还没完成：你没有完成本节点的权限。请本节点的负责人点「完成递交」，不会重新审核。")
            expect(actions(card)).to_have_text(["完成递交"])
            assert case.toasts() == [("error", "你没有完成本节点的权限")]
        assert not case.posts and len(case.confirms()) == 2
        case.checked()
    finally:
        page.close()


def test_a_release_refused_by_ppap_is_a_toast_and_the_round_stays_as_it_was(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        case.summary["can_release"] = True
        case.release = lambda body: (409, {"error": "release_not_open"})
        case.open()
        card = control(page)
        card.get_by_role("button", name="放行").click()
        eventually(page, lambda: len(case.toasts()) == 1)
        assert case.toasts()[0][0] == "error" and case.toasts()[0][1].startswith("现在不能放行")
        expect(card.get_by_role("status")).to_have_text(NOT_MET)
        case.checked()
    finally:
        page.close()


def test_a_round_to_fix_says_how_many_items_wait_for_sqe_beside_how_many_to_change(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        # A supplier reads both numbers of the round; of what waits for SQE, the number is all there is.
        case.summary["review"] = {"pending": 2, "decision": None, "state": None}
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text("第 2 轮需修改 3 处，另有 2 项待 SQE 判断。改好后在对应的栏里换上新文件，再点「提交」。")
        expect(actions(card)).to_have_text(["提交"])
        expect(items_box(card)).to_be_visible()
        case.checked()
    finally:
        page.close()


def test_a_completion_of_unknown_fate_keeps_submit_for_whoever_may_complete_the_node(browser, dist):
    page = host_page(browser, 1280)
    case = None

    def complete(method, path, body):
        if method != "POST" or path != ITEM + "/submissions":
            return None
        case.posts.append(body)
        case.handed_in()
        return 200, {"handin": case.summary["handin"]}

    try:
        case = Host(page, dist)
        case.handlers.append(complete)
        case.summary.update(round=completed_round(supplier_items=0), items_round=None, field_conclusion="符合", field_conclusion_color="green-1", can_submit=False, can_complete=True)
        case.summary["handin"] = {"state": "unknown", "reason": None, "node": {"key": "state_supply", "name": "PPAP资料递交"}}
        case.open()
        card = control(page)
        # Not a spinner without end: the person is told, and may ask again.
        expect(card.get_by_role("status")).to_have_text("预审已通过，没有确认本节点是否已完成。可以再点「完成递交」，不会重新审核。")

        expect(actions(card)).to_have_text(["完成递交"])
        expect(card.get_by_role("button", name="完成递交", exact=True)).to_be_enabled()
        card.get_by_role("button", name="完成递交", exact=True).click()
        expect(card.get_by_role("status")).to_have_text(HANDED_IN)
        assert len(case.posts) == 1 and case.posts[0]["intent"] == "complete_node" and case.posts[0]["expected_basis"] == "shown-selection"
        assert not any(path.startswith(ITEM + "/submissions/") for _method, path in case.calls)
        case.checked()
    finally:
        page.close()


def test_a_lost_receipt_of_completing_the_node_gives_way_to_the_reason_feishu_refused_it(browser, dist):
    page = host_page(browser, 1280)
    case = None

    def complete(method, path, body):
        if method != "POST" or path != ITEM + "/submissions":
            return None
        case.posts.append(body)
        if len(case.posts) == 1:
            # PPAP asked Feishu Project, which refused; the answer never reached the control.
            case.summary["handin"] = refused_handin()
            return 0, "abort"
        case.handed_in()
        return 200, {"handin": case.summary["handin"]}

    try:
        case = Host(page, dist)
        case.handlers.append(complete)
        # A person set 人工放行 on the work item: nothing has asked to complete the node yet.
        case.summary.update(round=completed_round(supplier_items=0), items_round=None, field_conclusion="符合", field_conclusion_color="green-1", can_complete=True)
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text("预审已通过，本节点还没完成。点「完成递交」，不会重新审核。")
        card.get_by_role("button", name="完成递交", exact=True).click()
        # What the summary now says answers the click: the real reason, not a doubt about the receipt.
        expect(card.get_by_role("status")).to_have_text(HELD)
        expect(card).not_to_contain_text("没有确认 PPAP 收到这次提交")
        assert case.count("GET", ITEM + "/submissions/" + case.posts[0]["request_id"]) == 1
        # The next click is a new request, sent without reading the lost one back first.
        card.get_by_role("button", name="完成递交", exact=True).click()
        expect(card.get_by_role("status")).to_have_text(HANDED_IN)
        assert len(case.posts) == 2 and case.posts[0]["request_id"] != case.posts[1]["request_id"]
        assert sum(path.startswith(ITEM + "/submissions/") for _method, path in case.calls) == 1
        case.checked()
    finally:
        page.close()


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
        case.summary.update(round=None, items_round=None, field_conclusion=None, field_conclusion_color=None)
        case.open()
        card = control(page)
        submit_button(card).click()
        # PPAP holds no submission under this id and said why: its sentence, and the line stays what it was.
        eventually(page, lambda: case.toasts() == [("error", sentence)])
        expect(card.get_by_role("status")).to_have_text("将审核 3 份文件。")
        expect(card).not_to_contain_text("没有确认 PPAP 收到这次提交")
        submit_button(card).click()
        expect(card.get_by_role("status")).to_have_text(WAITING)
        assert len(case.posts) == 2 and case.posts[0]["request_id"] != case.posts[1]["request_id"]
        case.checked()
    finally:
        page.close()


def test_release_asks_once_however_often_it_is_clicked_while_the_question_is_open(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        case.summary["can_release"] = True
        page.add_init_script("window.confirmHeld = true;")
        case.open()
        card = control(page)
        button = card.get_by_role("button", name="放行")
        button.click()
        eventually(page, lambda: len(case.confirms()) == 1)
        # Taken at the first click: while the question is open neither action answers another.
        expect(button).to_be_disabled()
        expect(submit_button(card)).to_be_disabled()
        button.dispatch_event("click")
        expect(button).to_be_disabled()
        assert page.evaluate("window.answers") == 0
        assert len(case.confirms()) == 1 and not case.releases
        page.evaluate("window.confirmRelease()")
        eventually(page, lambda: len(case.releases) == 1)
        expect(card.get_by_role("status")).to_have_text("已递交，有 3 项待 SQE 判断。")
        assert len(case.confirms()) == 1 and len(case.releases) == 1
        case.checked()
    finally:
        page.close()


def test_a_declined_release_leaves_both_actions_ready_again(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        case.summary["can_release"] = True
        page.add_init_script("window.confirmHeld = true; window.confirmAnswer = false;")
        case.open()
        card = control(page)
        card.get_by_role("button", name="放行").click()
        eventually(page, lambda: len(case.confirms()) == 1)
        page.evaluate("window.confirmRelease()")
        expect(card.get_by_role("button", name="放行")).to_be_enabled()
        expect(submit_button(card)).to_be_enabled()
        assert not case.releases
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("width", [1280, 390])
def test_a_submission_that_did_not_start_still_lists_what_sqe_sent_back(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = Host(page, dist)
        stopped = "附件《TRACE-review.pdf》读不到，这次没有开始审核，请检查附件后重新提交。"
        case.summary.update(round=completed_round(supplier_items=0, check_items=1), items_round=None, field_conclusion=None, field_conclusion_color=None)
        back = {"field_name": "17.5 供应商零件追溯说明", "file": "TRACE-review.pdf", "words": "请在交付追溯一栏补上文字说明后重新提交"}
        case.summary.update(voided={"cause": "returned"}, returned={"items": [back]})
        case.summary["submission"] = submission("q-3", "blocked", reason_code="attachment_unreadable", reason=stopped)
        case.open()
        card = control(page)
        # Why this submission did not start, as PPAP says it; what there is to fix is still what SQE wrote.
        expect(card.get_by_role("status")).to_have_text(stopped)
        box = card.get_by_role("group", name="退回的 1 项")
        expect(box).to_contain_text("17.5 供应商零件追溯说明")
        expect(box).to_contain_text("请在交付追溯一栏补上文字说明后重新提交")
        expect(actions(card)).to_have_text(["提交"])
        case.fits()
        case.checked()
    finally:
        page.close()


UNREADABLE = "暂时读不到飞书项目，请稍后再点。"


@pytest.mark.parametrize("mode", ["submit", "readonly"])
def test_feishu_project_not_readable_just_now_is_said_and_only_reading_again_is_offered(browser, dist, mode):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        normal = copy.deepcopy(case.summary) | {"round": None, "items_round": None, "field_conclusion": None, "field_conclusion_color": None}
        # PPAP could not read the conclusion or the workflow: it does not say a new submission can be made.
        case.summary = normal | {"mode": mode, "can_submit": False, "block": {"code": "meego_unavailable", "message": UNREADABLE}}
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
        case.summary = normal | {"mode": mode}
        card.get_by_role("button", name="刷新").click()
        expect(card.get_by_role("status")).to_have_text("将审核 3 份文件。" if mode == "submit" else "还没有提交过。")
        expect(actions(card)).to_have_text(["提交"] if mode == "submit" else [])
        assert not case.posts
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize(
    ("action", "status", "code", "own"),
    [
        ("提交", 409, "not_hand_in_node", "这一轮资料是从另一个节点提交的，请到那个节点里提交。"),
        ("提交", 409, "work_item_busy", "这个工作项正在处理另一次操作，请稍等几秒再点。"),
        ("提交", 400, "invalid_submission_request", "这次提交没有发出去，请刷新页面后再点「提交」。"),
        ("提交", 404, "meego_work_item_not_found", "找不到这个工作项，可能已被删除，或者你看不到它。"),
        ("放行", 400, "invalid_release_request", "这次放行没有发出去，请刷新页面后再点「放行」。"),
        ("放行", 409, "work_item_busy", "这个工作项正在处理另一次操作，请稍等几秒再点。"),
    ],
)
def test_a_refusal_is_said_in_ppaps_sentence_and_in_the_controls_own_words_only_without_one(browser, dist, action, status, code, own):
    page = host_page(browser, 1280)
    sent = []
    theirs = "PPAP 自己给的一句话。"

    def refuse(method, path, body):
        if method != "POST" or path not in (ITEM + "/submissions", ITEM + "/release"):
            return None
        sent.append(path)
        return status, {"error": code} | ({"message": theirs} if len(sent) > 1 else {})

    try:
        case = Host(page, dist)
        case.handlers.append(refuse)
        case.summary["can_release"] = True
        case.open()
        card = control(page)
        button = card.get_by_role("button", name=action, exact=True)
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
        expect(card.get_by_role("status")).to_have_text(NOT_MET)
        case.checked()
    finally:
        page.close()


# --- The review node: its owner confirms once; everyone else reads ------------------------------------------

REVIEW_NODE = "{ spaceId: 'space', workObjectId: 'story', workItemId: 17, nodeId: 'node_review' }"
FOR_SQE = "反应计划写的是「隔离」，请核对是否符合客户要求"
TRACE_FIELD = "17.5 供应商零件追溯说明"
WORDS = "请在交付追溯一栏补上文字说明后重新提交"
STALE = "递交之后文件改过，这一轮的结论已作废。只能不认可，把资料退回给供应商重新提交。"


def review_of(**extra):
    """GET …/review as the review node's owner reads it: two items wait for them, in two files."""
    return {
        "node_began_at": "2026-12-11T09:00:00Z",
        "round": {"id": "round-2", "number": 2, "conclusion": "待审核", "released": False},
        "overview": {"audited": 3, "pending": 2},
        "unaudited_fields": [{"name": "10.2 材料、性能试验结果", "count": 1}, {"name": "5. 采购件追溯性评审清单", "count": 2}],
        "items": [
            {"key": "2-S1", "number": "2-S1", "document": "控制计划", "file": "CP-A100.xlsx", "field_name": "7. 控制计划", "location": "工作表「控制计划」D12", "text": FOR_SQE},
            {"key": "2-S2", "number": "2-S2", "document": "零件追溯说明", "file": "TRACE.pdf", "field_name": TRACE_FIELD, "location": "第 1 页", "text": "交付追溯一栏只有图示，请判断是否足够"},
        ],
        "previous_rejected": [],
        "form": {
            "category": {"type": "select", "options": [{"label": "供应商原因", "value": "opt_supplier"}, {"label": "客户原因", "value": "opt_customer"}]},
            "deadline": True,
            "list": True,
            "fields": [{"field_key": "field_cp", "name": "7. 控制计划"}, {"field_key": "field_trace", "name": TRACE_FIELD}],
        },
        "review": None,
        "stale": False,
    } | extra


def at_review(page, dist, mode="confirm", **review):
    """The control in the review node after the hand-in: the round passed with two items for SQE."""
    case = Host(page, dist, context=REVIEW_NODE)
    case.summary.update(mode=mode, node={"id": "node_review", "state": "ongoing"}, can_submit=False, round=completed_round(supplier_items=0, check_items=2), items_round=None)
    case.summary.update(field_conclusion="待审核", field_conclusion_color="orange-1", review={"pending": 2, "decision": None, "state": None})
    case.summary["handin"] = {"state": "done", "reason": None, "node": {"key": "state_supply", "name": "PPAP资料递交"}}
    case.review = review_of(**review) if mode == "confirm" else None
    return case


def choices(card, number):
    return card.get_by_label(f"{number}的表态", exact=True)


def check_open_decisions(card, items):
    for item in items:
        group = choices(card, item["number"])
        expect(group).to_be_visible()
        for label in ("认可", "条件认可", "不认可"):
            option = group.get_by_role("radio", name=label, exact=True)
            expect(option).to_be_enabled()
            expect(option).not_to_be_checked()


def stance(card, name, label):
    choices(card, name).get_by_text(label, exact=True).click()


def result_box(card):
    return card.get_by_role("group", name="这一次的整体结果")


def confirm_button(card):
    return card.get_by_role("button", name=re.compile(r"^确认(评审|完全认可|条件认可|退回供应商)$"))


def sent_back(case):
    """PPAP rolled the hand-in node back in the reviewer's name: the review node is not started any more."""

    def confirm(body):
        case.summary.update(mode="readonly", node={"id": "node_review", "state": "unreached"}, field_conclusion=None, field_conclusion_color=None)
        case.summary.update(voided={"cause": "returned"}, review={"pending": 2, "decision": "rejected", "state": "returned"})
        return 200, {"review": {"decision": "rejected", "state": "returned", "reason": None}}

    case.confirm = confirm


def test_the_review_nodes_owner_takes_a_stance_on_every_item_and_a_rejection_needs_words_for_the_supplier(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = at_review(page, dist, previous_rejected=[{"text": "交付追溯一栏只有图示，请判断是否足够", "words": "上一轮写的话：请补文字说明"}])
        sent_back(case)
        case.open()
        card = control(page)
        # What PPAP audited and how much waits for this person; the review is read for this node.
        for fact in ("第 2 轮", "已审 3 份", "2 项待你判断"):
            expect(card.get_by_role("status")).to_contain_text(fact)
        expect(card.get_by_text("待审核", exact=True)).to_be_visible()
        case.check_node(ITEM + "/review", "node_review")
        assert case.count("GET", ITEM + "/items") == 0
        # Fields with files PPAP has no rules for stay the reviewer's to look at.
        unaudited = card.get_by_role("group", name="系统没审的栏")
        for field in case.review["unaudited_fields"]:
            expect(unaudited.get_by_text(f"{field['name']} · {field['count']} 份", exact=True)).to_be_visible()
        # What they sent back last time, as written then, with nothing said about whether it was fixed.
        history = card.get_by_role("button", name=re.compile("上一轮.*1 项"))
        expect(history).to_have_attribute("aria-expanded", "false")
        history.click()
        feedback = case.review["previous_rejected"][0]
        previous = card.get_by_role("listitem").filter(has_text=feedback["words"])
        expect(previous.get_by_text(feedback["text"], exact=True)).to_be_visible()
        expect(previous.get_by_text(feedback["words"])).to_be_visible()
        remaining = previous.inner_text().replace(feedback["text"], "").replace(feedback["words"], "")
        assert not re.search("已改|未改|改好", remaining)
        # Every item with its type, file, field, place and what is asked; no stance is chosen for them.
        box = card.get_by_role("group", name="待你表态的项")
        for item in case.review["items"]:
            expect(box.get_by_text(item["file"], exact=False)).to_be_visible()
            expect(box.get_by_text(item["field_name"], exact=False)).to_be_visible()
        first = box.get_by_role("listitem").filter(has_text=FOR_SQE)
        expect(first).to_contain_text("2-S1")
        expect(first).to_contain_text("工作表「控制计划」D12")
        check_open_decisions(box, case.review["items"])
        result = result_box(card)
        expect(result).not_to_contain_text(re.compile("完全认可|条件认可|不认可"))
        expect(result).to_contain_text("2 项没有表态")
        expect(confirm_button(card)).to_be_disabled()
        # One rejection settles the whole result, and the form says what confirming will then do.
        stance(card, "2-S2", "不认可")
        expect(result).to_contain_text("不认可")
        expect(confirm_button(card)).to_have_accessible_name("确认退回供应商")
        expect(result).to_contain_text("退回给供应商")
        expect(result).to_contain_text("1 项没有表态")
        expect(confirm_button(card)).to_be_disabled()
        stance(card, "2-S1", "认可")
        # An approval says nothing to the supplier; a rejection must.
        expect(box.get_by_role("textbox", name="2-S1：给供应商的话")).to_have_count(0)
        expect(result).to_contain_text("写一句给供应商")
        expect(confirm_button(card)).to_be_disabled()
        box.get_by_role("textbox", name="2-S2：给供应商的话").fill(WORDS)
        expect(confirm_button(card)).to_be_enabled()
        assert not case.confirmations
        confirm_button(card).click()
        eventually(page, lambda: len(case.confirmations) == 1)
        sent = case.confirmations[0]
        assert UUID.match(sent.pop("request_id"))
        assert sent == {
            "node_id": "node_review",
            "expected_round_id": "round-2",
            "expected_node_began_at": "2026-12-11T09:00:00Z",
            "items": [{"key": "2-S1", "stance": "approved"}, {"key": "2-S2", "stance": "rejected", "words": WORDS}],
            "added": [],
        }
        eventually(page, lambda: case.toasts() == [("success", "已退回给供应商")])
        # Sent back: the node now only says where the round stands.
        expect(card.get_by_role("status")).to_have_text("第 2 轮：SQE 已退回，等供应商重新提交。")
        expect(actions(card)).to_have_count(0)
        expect(card.get_by_role("radio")).to_have_count(0)
        assert len(case.confirms()) == 0
        case.fits()
        case.checked()
    finally:
        page.close()


def test_a_conditional_approval_asks_for_category_and_deadline_takes_an_added_item_and_retries_only_the_node(browser, dist):
    page = host_page(browser, 1280)
    case = None
    pending = {"decision": "conditional", "state": "node_pending", "reason": {"code": "conditions", "message": "「校验原材料、特殊工艺、模具放行状态」还在进行中"}}

    def confirm(body):
        if len(case.confirmations) == 1:
            case.summary["review"] = {"pending": 2, "decision": "conditional", "state": "node_pending"}
            return 200, {"review": pending}
        case.summary.update(mode="readonly", node={"id": "node_review", "state": "done"}, review={"pending": 2, "decision": "conditional", "state": "done"})
        return 200, {"review": {"decision": "conditional", "state": "done", "reason": None}}

    try:
        case = at_review(page, dist)
        case.confirm = confirm
        case.open()
        card = control(page)
        box = card.get_by_role("group", name="待你表态的项")
        result = result_box(card)
        stance(card, "2-S1", "条件认可")
        # Not known before every item has a stance: the next one could still be a rejection.
        expect(result).not_to_contain_text(re.compile("完全认可|条件认可|不认可"))
        expect(confirm_button(card)).to_be_disabled()
        stance(card, "2-S2", "认可")
        expect(result).to_contain_text("条件认可")
        expect(result).to_contain_text("条件认可清单")
        expect(result).to_contain_text("以你的身份")
        expect(confirm_button(card)).to_have_accessible_name("确认条件认可")
        # The customer's fields the space set up are asked for, only now.
        expect(result).to_contain_text("请选条件认可的分类。")
        expect(confirm_button(card)).to_be_disabled()
        card.get_by_role("radiogroup", name="条件认可的分类").get_by_text("供应商原因", exact=True).click()
        expect(result).to_contain_text("请填条件认可的截止日期。")
        deadline = card.get_by_label("截止日期", exact=True)
        deadline.fill("2027-01-10")
        expect(confirm_button(card)).to_be_enabled()
        deadline.clear()
        expect(confirm_button(card)).to_be_disabled()
        deadline.fill("2027-01-10")
        expect(confirm_button(card)).to_be_enabled()
        box.get_by_role("textbox", name="2-S1：给供应商的话").fill("下次变更时补")
        # An item of their own: what it is, optionally the field it is about, and a stance like any other.
        card.get_by_role("button", name="补一项").click()
        own = card.get_by_role("group", name="你补的第 1 项")
        expect(own.get_by_role("textbox", name="补的内容")).to_be_focused()
        expect(result).to_contain_text("自己补的那一项还没写内容。")
        expect(confirm_button(card)).to_be_disabled()
        own.get_by_role("textbox", name="补的内容").fill("控制计划的反应计划待下次变更时补充")
        expect(result).to_contain_text("1 项没有表态")
        own.get_by_label("所在的栏").select_option(label="7. 控制计划")
        stance(card, "你补的第 1 项", "条件认可")
        expect(confirm_button(card)).to_be_enabled()
        confirm_button(card).click()
        eventually(page, lambda: len(case.confirmations) == 1)
        sent = dict(case.confirmations[0])
        first_id = sent.pop("request_id")
        assert sent == {
            "node_id": "node_review",
            "expected_round_id": "round-2",
            "expected_node_began_at": "2026-12-11T09:00:00Z",
            "items": [{"key": "2-S1", "stance": "conditional", "words": "下次变更时补"}, {"key": "2-S2", "stance": "approved"}],
            "added": [{"text": "控制计划的反应计划待下次变更时补充", "stance": "conditional", "field_key": "field_cp"}],
            "category": "opt_supplier",
            "deadline": "2027-01-10",
        }
        # The result is written but the node's own condition holds it: said with the reason, and only the node is retried.
        expect(card.get_by_role("status")).to_have_text("评审结果（条件认可）已写入，但本节点还没完成：「校验原材料、特殊工艺、模具放行状态」还在进行中。条件满足后点「再试一次」，只完成本节点。")
        expect(actions(card)).to_have_text(["再试一次"])
        expect(card.get_by_role("radio")).to_have_count(0)
        card.get_by_role("button", name="再试一次").click()
        eventually(page, lambda: len(case.confirmations) == 2)
        assert case.confirmations[1]["expected_round_id"] == "round-2" and case.confirmations[1]["request_id"] != first_id
        expect(card.get_by_role("status")).to_have_text("第 2 轮：SQE 已确认，条件认可。")
        expect(actions(card)).to_have_count(0)
        eventually(page, lambda: case.toasts() == [("success", "已确认：条件认可")])
        case.checked()
    finally:
        page.close()


def test_a_review_left_with_its_node_not_completed_is_found_again_on_opening(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = at_review(page, dist, review={"decision": "approved", "state": "node_pending", "reason": {"code": "required", "message": "必填的「认可状态」还没填。"}})
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text("评审结果（完全认可）已写入，但本节点还没完成：必填的「认可状态」还没填。条件满足后点「再试一次」，只完成本节点。")
        expect(actions(card)).to_have_text(["再试一次"])
        card.get_by_role("button", name="再试一次").click()
        eventually(page, lambda: len(case.confirmations) == 1)
        assert set(case.confirmations[0]) == {"request_id", "node_id", "expected_round_id"}
        expect(card.get_by_role("status")).to_have_text("第 2 轮：SQE 已确认，完全认可。")
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("message", [None, "你不能修改「认可状态」，评审结果没有写入。"])
def test_a_confirmation_feishu_refused_to_write_says_why_above_the_form_to_fill_in_again(browser, dist, message):
    page = host_page(browser, 1280)
    try:
        case = at_review(page, dist, review={"decision": "approved", "state": "failed", "reason": {"code": "write_refused", "message": message}})
        case.open()
        card = control(page)
        # PPAP's sentence names the field; without one the control has its own words for the code.
        why = message or "飞书项目没有让 PPAP 写入评审结果，请确认你能编辑这些栏后再试。"
        expect(card.get_by_role("alert")).to_have_text(f"上一次确认没有做成：{why}")
        expect(card).not_to_contain_text("write_refused")
        # Nothing was decided: the form is there to be filled in and sent again.
        check_open_decisions(card, case.review["items"])
        expect(confirm_button(card)).to_be_disabled()
        case.checked()
    finally:
        page.close()


def test_a_round_with_nothing_to_judge_is_still_confirmed_by_a_person_as_a_full_approval(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = at_review(page, dist, items=[], overview={"audited": 1, "pending": 0}, unaudited_fields=[], input_files={"audited": ["控制计划.xlsx"], "references": ["图纸.pdf"]})
        case.summary.update(field_conclusion="符合", field_conclusion_color="green-1", review={"pending": 0, "decision": None, "state": None})
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text("第 2 轮已审 1 份文件，没有要你判断的项。")
        expect(card.get_by_role("group", name="系统没审的栏")).to_have_count(0)
        expect(card.get_by_role("group", name="待你表态的项")).to_have_count(0)
        expect(confirm_button(card)).to_be_enabled()
        expect(card.get_by_text("控制计划.xlsx", exact=True)).not_to_be_visible()
        card.get_by_text("本轮文件", exact=True).click()
        expect(card.get_by_text("控制计划.xlsx", exact=True)).to_be_visible()
        expect(card.get_by_text("仅用于比对", exact=True)).to_be_visible()
        expect(card.get_by_text("图纸.pdf", exact=True)).to_be_visible()
        result = result_box(card)
        expect(result).to_contain_text("完全认可")
        expect(result).to_contain_text("以你的身份")
        expect(confirm_button(card)).to_have_accessible_name("确认完全认可")
        # Nothing is done until the person clicks.
        expect(confirm_button(card)).to_be_enabled()
        assert not case.confirmations
        confirm_button(card).click()
        eventually(page, lambda: len(case.confirmations) == 1)
        sent = dict(case.confirmations[0])
        assert UUID.match(sent.pop("request_id")) and sent == {"node_id": "node_review", "expected_round_id": "round-2", "expected_node_began_at": "2026-12-11T09:00:00Z", "items": [], "added": []}
        expect(card.get_by_role("status")).to_have_text("第 2 轮：SQE 已确认，完全认可。")
        eventually(page, lambda: case.toasts() == [("success", "已确认：完全认可")])
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("width", [1280, 390])
def test_files_changed_after_the_hand_in_leave_only_a_rejection_with_one_sentence(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = at_review(page, dist, stale=True)
        case.summary.update(field_conclusion=None, field_conclusion_color=None, voided={"cause": "materials"}, materials={"count": 4, "changed": True})
        sent_back(case)
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text(STALE)
        # No approval of any kind to choose, and no items to go through: the round is no longer about these files.
        expect(card.get_by_role("radio")).to_have_count(0)
        expect(card.get_by_role("group", name="待你表态的项")).to_have_count(0)
        expect(card.get_by_role("button", name="补一项")).to_have_count(0)
        result = result_box(card)
        expect(result).to_contain_text("不认可")
        expect(result).to_contain_text("写一句话，告诉供应商为什么退回。")
        expect(confirm_button(card)).to_be_disabled()
        card.get_by_role("textbox", name="给供应商的话").fill("递交后文件有改动，请重新提交")
        expect(confirm_button(card)).to_be_enabled()
        confirm_button(card).click()
        eventually(page, lambda: len(case.confirmations) == 1)
        sent = dict(case.confirmations[0])
        assert UUID.match(sent.pop("request_id")) and sent == {
            "node_id": "node_review",
            "expected_round_id": "round-2",
            "expected_node_began_at": "2026-12-11T09:00:00Z",
            "note": "递交后文件有改动，请重新提交",
        }
        expect(card.get_by_role("status")).to_have_text("第 2 轮：SQE 已退回，等供应商重新提交。")
        case.fits()
        case.checked()
    finally:
        page.close()


def test_sqe_waits_for_the_native_node_without_signing_or_retrying_again(browser, dist):
    page = host_page(browser, 900)
    try:
        case = at_review(page, dist)
        outcome = {"decision": "approved", "state": "awaiting_node", "reason": None}

        def signed(_body):
            case.summary.update(mode="readonly", review={"pending": 2, **outcome})
            case.review["review"] = outcome
            return 200, {"review": outcome}

        case.confirm = signed
        case.open()
        card = control(page)
        for key in ("2-S1", "2-S2"):
            stance(card, key, "认可")
        confirm_button(card).click()
        expect(card.get_by_role("status")).to_have_text("本轮 SQE 决定为完全认可。飞书已记录 SQE 签字，评审节点仍在进行中。")
        expect(actions(card)).to_have_count(0)
        expect(card.get_by_role("radio")).to_have_count(0)
        assert len(case.confirmations) == 1
        case.checked()
    finally:
        page.close()


def test_a_lost_receipt_of_a_confirmation_is_read_back_and_asked_again_under_the_same_request(browser, dist):
    page = host_page(browser, 1280)
    case = None

    def lose(method, path, body):
        if method == "POST" and path == ITEM + "/review" and not case.confirmations:
            case.confirmations.append(body)
            return 0, "abort"
        return None

    try:
        case = at_review(page, dist)
        case.handlers.append(lose)
        case.open()
        card = control(page)
        stance(card, "2-S1", "认可")
        stance(card, "2-S2", "认可")
        confirm_button(card).click()
        # No receipt yet. The same id cannot be used to submit a different decision.
        expect(card.get_by_role("alert")).to_contain_text("原决定")
        expect(choices(card, "2-S1").get_by_role("radio", name="不认可", exact=True)).to_be_disabled()
        expect(card.get_by_role("button", name="补一项")).to_be_disabled()
        assert case.count("GET", ITEM + "/review") == 2
        for item in case.review["items"]:
            expect(choices(card, item["number"]).get_by_role("radio", name="认可", exact=True)).to_be_checked()
        confirm_button(card).click()
        eventually(page, lambda: len(case.confirmations) == 2)
        assert case.confirmations[0] == case.confirmations[1]
        expect(card.get_by_role("status")).to_have_text("第 2 轮：SQE 已确认，完全认可。")
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("problem", ["missing", "duplicate"])
def test_inconsistent_review_cannot_be_signed_and_can_be_refreshed(browser, dist, problem):
    page = host_page(browser, 720)
    try:
        case = at_review(page, dist)
        if problem == "missing":
            case.review["items"] = []
        else:
            case.review["items"][1]["key"] = case.review["items"][0]["key"]
        case.open()
        card = control(page)
        refresh = card.get_by_role("button", name="刷新")
        expect(refresh).to_be_visible()
        expect(confirm_button(card)).not_to_be_visible()
        case.review = review_of()
        refresh.click()
        check_open_decisions(card, case.review["items"])
        expect(confirm_button(card)).to_be_disabled()
        assert not case.confirmations
        case.checked()
    finally:
        page.close()


def test_items_that_changed_under_the_form_are_read_again_and_judged_anew(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = at_review(page, dist)
        case.confirm = lambda body: (409, {"error": "review_items_changed"})
        case.open()
        card = control(page)
        stance(card, "2-S1", "认可")
        stance(card, "2-S2", "认可")
        confirm_button(card).click()
        eventually(page, lambda: case.toasts() == [("error", "要判断的项有变化，已重新读取，请重新表态。")])
        eventually(page, lambda: case.count("GET", ITEM + "/review") == 2)
        expect(card.get_by_role("radio", checked=True)).to_have_count(0)
        expect(confirm_button(card)).to_be_disabled()
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("reply_lost", [False, True])
def test_reentered_review_node_clears_stances_even_if_the_round_is_the_same(browser, dist, reply_lost):
    page = host_page(browser, 900)
    try:
        case = at_review(page, dist)

        def changed(body):
            assert body["expected_node_began_at"] == case.review["node_began_at"]
            case.review["node_began_at"] = "2026-12-11T10:00:00Z"
            return (0, "abort") if reply_lost else (409, {"error": "review_visit_changed"})

        case.confirm = changed
        case.open()
        card = control(page)
        for key in ("2-S1", "2-S2"):
            stance(card, key, "认可")
        confirm_button(card).click()
        expect(card.get_by_role("alert")).to_have_text("评审节点已变化，请核对当前资料后重新决定。")
        expect(card.get_by_role("radio", checked=True)).to_have_count(0)
        expect(confirm_button(card)).to_be_disabled()
        assert len(case.confirmations) == 1
        case.checked()
    finally:
        page.close()


def test_review_form_can_refresh_after_a_missing_node_start(browser, dist):
    page = host_page(browser, 900)
    try:
        case = at_review(page, dist)
        visit = case.review["node_began_at"]
        case.review["node_began_at"] = None
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_contain_text("暂时无法核对这次评审节点的开始时间")
        expect(confirm_button(card)).to_have_count(0)
        case.review["node_began_at"] = visit
        card.get_by_role("button", name="刷新").click()
        expect(confirm_button(card)).to_be_disabled()
        assert not case.confirmations
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("told", ["by the summary", "by the review"])
def test_whoever_does_not_own_the_review_node_sees_the_conclusion_and_the_counts_only(browser, dist, told):
    page = host_page(browser, 1280)
    try:
        # PPAP says so in the summary; or it only turns out when the review is asked for.
        case = at_review(page, dist, mode="readonly" if told == "by the summary" else "confirm")
        case.review = None
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text("第 2 轮有 2 项待 SQE 判断。已递交，等评审节点的负责人确认。")
        expect(card.get_by_text("待审核", exact=True)).to_be_visible()
        # A number, never what PPAP wrote to SQE; nothing to click.
        expect(card).not_to_contain_text(FOR_SQE)
        expect(page.get_by_role("button")).to_have_count(0)
        expect(page.get_by_role("alert")).to_have_count(0)
        expect(card.get_by_role("radio")).to_have_count(0)
        expected = [("POST", "/integrations/meego/session"), ("GET", ITEM + "/summary")] + ([] if told == "by the summary" else [("GET", ITEM + "/review")])
        assert Counter(case.calls) == Counter(expected)
        case.fits()
        case.checked()
    finally:
        page.close()


def test_role_change_hides_private_review_until_manual_refresh(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = at_review(page, dist)
        case.open()
        card = control(page)
        stance(card, "2-S1", "认可")
        case.summary["mode"] = "readonly"
        reads = case.count("GET", ITEM + "/summary")
        change_field(page, "role_owners")
        expect(page.get_by_role("alert")).to_contain_text("角色已变更")
        expect(page.get_by_role("radio")).to_have_count(0)
        expect(page.get_by_text(FOR_SQE)).to_have_count(0)
        assert case.count("GET", ITEM + "/summary") == reads
        page.get_by_role("button", name="刷新").click()
        expect(card.get_by_role("status")).to_contain_text("等评审节点的负责人确认")
        expect(card).not_to_contain_text(FOR_SQE)
        assert case.count("POST", ITEM + "/review") == 0
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("summary_follows", [True, False])
def test_a_round_no_longer_open_for_confirming_turns_the_node_to_reading_without_asking_again(browser, dist, summary_follows):
    page = host_page(browser, 1280)
    case = None

    def closed(method, path, body):
        if method != "GET" or path != ITEM + "/review":
            return None
        # Sent back or voided by other means since the summary was read.
        if summary_follows:
            case.summary.update(mode="readonly", node={"id": "node_review", "state": "unreached"}, field_conclusion=None, field_conclusion_color=None, voided={"cause": "reopened"})
        return 409, {"error": "review_not_open", "message": "这一轮现在不能确认。"}

    try:
        page.clock.install()
        case = at_review(page, dist)
        case.handlers.append(closed)
        case.open()
        card = control(page)
        # The summary is read again and says where things stand; nothing offers to retry what would answer the same.
        text = "第 2 轮：递交节点被退回，等供应商重新提交。" if summary_follows else "第 2 轮有 2 项待 SQE 判断。已递交，等评审节点的负责人确认。"
        expect(card.get_by_role("status")).to_have_text(text)
        eventually(page, lambda: case.count("GET", ITEM + "/summary") == 2)
        expect(page.get_by_role("button")).to_have_count(0)
        expect(page.get_by_role("alert")).to_have_count(0)
        page.clock.run_for(6000)
        assert case.count("GET", ITEM + "/review") == 1 and case.count("GET", ITEM + "/summary") == 2
        assert case.toasts() == []
        case.checked()
    finally:
        page.close()


@pytest.mark.parametrize("submitted", [True, False])
def test_a_node_not_started_that_nobody_submits_from_says_so_and_where_the_round_stands(browser, dist, submitted):
    page = host_page(browser, 1280)
    try:
        case = at_review(page, dist, mode="readonly")
        # PPAP's sentence for the block speaks to whoever uploads and submits; in the review node nobody does.
        case.summary.update(node={"id": "node_review", "state": "unreached"}, handin=None, block={"code": "node_not_started", "message": NOT_STARTED})
        if submitted:
            case.summary.update(round=completed_round(supplier_items=3, check_items=2), field_conclusion="不符合", field_conclusion_color="red-1")
        else:
            case.summary.update(round=None, items_round=None, field_conclusion=None, field_conclusion_color=None, review=None)
        case.open()
        card = control(page)
        if submitted:
            expect(card.get_by_role("status")).to_have_text("本节点还没开始。第 2 轮需修改 3 处，有 2 项待 SQE 判断。预审没过，资料还在供应商手里。")
            expect(card.get_by_text("不符合", exact=True)).to_be_visible()
        else:
            expect(card.get_by_role("status")).to_have_text("本节点还没开始。")
            expect(card.get_by_text(re.compile(r"^(符合|不符合|待审核|人工放行)$"))).to_have_count(0)
        expect(card).not_to_contain_text("上传的文件不会保存")
        expect(page.get_by_role("button")).to_have_count(0)
        case.checked()
    finally:
        page.close()


def many_for_sqe(count=24):
    where = {"document": "控制计划", "field_name": "7. 控制计划"}
    return [
        where | {"key": f"2-S{n}", "number": f"2-S{n}", "file": f"CP-{(n - 1) // 6 + 1}.xlsx", "location": f"工作表「控制计划」D{n + 11}", "text": f"第 {n} 处：" + "请核对是否符合要求" * 6}
        for n in range(1, count + 1)
    ]


@pytest.mark.parametrize("width", [1440, 900])
def test_long_review_keeps_decision_and_confirmation_visible(browser, dist, width):
    page = host_page(browser, width)
    try:
        case = at_review(page, dist, items=many_for_sqe(), overview={"audited": 20, "pending": 24}, round={"number": 2, "conclusion": "人工放行", "released": True})
        page.set_viewport_size({"width": width, "height": 690})
        case.open()
        card = control(page)
        # Let through by a person: what did not pass waits for a stance with the rest.
        expect(card.get_by_role("status")).to_have_text("第 2 轮经人工放行递交，已审 20 份文件，预审没过的和待判断的共 24 项待你判断。")
        box = card.get_by_role("group", name="待你表态的项")
        for item in case.review["items"]:
            expect(choices(box, item["number"])).to_be_visible()

        # Only the part to read and decide scrolls; the line, the result and 「确认」 stay.
        body = page.locator(".ppap-review-body")
        assert body.evaluate("box => box.scrollHeight > box.clientHeight")
        assert body.evaluate("box => getComputedStyle(box).overscrollBehaviorY") in {"contain", "none"}
        body.evaluate("box => { box.scrollTop = box.scrollHeight; }")
        expect(card.get_by_role("button", name="补一项")).to_be_in_viewport()
        assert page.evaluate("document.scrollingElement.scrollTop") == 0
        expect(card.get_by_role("status")).to_be_in_viewport()
        expect(result_box(card)).to_be_in_viewport()
        expect(confirm_button(card)).to_be_in_viewport()
        expect(result_box(card)).to_contain_text("24 项没有表态")
        case.fits()
        case.checked()
    finally:
        page.close()


def test_mobile_review_keeps_the_result_and_confirmation_visible_with_long_feedback(browser, dist):
    page = host_page(browser, 390)
    try:
        case = at_review(page, dist, items=many_for_sqe(8), overview={"audited": 3, "pending": 8})
        case.open()
        card = control(page)
        expect(card.get_by_role("status")).to_have_text("第 2 轮已审 3 份文件，有 8 项待你判断。")
        box = card.get_by_role("group", name="待你表态的项")
        expect(box).to_contain_text("控制计划（CP-1.xlsx）")
        first = box.get_by_role("listitem").filter(has_text="2-S1")
        expect(first).to_contain_text(case.review["items"][0]["location"])
        expect(box.get_by_role("radio", checked=True)).to_have_count(0)
        bar = result_box(card)
        expect(bar).to_contain_text("8 项没有表态")
        button = confirm_button(card)
        expect(button).to_be_disabled()
        page.evaluate("window.scrollTo(0, 0)")
        expect(button).to_be_in_viewport(ratio=1)
        expect(bar).to_be_in_viewport(ratio=1)
        stance(card, "2-S1", "不认可")
        expect(bar).to_contain_text("不认可")
        expect(box.get_by_role("textbox", name="2-S1：给供应商的话")).to_be_visible()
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
    {"key": "ppap_conclusion", "name": "PPAP 审核结论", "state": "options_missing", "detail": "缺少选项「人工放行」。"},
    {"key": "ppap_opinion", "name": "PPAP 审核意见", "state": "missing", "detail": "还没有此字段。"},
    {"key": "ppap_checks", "name": "PPAP 核对项", "state": "missing", "detail": "还没有此字段。"},
]
CUSTOMERS = [
    {"code": "UAES", "name": "联合汽车电子", "types": [{"code": "U01", "name": "零件提交保证书"}, {"code": "U04", "name": "控制计划"}, {"code": "U05", "name": "过程流程图"}]},
    {"code": "NIO", "name": "蔚来", "types": [{"code": "N01", "name": "零件提交保证书"}, {"code": "N02", "name": "控制计划"}]},
]
KINDS = [{"code": "图纸", "name": "图纸"}]
CATALOG = [
    {"field_key": "att_psw", "name": "18. 零件提交保证书", "type": "attachment", "options": []},
    {"field_key": "att_pfd", "name": "5. 过程流程图", "type": "attachment", "options": []},
    {"field_key": "att_cp", "name": "7. 控制计划", "type": "attachment", "options": []},
    {"field_key": "att_design", "name": "1. 设计记录", "type": "attachment", "options": []},
    {"field_key": "att_change", "name": "2.1 工程更改附件", "type": "attachment", "options": []},
    {"field_key": "att_list", "name": "条件认可清单", "type": "attachment", "options": []},
    {"field_key": "sel_status", "name": "认可状态", "type": "select", "options": [{"label": "完全认可", "value": "o1"}, {"label": "条件认可", "value": "o2"}, {"label": "不认可", "value": "o3"}]},
    {"field_key": "sel_cat", "name": "条件认可分类", "type": "select", "options": [{"label": "供应商原因", "value": "c1"}]},
    {"field_key": "sel_back", "name": "是否退回", "type": "select", "options": [{"label": "是", "value": "y"}, {"label": "否", "value": "n"}]},
    {"field_key": "date_1", "name": "条件认可截止日期", "type": "date", "options": []},
]
REVIEW_FIELDS = {
    "approval_field_key": "sel_status",
    "approved_option": "o1",
    "conditional_option": "o2",
    "rejected_option": "o3",
    "category_field_key": "sel_cat",
    "deadline_field_key": "date_1",
    "list_field_key": "att_list",
}
NO_REVIEW_FIELDS = dict.fromkeys(REVIEW_FIELDS)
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
    "review_fields": REVIEW_FIELDS,
}
UAES_SETTINGS = {
    "customer": "UAES",
    "type_fields": [
        {"field_key": "att_psw", "type_code": "U01", "reference": False},
        {"field_key": "att_cp", "type_code": "U04", "reference": False},
        {"field_key": "att_pfd", "type_code": "U05", "reference": False},
        {"field_key": "att_design", "type_code": "图纸", "reference": True},
    ],
    "review_fields": REVIEW_FIELDS,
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
            "suggested": SUGGESTED if chosen else {"type_fields": {}, "review_fields": {}},
        }
        return 200, reply


def item(page, title):
    return page.get_by_role("listitem").filter(has=page.get_by_text(title, exact=True))


def choose(page, combobox, option):
    page.get_by_role("combobox", name=combobox).click()
    page.get_by_role("option", name=option).click()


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
    for field in ("控制计划的栏", "认可状态栏"):
        control = chosen(page, field)
        if editing:
            expect(control).to_be_visible()
        else:
            expect(control).to_have_count(0)


def local_problems(page):
    return page.locator('.configuration-lines[role="alert"]')


@pytest.mark.parametrize("lose_apply", [False, True])
def test_configuration_supplements_fields_and_saves_customer_attachments_and_review_targets(browser, dist, lose_apply):
    page = host_page(browser, 375)
    try:
        case = Host(page, dist)
        endpoint = Configuration([{"key": "parts", "name": "零件送审"}, {"key": "story", "name": "需求"}], lose_apply=lose_apply)
        case.handlers.append(endpoint)
        case.open("configuration")
        expect(page.get_by_role("heading", name="PPAP 预审设置")).to_be_visible()
        # Nothing set up yet: the first type is shown, never an empty choice.
        expect(chosen(page, "工作项类型")).to_contain_text("零件送审")
        assert [r.get("work_item_type_key") for r in endpoint.requests] == [None, "parts"]

        fields = item(page, "字段")
        expect(fields.get_by_text("待处理", exact=True)).to_be_visible()
        missing = fields.get_by_text("缺少「PPAP", exact=False)
        for field in ("PPAP 审核意见", "PPAP 核对项"):
            expect(missing).to_contain_text(field)
        expect(fields).to_contain_text("「PPAP 审核结论」缺少选项「人工放行」。")
        body = page.locator("body")
        expect(body).not_to_contain_text("意见表")
        expect(body).not_to_contain_text("轮次")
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
        for fact in ("审核标准", "文件", "评审结果", "保存"):
            expect(mapping).to_contain_text(fact, use_inner_text=True)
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
        for name, value in (("认可状态栏", "认可状态"), ("完全认可的选项", "完全认可"), ("条件认可的选项", "条件认可"), ("不认可的选项", "不认可")):
            expect(chosen(page, name)).to_contain_text(value)
        for name, value in (("条件认可分类栏", "条件认可分类"), ("条件认可截止日期栏", "条件认可截止日期"), ("条件认可清单栏", "条件认可清单")):
            expect(chosen(page, name)).to_contain_text(value)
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
        expect(mapping).to_contain_text("评审结果写到 4 个栏")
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


def test_configuration_opens_the_type_already_set_up_and_lists_what_is_left_to_do_in_feishu(browser, dist):
    page = host_page(browser, 1280)
    try:
        case = Host(page, dist)
        ready = [field | {"state": "ready"} for field in FIELDS]
        endpoint = Configuration([{"key": "parts", "name": "零件送审"}, {"key": "story", "name": "需求"}], fields=ready)
        endpoint.settings["story"] = {
            "customer": "NIO",
            "type_fields": [{"field_key": "att_cp", "type_code": "N02", "reference": False}, {"field_key": "att_change", "type_code": "图纸", "reference": True}],
            "review_fields": NO_REVIEW_FIELDS,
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
        expect(mapping).to_contain_text("不写进栏")
        expect(mapping.get_by_text("已配置", exact=True)).to_be_visible()
        expect(item(page, "字段").get_by_text("已完成", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="补齐字段")).to_have_count(0)
        guide = page.get_by_text("查看原生配置说明", exact=True)
        request_count = len(endpoint.requests)
        native = page.get_by_role("region", name="原生流程与权限")
        expect(native).to_contain_text("无法核实", use_inner_text=True)
        warning = native.get_by_text("旧结论", exact=False)
        expect(warning).to_be_hidden()
        guide.focus()
        guide.press("Enter")
        # Check access to the guidance. Whether the tenant actually enforces it needs the native roles.
        expect(warning).to_be_visible()
        for topic in ("PPAP 预审", "PPAP 审核结论", "PPAP 核对项", "人工放行", "解锁", "编辑权限", "查看权限"):
            expect(native).to_contain_text(topic, use_inner_text=True)
        guide.press("Space")
        expect(warning).to_be_hidden()
        assert len(endpoint.requests) == request_count

        # Saved mappings take precedence over suggestions and survive cancellation.
        mapping.get_by_role("button", name="修改").click()
        check_mapping_access(page, editing=True)
        expect(page.get_by_text(PREFILLED)).to_have_count(0)
        expect(page.get_by_text("预填", exact=True)).to_have_count(0)
        expect(chosen(page, "控制计划的栏")).to_contain_text("7. 控制计划")
        expect(chosen(page, "零件提交保证书的栏")).not_to_contain_text("18. 零件提交保证书")
        expect(chosen(page, "图纸（只用来比对）的栏")).to_contain_text("2.1 工程更改附件")
        expect(chosen(page, "认可状态栏")).to_contain_text("选单选栏；留空则不写")
        # The three results are options of the status field: without it there is nothing to choose from.
        expect(chosen(page, "完全认可的选项")).to_have_attribute("aria-disabled", "true")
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
        saved["review_fields"].update(approved_option="retired", deadline_field_key="sel_back")
        endpoint.settings["parts"] = saved
        case.handlers.append(endpoint)
        case.open("configuration")
        mapping = item(page, "审核标准与字段")
        expect(mapping.get_by_text("待处理", exact=True)).to_be_visible()
        mapping.get_by_role("button", name="修改").click()
        expect(local_problems(page)).to_contain_text("当前可选栏里没有原来选的栏")
        expect(local_problems(page)).to_contain_text("「完全认可」原来对应的选项当前不可用")
        expect(local_problems(page)).to_contain_text("「是否退回」的字段类型不适用")
        expect(chosen(page, "完全认可的选项")).to_contain_text("原选择当前不可用")
        pick(page, "完全认可的选项", "完全认可")
        expect(mapping.get_by_role("button", name="保存")).to_be_disabled()
        mapping.get_by_role("button", name="取消").click()
        assert not endpoint.saves()
        mapping.get_by_role("button", name="修改").click()
        expect(chosen(page, "完全认可的选项")).to_contain_text("原选择当前不可用")
        pick(page, "零件提交保证书的栏", "18. 零件提交保证书")
        pick(page, "完全认可的选项", "完全认可")
        pick(page, "条件认可截止日期栏", "条件认可截止日期")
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
        pick(page, "条件认可截止日期栏", "不选（不写这一项）")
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
        expect(chosen(page, "条件认可截止日期栏")).to_contain_text("选日期栏；留空则不写")
        endpoint.allowance = "none"
        page.clock.fast_forward(5100)
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(page.get_by_text("尚未批准整空间用点。", exact=False)).to_be_visible()
        expect(page.get_by_text("本页无法核实节点表单", exact=False)).to_be_visible()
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
        endpoint.settings["story"] = {"customer": "UAES", "type_fields": [], "review_fields": NO_REVIEW_FIELDS, "updated_by": "空间管理员王五", "updated_at": "2026-12-09T10:00:00Z"}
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


def test_configuration_shows_a_refused_save_as_ppap_says_it_and_saves_with_no_review_fields(browser, dist):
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
        endpoint.refuse = (409, {"error": "approval_options_invalid"})
        save.click()
        refusal_message = page.get_by_text("认可状态的三个选项要各不相同，并且都是这个栏里的选项。")
        expect(refusal_message).to_be_visible()
        # Changing anything takes the refusal away. Two results on one option is said before anything is sent.
        pick(page, "条件认可的选项", "完全认可")
        expect(refusal_message).to_have_count(0)
        expect(local_problems(page)).to_contain_text("「完全认可」和「条件认可」选了同一个选项，三种结果要各用一个。")
        expect(save).to_be_disabled()
        # Every review row left empty is allowed: confirming then only completes or returns the node.
        for name in ("认可状态栏", "条件认可分类栏", "条件认可截止日期栏", "条件认可清单栏"):
            pick(page, name, "不选（不写这一项）")
        expect(local_problems(page)).to_have_count(0)
        expect(chosen(page, "完全认可的选项")).to_have_attribute("aria-disabled", "true")
        save.click()
        eventually(page, lambda: case.toasts() == [("success", "已保存")])
        assert len(endpoint.saves()) == 3
        assert endpoint.saves()[-1] == UAES_SETTINGS | {"review_fields": NO_REVIEW_FIELDS}
        check_mapping_access(page, editing=False)
        expect(mapping).to_contain_text("不写进栏")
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


@pytest.mark.parametrize("view", ["submit", "review", "page", "configuration"])
def test_resize_inside_the_same_web_host_keeps_actions_and_input(browser, dist, view):
    page = host_page(browser, 1440)
    try:
        case = at_review(page, dist) if view == "review" else Host(page, dist)
        if view == "page":
            plan = Plan(case)
            case.handlers.append(plan)
        if view == "configuration":
            case.handlers.append(Configuration([{"key": "parts", "name": "零件送审"}]))
        case.open(view if view in ("page", "configuration") else "control")
        if view == "configuration":
            pick(page, "审核标准", "联合汽车电子")
        target = {
            "review": page.get_by_text(FOR_SQE, exact=True),
            "submit": page.get_by_text("2-1", exact=True),
            "configuration": chosen(page, "控制计划的栏"),
            "page": approval_for(page.get_by_role("region", name="等待批准"), "支架总成 PPAP").get_by_role("button", name="只批准这一次"),
        }[view]
        expect(target).to_be_visible()
        if view == "review":
            card = control(page)
            stance(card, "2-S1", "认可")
            stance(card, "2-S2", "不认可")
            words = card.get_by_role("textbox", name="2-S2：给供应商的话")
            words.fill(WORDS)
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
            if view == "review":
                expect(words).to_be_focused()
                expect(words).to_have_value(WORDS)
                expect(words).to_be_in_viewport(ratio=1)
                expect(card.get_by_role("button", name="确认退回供应商")).to_be_enabled()
                group = choices(card, "2-S2")
                expect(group.get_by_role("radio", name="不认可", exact=True)).to_be_checked()
                for label in ("认可", "条件认可", "不认可"):
                    choice = group.get_by_text(label, exact=True)
                    expect(choice).to_be_in_viewport(ratio=1)
                    assert choice.evaluate("el => el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight")
        if view == "page":
            assert not plan.sent
        assert not case.confirmations and not case.posts
        case.checked()
    finally:
        page.close()
