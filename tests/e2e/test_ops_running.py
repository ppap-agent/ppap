"""The back office's 进行中 page in the built Web (O8 in apps/web/README.md): what a row shows, the empty list and narrow
widths, from a controlled answer of /ops/running."""

import pytest
from playwright.sync_api import expect, sync_playwright

from .conftest import SQUEEZED, WEB, route_api_address, wait_until

PRINCIPAL = {
    "display_name": "运营人员",
    "tenant_id": "ops-tenant",
    "user_id": "ops-user",
    "membership": "member",
    "identity": {"provider": "isolated-dev", "app_id": "test-app", "tenant_key": "ops-tenant", "subject": "ops-user"},
}

AS_OF = "2026-12-15T08:00:00+00:00"
NAMED, UNNAMED, UNKNOWN = "running-named-0001", "running-unnamed-0002", "9b1f0c2e-0000-4000-8000-00000000abcd"


def _item(ident, tenant_key, **fields):
    return {
        "id": ident,
        "kind": "audit",
        "tenant_key": tenant_key,
        "name": None,
        "hint": None,
        "known": True,
        "state": "running",
        "deep_mode": False,
        "accepted_at": "2026-12-15T07:30:00+00:00",
        "initiator": "张工",
        "channel": "other",
        "files": ["控制计划.xlsx"],
    } | fields


ITEMS = [
    _item(
        "00000000-0000-4000-8000-0000000000a1",
        NAMED,
        name="甲方零部件有限公司",
        deep_mode=True,
        channel="meego",
        initiator="王工",
        files=["PFMEA.xlsx", "控制计划.xlsx", "尺寸报告.xlsx", "材料报告.pdf", "外观报告.pdf"],
    ),
    _item("00000000-0000-4000-8000-0000000000a2", UNNAMED, hint="空间「乙方项目」", state="queued", accepted_at="2026-12-15T07:58:30+00:00"),
    _item("00000000-0000-4000-8000-0000000000a3", UNKNOWN, kind="file_validation", known=False, channel=None, initiator="发起人信息不可用", files=[]),
]


def _routes(page, items, held=None):
    """Answer the page's reads; any other request is recorded and refused. With `held`, /ops/running waits for it."""
    route_api_address(page)
    unexpected = []
    answers = {
        "/public-config": {"api_url": WEB + "/api", "profile": "isolated-dev", "login": "isolated-dev", "feishu_app_id": "", "current_access": "allowed", "usage_charge_enabled": False},
        "/me": PRINCIPAL,
        "/ops/running": {"as_of": AS_OF, "timezone": "Asia/Shanghai", "items": items},
    }

    def api(route):
        path = route.request.url.split("/api", 1)[1].split("?", 1)[0]
        if held is not None and path == "/ops/running":
            held.append(route)
        elif path in answers:
            route.fulfill(json=answers[path])
        else:
            unexpected.append(route.request.method + " " + path)
            route.fulfill(status=404, json={"error": "unexpected_test_request"})

    page.route("**/api/**", api)
    return unexpected


def _cells(row, *names):
    """The row's cells as a person using a screen reader hears them, in column order."""
    cells = row.get_by_role("cell")
    expect(cells).to_have_count(len(names))
    for index, name in enumerate(names):
        expect(cells.nth(index)).to_have_accessible_name(name)


def test_each_row_shows_the_enterprise_work_person_entrance_state_and_times():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        unexpected = _routes(page, ITEMS)
        page.goto(WEB + "/ops/running")
        table = page.get_by_role("table", name="进行中的工作")
        expect(table).to_be_visible()
        rows = table.get_by_role("row")
        expect(rows).to_have_count(1 + len(ITEMS))
        expect(page.get_by_text("共 3 项")).to_be_visible()

        named, unnamed, unknown = rows.nth(1), rows.nth(2), rows.nth(3)
        # A named enterprise links to its page; the work's kind, deep mode, all associated files.
        expect(named.get_by_role("link", name="甲方零部件有限公司")).to_have_attribute("href", f"/ops/{NAMED}")
        _cells(
            named,
            "甲方零部件有限公司 甲方零部件有限公司的飞书企业标识",
            "审核 深度模式 PFMEA.xlsx 控制计划.xlsx 尺寸报告.xlsx 材料报告.pdf 外观报告.pdf",
            "王工",
            "飞书项目",
            "执行中",
            "2026-12-15 15:30",
            "30 分钟",
        )
        # An enterprise without a name: told apart as the API says, still linking to its page.
        expect(unnamed.get_by_role("link", name="未取得名称")).to_have_attribute("href", f"/ops/{UNNAMED}")
        _cells(unnamed, "未取得名称 未取得名称的飞书企业标识 空间「乙方项目」", "审核 控制计划.xlsx", "张工", "飞书应用", "排队中", "2026-12-15 15:58", "1 分钟")
        # An enterprise not on record: no page to link to, told apart by the end of its identifier.
        expect(unknown.get_by_role("link")).to_have_count(0)
        _cells(unknown, "未取得名称 未取得名称的飞书企业标识 标识尾号 abcd", "文件检查 没有关联的文件", "发起人信息不可用", "—", "执行中", "2026-12-15 15:30", "30 分钟")
        # Times are Beijing time (07:30 UTC shows as 15:30); no row shows its internal identifier.
        assert not [item["id"] for item in ITEMS if item["id"] in table.inner_text()]
        # The page waits on its sign-in and this list, nothing else.
        assert not unexpected
        browser.close()


def test_the_list_says_it_is_reading_until_the_answer_comes():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        held = []
        unexpected = _routes(page, ITEMS, held)
        page.goto(WEB + "/ops/running")
        wait_until(page, lambda: len(held) == 1, "进行中的列表请求没有发出")
        expect(page.get_by_text("正在读取进行中的工作…")).to_be_visible()
        expect(page.get_by_role("table", name="进行中的工作")).to_have_count(0)
        held[0].fulfill(json={"as_of": AS_OF, "timezone": "Asia/Shanghai", "items": ITEMS})
        expect(page.get_by_role("table", name="进行中的工作").get_by_role("row")).to_have_count(1 + len(ITEMS))
        expect(page.get_by_text("正在读取进行中的工作…")).to_have_count(0)
        assert not unexpected
        browser.close()


def test_an_empty_list_says_nothing_is_running():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        _routes(page, [])
        page.goto(WEB + "/ops/running")
        expect(page.get_by_text("现在没有进行中的审核、文件检查或资料识别。")).to_be_visible()
        expect(page.get_by_role("table", name="进行中的工作")).to_have_count(0)
        browser.close()


@pytest.mark.parametrize("width", (375, 768, 1279))
def test_narrow_widths_keep_the_list_readable_without_sideways_scroll(width):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 900})
        _routes(page, ITEMS)
        page.goto(WEB + "/ops/running")
        expect(page.get_by_text("空间「乙方项目」")).to_be_visible()
        problems = page.evaluate(SQUEEZED)
        browser.close()
    assert not problems, "\n".join(problems)
