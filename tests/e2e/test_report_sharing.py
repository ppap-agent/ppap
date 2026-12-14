"""The native shared-report entry reuses the fixed-artifact PDF reader."""

import hashlib
import io
import zipfile
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from .conftest import WEB, route_api_address


@pytest.mark.parametrize("stall", [False, True], ids=["ready", "stalled"])
def test_shared_report_switch_download_and_denied_revisit_never_open_private_inputs(tmp_path, stall):
    import fitz

    reports, bodies = [], {}
    for index, (name, conclusion) in enumerate((("控制计划.xlsx", "PASS"), ("尺寸检验报告.xlsx", "NG")), 1):
        with fitz.open() as document:
            sheet = document.new_page()
            sheet.insert_text((40, 60), "FROZEN REPORT " + str(index))
            if index == 1:
                sheet.insert_text((40, 90), "冻结审核报告", fontname="china-s")
            body = document.tobytes()
        reference = {"task_id": "private-task", "round_id": "frozen-round", "file_version_id": "version-" + str(index), "result_attempt": 1, "report_id": "report-" + str(index)}
        bodies[reference["report_id"]] = body
        reports.append(
            {
                "name": name,
                "conclusion": conclusion,
                "rule": {"id": "rule-" + str(index), "title": "固定要求 " + str(index)},
                "reference": reference,
                "report": {
                    "state": "ready",
                    "report_id": reference["report_id"],
                    "reason": None,
                    "artifact": {"artifact_id": "artifact-" + str(index), "filename": name + "-审核报告.pdf", "byte_size": len(body), "content_type": "application/pdf"},
                },
            }
        )
    with fitz.open() as document:
        document.new_page().insert_text((40, 60), "FROZEN PACKAGE REPORT")
        bodies["report-3"] = document.tobytes()
    package = {
        "name": "整包审核报告",
        "conclusion": "UNKNOWN",
        "rule": None,
        "reference": {"task_id": "private-task", "round_id": "frozen-round", "result_attempt": 1, "report_id": "report-3", "scope": "package"},
        "report": {
            "state": "ready",
            "report_id": "report-3",
            "reason": None,
            "artifact": {"artifact_id": "artifact-3", "filename": "PPAP-分享-整包审核报告.pdf", "byte_size": len(bodies["report-3"]), "content_type": "application/pdf"},
        },
    }
    from product.checker_verification import frozen_checker_verification

    for index, row in enumerate(reports):
        row["checker_verification"] = frozen_checker_verification(
            {
                "mode": "checker_core",
                "suite_revision_id": f"frozen-suite-{index + 1}",
                "suite_revision_number": index + 1,
                "verification": "unverified" if index == 0 else "verified",
                "samples_not_rerun": index == 1,
            }
        )
    zipped = io.BytesIO()
    with zipfile.ZipFile(zipped, "w") as archive:
        for row in reports:
            archive.writestr(row["report"]["artifact"]["filename"], bodies[row["reference"]["report_id"]])
    zip_body = zipped.getvalue()
    zip_artifact = {"artifact_id": "frozen-zip:1", "filename": "审核报告.zip", "byte_size": len(zip_body), "content_type": "application/zip"}
    calls, denied, decoder_reads = [], [False], []
    binary_reads = {"pdf": [], "zip": []}
    held_pdf, held_zip, downloads = [], [], []
    pdf_ready, zip_ready = [not stall], [not stall]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.set_default_timeout(10000)
        if stall:
            page.clock.install()
            # Retain late transport completion so expiry itself must settle the read.
            page.add_init_script(
                "const realFetch = window.fetch.bind(window); window.fetch = (url, init) => realFetch(url, "
                r"/\/audit-report-shares\/shared-one\/(pdf|zip)\?/.test(String(url)) ? {...init, signal: undefined} : init)"
            )
        page.on("download", lambda download: downloads.append(download.suggested_filename))
        route_api_address(page)
        page.on("response", lambda response: decoder_reads.append((urlsplit(response.url).path, response.status)) if "/cmaps/" in response.url else None)

        def api(route):
            request, path = route.request, urlsplit(route.request.url).path.removeprefix("/api")
            calls.append((request.method, path))
            if path == "/public-config":
                route.fulfill(
                    json={
                        "git_sha": "fixture",
                        "api_url": WEB + "/api",
                        "profile": "isolated-dev",
                        "login": "feishu",
                        "feishu_app_id": "test-app",
                        "current_access": "allowed",
                        "usage_charge_enabled": False,
                    }
                )
            elif path == "/me":
                route.fulfill(
                    json={
                        "user_id": "reader",
                        "tenant_id": "same-organization",
                        "membership": "member",
                        "display_name": "报告接收人",
                        "identity": {"provider": "feishu", "app_id": "test-app", "tenant_key": "tenant-one", "subject": "ou_reader"},
                    }
                )
            elif path == "/audit-report-shares/shared-one/reports":
                route.fulfill(status=403 if denied[0] else 200, json={"error": "access_denied"} if denied[0] else {"reports": [*reports, package], "archive": zip_artifact})
            elif path == "/audit-report-shares/shared-one/pdf":
                binary_reads["pdf"].append(request.url)
                if not pdf_ready[0]:
                    held_pdf.append(route)
                    return
                selected = parse_qs(urlsplit(request.url).query)
                report_id = selected["report_id"][0]
                assert selected["artifact_id"] == ["artifact-" + report_id[-1]]
                body = bodies[report_id]
                route.fulfill(body=body, headers={"Content-Type": "application/pdf", "X-Content-SHA256": hashlib.sha256(body).hexdigest()})
            elif path == "/audit-report-shares/shared-one/zip":
                binary_reads["zip"].append(request.url)
                if not zip_ready[0]:
                    held_zip.append(route)
                    return
                assert parse_qs(urlsplit(request.url).query)["artifact_id"] == ["frozen-zip:1"]
                route.fulfill(body=zip_body, headers={"Content-Type": "application/zip", "X-Content-SHA256": hashlib.sha256(zip_body).hexdigest()})
            else:
                route.fulfill(status=404, json={"error": "unexpected_request"})

        page.route("**/api/**", api)
        page.goto(WEB + "/audit?share=shared-one")
        expect(page.get_by_role("link", name="返回 PPAP Audit", exact=True)).to_have_attribute("href", "/tasks/new")
        navigation = page.get_by_role("navigation", name="分享的报告")
        expect(navigation.get_by_role("button")).to_have_count(3)
        expect(page.get_by_role("heading", name="控制计划.xlsx", exact=True)).to_be_visible()
        if stall:
            expect(page.get_by_text("正在读取 PDF…", exact=True)).to_be_visible()
            page.clock.fast_forward(45_000)
            expect(page.get_by_role("alert")).to_contain_text("PDF 暂时无法读取，请重新读取。")
            assert len(binary_reads["pdf"]) == 1
            pdf_ready[0] = True
            page.get_by_role("button", name="重新读取 PDF", exact=True).click()
        expect(page.get_by_role("img", name="控制计划.xlsx-审核报告.pdf · 第 1 页", exact=True)).to_be_visible()
        # The internal checker sample verification is not shown on the report page (#331).
        expect(page.get_by_role("note", name="本轮验证状态")).to_have_count(0)
        if stall:
            assert binary_reads["pdf"] == [binary_reads["pdf"][0]] * 2
        reader = page.get_by_role("region", name="当前报告")
        reader.get_by_role("textbox", name="查找内容", exact=True).fill("冻结审核报告")
        reader.get_by_role("button", name="查找下一处", exact=True).click()
        expect(reader.get_by_role("search", name="在报告中查找").get_by_role("status")).to_have_text("在第 1 页")
        assert decoder_reads and all(status == 200 for _path, status in decoder_reads)
        navigation.get_by_role("button").filter(has_text="尺寸检验报告.xlsx").click()
        expect(page.get_by_role("heading", name="尺寸检验报告.xlsx", exact=True)).to_be_visible()
        expect(page.get_by_role("note", name="本轮验证状态")).to_have_count(0)
        expect(page.get_by_role("img", name="尺寸检验报告.xlsx-审核报告.pdf · 第 1 页", exact=True)).to_be_visible()
        if stall:
            assert len(held_pdf) == 1
            with page.expect_response(lambda response: response.url == binary_reads["pdf"][0]) as late:
                body = bodies["report-1"]
                held_pdf[0].fulfill(body=body, headers={"Content-Type": "application/pdf", "X-Content-SHA256": hashlib.sha256(body).hexdigest()})
            late.value.finished()
            page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
            expect(page.get_by_role("img", name="尺寸检验报告.xlsx-审核报告.pdf · 第 1 页", exact=True)).to_be_visible()
        page.get_by_role("button", name="报告信息", exact=True).click()
        info = page.get_by_role("dialog", name="报告信息", exact=True)
        expect(info.get_by_text("固定要求 2", exact=True)).to_be_visible()
        # Internal identifiers are never shown, copied or put in a hover hint.
        expect(info.get_by_role("button", name="复制追溯信息", exact=True)).to_have_count(0)
        expect(info.locator("[title*='rule-2'], [title*='version-2']")).to_have_count(0)
        expect(info.locator("dt")).to_have_text(["报告名称", "生成时间", "原始文件", "审核规则"])
        expect(info.get_by_text("rule-2", exact=True)).to_have_count(0)
        expect(info.get_by_text("version-2", exact=True)).to_have_count(0)
        expect(info.get_by_text("未记录", exact=True)).to_be_visible()
        expect(info.get_by_text("尚未生成", exact=True)).to_have_count(0)
        info.get_by_role("button", name="关闭", exact=True).click()
        with page.expect_download() as waiting:
            page.get_by_role("button", name="下载当前报告", exact=True).click()
        download = waiting.value
        assert download.suggested_filename == "尺寸检验报告.xlsx-审核报告.pdf"
        target = tmp_path / download.suggested_filename
        download.save_as(target)
        assert target.read_bytes() == bodies["report-2"]
        if stall:
            with page.expect_request("**/api/audit-report-shares/shared-one/zip?*"):
                page.get_by_role("button", name="下载报告 ZIP", exact=True).click()
            expect(page.get_by_role("button", name="正在读取 ZIP…", exact=True)).to_be_disabled()
            page.clock.fast_forward(45_000)
            expect(page.get_by_role("alert")).to_contain_text("ZIP 暂时无法下载，请重试。")
            assert len(binary_reads["zip"]) == 1
            zip_ready[0] = True
        with page.expect_download() as waiting:
            page.get_by_role("button", name="下载报告 ZIP", exact=True).click()
        waiting.value.save_as(tmp_path / "selected.zip")
        assert (tmp_path / "selected.zip").read_bytes() == zip_body
        if stall:
            assert binary_reads["zip"] == [binary_reads["zip"][0]] * 2
            assert len(held_zip) == 1
            with page.expect_response(lambda response: response.url == binary_reads["zip"][0]) as late:
                held_zip[0].fulfill(body=zip_body, headers={"Content-Type": "application/zip", "X-Content-SHA256": hashlib.sha256(zip_body).hexdigest()})
            late.value.finished()
            page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
            assert len(downloads) == 2
        # The package report has no original file or rule of its own, and its conclusion may be 待审核.
        navigation.get_by_role("button").filter(has_text="整包审核报告").click()
        expect(navigation.get_by_role("button").filter(has_text="整包审核报告")).to_contain_text("待审核")
        expect(page.get_by_role("img", name="PPAP-分享-整包审核报告.pdf · 第 1 页", exact=True)).to_be_visible()
        page.get_by_role("button", name="报告信息", exact=True).click()
        info = page.get_by_role("dialog", name="报告信息", exact=True)
        expect(info.locator("dt")).to_have_text(["报告名称", "生成时间"])
        info.get_by_role("button", name="关闭", exact=True).click()
        expect(page.get_by_role("heading", name="审核报告", exact=True)).to_be_visible()
        assert page.locator("h1").count() == 1
        denied[0] = True
        page.reload()
        expect(page.get_by_role("alert")).to_contain_text("分享暂不可用")
        expect(page.get_by_role("button", name="下载当前报告", exact=True)).to_have_count(0)
        assert all(method == "GET" for method, _path in calls)
        assert not any(path.startswith(("/audit-tasks", "/files", "/rounds")) for _method, path in calls)
        browser.close()


def test_directory_timeout_retries_the_same_page_and_ignores_its_late_reply():
    """Only control the public directory HTTP edge; never create or send a share."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1057, "height": 853})
        page.set_default_timeout(5000)
        import fitz

        task_id, round_id, version_id, report_id, package_id = ("00000000-0000-4000-8000-00000000000" + str(n) for n in range(1, 6))
        with fitz.open() as document:
            document.new_page().insert_text((72, 72), "Frozen directory test report")
            pdf = document.tobytes()
        clause = {"id": "1", "category": "签字", "priority": None, "rule_to_check": "原件必须有签字", "type_of_rule": "text"}
        rule = {"id": "frozen-rule", "title": "控制计划规则", "body": {"kind": "engine", "type": "控制计划", "rule_profile": "v3", "customers": [], "models": [], "parts": [], "rules": [clause]}}
        version = {"id": version_id, "file_id": "original-file", "original_filename": "控制计划.xlsx", "status": "ready", "content_type": "application/octet-stream", "byte_size": 8, "sha256": None}
        audit = {
            "round_id": round_id,
            "file_version_id": version_id,
            "result_attempt": 1,
            "rule": rule,
            "execution": "completed",
            "progress": {"completed": 1, "total": 1},
            "failure": None,
            "conclusion": "NG",
            "counts": {"pass_count": 0, "ng_count": 1, "unknown_count": 0, "not_covered_count": 0, "error_count": 0},
            "checks": [
                {
                    "rule_item": clause,
                    "execution": "completed",
                    "coverage": "executed",
                    "finding": {"item_key": "1", "status": "NG", "item": "签字为空", "classification": "签字", "suggestions": "", "priority": None, "locator": None, "review": None},
                    "evidence": [],
                    "scope": None,
                    "review": None,
                }
            ],
            "unmapped_findings": [],
            "summary": {"conclusion": "NG", "text": "不符合 1 项。", "corrective_actions": [], "extended_suggestions": []},
            "report": {
                "state": "ready",
                "report_id": report_id,
                "reason": None,
                "generated_at": "2026-10-20T00:00:00Z",
                "artifact": {"artifact_id": report_id + ":1", "filename": "控制计划.xlsx-审核报告.pdf", "content_type": "application/pdf", "byte_size": len(pdf)},
                "regenerate_allowed": False,
            },
        }
        task = {
            "id": task_id,
            "number": "PPAP-目录读取测试",
            "creator": {"name": "示例用户", "mine": True},
            "state": "completed",
            "confirmation_basis_digest": None,
            "confirmation_scope": None,
            "created_at": "2026-10-20T00:00:00Z",
            "updated_at": "2026-10-20T00:00:00Z",
            "source_draft_id": task_id,
            "input_revision": 0,
            "round_id": round_id,
            "customer_preference": None,
            "completion_reason": "processed",
            "estimated_points": 500,
            "acceptance": {"request_id": "original-confirmation", "state": "accepted", "reason": None},
            "progress": {"completed": 1, "total": 1},
            "files": [
                {
                    "file": version,
                    "selection": "selected",
                    "removal_reason": None,
                    "validation": {"state": "valid", "reasons": []},
                    "match": {"state": "matched", "document_type": "控制计划", "metadata": {"customer": None, "model": None, "part": None, "part_number": None}, "rule": rule, "gaps": []},
                    "audit": audit,
                }
            ],
            "package_report": {
                "state": "ready",
                "report_id": package_id,
                "reason": None,
                "generated_at": "2026-10-20T00:00:00Z",
                "artifact": {"artifact_id": package_id + ":1", "filename": "PPAP-目录读取测试-整包审核报告.pdf", "content_type": "application/pdf", "byte_size": len(pdf)},
                "regenerate_allowed": False,
                "reference": {"task_id": task_id, "round_id": round_id, "result_attempt": 1, "report_id": package_id, "scope": "package"},
                "conclusion": "NG",
            },
        }
        calls = []
        route_api_address(page)

        def api(route):
            path = urlsplit(route.request.url).path.removeprefix("/api")
            calls.append((route.request.method, path))
            if route.request.method != "GET":
                route.fulfill(status=405, json={"error": "read_only_test"})
            elif path == "/public-config":
                route.fulfill(
                    json={
                        "git_sha": "controlled-directory",
                        "api_url": WEB + "/api",
                        "profile": "isolated-dev",
                        "login": "feishu",
                        "feishu_app_id": "test-app",
                        "current_access": "allowed",
                        "usage_charge_enabled": False,
                    }
                )
            elif path == "/me":
                route.fulfill(
                    json={
                        "display_name": "测试用户",
                        "tenant_id": "test-tenant",
                        "user_id": "test-user",
                        "membership": "member",
                        "identity": {"provider": "feishu", "app_id": "test-app", "tenant_key": "test-tenant", "subject": "test-user"},
                    }
                )
            elif path == "/audit-tasks":
                route.fulfill(json={"tasks": [], "next_offset": None})
            elif path == "/audit-tasks/" + task_id:
                route.fulfill(json=task)
            elif path == f"/audit-tasks/{task_id}/reports/{report_id}/pdf":
                route.fulfill(body=pdf, content_type="application/pdf")
            else:
                route.fulfill(status=404, json={"error": "unexpected_request"})

        page.route("**/api/**", api)
        queries, pending = [], []
        alice = {"kind": "user", "id": "alice", "display_name": "质量王工", "organization_id": "test-tenant", "eligibility": "eligible", "reason": ""}

        def directory(route):
            assert route.request.method == "GET"
            params = parse_qs(urlsplit(route.request.url).query)
            queries.append(params)
            if params.get("page_token"):
                pending.append(route)
            else:
                route.fulfill(json={"organization_id": "test-tenant", "organization_name": "测试组织", "targets": [alice], "next_page_token": "page-two" if params.get("query") else None})

        page.route("**/api/audit-share-targets?*", directory)
        # A transport may ignore AbortSignal; the native adapter must still settle.
        page.add_init_script("""
          const originalFetch = window.fetch.bind(window);
          window.fetch = (input, init) => String(input).includes('/audit-share-targets?')
            ? originalFetch(input, {...init, signal: undefined}) : originalFetch(input, init);
        """)
        page.goto(WEB + f"/tasks/{task_id}?report={version_id}")
        expect(page.get_by_role("toolbar", name="PDF 阅读工具", exact=True)).to_be_visible()
        page.clock.install()
        page.get_by_role("button", name="分享", exact=True).click()
        panel = page.get_by_role("dialog", name="分享报告", exact=True)
        search = panel.get_by_role("button", name="搜索", exact=True)
        expect(search).to_be_enabled()
        field = panel.get_by_role("textbox", name="搜索人员或群组", exact=True)
        field.fill("质量 & 王工")
        search.click()
        selected = panel.get_by_role("checkbox", name="选择人员 质量王工", exact=True)
        expect(selected).to_be_enabled()
        selected.check()
        send = panel.get_by_role("button", name="发送给 1 个目标", exact=True)
        expect(send).to_be_enabled()
        panel.get_by_role("button", name="加载更多目标", exact=True).click()
        expect(send).to_be_disabled()
        expect(panel.get_by_text("正在读取组织目录…", exact=True)).to_be_visible()
        page.clock.fast_forward(45_001)
        expect(panel.get_by_role("alert")).to_contain_text("读取组织目录超时，请重新读取目标。")
        expect(search).to_be_enabled()
        expect(selected).to_be_checked()
        assert len(pending) == 1 and len(queries) == 3
        original_query = {"query": ["质量 & 王工"], "kind": ["user"], "page_token": ["page-two"]}
        assert queries[-1] == original_query
        field.fill("尚未提交的新搜索")
        with page.expect_request(lambda request: parse_qs(urlsplit(request.url).query) == original_query):
            panel.get_by_role("button", name="重新读取目标", exact=True).click()
        expect(panel.get_by_text("正在读取组织目录…", exact=True)).to_be_visible()
        assert len(pending) == 2 and queries[-1] == original_query
        ghost = {**alice, "id": "late", "display_name": "过期响应人员"}
        with page.expect_response(lambda response: "/audit-share-targets?" in response.url):
            pending[0].fulfill(json={"organization_id": "test-tenant", "organization_name": "测试组织", "targets": [ghost], "next_page_token": None})
        page.clock.run_for(1)
        expect(panel.get_by_text("过期响应人员", exact=True)).to_have_count(0)
        expect(send).to_be_disabled()
        bob = {**alice, "id": "bob", "display_name": "质量李工"}
        pending[1].fulfill(json={"organization_id": "test-tenant", "organization_name": "测试组织", "targets": [bob], "next_page_token": None})
        expect(panel.get_by_role("checkbox", name="选择人员 质量李工", exact=True)).to_be_visible()
        expect(selected).to_be_checked()
        expect(send).to_be_enabled()
        assert len(queries) == 4
        assert all(method == "GET" for method, _path in calls)
        browser.close()
