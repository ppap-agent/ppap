"""Controlled login interleavings through the product UI and HTTP boundary."""

import re
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from .conftest import ROUND, WEB, route_api_address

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


def test_a_reaudit_of_a_work_item_round_points_back_to_the_work_item(browser_page):
    """A round from a Feishu Project work item is submitted again from the work item; the Web neither uploads nor starts one."""
    page = browser_page
    login_config(page)
    page.route("**/api/me", lambda route: route.fulfill(json=PRINCIPAL))
    page.route(
        "**/api/audit-customers", lambda route: route.fulfill(json={"customers": [{"customer_id": "uaes", "key": "UAES", "name": "UAES", "coverage": None}], "unregistered": [], "type_names": {}})
    )
    original = {
        "id": "previous-version",
        "file_id": "previous-file",
        "original_filename": "控制计划.xlsx",
        "byte_size": 32,
        "content_type": "application/octet-stream",
        "status": "ready",
        "sha256": None,
    }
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
    starts = []

    def tasks(route):
        if route.request.method == "POST":
            starts.append(route.request.post_data_json)
        return route.fulfill(status=409, json={"error": "test_unexpected_write"})

    page.route("**/api/audit-tasks", tasks)
    page.goto(f"{WEB}/tasks/new?fromRound={ROUND}")
    notice = page.get_by_role("alert").filter(has_text="这次审核来自飞书项目工作项")
    expect(notice).to_contain_text("请在工作项里更新「PPAP 资料」后点「提交预审」")
    expect(page.get_by_role("button", name="选择本地文件", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="核对送审范围", exact=True)).to_be_disabled()
    assert starts == []
