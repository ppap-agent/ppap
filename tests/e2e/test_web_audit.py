"""The docs add-on entry page against the isolated-dev stack."""

from __future__ import annotations

import unittest

from playwright.sync_api import expect, sync_playwright

from .conftest import WEB


class DocsAddonEntryTests(unittest.TestCase):
    def test_docs_addon_entry_reports_missing_host(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page()
            page.set_viewport_size({"width": 560, "height": 600})
            page.goto(f"{WEB}/addon")
            page.wait_for_selector("text=请在飞书云文档中打开 PPAP Audit。")
            expect(page.get_by_test_id("addon-history")).to_be_visible()
            href = page.get_by_test_id("addon-history").get_attribute("href")
            # History opens the file archive page of the audit app.
            self.assertTrue(href and href.rstrip("/").endswith("/files"))
            expect(page.get_by_test_id("addon-submit")).to_be_disabled()
            browser.close()


def test_visual_fact_answer_refreshes_task_standing_and_keeps_sibling_question_open():
    from urllib.parse import urlsplit

    from .conftest import route_api_address

    task_id = "00000000-0000-4000-8000-000000000041"
    round_id = "00000000-0000-4000-8000-000000000042"
    state = {"answered": False, "last_op": "op-1", "task_reads": 0}

    def current_task():
        confirmed = (
            {
                "status": "PASS",
                "suggestions": "人工确认「原件此处的“批准”区域有手写签字吗？」的回答为是。",
                "confirmed_by": ["测试用户"],
                "confirmed_at": "2026-10-21T01:00:00Z",
                "sources": [{"file_version_id": "v-sign", "field": "page-1:sign", "value": True}],
            }
            if state["answered"]
            else None
        )
        effective = "PASS" if state["answered"] else "UNABLE"
        rules = [
            {"id": "L08:1", "category": "控制计划阶段", "priority": "P0", "rule_to_check": "表头阶段勾选生产。", "type_of_rule": "text"},
            {"id": "L08:5", "category": "底部批准栏手写签字", "priority": "P0", "rule_to_check": "底部批准栏须有手写签字。", "type_of_rule": "text"},
            {"id": "L08:6", "category": "第二页批准栏手写签字", "priority": "P0", "rule_to_check": "第二页批准栏须有手写签字。", "type_of_rule": "text"},
        ]
        rule = {"id": "rule-sign", "title": "控制计划规则", "body": {"kind": "engine", "type": "控制计划", "rule_profile": "v3", "customers": [], "models": [], "parts": [], "rules": rules}}
        checks = [
            {
                "rule_item": rules[0],
                "execution": "completed",
                "coverage": "executed",
                "outcome": "PASS",
                "attention": False,
                "review_item_key": "v-sign:rule:L08:1",
                "scope": {"total": 1, "checked": 1, "unknown": 0},
                "scope_notice": None,
                "verification_scope": "checker_execution",
                "evidence": [],
                "diagnostic_actions": [],
                "review": None,
                "finding": {
                    "item_key": "L08:1",
                    "classification": "控制计划阶段",
                    "item": "控制计划阶段",
                    "priority": "P0",
                    "locator": None,
                    "review": None,
                    "status": "PASS",
                    "suggestions": "阶段勾选生产。",
                },
            },
            {
                "rule_item": rules[1],
                "execution": "completed",
                "coverage": "executed",
                "outcome": effective,
                "attention": effective != "PASS",
                "review_item_key": "v-sign:rule:L08:5",
                "scope": {"total": 1, "checked": 0, "unknown": 1},
                "scope_notice": None,
                "verification_scope": "checker_execution",
                "evidence": [{"file_version_id": "v-sign", "kind": "visual", "label": "第 1 页", "locator": {"kind": "pdf_page", "page": 1}, "excerpt": ""}],
                "diagnostic_actions": [],
                "review": None,
                "finding": {
                    "item_key": "L08:5",
                    "classification": "底部批准栏手写签字",
                    "item": "底部批准栏手写签字",
                    "priority": "P0",
                    "locator": None,
                    "review": None,
                    "status": "UNABLE",
                    "suggestions": "图像模糊尚未能确认手写签字。",
                },
                **({"confirmation": confirmed} if confirmed else {}),
            },
            {
                "rule_item": rules[2],
                "execution": "completed",
                "coverage": "executed",
                "outcome": "UNABLE",
                "attention": True,
                "review_item_key": "v-sign:rule:L08:6",
                "scope": {"total": 1, "checked": 0, "unknown": 1},
                "scope_notice": None,
                "verification_scope": "checker_execution",
                "evidence": [{"file_version_id": "v-sign", "kind": "visual", "label": "第 2 页", "locator": {"kind": "pdf_page", "page": 2}, "excerpt": ""}],
                "diagnostic_actions": [],
                "review": None,
                "finding": {
                    "item_key": "L08:6",
                    "classification": "第二页批准栏手写签字",
                    "item": "第二页批准栏手写签字",
                    "priority": "P0",
                    "locator": None,
                    "review": None,
                    "status": "UNABLE",
                    "suggestions": "第二页图像模糊尚未能确认手写签字。",
                },
            },
        ]
        return {
            "id": task_id,
            "number": "PPAP-视觉确认",
            "creator": {"name": "测试用户", "mine": True},
            "can_review": True,
            "state": "completed",
            "created_at": "2026-10-21T00:50:00Z",
            "updated_at": "2026-10-21T00:55:00Z",
            "source_draft_id": task_id,
            "input_revision": 1,
            "round_id": round_id,
            "customer_preference": "UAES",
            "completion_reason": "processed",
            "estimated_points": 500,
            "acceptance": {"request_id": "acc-41", "state": "accepted", "reason": None},
            "progress": {"completed": 1, "total": 1},
            "files": [
                {
                    "selection": "selected",
                    "removal_reason": None,
                    "file": {
                        "id": "v-sign",
                        "file_id": "file-sign",
                        "original_filename": "16-零件提交保证书.pdf",
                        "status": "ready",
                        "content_type": "application/pdf",
                        "byte_size": 100,
                        "sha256": None,
                    },
                    "validation": {"state": "valid", "reasons": []},
                    "match": {"state": "matched", "document_type": "零件提交保证书", "metadata": {"customer": "UAES", "model": None, "part": "阀体", "part_number": "P-2"}, "rule": rule, "gaps": []},
                    "audit": {
                        "round_id": round_id,
                        "file_version_id": "v-sign",
                        "result_attempt": 1,
                        "rule": rule,
                        "execution": "completed",
                        "progress": {"completed": 3, "total": 3},
                        "failure": None,
                        "conclusion": "PASS",
                        "confirmed_conclusion": "PASS",
                        "counts": {"pass_count": 1, "ng_count": 0, "unknown_count": 2, "not_covered_count": 0, "error_count": 0},
                        "checks": checks,
                        "unmapped_findings": [],
                        "summary": {"conclusion": "PASS", "text": "符合 1 项。", "corrective_actions": [], "extended_suggestions": []},
                        "report": {"state": "not_eligible", "report_id": None, "reason": "仍有待审核项"},
                    },
                }
            ],
        }

    def fact_view():
        answered = state["answered"]
        return {
            "round_id": round_id,
            "revision": 2 if answered else 1,
            "model_calls": 0,
            "questions": [
                {
                    "file_version_id": "v-sign",
                    "field": "page-1:sign",
                    "prompt": "原件此处的“批准”区域有手写签字吗？",
                    "answer_type": "boolean",
                    "locator": {"kind": "pdf_page", "page": 1},
                    "label": "第 1 页",
                    "fingerprint": "fp-p1",
                    "clause_ids": ["L08:5"],
                    "item_keys": ["v-sign:rule:L08:5"],
                    "answered": answered,
                },
                {
                    "file_version_id": "v-sign",
                    "field": "page-2:sign",
                    "prompt": "原件此处的第2页“批准”区域有手写签字吗？",
                    "answer_type": "boolean",
                    "locator": {"kind": "pdf_page", "page": 2},
                    "label": "第 2 页",
                    "fingerprint": "fp-p2",
                    "clause_ids": ["L08:6"],
                    "item_keys": ["v-sign:rule:L08:6"],
                    "answered": False,
                },
            ],
            "answers": (
                [
                    {
                        "round_id": round_id,
                        "operation_id": state["last_op"],
                        "file_version_id": "v-sign",
                        "field": "page-1:sign",
                        "prompt": "原件此处的“批准”区域有手写签字吗？",
                        "answer_type": "boolean",
                        "value": True,
                        "answered_by": "测试用户",
                        "answered_at": "2026-10-21T01:00:00Z",
                    }
                ]
                if answered
                else []
            ),
            "results": (
                [
                    {
                        "item_key": "v-sign:rule:L08:5",
                        "status": "PASS",
                        "suggestions": "人工确认「原件此处的“批准”区域有手写签字吗？」的回答为是。",
                        "confirmed_by": ["测试用户"],
                        "confirmed_at": "2026-10-21T01:00:00Z",
                        "sources": [{"file_version_id": "v-sign", "field": "page-1:sign", "value": True}],
                    }
                ]
                if answered
                else []
            ),
        }

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.set_default_timeout(5000)
        route_api_address(page)

        def api(route):
            request = route.request
            path = urlsplit(request.url).path.removeprefix("/api")
            if path == "/public-config":
                route.fulfill(
                    json={
                        "git_sha": "visual-fact-live",
                        "api_url": WEB + "/api",
                        "profile": "isolated-dev",
                        "login": "isolated-dev",
                        "feishu_app_id": "",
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
                        "identity": {"provider": "isolated-dev", "app_id": "test-app", "tenant_key": "test-tenant", "subject": "test-user"},
                    }
                )
            elif path == "/audit-customers":
                route.fulfill(json={"customers": [{"customer_id": "uaes", "name": "UAES", "key": "UAES", "coverage": None}], "unregistered": [], "type_names": {}})
            elif path == "/audit-tasks":
                route.fulfill(json={"tasks": [current_task()], "next_offset": None})
            elif path == "/audit-tasks/" + task_id:
                state["task_reads"] += 1
                route.fulfill(json=current_task())
            elif path.endswith("/signoff"):
                route.fulfill(json={"round_id": round_id, "state": "unsigned", "can_sign": False, "can_withdraw": False, "reason": None, "history": []})
            elif path == f"/audit-rounds/{round_id}/fact-answers" and request.method == "GET":
                route.fulfill(json=fact_view())
            elif path == f"/audit-rounds/{round_id}/fact-answers" and request.method == "POST":
                body = request.post_data_json
                assert body["file_version_id"] == "v-sign" and body["field"] == "page-1:sign" and body["value"] is True
                state["answered"] = True
                state["last_op"] = body["operation_id"]
                view = fact_view()
                route.fulfill(
                    json={"round_id": round_id, "operation_id": body["operation_id"], "revision": view["revision"], "model_calls": 0, "answer": view["answers"][0], "results": view["results"]}
                )
            else:
                route.fulfill(status=404, json={"error": "unexpected_request"})

        page.route("**/api/**", api)
        page.goto(WEB + "/tasks/" + task_id)
        facts = page.get_by_role("region", name="原件事实确认", exact=True)
        expect(facts).to_contain_text("待确认 2 项 · 人工确认结果 0 项")
        expect(page.get_by_role("navigation", name="文件队列", exact=True)).to_contain_text("另 2 项待审核")
        pending = page.get_by_role("banner").get_by_role("button", name="待审核 2", exact=True)
        pending.click()
        checks = page.get_by_role("region", name="审核项", exact=True)
        expect(checks.get_by_text("底部批准栏手写签字", exact=True)).to_be_in_viewport()
        expect(checks.get_by_text("控制计划阶段", exact=True)).to_have_count(0)
        page.go_back()
        expect(pending).to_be_focused()
        reads_before = state["task_reads"]

        question_one = facts.get_by_role("article", name="原件此处的“批准”区域有手写签字吗？", exact=True)
        expect(question_one).to_be_visible()
        question_one.get_by_role("radiogroup", name="原件此处的“批准”区域有手写签字吗？", exact=True).locator("label", has_text="是").locator('[role="radio"]').click()
        page.get_by_role("button", name="跳至需关注项").click()
        issue = page.get_by_role("button", name="底部批准栏手写签字", exact=True)
        expect(issue).to_be_focused()
        issue.press("Enter")
        expect(page.get_by_role("region", name="审核项", exact=True).get_by_text("底部批准栏手写签字", exact=True)).to_be_in_viewport()
        page.go_back()
        expect(issue).to_be_focused()
        expect(question_one.get_by_role("radio", name="是", exact=True)).to_be_checked()
        question_one.get_by_role("button", name="保存回答", exact=True).click()

        expect(facts).to_contain_text("待确认 1 项 · 人工确认结果 1 项")
        assert state["task_reads"] > reads_before
        expect(page.get_by_role("navigation", name="文件队列", exact=True)).to_contain_text("另 1 项待审核")
        expect(facts.get_by_role("article", name="原件此处的第2页“批准”区域有手写签字吗？", exact=True)).to_be_visible()

        page.get_by_role("navigation", name="文件队列", exact=True).get_by_role("button", name="16-零件提交保证书.pdf", exact=True).click()
        detail = page.get_by_role("region", name="审核详情", exact=True)
        expect(detail).to_contain_text("另 1 项待审核")
        page.get_by_role("group", name="审核结果筛选", exact=True).get_by_role("button", name="全部", exact=True).click()
        confirmed_row = page.get_by_role("region", name="审核项", exact=True).locator("tbody tr", has_text="底部批准栏手写签字")
        expect(confirmed_row).to_contain_text("符合")
        expect(confirmed_row).to_contain_text("人工确认")
        expect(confirmed_row).to_contain_text("原机器结果：待审核")
        expect(confirmed_row).to_contain_text("测试用户")
        expect(confirmed_row.locator("time")).to_have_attribute("datetime", "2026-10-21T01:00:00Z")
        browser.close()
