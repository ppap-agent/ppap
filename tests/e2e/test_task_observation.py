"""A notification is a cue to read the task. Its absence is not evidence that the task is still running."""

import pytest
from playwright.sync_api import expect, sync_playwright

from .conftest import STREAM, TASK, WEB, round_report_routes, wait_until


@pytest.fixture
def observed_task():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1366, "height": 850})
        page.add_init_script(STREAM)
        page.clock.install(time="2026-10-20T01:00:00Z")
        page.clock.pause_at("2026-10-20T01:00:05Z")
        reads = []
        server = {"state": "running"}

        def respond(route, task):
            reads.append(route)
            if server["state"] == "error":
                return route.fulfill(status=503, json={"error": "temporarily_unavailable"})
            if server["state"] == "hold":
                server["held"] = task
                return
            if server["state"] == "running":
                task.update(state="reviewing", completion_reason=None, progress={"completed": 0, "total": 1})
                if stage := server.get("stage"):
                    row = task["files"][0]
                    row["run_state"] = "processing" if stage == "audit" else "done"
                    if stage == "summary":
                        task["progress"]["completed"] = 1
                        task["run"] = {"stage": stage}
                    else:
                        task["run"] = {"stage": stage, "index": 1, "total": 1, "file_version_id": row["file"]["id"]}
                audit = task["files"][0]["audit"]
                audit.update(execution="running", conclusion=None, summary=None, result_attempt=None, progress={"completed": 0, "total": 1})
                audit["counts"]["ng_count"] = 0
                audit["checks"][0].update(execution="running", outcome="running", coverage="mapped", finding=None)
                audit["report"].update(state="not_eligible", artifact=None, generated_at=None, report_id=None)
                task["package_report"] = None
            else:
                task["files"][0]["audit"]["checks"][0]["outcome"] = "NG"
            route.fulfill(json=task)

        calls, _ = round_report_routes(page, task_reply=respond)
        page.goto(WEB + f"/tasks/{TASK}")
        expect(page.get_by_text("文件已结束 0/1", exact=True)).to_be_visible(timeout=5000)
        page.wait_for_function("() => !!window.stream")
        page.evaluate("stream.dispatchEvent(new Event('ready'))")
        wait_until(page, lambda: len(reads) >= 2, "stream connection must reconcile the task")
        expect(page.get_by_role("button", name="读取审核结果")).to_be_enabled()
        yield page, server, reads
        assert all(method == "GET" for method, _ in calls)
        browser.close()


@pytest.mark.parametrize("event", ["missing", "change", "ready", "return", "disconnected", "retry"])
def test_visible_task_reads_the_terminal_result_and_stops_observing(observed_task, event):
    page, server, reads = observed_task
    server["state"] = "done"
    if event == "missing":
        # No change or focus event and no disconnection. One reconciliation period must suffice.
        page.clock.fast_forward(30_000)
    elif event == "disconnected":
        page.evaluate("stream.dispatchEvent(new Event('end'))")
        page.clock.fast_forward(3000)
    elif event == "return":
        page.evaluate("Object.defineProperty(document, 'hidden', {configurable:true, value:true}); document.dispatchEvent(new Event('visibilitychange'))")
        before = len(reads)
        page.clock.fast_forward(60_000)
        assert len(reads) == before
        page.evaluate("delete document.hidden; document.dispatchEvent(new Event('visibilitychange'))")
    elif event == "retry":
        server["state"] = "error"
        page.clock.fast_forward(30_000)
        expect(page.get_by_text("最新进度尚未确认", exact=False)).to_be_visible(timeout=5000)
        expect(page.get_by_text("文件已结束 0/1", exact=True)).to_be_visible()
        server["state"] = "done"
        page.clock.fast_forward(30_000)
    else:
        page.evaluate("kind => stream.dispatchEvent(new MessageEvent(kind, {data:'{}'}))", event)
    expect(page.get_by_text("文件已结束 1/1", exact=True)).to_be_attached(timeout=5000)
    # The package report and the file's report are both ready.
    expect(page.get_by_role("button", name="审核报告")).to_contain_text("(2)")
    expect(page.get_by_role("banner").get_by_text("审核完成", exact=True)).to_be_visible()
    expect(page.get_by_role("banner").get_by_text("不符合 1", exact=True)).to_be_visible(timeout=5000)
    terminal = len(reads)
    page.clock.fast_forward(60_000)
    assert len(reads) == terminal and page.evaluate("stream.closed")


def test_late_progress_cannot_reopen_a_task_after_leaving_it(observed_task):
    page, server, reads = observed_task
    server["state"] = "hold"
    previous = len(reads)
    page.evaluate("stream.dispatchEvent(new MessageEvent('change', {data:'{}'}))")
    wait_until(page, lambda: len(reads) > previous, "read the original task before leaving")
    late = reads[-1]
    other = "00000000-0000-4000-8000-000000000022"
    current = {**server["held"], "id": other, "source_draft_id": other, "number": "PPAP-新审核"}
    page.route(f"**/api/audit-tasks/{other}", lambda route: route.fulfill(json=current))
    page.evaluate("id => {history.pushState({}, '', '/tasks/' + id); window.dispatchEvent(new PopStateEvent('popstate'))}", other)
    page.wait_for_function("() => stream.closed")
    expect(page.get_by_role("button", name="PPAP-新审核")).to_be_visible(timeout=5000)
    late.fulfill(json=server["held"])
    page.clock.fast_forward(60_000)
    expect(page).to_have_url(WEB + f"/tasks/{other}")
    expect(page.get_by_role("button", name="PPAP-新审核")).to_be_visible()
    expect(page.get_by_role("banner").get_by_text("审核完成", exact=True)).to_be_visible()
    assert len(reads) == previous + 1


def test_starting_the_last_file_and_summarizing_are_not_completion(observed_task):
    page, server, _ = observed_task
    server["stage"] = "audit"
    page.evaluate("stream.dispatchEvent(new MessageEvent('change', {data:'{}'}))")
    expect(page.get_by_role("progressbar", name="审核进度")).to_have_attribute("aria-valuenow", "0")
    server["stage"] = "summary"
    page.evaluate("stream.dispatchEvent(new MessageEvent('change', {data:'{}'}))")
    expect(page.get_by_text("正在汇总审核结果…", exact=True)).to_be_visible()
    expect(page.get_by_text("文件已结束 1/1", exact=True)).to_be_visible()
    expect(page.get_by_text("任务进度与文件状态不一致", exact=False)).to_have_count(0)
    expect(page.get_by_text("审核完成", exact=True)).to_have_count(0)
