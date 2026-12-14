"""Actual browser/API/PG/Worker journeys with explicit Standard Suite adoption.

Metadata transport and Core RPC/guest OS boundaries are controlled. No business
HTTP response or Checker result is mocked. These cases do not certify process
isolation, external model quality, Feishu delivery, charging, or visual judgments.
"""

import io
import json
import os
import re
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path

import fitz
import httpx
import pytest
import uvicorn
from api import create_app
from openpyxl import Workbook
from product import build_product_store
from product.customers import customer_name
from product.identity import SESSION_COOKIE
from product.settings import Settings
from worker import process_claimed

pytest.importorskip("playwright.sync_api")
from documents.ai import AIResult
from playwright.sync_api import expect, sync_playwright  # noqa: E402


class Metadata:
    def __init__(self, customer):
        self.customer = customer

    def __call__(self, operation, **kwargs):
        if operation == "document_metadata_extraction":
            return AIResult({"customer": self.customer, "part_number": "P12345"})
        if operation == "document_classification":
            return AIResult({"document_type": "过程特殊特性清单"})
        raise AssertionError("Unexpected external operation in a native XLSX journey")


def original(customer):
    book = Workbook()
    sheet = book.active
    sheet.title = "特殊特性清单"
    sheet.append(["客户", customer])
    if customer == "UAES":
        sheet.append(["物料名称", "支架"])
        sheet.append(["物料编号", "P12345"])
        sheet.append(["编号", "产品特性", "特性及公差", "特性类型"])
        sheet.append([1, "孔径", None, "CC"])
    elif customer == "理想":
        sheet.append(["零件名称", "支架", "零件号", "P12345"])
        sheet.append(["供应商名称", None, "供应商编码", "S01"])
        columns = ["过程/流程步骤", "部件(来料检时涉及)", "客户要求/功能要求", "特性名称", "检验岗位", "产品/过程特性分类", "名义值/规格中心值", "规格下限", "规格上限"]
        controls = ["测量设备", "测量方式", "防错控制", "检查控制", "抽样频率", "SPC监控", "SPC线上管理计划时间", "说明（关键要求/操作参数等）"]
        sheet.append(columns + ["T1-特性监控方法"] + [None] * 7 + ["现有管理方式风险评估", "高风险管理项预防措施"])
        sheet.append([None] * 9 + controls)
        sheet.merge_cells("J4:Q4")
        for column in (*range(1, 10), 18, 19):
            sheet.merge_cells(start_row=4, end_row=5, start_column=column, end_column=column)
        sheet.append(["10 压装", "衬套", "定位", "孔径", "检验", "产品", 10, 9.9, 10.1] + ["适用"] * 8 + ["高风险", "定位防错"])
    else:
        sheet.append(["P12345 特殊特性清单"])
        names = ["零件编号", "零件名称", "特性分类", "特性描述", "特性值", "特性类别", "特殊特性种类", "控制方法（制造过程）", "防错方案描述", "频次", "样本数"]
        sheet.append(names)
        sheet.append(["P12345", "支架", "产品", "孔径", "10±0.1", "CC", "CC", "量规", "定位", "每班", None])
    stream = io.BytesIO()
    book.save(stream)
    book.close()
    return stream.getvalue()


@pytest.fixture
def running_product(auth_store_factory, v4_objects, core_system, tmp_path, request):
    customer = request.param
    settings = Settings(usage_charge_enabled=False, feishu_app_id="native-v4", git_sha="a" * 40)
    admin = auth_store_factory(settings)
    admin.objects = v4_objects
    principal = admin.upsert_feishu_identity("browser-v4", "member")
    suites = {"UAES": ("UAES:U12",), "理想": ("理想:L12",), "蔚来": ("蔚来:N04", "蔚来:N02")}
    core_system.adopt_standard(admin, principal, *suites[customer])
    core_system.install(admin, guest_process=True)
    api = build_product_store(settings, objects=admin.objects, role="api")
    worker = build_product_store(settings, objects=admin.objects, role="worker")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    api_url = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(create_app(settings, auth_store=api), log_level="warning"))
    api_thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    api_thread.start()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        web_port = probe.getsockname()[1]
    web = f"http://127.0.0.1:{web_port}"
    log = (tmp_path / "web.log").open("w+")
    request.node.web_log = tmp_path / "web.log"
    root = Path(__file__).resolve().parents[3]
    vite = subprocess.Popen(
        ["pnpm", "exec", "vite", "--host", "127.0.0.1", "--port", str(web_port), "--strictPort"],
        cwd=root / "apps/web",
        env={**os.environ, "PPAP_PUBLIC_API_URL": api_url},
        stdout=log,
        stderr=log,
        start_new_session=True,
    )
    stop = threading.Event()
    errors = []

    def work():
        while not stop.wait(0.05):
            try:
                job = worker.claim_job("native-browser")
                if job:
                    started = time.monotonic()
                    result = process_claimed(worker, job, "native-browser", rule_ai=Metadata(customer))
                    if job.kind == "audit":
                        failures = [{key: row.get(key) for key in ("status", "suggestions", "item_key")} for row in result.get("findings", []) if row.get("status") == "ERR"]
                        if result.get("error_code") or failures:
                            print(f"audit execution diagnostics: {result.get('error_code') or failures}", flush=True)
                    print(f"worker job {job.kind} took {time.monotonic() - started:.2f}s", flush=True)
            except Exception as error:
                errors.append(type(error).__name__)
                return

    worker_thread = threading.Thread(target=work, daemon=True)
    try:
        deadline = time.monotonic() + 45
        while True:
            try:
                if httpx.get(web + "/runtime-config.json", timeout=1).status_code == 200 and server.started:
                    break
            except httpx.HTTPError:
                pass
            assert vite.poll() is None, "Native Web did not start"
            assert time.monotonic() < deadline, "Native product server startup timed out"
            time.sleep(0.1)
        worker_thread.start()
        yield web, admin.create_session(principal), errors, admin, principal
    finally:
        stop.set()
        if worker_thread.ident:
            worker_thread.join()
        server.should_exit = True
        api_thread.join()
        try:
            os.killpg(vite.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            vite.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(vite.pid, signal.SIGKILL)
            vite.wait(timeout=5)
        listener.close()
        log.close()
        assert not errors, errors


def print_page(page, *, asset_diagnostics=(), screenshot=None):
    """Collect independent failure evidence without replacing the test exception."""
    for snapshot in asset_diagnostics:
        try:
            print("Browser asset diagnostics:", json.dumps(snapshot()), flush=True)
        except Exception:
            print("Browser asset diagnostics unavailable", flush=True)
    try:
        print(f"Page at failure: {page.url}", flush=True)
    except Exception:
        print("Page URL at failure unavailable", flush=True)
    try:
        document = page.locator("body").evaluate(
            """() => ({
                readyState: document.readyState, appChildren: document.getElementById('app')?.childElementCount ?? null,
                bodyTextLength: document.body.innerText.length, bodyAriaHidden: document.body.getAttribute('aria-hidden')
            })""",
            timeout=1000,
        )
        print("Document at failure:", json.dumps(document), flush=True)
    except Exception:
        print("Document at failure unavailable", flush=True)
    try:
        print(page.locator("body").aria_snapshot(timeout=1000)[:4000], flush=True)
    except Exception:
        print("Page ARIA at failure unavailable", flush=True)
    if screenshot is not None:
        try:
            page.screenshot(path=screenshot, full_page=True)
        except Exception:
            print("Page screenshot at failure unavailable", flush=True)


@pytest.mark.parametrize("running_product", ["UAES", "理想", "蔚来"], indirect=True)
def test_customer_intake_to_original_issue(running_product, core_system, request, observe_browser_assets):
    web, session, errors, _admin, _principal = running_product
    customer = request.node.callspec.params["running_product"]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 1000}, accept_downloads=True)
        context.add_cookies([{"name": SESSION_COOKIE, "value": session, "url": web, "httpOnly": True}])
        page = context.new_page()
        asset_diagnostics = [observe_browser_assets(page, web)]
        page.set_default_timeout(20000)
        try:
            page.goto(web + "/tasks/new")
            picker = page.get_by_role("combobox", name="审核客户", exact=True)
            expect(picker).to_be_visible()
            picker.click()
            page.get_by_role("option", name=customer_name("理想" if customer != "理想" else "蔚来"), exact=False).click()
            picker.click()
            page.get_by_role("option", name=customer_name(customer), exact=False).click()
            default = page.request.get(web + "/api/audit-customers/default")
            assert default.status == 200 and default.json()["customer_preference"] is None
            if customer == "UAES":
                page.get_by_role("button", name="设为企业默认", exact=True).click()
                dialog = page.get_by_role("dialog", name="更改企业默认客户？")
                dialog.get_by_role("button", name="取消", exact=True).click()
                assert page.request.get(web + "/api/audit-customers/default").json() == default.json()
                page.get_by_role("button", name="设为企业默认", exact=True).click()
                page.get_by_role("button", name="确认更改", exact=True).click()
                expect(page.get_by_role("status")).to_contain_text("已保存企业默认")
                saved_default = page.request.get(web + "/api/audit-customers/default").json()
                assert saved_default == {"customer_preference": "UAES", "revision": 1}
                page.goto(web + "/tasks/new")
                expect(picker).to_contain_text(customer_name("UAES"))
                picker.click()
                page.get_by_role("option", name=customer_name("理想"), exact=False).click()
                assert page.request.get(web + "/api/audit-customers/default").json() == saved_default
                picker.click()
                page.get_by_role("option", name=customer_name("UAES"), exact=False).click()
            source_bytes = original(customer)
            with page.expect_file_chooser() as choose:
                page.get_by_role("button", name="选择本地文件", exact=True).click()
            choose.value.set_files({"name": "特殊特性清单.xlsx", "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "buffer": source_bytes})
            # The file stays on the upload page until the person reviews the batch.
            expect(page.get_by_role("button", name="核对送审范围", exact=True)).to_be_enabled(timeout=30000)
            page.get_by_role("button", name="核对送审范围", exact=True).click()
            expect(page.get_by_role("heading", name="预检并匹配规则", exact=True)).to_be_visible(timeout=30000)
            expect(page.get_by_role("button", name="开始审核", exact=True)).to_be_enabled(timeout=30000)
            # Reload reads the same actual database record.
            page.reload()
            expect(page.get_by_role("button", name="开始审核", exact=True)).to_be_enabled()
            page.get_by_role("button", name="开始审核", exact=True).click()
            issue = "不符合"
            result_file = page.get_by_role("navigation", name="文件队列", exact=True).get_by_role("button", name="特殊特性清单.xlsx", exact=True)
            expect(result_file).to_have_accessible_description(re.compile("^" + issue), timeout=30000)
            result_file.click()
            page.get_by_role("group", name="审核结果筛选", exact=True).get_by_role("button", name="不符合", exact=True).click()
            # The basis is read in the row; a location opens the frozen original there.
            row = page.get_by_role("region", name="审核项", exact=True).get_by_role("row").nth(1)
            expect(row.get_by_role("cell").nth(3)).not_to_be_empty()
            # The 蔚来 reader reports this finding without a cell locator; its original opens directly.
            if customer == "蔚来":
                page.get_by_role("button", name="查看原件", exact=True).click()
            else:
                row.get_by_role("list", name="证据位置", exact=True).get_by_role("button").first.click()
            preview = page.get_by_role("dialog", name="原件对照", exact=True).get_by_role("region", name="原件预览", exact=True)
            expect(preview).to_be_visible()
            download_link = preview.get_by_role("link", name="下载原件", exact=True)
            expect(download_link).to_be_visible()
            original_response = page.request.get(web + download_link.get_attribute("href") if download_link.get_attribute("href").startswith("/") else download_link.get_attribute("href"))
            assert original_response.status == 200
            assert original_response.body() == source_bytes
            page.keyboard.press("Escape")
            expect(page.get_by_role("dialog", name="原件对照", exact=True)).to_have_count(0)
            page.get_by_role("button", name="审核报告", exact=True).click()
            report_download = page.get_by_role("button", name="下载当前报告", exact=True)
            expect(report_download).to_be_enabled(timeout=30000)
            with page.expect_download() as report_file:
                report_download.click()
            assert Path(report_file.value.path()).read_bytes().startswith(b"%PDF")
            page.reload()
            expect(page.get_by_role("region", name="逐文件审核报告", exact=True)).to_be_visible()
            if customer == "UAES":
                old_url = page.url
                tasks = page.request.get(web + "/api/audit-tasks").json()
                old_tasks = tasks.get("tasks", [])
                assert old_tasks
                frozen_task = next(row for row in old_tasks if row.get("round_id"))
                frozen = page.request.get(web + "/api/audit-tasks/" + frozen_task["id"]).json()
                fresh = context.new_page()
                asset_diagnostics.append(observe_browser_assets(fresh, web))
                fresh.goto(web + "/tasks/new")
                expect(fresh.get_by_role("combobox", name="审核客户", exact=True)).to_contain_text(customer_name("UAES"))
                fresh.get_by_role("combobox", name="审核客户", exact=True).click()
                fresh.get_by_role("option", name=customer_name("理想"), exact=False).click()
                fresh.get_by_role("button", name="设为企业默认", exact=True).click()
                fresh.get_by_role("button", name="确认更改", exact=True).click()
                expect(fresh.get_by_role("status")).to_contain_text("已保存企业默认")
                assert fresh.request.get(web + "/api/audit-customers/default").json() == {"customer_preference": "理想", "revision": 2}
                fresh.close()
                restored = page.request.get(web + "/api/audit-tasks/" + frozen_task["id"]).json()
                assert restored["customer_preference"] == frozen["customer_preference"] == "UAES"
                assert restored["round_id"] == frozen["round_id"] and restored["files"] == frozen["files"]
                assert page.url == old_url
            assert core_system.calls >= 1, "The audit must execute through Core"
            assert not errors, errors
        except BaseException:
            print_page(page, asset_diagnostics=asset_diagnostics, screenshot=str(Path("/tmp") / f"ppap-v4-real-browser-{customer}.png"))
            raise
        finally:
            context.close()
            browser.close()


@pytest.mark.parametrize("running_product", ["UAES"], indirect=True)
def test_uncertain_scan_can_be_confirmed_and_audited(running_product, core_system, monkeypatch):
    web, session, errors, admin, principal = running_product
    classifications = []

    read = Metadata.__call__

    def uncertain(self, operation, **kwargs):
        if operation == "document_classification":
            classifications.append((kwargs["purpose"], len(kwargs["images"])))
            return AIResult({"document_type": "未知"})
        return read(self, operation, **kwargs)

    monkeypatch.setattr(Metadata, "__call__", uncertain)
    with fitz.open() as source, fitz.open() as scan:
        sheet = source.new_page()
        sheet.draw_rect(fitz.Rect(32, 32, 180, 90), fill=(0, 0, 0))
        page_image = scan.new_page()
        page_image.insert_image(page_image.rect, pixmap=sheet.get_pixmap())
        content = scan.tobytes()
    chosen = next(rule for rule in admin.audit_rule_choices(principal.tenant_id) if rule["customers"] == ["UAES"] and rule["type"] == "过程特殊特性清单")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 1000})
        context.add_cookies([{"name": SESSION_COOKIE, "value": session, "url": web, "httpOnly": True}])
        page = context.new_page()
        page.set_default_timeout(15000)
        try:
            page.goto(web + "/tasks/new")
            page.get_by_role("combobox", name="审核客户", exact=True).click()
            page.get_by_role("option", name=customer_name("UAES"), exact=False).click()
            with page.expect_file_chooser() as choose:
                page.get_by_role("button", name="选择本地文件", exact=True).click()
            choose.value.set_files({"name": "扫描件.pdf", "mimeType": "application/pdf", "buffer": content})
            expect(page.get_by_text("类型待确认", exact=False)).to_be_visible(timeout=30000)
            page.get_by_role("button", name="核对送审范围", exact=True).click()
            page.get_by_role("button", name="手动选择规则", exact=True).click()
            start = page.get_by_role("button", name="开始审核", exact=True)
            expect(start).to_be_disabled()
            task_id = page.url.rsplit("/", 1)[-1]
            before = admin.get_audit_task(principal, task_id)
            (original,) = before["files"]
            assert "matching_document_type_required" in original["match"]["gaps"]
            assert not before["round_id"] and not before["confirmation_scope"]
            assert classifications == [("vision", 1)]
            page.get_by_role("combobox", name="扫描件.pdf 的适用规则", exact=True).click()
            page.get_by_role("option", name=chosen["title"], exact=True).click()
            page.get_by_role("button", name="按所选规则重新识别", exact=True).click()
            expect(start).to_be_enabled(timeout=30000)
            task = admin.get_audit_task(principal, task_id)
            (row,) = task["files"]
            assert row["match"]["rule"]["id"] == chosen["id"]
            assert "scanned_document" in row["match"]["gaps"]
            assert task["confirmation_scope"]["target_file_version_ids"] == [row["file"]["id"]]
            assert row["file"]["id"] == original["file"]["id"] and row["validation_id"] == original["validation_id"]
            assert not task["round_id"]
            start.click()
            result = page.get_by_role("navigation", name="文件队列", exact=True).get_by_role("button", name="扫描件.pdf", exact=True)
            # This page has no readable fields and the guest has no model. It must be audited
            # and left for review, without inventing values, skipping the scan or failing execution.
            expect(result).to_have_accessible_description(re.compile("^待审核"), timeout=30000)
            result.click()
            expect(page.get_by_role("region", name="审核项", exact=True).get_by_role("row").nth(1)).to_be_visible()
            completed = admin.get_audit_task(principal, task_id)
            assert completed["round_id"] and completed["files"][0]["file"]["id"] == row["file"]["id"]
            audit = completed["files"][0]["audit"]
            assert audit["execution"] == "completed" and audit["checks"]
            assert all(check["coverage"] == "executed" and check["finding"]["status"] != "ERR" for check in audit["checks"])
            assert any(check["finding"]["status"] == "UNABLE" for check in audit["checks"])
            assert classifications == [("vision", 1)]
            assert core_system.calls >= 1 and not errors
        except BaseException:
            print_page(page)
            raise
        finally:
            context.close()
            browser.close()
