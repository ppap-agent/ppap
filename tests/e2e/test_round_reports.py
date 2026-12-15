"""Read a frozen Round's existing report from its Task in the authorized native UI."""

import copy
import json
import re
import time
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

from .conftest import (
    PACKAGE_REPORT,
    REPORT,
    ROUND,
    STREAM,
    TASK,
    VERSION,
    WEB,
    failed_package_report,
    package_pdf,
    package_reference,
    pending_package_report,
    ready_package_report,
    round_report_routes,
    wait_until,
)

# Anything on the page named as a way back; the report page has exactly one.
BACK = re.compile(r"^返回")


def test_task_opens_its_package_report_first_and_one_return_restores_the_result_context():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1057, "height": 853})
        page.set_default_timeout(5000)
        calls, content = round_report_routes(page)
        address = WEB + f"/tasks/{TASK}?file={VERSION}&clause=1&focus=review&checkFilter=ng"
        page.goto(address)
        expect(page.get_by_role("heading", name="原控制计划.xlsx", exact=True)).to_be_visible()
        expect(page.get_by_role("region", name="专注复核", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="结果数据需要核对", exact=True)).to_have_count(0)
        report = page.get_by_role("button", name="审核报告", exact=True)
        expect(report).to_be_enabled()
        # It counts the ready reports the report page lists: the package report and the file's.
        expect(report).to_contain_text("(2)")
        report.click()
        expect(page).to_have_url(address + "&report=package")
        # The package report leads the list and opens first.
        current = page.get_by_role("region", name="当前报告", exact=True)
        expect(current.get_by_role("heading", name="整包审核报告", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="整包审核报告", exact=True)).to_have_attribute("aria-pressed", "true")
        expect(page.get_by_role("img", name="PPAP-原审核-整包审核报告.pdf · 第 1 页", exact=True)).to_be_visible()
        with page.expect_download() as download:
            page.get_by_role("button", name="下载当前报告", exact=True).click()
        assert download.value.suggested_filename == "PPAP-原审核-整包审核报告.pdf"
        with open(download.value.path(), "rb") as source:
            assert source.read() == package_pdf()
        # A file's own report is one choice below it, with its frozen bytes.
        page.get_by_role("button", name="原控制计划.xlsx", exact=True).click()
        expect(current.get_by_role("heading", name="原控制计划.xlsx", exact=True)).to_be_visible()
        expect(page.get_by_role("img", name="原控制计划.xlsx-审核报告.pdf · 第 1 页", exact=True)).to_be_visible()
        with page.expect_download() as download:
            page.get_by_role("button", name="下载当前报告", exact=True).click()
        with open(download.value.path(), "rb") as source:
            assert source.read() == content
        # The report page's only way back returns to the same result position.
        expect(page.get_by_role("link", name=BACK)).to_have_count(1)
        expect(page.get_by_role("button", name=BACK)).to_have_count(0)
        page.get_by_role("link", name="返回审核详情", exact=True).click()
        expect(page).to_have_url(address)
        expect(page.get_by_role("heading", name="原控制计划.xlsx", exact=True)).to_be_visible()
        expect(page.get_by_role("region", name="专注复核", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="第 1 条 · 原签字要求", exact=True)).to_be_visible()
        assert all(method == "GET" for method, _path in calls)
        browser.close()


def test_package_and_file_report_views_mark_only_the_file_that_kept_the_standard_result():
    def respond(route, task):
        task.update(deep_mode=True, progress={"completed": 2, "total": 2})
        original = task["files"][0]
        original["deep_review"] = {"state": "degraded", "reason": "deep_timeout"}
        other = copy.deepcopy(original)
        other["deep_review"] = {"state": "completed"}
        other["file"].update(id="other-version", file_id="other-file", original_filename="其他控制计划.xlsx")
        other["audit"]["file_version_id"] = "other-version"
        other["audit"]["report"]["report_id"] = "other-report"
        other["audit"]["report"]["artifact"].update(artifact_id="other-report:1", filename="其他控制计划.xlsx-审核报告.pdf")
        task["files"].append(other)
        route.fulfill(json=task)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        round_report_routes(page, task_reply=respond)
        page.goto(WEB + f"/tasks/{TASK}?report=package")
        current = page.get_by_role("region", name="当前报告", exact=True)
        reports = page.get_by_role("list", name="逐文件报告清单")
        timed_out = page.get_by_role("button", name="原控制计划.xlsx", exact=True)
        completed = page.get_by_role("button", name="其他控制计划.xlsx", exact=True)
        notice = re.compile("深度复核未完成.*保留标准审核结果")
        expect(current.get_by_role("heading", name="整包审核报告", exact=True)).to_be_visible()
        expect(reports.get_by_role("listitem").filter(has=timed_out).get_by_text(notice)).to_be_visible()
        expect(reports.get_by_role("listitem").filter(has=completed).get_by_text(notice)).to_have_count(0)
        timed_out.click()
        expect(current.get_by_role("heading", name="原控制计划.xlsx", exact=True)).to_be_visible()
        expect(timed_out).to_have_accessible_description(notice)
        expect(completed).not_to_have_accessible_description(notice)
        expect(page.get_by_role("img", name="原控制计划.xlsx-审核报告.pdf · 第 1 页", exact=True)).to_be_visible()
        browser.close()


def test_narrow_report_page_has_one_way_back_and_it_returns_to_the_same_file():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 375, "height": 812})
        page.set_default_timeout(5000)
        calls, _content = round_report_routes(page)
        address = WEB + f"/tasks/{TASK}?file={VERSION}"
        page.goto(address)
        expect(page.get_by_role("heading", name="原控制计划.xlsx", exact=True)).to_be_visible()
        page.get_by_role("button", name="审核报告", exact=True).click()
        expect(page.get_by_role("region", name="当前报告", exact=True).get_by_role("heading", name="整包审核报告", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="审核报告", exact=True)).to_be_visible()
        # The task list's narrow way back is not offered on top of the report's own.
        expect(page.get_by_role("link", name=BACK)).to_have_count(1)
        expect(page.get_by_role("button", name=BACK)).to_have_count(0)
        page.get_by_role("link", name="返回审核详情", exact=True).click()
        expect(page).to_have_url(address)
        expect(page.get_by_role("heading", name="原控制计划.xlsx", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="返回审核任务", exact=True)).to_be_visible()
        assert all(method == "GET" for method, _path in calls)
        browser.close()


def test_embedded_native_task_report_keeps_the_selected_report_when_its_host_reloads():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.set_default_timeout(5000)
        calls, _content = round_report_routes(page)
        initial = f"/tasks/{TASK}?file={VERSION}"
        # The external host only carries the existing public navigation message.
        host = """<iframe title="原生客户端" id="product" style="width:100%;height:90vh"></iframe><script>
        const frame = document.getElementById('product');
        const address = new URL(location.href);
        frame.src = address.searchParams.has('task')
          ? '/tasks/' + encodeURIComponent(address.searchParams.get('task')) + '?report=' + encodeURIComponent(address.searchParams.get('report') || '')
          : INITIAL;
        addEventListener('message', event => {
          if (event.origin !== location.origin || event.source !== frame.contentWindow || event.data?.type !== 'ppap-audit-task') return;
          const next = new URL(location.href);
          next.searchParams.set('task', event.data.task || '');
          next.searchParams.set('report', event.data.report || '');
          history.replaceState(null, '', next);
        });</script>""".replace("INITIAL", json.dumps(initial))
        page.route(WEB + "/round-report-host.html*", lambda route: route.fulfill(body=host, content_type="text/html"))
        page.goto(WEB + "/round-report-host.html")
        product = page.frame_locator("#product")
        product.get_by_role("button", name="审核报告", exact=True).click()
        expect(product.get_by_role("toolbar", name="PDF 阅读工具", exact=True)).to_be_visible()
        expect(page).to_have_url(WEB + f"/round-report-host.html?task={TASK}&report=package")
        page.reload()
        expect(product.get_by_role("region", name="当前报告", exact=True).get_by_role("heading", name="整包审核报告", exact=True)).to_be_attached()
        expect(product.get_by_role("toolbar", name="PDF 阅读工具", exact=True)).to_be_visible()
        assert all(method == "GET" for method, _path in calls)
        browser.close()


def made_by_the_server(server):
    """The task as the server reads it while a package report is asked for, queued and then made."""

    def respond(route, task):
        if server["package"] == "pending":
            task["package_report"] = pending_package_report()
        elif server["package"] == "ready":
            task["package_report"] = ready_package_report()
        route.fulfill(json=task)

    return respond


def notify_change(page):
    """The server's notice that the task changed, as when the Worker has made its package report."""
    page.wait_for_function("() => window.stream && !window.stream.closed")
    page.evaluate("stream.dispatchEvent(new MessageEvent('change', {data: '{}'}))")


NOT_MADE = "这一轮还没有整包审核报告。打开「审核报告」会生成一次，不收费；生成后即可签发。"
NOT_FINISHED = "审核结束、报告生成完后才能签发。"


def signoff_by_the_server(server):
    """The round's signing as the server answers it while its package report is asked for, queued and then made."""

    def signoff(route, address):
        if address != f"/rounds/{ROUND}/signoff":
            return False
        made = server["package"] == "ready"
        unavailable = None if made else {"code": "package_report_not_made", "message": NOT_MADE} if server["package"] == "backfill" else {"code": "not_finished", "message": NOT_FINISHED}
        route.fulfill(
            json={
                "round_id": ROUND,
                "task_id": TASK,
                "state": "unsigned",
                "can_sign": made,
                "can_withdraw": False,
                "current": None,
                "signed": None,
                "signed_at": None,
                "signer": None,
                "history": [],
                "unavailable": unavailable,
            }
        )
        return True

    return signoff


def read_once_more(page, reads, step):
    """Move the page's clock on by `step` until the page reads by itself once more; False if it has not within two seconds."""
    before, deadline = len(reads), time.monotonic() + 2
    while len(reads) == before and time.monotonic() < deadline:
        page.clock.fast_forward(step)
        page.wait_for_timeout(20)
    return len(reads) > before


def read_until_quiet(page, reads, step):
    """Move the page's clock on by `step` until the page stops reading by itself; returns how many reads it took."""
    start = len(reads)
    while read_once_more(page, reads, step):
        pass
    return len(reads) - start


def test_a_lost_package_report_request_is_asked_again_when_the_task_read_back_still_names_no_report():
    posts, server = [], {"package": "backfill"}

    def backfill(route):
        posts.append(route.request.post_data_json)
        # The first request never reaches the server; the next one queues the report.
        if len(posts) == 1:
            return route.abort()
        server["package"] = "pending"
        route.fulfill(json=pending_package_report())

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 844})
        page.set_default_timeout(5000)
        page.add_init_script(STREAM)
        calls, _content = round_report_routes(page, package="backfill", backfill_reply=backfill, task_reply=made_by_the_server(server))
        page.goto(WEB + f"/tasks/{TASK}?file={VERSION}")
        page.get_by_role("button", name="审核报告", exact=True).click()
        current = page.get_by_role("region", name="当前报告", exact=True)
        whole = page.get_by_role("button", name="整包审核报告", exact=True)
        expect(current.get_by_role("heading", name="整包审核报告", exact=True)).to_be_visible()
        unconfirmed = current.get_by_role("status").filter(has_text="整包审核报告的生成结果暂未确认。")
        expect(unconfirmed).to_be_visible()
        expect(page.get_by_text("不重复生成")).to_have_count(0)
        assert posts == [{"round_id": ROUND, "result_attempt": 1}]
        # The task read back still names no report: the server made none, so the page asks for it again.
        current.get_by_role("button", name="重新读取", exact=True).click()
        expect(whole).to_contain_text("待生成")
        expect(unconfirmed).to_have_count(0)
        assert posts == [{"round_id": ROUND, "result_attempt": 1}] * 2
        # The queued report is read, with nothing clicked, when the Worker has made it.
        server["package"] = "ready"
        notify_change(page)
        expect(page.get_by_role("img", name="PPAP-原审核-整包审核报告.pdf · 第 1 页", exact=True)).to_be_visible()
        expect(whole).to_contain_text("不符合")
        expect(current.get_by_role("alert")).to_have_count(0)
        assert len(posts) == 2
        assert [call for call in calls if call[0] != "GET"] == [("POST", f"/audit-tasks/{TASK}/package-report")] * 2
        browser.close()


def test_a_package_report_request_outlives_its_report_page_and_its_reply_reaches_the_reopened_page():
    posts, held, server = [], [], {"package": "backfill"}

    def backfill(route):
        posts.append(route.request.post_data_json)
        held.append(route)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 844})
        page.set_default_timeout(5000)
        page.add_init_script(STREAM)
        calls, _content = round_report_routes(page, package="backfill", backfill_reply=backfill, task_reply=made_by_the_server(server))
        page.goto(WEB + f"/tasks/{TASK}?file={VERSION}")
        report = page.get_by_role("button", name="审核报告", exact=True)
        current = page.get_by_role("region", name="当前报告", exact=True)
        whole = page.get_by_role("button", name="整包审核报告", exact=True)
        making = current.get_by_role("status").filter(has_text="正在生成整包审核报告…")
        report.click()
        wait_until(page, lambda: held, "the report page asks for the package report")
        expect(making).to_be_visible()
        # Leaving and reopening the report page while the request is in flight shows that request; none is sent again.
        page.get_by_role("link", name="返回审核详情", exact=True).click()
        expect(current).to_have_count(0)
        report.click()
        expect(making).to_be_visible()
        expect(whole).to_contain_text("生成中")
        assert len(posts) == 1
        # The reply reaches the task and the reopened page, though the page that sent it has closed.
        server["package"] = "pending"
        held[0].fulfill(json=pending_package_report())
        expect(whole).to_contain_text("待生成")
        expect(making).to_have_count(0)
        expect(current.get_by_text("暂未确认", exact=False)).to_have_count(0)
        server["package"] = "ready"
        notify_change(page)
        expect(page.get_by_role("img", name="PPAP-原审核-整包审核报告.pdf · 第 1 页", exact=True)).to_be_visible()
        assert len(posts) == 1
        assert [call for call in calls if call[0] != "GET"] == [("POST", f"/audit-tasks/{TASK}/package-report")]
        browser.close()


def test_a_refused_package_report_request_shows_the_servers_reason_and_is_not_sent_again():
    posts = []

    def backfill(route):
        posts.append(route.request.post_data_json)
        route.fulfill(status=409, json={"error": "package_report_unavailable"})

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 844})
        page.set_default_timeout(5000)
        calls, _content = round_report_routes(page, package="backfill", backfill_reply=backfill)
        page.goto(WEB + f"/tasks/{TASK}?file={VERSION}")
        page.get_by_role("button", name="审核报告", exact=True).click()
        current = page.get_by_role("region", name="当前报告", exact=True)
        refusal = current.get_by_role("alert").filter(has_text="整包审核报告未生成")
        expect(refusal).to_contain_text("这一轮还没有结束，或页面上的审核结果已经更新，暂时不能生成整包审核报告。请读取最新状态。")
        expect(current.get_by_text("整包审核报告的生成结果暂未确认。只读取结果，不重复生成。", exact=True)).to_have_count(0)
        expect(page.get_by_role("button", name="整包审核报告", exact=True)).to_contain_text("未生成")
        # Reading the latest state reads the task; the refused request is not sent again.
        reads = sum(1 for call in calls if call == ("GET", f"/audit-tasks/{TASK}"))
        refusal.get_by_role("button", name="读取最新状态", exact=True).click()
        expect(refusal.get_by_role("button", name="读取最新状态", exact=True)).to_be_enabled()
        assert sum(1 for call in calls if call == ("GET", f"/audit-tasks/{TASK}")) == reads + 1
        expect(refusal).to_be_visible()
        assert posts == [{"round_id": ROUND, "result_attempt": 1}]
        assert [call for call in calls if call[0] != "GET"] == [("POST", f"/audit-tasks/{TASK}/package-report")]
        browser.close()


def test_a_package_report_that_could_not_be_frozen_shows_failed_and_every_regeneration_reply_reaches_the_page():
    posts, regenerations = [], []
    path = f"/audit-tasks/{TASK}/reports/{PACKAGE_REPORT}/regenerations"

    def backfill(route):
        posts.append(route.request.post_data_json)
        route.fulfill(json=failed_package_report())

    def regeneration(route, address):
        request = route.request
        if address == path and request.method == "POST":
            body = request.post_data_json
            assert body["reference"] == package_reference()
            regenerations.append(body["request_id"])
            # Refused first; the next request's reply is lost.
            if len(regenerations) == 1:
                route.fulfill(status=409, json={"error": "report_recovery_unavailable"})
            else:
                route.abort()
            return True
        if address == f"{path}/{regenerations[-1] if regenerations else ''}" and request.method == "GET":
            assert parse_qs(urlsplit(request.url).query) == {"round_id": [ROUND], "scope": ["package"], "result_attempt": ["1"]}
            receipt = {"request_id": regenerations[-1], "state": "accepted", "reason": None}
            route.fulfill(json={"reference": package_reference(), "receipt": receipt, "report": {**ready_package_report(), "generation_request": receipt}})
            return True
        return False

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 844})
        page.set_default_timeout(5000)
        calls, _content = round_report_routes(page, package="backfill", backfill_reply=backfill, other=regeneration)
        page.goto(WEB + f"/tasks/{TASK}?file={VERSION}")
        page.get_by_role("button", name="审核报告", exact=True).click()
        current = page.get_by_role("region", name="当前报告", exact=True)
        whole = page.get_by_role("button", name="整包审核报告", exact=True)
        # The request is answered with the report as it stands: failed, its results kept, and its creator may regenerate it.
        expect(whole).to_contain_text("生成失败")
        expect(current.get_by_text("报告生成失败。审核结果已保存。", exact=True)).to_be_visible()
        expect(current.get_by_text("整包审核报告的生成结果暂未确认。只读取结果，不重复生成。", exact=True)).to_have_count(0)
        regenerate = current.get_by_role("button", name="重生成同一结果", exact=True)
        asking = current.get_by_text("未取得报告生成结果，只查看原请求，不重复生成。", exact=True)
        # A refusal is shown with its reason, and the report can be asked for again.
        regenerate.click()
        expect(current.get_by_role("status").filter(has_text="这份报告当前不能重新生成，请读取最新状态。")).to_be_visible()
        expect(asking).to_have_count(0)
        expect(regenerate).to_be_enabled()
        # A lost reply leaves only the original request to read back, and reading it shows the regenerated report.
        regenerate.click()
        expect(current.get_by_text("报告生成结果未知。只查看原请求，不重复生成或重审。", exact=True)).to_be_visible()
        expect(asking).to_have_count(0)
        current.get_by_role("button", name="读取生成结果", exact=True).click()
        expect(page.get_by_role("img", name="PPAP-原审核-整包审核报告.pdf · 第 1 页", exact=True)).to_be_visible()
        expect(whole).to_contain_text("不符合")
        expect(regenerate).to_have_count(0)
        assert len(posts) == 1 and len(set(regenerations)) == 2
        assert [call for call in calls if call[0] != "GET"] == [("POST", f"/audit-tasks/{TASK}/package-report"), ("POST", path), ("POST", path)]
        assert ("GET", f"{path}/{regenerations[1]}") in calls
        browser.close()


def test_signing_waits_for_the_queued_package_report_and_is_offered_once_the_observed_task_shows_it_made():
    posts, held, server = [], [], {"package": "backfill"}

    def backfill(route):
        posts.append(route.request.post_data_json)
        held.append(route)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 844})
        page.set_default_timeout(5000)
        page.add_init_script(STREAM)
        calls, _content = round_report_routes(page, package="backfill", backfill_reply=backfill, task_reply=made_by_the_server(server), other=signoff_by_the_server(server))
        page.goto(WEB + f"/tasks/{TASK}")
        strip = page.get_by_role("region", name="签发", exact=True)
        sign = strip.get_by_role("button", name="签发这一轮", exact=True)
        link = strip.get_by_role("link", name="打开审核报告", exact=True)
        expect(strip).to_contain_text(NOT_MADE)
        expect(sign).to_have_count(0)
        expect(link).to_have_attribute("href", f"/tasks/{TASK}?report=package")
        # Nothing is asked for until the report page opens.
        assert posts == []
        link.click()
        expect(page).to_have_url(WEB + f"/tasks/{TASK}?report=package")
        wait_until(page, lambda: held, "the report page asks for the package report")
        expect(page.get_by_role("region", name="当前报告", exact=True).get_by_role("status").filter(has_text="正在生成整包审核报告…")).to_be_visible()
        assert posts == [{"round_id": ROUND, "result_attempt": 1}]
        # Back on the task before the reply: the queued report still reaches the task, and signing waits for it.
        page.get_by_role("link", name="返回审核详情", exact=True).click()
        server["package"] = "pending"
        held[0].fulfill(json=pending_package_report())
        expect(strip).to_contain_text(NOT_FINISHED)
        expect(link).to_have_count(0)
        expect(sign).to_have_count(0)
        # The task is read, with nothing clicked, when the Worker has made the report; then signing is offered.
        server["package"] = "ready"
        notify_change(page)
        expect(sign).to_be_visible()
        expect(strip).not_to_contain_text(NOT_FINISHED)
        report = page.get_by_role("button", name="审核报告", exact=True)
        expect(report).to_contain_text("(2)")
        report.click()
        expect(page.get_by_role("img", name="PPAP-原审核-整包审核报告.pdf · 第 1 页", exact=True)).to_be_visible()
        assert [call for call in calls if call[0] != "GET"] == [("POST", f"/audit-tasks/{TASK}/package-report")]
        browser.close()


def test_a_package_report_that_stays_queued_is_read_a_bounded_number_of_times_and_then_only_when_asked():
    reads, server = [], {"fail": False}

    def respond(route, task):
        reads.append(route.request.url)
        if server["fail"]:
            return route.fulfill(status=503, json={"error": "temporarily_unavailable"})
        route.fulfill(json=task)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 844})
        page.set_default_timeout(5000)
        page.add_init_script(STREAM)
        page.clock.install(time="2026-10-20T01:00:00Z")
        page.clock.pause_at("2026-10-20T01:00:05Z")
        round_report_routes(page, package="pending", task_reply=respond)
        page.goto(WEB + f"/tasks/{TASK}")
        expect(page.get_by_role("button", name="审核报告", exact=True)).to_contain_text("(1)")
        page.wait_for_function("() => !!window.stream")
        retried = page.get_by_text("最新进度尚未确认，页面会自动重试。", exact=False)
        stopped = page.get_by_text("任务结果读取失败，任务与文件仍保留。重新读取不会重新创建任务或开始审核。", exact=False)
        # Without live notices the finished task is read on a timer while its package report is made. While it still is,
        # a failed read says it is retried.
        loaded = len(reads)
        page.evaluate("stream.dispatchEvent(new Event('end'))")
        server["fail"] = True
        assert read_once_more(page, reads, 3000)
        expect(retried).to_be_visible()
        server["fail"] = False
        read_until_quiet(page, reads, 3000)
        assert len(reads) - loaded == 40
        expect(retried).to_have_count(0)
        # Neither time nor the page coming back to the foreground or online reads it again.
        page.clock.fast_forward(600_000)
        page.evaluate("window.dispatchEvent(new Event('focus')); window.dispatchEvent(new Event('online')); document.dispatchEvent(new Event('visibilitychange'))")
        page.wait_for_timeout(200)
        assert len(reads) - loaded == 40
        # A person's read still reads it; when it fails, the page does not promise to retry it.
        server["fail"] = True
        page.get_by_role("button", name="读取审核结果", exact=True).click()
        wait_until(page, lambda: len(reads) - loaded == 41, "a person can still read the task")
        expect(stopped).to_be_visible()
        expect(page.get_by_text("会自动重试", exact=False)).to_have_count(0)
        page.clock.fast_forward(600_000)
        page.wait_for_timeout(200)
        assert len(reads) - loaded == 41
        browser.close()


def test_a_queued_package_report_is_read_on_the_servers_notice_after_the_page_stops_reading_by_itself():
    reads, server = [], {"package": "pending"}
    made = made_by_the_server(server)

    def respond(route, task):
        reads.append(route.request.url)
        made(route, task)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 844})
        page.set_default_timeout(5000)
        page.add_init_script(STREAM)
        page.clock.install(time="2026-10-20T01:00:00Z")
        page.clock.pause_at("2026-10-20T01:00:05Z")
        round_report_routes(page, package="pending", task_reply=respond, other=signoff_by_the_server(server))
        page.goto(WEB + f"/tasks/{TASK}")
        strip = page.get_by_role("region", name="签发", exact=True)
        sign = strip.get_by_role("button", name="签发这一轮", exact=True)
        expect(strip).to_contain_text(NOT_FINISHED)
        page.wait_for_function("() => window.stream && !window.stream.closed")
        # With live notices the page checks the task every 30 seconds by itself, a bounded number of times.
        loaded = len(reads)
        assert read_until_quiet(page, reads, 30_000) == 40
        page.clock.fast_forward(600_000)
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.wait_for_timeout(200)
        assert len(reads) - loaded == 40
        expect(sign).to_have_count(0)
        # The server's notice that the Worker has made the report is still read, and signing is offered.
        server["package"] = "ready"
        notify_change(page)
        expect(sign).to_be_visible()
        expect(strip).not_to_contain_text(NOT_FINISHED)
        assert len(reads) - loaded == 41
        expect(page.get_by_role("button", name="审核报告", exact=True)).to_contain_text("(2)")
        browser.close()


def test_failed_round_report_generation_reaches_the_existing_report_recovery_ui():
    state, label = "failed", "生成失败"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 844})
        calls, _content = round_report_routes(page, report_state=state)
        page.goto(WEB + f"/tasks/{TASK}?file={VERSION}")
        page.get_by_role("button", name="审核报告", exact=True).click()
        page.get_by_role("button", name="原控制计划.xlsx", exact=True).click()
        preview = page.get_by_role("region", name="当前报告", exact=True)
        expect(preview.get_by_role("heading", name="原控制计划.xlsx", exact=True)).to_be_visible()
        expect(preview.get_by_text(label, exact=True)).to_be_visible()
        expect(preview.get_by_role("button", name="下载当前报告", exact=True)).to_be_disabled()
        expect(preview.get_by_text("生成服务暂不可用", exact=True)).to_be_visible()
        expect(preview.get_by_role("button", name="重生成同一结果", exact=True)).to_be_disabled()
        assert not any(path.endswith(f"/reports/{REPORT}/pdf") for _method, path in calls)
        assert all(method == "GET" for method, _path in calls)
        browser.close()


def test_internal_checker_verification_stays_out_of_results_focus_and_report():
    from product.checker_verification import frozen_checker_verification

    verification = frozen_checker_verification({"mode": "checker_core", "suite_revision_id": "frozen-checker-3", "suite_revision_number": 3, "verification": "unverified", "samples_not_rerun": False})
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1057, "height": 853})
        page.set_default_timeout(5000)
        round_report_routes(page, verification=verification)
        page.goto(WEB + f"/tasks/{TASK}?file={VERSION}&clause=1")
        details = page.get_by_role("region", name="审核详情")
        expect(details.get_by_role("table")).to_be_visible()

        def expect_no_internal_identity():
            html = page.content()
            for internal in ("样本验证", "frozen-checker-3", "检查版本第", "data-suite-revision", verification["notice"]):
                assert internal not in html, internal
            expect(page.get_by_role("note", name="本轮验证状态")).to_have_count(0)

        expect_no_internal_identity()
        page.get_by_role("button", name="逐条复核", exact=True).click()
        expect(page.get_by_role("region", name="专注复核")).to_be_visible()
        expect_no_internal_identity()
        page.get_by_role("button", name="审核报告", exact=True).click()
        expect(page.get_by_role("region", name="当前报告")).to_be_visible()
        expect_no_internal_identity()
        browser.close()


def test_pre_fingerprint_round_opens_first_file_report_and_running_round_never_claims_no_formal_report():
    mode = {"kind": "pre_fingerprint"}

    def respond(route, task):
        if mode["kind"] == "pre_fingerprint":
            task["package_report"] = {
                "state": "not_eligible",
                "report_id": None,
                "reason": "这一轮没有整包审核报告。",
                "conclusion": None,
                "reference": None,
                "result_attempt": 1,
                "backfill_allowed": False,
            }
        else:
            task["state"] = "reviewing"
            task["completion_reason"] = None
            task["progress"] = {"completed": 0, "total": 1}
            task["package_report"] = {"state": "not_eligible", "report_id": None, "reason": "审核尚未完成", "conclusion": None, "reference": None, "result_attempt": 1, "backfill_allowed": False}
            file_audit = task["files"][0]["audit"]
            file_audit["execution"] = "running"
            file_audit["progress"] = {"completed": 0, "total": 1}
            file_audit["conclusion"] = None
            file_audit["checks"][0]["execution"] = "running"
            file_audit["checks"][0]["finding"] = None
            file_audit["counts"] = {"pass_count": 0, "ng_count": 0, "unknown_count": 0, "not_covered_count": 0, "error_count": 0}
            file_audit["report"] = {"state": "not_eligible", "report_id": None, "reason": "审核尚未完成"}
        route.fulfill(json=task)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 844})
        page.set_default_timeout(5000)
        calls, _content = round_report_routes(page, package=None, task_reply=respond)
        page.goto(WEB + f"/tasks/{TASK}")
        page.get_by_role("button", name="审核报告", exact=True).click()
        current = page.get_by_role("region", name="当前报告", exact=True)
        expect(page.get_by_role("button", name="整包审核报告", exact=True)).to_have_count(0)
        expect(page.get_by_text("共 1 份", exact=True)).to_be_visible()
        expect(current.get_by_role("heading", name="原控制计划.xlsx", exact=True)).to_be_visible()
        expect(page.get_by_role("img", name="原控制计划.xlsx-审核报告.pdf · 第 1 页", exact=True)).to_be_visible()

        mode["kind"] = "running"
        page.goto(WEB + f"/tasks/{TASK}")
        page.get_by_role("button", name="审核报告", exact=True).click()
        expect(page.get_by_role("button", name="整包审核报告", exact=True)).to_contain_text("待生成")
        expect(current.get_by_text("待生成", exact=True)).to_be_visible()
        expect(current.get_by_text("审核尚未完成", exact=True)).to_be_visible()
        expect(page.get_by_text("无正式报告")).to_have_count(0)
        assert all(method == "GET" for method, _path in calls)
        browser.close()


def test_lost_delivery_response_recovers_the_same_report_without_a_second_creation():
    path = f"/integrations/feishu/rounds/{ROUND}/report"
    report = {}
    writes = []

    def deliver(route, endpoint):
        if endpoint == path and route.request.method == "GET":
            route.fulfill(json={"content_fingerprint": "signed", "report": report or None})
        elif endpoint == path and route.request.method == "POST":
            writes.append(route.request.post_data_json)
            report.update(id="original", document_id="original-doc", status="unknown", retry=["body"])
            route.abort()
        elif endpoint == path + "/retry" and route.request.method == "POST":
            writes.append(route.request.post_data_json)
            report.update(status="ready", retry=[], read_only={"state": "set"})
            route.fulfill(json={"report": report})
        else:
            return False
        return True

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 375, "height": 812})
        page.set_default_timeout(5000)
        round_report_routes(page, other=deliver)
        page.goto(WEB + f"/tasks/{TASK}?report=package")
        page.get_by_role("button", name="在飞书里生成报告文档").click()
        dialog = page.get_by_role("dialog")
        create = dialog.get_by_role("button", name="生成", exact=True)
        create.click()
        resume = dialog.get_by_role("button", name="核对并续写原文档")
        expect(resume).to_be_visible()
        expect(create).to_have_count(0)
        resume.click()
        expect(dialog.get_by_text("已设为只读", exact=False)).to_be_visible()
        expect(dialog.get_by_role("link", name="在飞书里打开")).to_have_attribute("href", "https://feishu.cn/docx/original-doc")
        assert writes == [{"if_match": "signed"}, {"report_id": "original", "step": "body"}]
        browser.close()
