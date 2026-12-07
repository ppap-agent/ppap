"""Controlled login interleavings through the product UI and HTTP boundary."""

import re
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from .conftest import ROUND, TASK, WEB, round_report_routes, route_api_address

PRINCIPAL = {
    "user_id": "access-test-user",
    "tenant_id": "access-test-tenant",
    "membership": "member",
    "display_name": "登录恢复测试",
    "identity": {"provider": "feishu", "app_id": "test-app", "tenant_key": "test-tenant", "subject": "test-user"},
}


FEISHU_CLIENT = "Feishu/7.0 PPAP-access-test"


@pytest.fixture
def page():
    yield from _page(FEISHU_CLIENT)


@pytest.fixture
def browser_page():
    # In an ordinary browser the product shows the account menu with sign-out; inside Feishu it does not.
    yield from _page(None)


def _page(user_agent):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(user_agent=user_agent) if user_agent else browser.new_context()
        page = context.new_page()
        route_api_address(page)
        page.route("**/api/**", lambda route: route.fulfill(status=404, json={"error": "unexpected_test_request"}))
        page.route("**/api/audit-customers/default", lambda route: route.fulfill(json={"customer_preference": None, "revision": 0}))
        yield page
        context.close()
        browser.close()


def expect_login_returns_to(link, address):
    """The sign-in link carries the current address, encoded like encodeURIComponent."""
    expect(link).to_have_attribute("href", re.compile(r"[?&]return_to=" + re.escape(quote(address, safe="!*'()")) + "(&|$)"))


def login_config(page, login="feishu"):
    page.route("**/api/public-config", lambda route: route.fulfill(json={"api_url": WEB + "/api", "profile": "isolated-dev", "login": login, "feishu_app_id": "test-app"}))


def test_customer_catalog_refresh_keeps_the_restored_task_and_file_selection(page):
    login_config(page)
    page.route("**/api/me", lambda route: route.fulfill(json=PRINCIPAL))
    page.route("**/api/audit-tasks?*", lambda route: route.fulfill(json={"tasks": [], "next_offset": None}))
    task = {
        "id": "original-task",
        "number": "PPAP-20261019-001",
        "creator": {"name": "示例用户", "mine": True},
        "state": "pending_confirm",
        "created_at": "2026-10-19T00:00:00Z",
        "updated_at": "2026-10-19T00:00:00Z",
        "source_draft_id": "original-task",
        "round_id": None,
        "customer_preference": None,
        "completion_reason": None,
        "estimated_points": 0,
        "input_revision": 0,
        "files": [
            {
                "file": {
                    "id": "version-one",
                    "file_id": "file-one",
                    "original_filename": "控制计划.xlsx",
                    "byte_size": 32,
                    "content_type": "application/octet-stream",
                    "status": "ready",
                    "sha256": None,
                },
                "selection": "selected",
                "removal_reason": None,
                "validation_id": "validation-one",
                "validation": {"state": "valid", "reasons": []},
                "match": {
                    "state": "unmatched",
                    "metadata": {"customer": None, "model": None, "part": None, "part_number": None},
                    "document_type": "控制计划",
                    "rule": None,
                    "gaps": [],
                },
            }
        ],
    }
    page.route("**/api/audit-tasks/original-task", lambda route: route.fulfill(json=task))
    reads = []

    # The page also reads the register for coverage; only reads after an explicit picker refresh return the new customer.
    refreshed = []

    def catalog(route):
        reads.append(route.request.method)
        customers = [{"customer_id": "customer-new", "name": "新客户", "key": "新客户", "coverage": None}] if len(refreshed) > 1 else []
        route.fulfill(json={"customers": customers, "unregistered": [], "type_names": {}})

    page.route("**/api/audit-customers", catalog)
    page.goto(WEB + "/audit?task=original-task")
    # A task from before every task named its customer goes back to the upload page to choose one.
    page.get_by_role("button", name="上一步", exact=True).click()
    customer_picker = page.get_by_role("combobox", name="审核客户", exact=True)
    expect(customer_picker).to_be_visible()
    before = len(reads)
    refreshed.append(1)
    with page.expect_response(lambda response: response.url.endswith("/api/audit-customers")):
        customer_picker.click()
    expect(page.get_by_role("option", name="新客户", exact=True)).to_have_count(0)
    assert len(reads) > before and set(reads) == {"GET"}
    page.keyboard.press("Escape")
    refreshed.append(1)
    with page.expect_response(lambda response: response.url.endswith("/api/audit-customers")):
        customer_picker.click()
    page.get_by_role("option", name="新客户", exact=True).click()
    # The upload page keeps the restored task's files and their selection beside the customer choice.
    expect(page.get_by_role("checkbox", name="选择 控制计划.xlsx", exact=True)).to_be_checked()
    expect(customer_picker).to_contain_text("新客户")
    expect(page).to_have_url(WEB + "/tasks/original-task")
    assert set(reads) == {"GET"}

    expect(page.get_by_role("button", name="模板库", exact=True)).to_be_visible()


def test_disabled_login_has_no_dead_authorization_link_and_can_recheck_configuration(page):
    login_config(page, "disabled")
    page.route("**/api/me", lambda route: route.fulfill(status=401, json={"error": "unauthenticated"}))
    page.goto(WEB + "/files?archiveDoc=access-test")
    expect(page.get_by_text("当前无法使用飞书登录，请稍后重试。")).to_be_visible()
    expect(page.get_by_role("link", name="使用飞书登录")).to_have_count(0)
    login_config(page)
    page.get_by_role("button", name="重试").click()
    link = page.get_by_role("link", name="使用飞书登录")
    expect(link).to_be_visible()
    address = urlsplit(link.get_attribute("href"))
    assert address.path == "/api/login/feishu"
    expect_login_returns_to(link, WEB + "/files?archiveDoc=access-test")


def test_initial_anonymous_probe_does_not_discard_a_successful_host_login(page):
    login_config(page)
    page.route("**/api/me", lambda route: route.fulfill(status=401, json={"error": "unauthenticated"}))
    page.add_init_script("window.__PPAP_FEISHU_HOST__ = {login: async () => 'controlled-host-code'}")
    codes = []

    def host_login(route):
        codes.append(route.request.post_data_json)
        route.fulfill(json=PRINCIPAL)

    page.route("**/api/login/feishu/host", host_login)
    page.goto(WEB + "/tasks/new")
    expect(page.get_by_role("navigation", name="产品导航", exact=True)).to_be_visible()
    expect(page.get_by_role("heading", name="登录 PPAP Audit")).to_have_count(0)
    assert codes == [{"code": "controlled-host-code"}]


def test_disabled_new_login_does_not_revoke_an_existing_authenticated_session(page):
    login_config(page, "disabled")
    page.route("**/api/me", lambda route: route.fulfill(json=PRINCIPAL))
    page.goto(WEB + "/tasks/new")
    expect(page.get_by_role("navigation", name="产品导航", exact=True)).to_be_visible()
    expect(page.get_by_role("link", name="使用飞书登录")).to_have_count(0)


def test_a_business_401_still_hides_the_authenticated_product_without_restarting_host_login(page):
    login_config(page)
    page.route("**/api/me", lambda route: route.fulfill(json=PRINCIPAL))
    # A further page of tasks gives the task rail an explicit business read to start.
    page.route("**/api/audit-tasks?*", lambda route: route.fulfill(json={"tasks": [], "next_offset": 50}))
    page.add_init_script("window.__PPAP_FEISHU_HOST__ = {login: async () => 'must-not-request'}")
    host_posts = []
    page.route("**/api/login/feishu/host", lambda route: (host_posts.append(route.request.url), route.fulfill(json=PRINCIPAL)))
    page.goto(WEB + "/tasks/new")
    expect(page.get_by_role("navigation", name="产品导航", exact=True)).to_be_visible()
    # A new audit starts with the task list folded.
    page.get_by_role("button", name="展开审核任务", exact=True).click()
    more = page.get_by_role("navigation", name="审核任务列表", exact=True).get_by_role("button", name="加载更多任务", exact=True)
    expect(more).to_be_enabled()
    before = page.url
    page.route("**/api/audit-tasks?*", lambda route: route.fulfill(status=401, json={"error": "unauthenticated"}))
    more.click()
    expect(page.get_by_role("heading", name="登录 PPAP Audit")).to_be_visible()
    expect(page.get_by_role("navigation", name="产品导航", exact=True)).to_have_count(0)
    expect(page.get_by_role("link", name="使用飞书登录")).to_be_visible()
    assert page.url == before
    assert host_posts == []


@pytest.mark.parametrize(
    ("reason", "message"),
    [
        ("tenant_not_allowed", "当前企业尚未开通此审核服务，请切换飞书账号或联系管理员。"),
        ("untrusted-provider-text", "飞书登录未完成，请重新登录。"),
    ],
)
@pytest.mark.parametrize(
    "path,canonical",
    [("/audit?report=frozen-report", "/tasks/original-task?report=frozen-report#original-clause")],
)
def test_authorization_failure_keeps_task_and_requires_an_explicit_new_login(page, reason, message, path, canonical):
    login_config(page)
    page.route("**/api/me", lambda route: route.fulfill(status=401, json={"error": "unauthenticated"}))
    page.add_init_script("window.__PPAP_FEISHU_HOST__ = {login: async () => 'must-not-request'}")
    host_posts = []
    page.route("**/api/login/feishu/host", lambda route: (host_posts.append(route.request.url), route.fulfill(json=PRINCIPAL)))
    page.goto(WEB + path + "&task=original-task&auth_error=" + reason + "#original-clause")
    expect(page.get_by_role("alert")).to_contain_text(message)
    expect(page).to_have_url(WEB + canonical)
    link = page.get_by_role("link", name="使用飞书登录")
    expect(link).to_be_visible()
    expect_login_returns_to(link, WEB + canonical)
    page.get_by_role("button", name="重试").click()
    expect(page.get_by_role("alert")).to_contain_text(message)
    assert host_posts == []


def test_native_usage_and_logout_keep_the_task_report_address(browser_page):
    page = browser_page
    page.set_viewport_size({"width": 1280, "height": 720})
    login_config(page)
    page.route("**/api/me", lambda route: route.fulfill(json=PRINCIPAL))
    page.route("**/api/audit-customers", lambda route: route.fulfill(json={"customers": [], "unregistered": [], "type_names": {}}))
    page.route("**/api/audit-tasks?*", lambda route: route.fulfill(json={"tasks": [], "next_offset": None}))
    logged_out = []

    def logout(route):
        logged_out.append(route.request.method)
        route.fulfill(json={"ok": True})

    page.route("**/api/logout", logout)
    page.goto(WEB + "/audit?task=original-task&report=frozen-report#original-clause")
    account = page.get_by_role("button", name="登录恢复测试，账号菜单")
    expect(account).to_be_visible()
    expect(page).to_have_url(WEB + "/tasks/original-task?report=frozen-report#original-clause")
    account.click()
    # Usage is reached from the product navigation only; the account menu holds the person's receipts and sign-out.
    expect(page.get_by_role("menuitem", name="退出登录")).to_be_visible()
    expect(page.get_by_role("menuitem")).to_have_text(["我的回执", "退出登录"])
    page.keyboard.press("Escape")
    page.get_by_role("navigation", name="产品导航", exact=True).get_by_role("button", name="用量记录", exact=True).click()
    expect(page.get_by_role("heading", name="用量记录", exact=True)).to_be_visible()
    expect(page).to_have_url(re.compile(r"/usage#original-clause$"))
    address = urlsplit(page.url)
    assert address.path == "/usage"
    assert parse_qs(address.query) == {}
    assert address.fragment == "original-clause"
    page.get_by_role("button", name="PPAP Audit", exact=True).click()
    expect(page).to_have_url(WEB + "/tasks/original-task?report=frozen-report#original-clause")
    account.click()
    page.get_by_role("menuitem", name="退出登录").click()
    expect(page.get_by_role("heading", name="登录 PPAP Audit")).to_be_visible()
    assert logged_out == ["POST"]
    expect(account).to_have_count(0)
    link = page.get_by_role("link", name="使用飞书登录")
    expect(page).to_have_url(WEB + "/tasks/original-task?report=frozen-report#original-clause")
    expect_login_returns_to(link, WEB + "/tasks/original-task?report=frozen-report#original-clause")


def test_meego_work_item_link_prepares_exact_attachments_without_starting_an_audit(browser_page):
    page = browser_page
    login_config(page)
    page.route("**/api/me", lambda route: route.fulfill(json=PRINCIPAL))
    discovery = "/api/integrations/meego/work-items/supplier/story/73/web-intake"
    imported = []
    commands = []
    ready = False

    def work_item(route):
        nonlocal ready
        if route.request.method == "GET":
            return route.fulfill(
                json={
                    "name": "供应商交付",
                    "work_item_url": "https://project.feishu.cn/supplier/story/detail/73",
                    "files": [{"uid": "original-uid", "name": "控制计划.xlsx", "size": "12 KB"}],
                    "task_id": None,
                }
            )
        imported.append(route.request.post_data_json)
        status = "ready" if ready else "staging"
        return route.fulfill(
            status=201 if ready else 202,
            json={"file_id": "exact-file", "id": "exact-version", "original_filename": "控制计划.xlsx", "content_type": "application/octet-stream", "byte_size": 12, "sha256": None, "status": status},
        )

    def mutations(route):
        if route.request.method == "POST":
            commands.append(route.request.url)
        return route.fulfill(status=404, json={"error": "not_used"})

    page.route("**" + discovery, work_item)
    page.route("**/api/audit-tasks**", mutations)
    target = WEB + "/tasks/new?meegoWorkItem=supplier%2Fstory%2F73"
    page.goto(target)
    pane = page.get_by_role("region", name="飞书工作项资料")
    expect(pane.get_by_role("heading", name="供应商交付")).to_be_visible()
    expect(page.get_by_role("button", name="选择本地文件", exact=True)).to_have_count(0)
    pane.get_by_role("button", name="使用所选 1 份资料").click()
    expect(pane.get_by_text("控制计划.xlsx。已接收的会保留", exact=False)).to_be_visible()
    ready = True
    pane.get_by_role("button", name="使用所选 1 份资料").click()
    expect(pane.get_by_text("已接收 1 份。请在下方核对", exact=False)).to_be_visible()
    assert imported == [{"uid": "original-uid"}, {"uid": "original-uid"}]
    assert commands == []


def test_meego_web_can_reselect_same_name_replacement_on_the_existing_task(browser_page):
    page = browser_page
    login_config(page)
    page.route("**/api/me", lambda route: route.fulfill(json=PRINCIPAL))
    name = "控制计划.xlsx"
    original = {"id": "old-version", "file_id": "old-file", "original_filename": name, "byte_size": 32, "content_type": "application/octet-stream", "status": "ready", "sha256": None}
    work_item = "https://project.feishu.cn/supplier/story/detail/73"
    task = {
        "id": TASK,
        "number": "PPAP-20261019-001",
        "creator": {"name": "发起人", "mine": True},
        "state": "pending_confirm",
        "created_at": "2026-10-19T00:00:00Z",
        "updated_at": "2026-10-19T00:00:00Z",
        "source_draft_id": TASK,
        "source": {"kind": "meego_work_item", "url": work_item},
        "round_id": None,
        "customer_preference": "UAES",
        "completion_reason": None,
        "estimated_points": 0,
        "input_revision": 0,
        "files": [
            {
                "file": original,
                "selection": "selected",
                "validation_id": "validation-old",
                "validation": {"state": "valid", "reasons": []},
                "match": {"state": "unmatched", "gaps": [], "rule": None, "document_type": "控制计划", "metadata": {"customer": None, "model": None, "part": None, "part_number": None}},
            }
        ],
    }
    imported = []
    commands = []
    page.route(
        "**/api/audit-customers", lambda route: route.fulfill(json={"customers": [{"customer_id": "uaes", "key": "UAES", "name": "UAES", "coverage": None}], "unregistered": [], "type_names": {}})
    )

    def audit_tasks(route):
        if route.request.method == "POST":
            commands.append(route.request.post_data_json)
            return route.fulfill(status=409, json={"error": "test_unexpected_write"})
        return route.fulfill(json=task)

    def attachment(route):
        if route.request.method == "POST":
            imported.append(route.request.post_data_json)
            return route.fulfill(status=201, json={**original, "id": "new-version", "file_id": "new-file"})
        return route.fulfill(
            json={"name": "交付批次", "work_item_url": work_item, "task_id": TASK, "files": [{"uid": "new-uid", "name": name, "size": "12 KB"}], "saved_versions": {"old-version": "old-uid"}}
        )

    def validate(route):
        body = route.request.post_data_json
        return route.fulfill(
            json={
                "id": body["request_id"],
                "source_file_id": body["source_file_id"],
                "source_file_version_id": body["source_file_version_id"],
                "status": "succeeded",
                "result": {"state": "valid", "reasons": []},
            }
        )

    page.route("**/api/files/new-file/versions/new-version/validation", lambda route: route.fulfill(json={"validation": None}))
    page.route("**/api/file-validations", validate)
    page.route("**/api/audit-tasks", audit_tasks)
    page.route(f"**/api/audit-tasks/{TASK}", audit_tasks)
    page.route(f"**/api/integrations/meego/tasks/{TASK}/web-materials", attachment)
    page.goto(f"{WEB}/tasks/{TASK}")
    next_step = page.get_by_role("button", name="重新选择飞书资料", exact=True)
    expect(next_step).to_be_visible()
    next_step.click()
    pane = page.get_by_role("region", name="飞书工作项资料")
    expect(pane.get_by_role("heading", name="交付批次")).to_be_visible()
    expect(page.get_by_role("button", name="选择本地文件", exact=True)).to_have_count(0)
    pane.get_by_role("button", name="使用所选 1 份资料").click()
    expect(page.get_by_text("该附件已不在当前飞书工作项", exact=False)).to_be_visible()
    expect(page.get_by_role("checkbox", name=f"选择 {name}", exact=True)).to_be_checked()
    expect(page).to_have_url(f"{WEB}/tasks/{TASK}")
    assert imported == [{"uid": "new-uid"}]
    assert not commands


@pytest.mark.parametrize("keep_replacement", [True, False])
def test_meego_reaudit_chooses_current_attachment_without_local_upload(browser_page, keep_replacement):
    page = browser_page
    login_config(page)
    page.route("**/api/me", lambda route: route.fulfill(json=PRINCIPAL))
    page.route(
        "**/api/audit-customers", lambda route: route.fulfill(json={"customers": [{"customer_id": "uaes", "key": "UAES", "name": "UAES", "coverage": None}], "unregistered": [], "type_names": {}})
    )
    source = f"/api/integrations/meego/rounds/{ROUND}/web-materials"
    imports, starts = [], []
    original = {
        "id": "previous-version",
        "file_id": "previous-file",
        "original_filename": "控制计划.xlsx",
        "byte_size": 32,
        "content_type": "application/octet-stream",
        "status": "ready",
        "sha256": None,
    }
    replacement = {**original, "id": "replacement-version", "file_id": "replacement-file"}
    extra = {**original, "id": "extra-version", "file_id": "extra-file", "original_filename": "检验报告.xlsx"}
    page.route(
        f"**/api/rounds/{ROUND}/reaudit-inputs",
        lambda route: route.fulfill(
            json={
                "predecessor_id": ROUND,
                "customer_preference": "UAES",
                "source": {"kind": "meego_work_item"},
                "files": [{"file": original, "selection": "selected", "removal_reason": None, "validation_id": "previous-validation", "validation": {"state": "valid", "reasons": []}, "match": None}],
            }
        ),
    )

    def inventory(route):
        if route.request.method == "POST":
            imports.append(route.request.post_data_json)
            return route.fulfill(status=201, json=replacement if imports[-1]["uid"] == "replacement-uid" else extra)
        return route.fulfill(
            json={
                "name": "供应商补件",
                "work_item_url": "https://project.feishu.cn/supplier/story/detail/73",
                "task_id": None,
                "files": [
                    {"uid": "replacement-uid", "name": original["original_filename"], "size": "12 KB"},
                    {"uid": "extra-uid", "name": extra["original_filename"], "size": "12 KB"},
                ],
                "saved_versions": {original["id"]: "previous-uid"},
            }
        )

    def prep(route):
        body = route.request.post_data_json
        identity = body.get("request_id") or route.request.url.split("/")[-1]
        return route.fulfill(json={"id": identity, "status": "open", "task_id": None, "upload_preparation": body["upload_preparation"], "preparation_revision": body.get("expected_revision", -1) + 1})

    def validate(route):
        body = route.request.post_data_json
        return route.fulfill(
            json={
                "id": body["request_id"],
                "source_file_id": body["source_file_id"],
                "source_file_version_id": body["source_file_version_id"],
                "status": "succeeded",
                "result": {"state": "valid", "reasons": []},
            }
        )

    def tasks(route):
        if route.request.method == "POST":
            starts.append(route.request.post_data_json)
        return route.fulfill(status=409, json={"error": "test_stop_before_recognition"})

    page.route("**" + source, inventory)
    page.route("**/api/drafts", prep)
    page.route("**/api/drafts/*", prep)
    page.route("**/api/audit-tasks", tasks)
    for file in (replacement, extra):
        page.route(f"**/api/files/{file['file_id']}/versions/{file['id']}/validation", lambda route: route.fulfill(json={"validation": None}))
    page.route("**/api/file-validations", validate)
    page.goto(f"{WEB}/tasks/new?fromRound={ROUND}")
    materials = page.get_by_role("region", name="飞书工作项资料")
    expect(materials.get_by_role("heading", name="供应商补件")).to_be_visible()
    expect(page.get_by_role("button", name="选择本地文件", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="开始识别", exact=True)).to_be_disabled()
    current = materials.get_by_role("checkbox", name=re.compile("控制计划"))
    expect(current).not_to_be_checked()
    current.check()
    materials.get_by_role("button", name="使用所选 1 份资料").click()
    expect(page.get_by_role("button", name="开始识别", exact=True)).to_be_enabled()
    assert imports == [{"uid": "replacement-uid"}] and starts == []
    materials.get_by_role("button", name="调整工作项附件").click()
    expect(current).to_be_checked()
    if not keep_replacement:
        current.uncheck()
    materials.get_by_role("checkbox", name=re.compile("检验报告")).check()
    materials.get_by_role("button", name=f"使用所选 {2 if keep_replacement else 1} 份资料").click()
    expect(page.get_by_role("region", name="已添加").get_by_text(extra["original_filename"], exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="开始识别", exact=True)).to_be_enabled()
    assert imports == [{"uid": "replacement-uid"}, {"uid": "extra-uid"}] and starts == []
    with page.expect_response(lambda response: response.request.method == "POST" and response.url.endswith("/api/audit-tasks")):
        page.get_by_role("button", name="开始识别", exact=True).click()
    assert starts[0]["predecessor_id"] == ROUND
    expected = [replacement["id"], extra["id"]] if keep_replacement else [extra["id"]]
    assert [f["file_version_id"] for f in starts[0]["files"] if f["selection"] == "selected"] == expected
    if not keep_replacement:
        assert any(f["file_version_id"] == replacement["id"] and f["selection"] == "unselected" for f in starts[0]["files"])


def test_meego_web_writeback_reads_lost_reply_without_resending(browser_page):
    page = browser_page
    work_item = "https://project.feishu.cn/supplier/story/detail/73"
    round_report_routes(page, source={"kind": "meego_work_item", "url": work_item})
    calls = []

    def writeback(route):
        calls.append(route.request.method)
        if route.request.method == "POST":
            return route.fulfill(status=502, json={"error": "meego_writeback_unknown"})
        landed = "POST" in calls
        return route.fulfill(
            json={
                "round_id": ROUND,
                "can_write": True,
                "work_item_url": work_item,
                "comment": "present" if landed else "not_observed",
                "field": "not_configured",
                "reports": {"state": "observed", "found": 1 if landed else 0, "total": 1},
            }
        )

    page.route(f"**/api/integrations/meego/rounds/{ROUND}/web-writeback", writeback)
    page.goto(f"{WEB}/tasks/{TASK}")
    pane = page.get_by_role("region", name="飞书工作项写回")
    command = pane.get_by_role("button", name="写回此轮结果")
    expect(command).to_be_enabled()
    command.click()
    expect(pane.get_by_text("评论：已读到本轮评论", exact=True)).to_be_visible()
    expect(pane.get_by_text("报告：已按轮次确认 1/1 份", exact=True)).to_be_visible()
    expect(command).to_have_count(0)
    assert calls == ["GET", "POST", "GET"]
