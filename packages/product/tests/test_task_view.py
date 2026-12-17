import unittest
from copy import deepcopy
from unittest.mock import MagicMock

import pytest
from product.store.store import AuthStore
from product.store.task_view import has_execution_error, pending_count, report_eligible, round_file_audits, round_read_view, task_round_view


def frozen_round(execution="completed"):
    return {
        "id": "round-1",
        "execution": execution,
        "result_attempt": 1 if execution in {"completed", "failed"} else None,
        "failure": None,
        "coverage": {"rule_items": [{"file_version_id": "version-a", "id": "clause-a", "coverage": "unsupported", "reason": "没有对应的标准检查器"}]},
        "findings": [],
        "inputs": [
            {
                "role": "target",
                "file_version_id": "version-a",
                "rule": {"id": "rule-a", "title": "控制计划要求", "body": {"kind": "engine", "rules": [{"id": "clause-a", "category": "控制计划", "rule_to_check": "核对检验频次"}]}},
            }
        ],
    }


def task_input():
    return {"id": "task-1", "files": [{"file": {"id": "version-a"}, "selection": "selected"}]}


def checked_round(status="NG"):
    round = frozen_round()
    round["coverage"]["rule_items"][0].update(
        coverage="executed",
        rule_version_id="rule-a",
        rule_item_id="clause-a",
        item_key="version-a:rule:clause-a",
        status=status,
        rule_to_check="核对检验频次",
    )
    round["findings"] = [
        {
            "item_key": "version-a:rule:clause-a",
            "item": "核对检验频次",
            "status": status,
            "review": None,
            "locator": {
                "file_version_id": "version-a",
                "rule_item_id": "clause-a",
                "semantic": {
                    "rule_version_id": "rule-a",
                    "clause_id": "clause-a",
                    "rule_text": "核对检验频次",
                    "scope": {"total": 2, "checked": 2, "unknown": 0},
                    "sources": [{"file_version_id": "version-a", "locator": {"kind": "xlsx_cell", "sheet": "参数", "cell": "B2"}, "excerpt": "每小时"}],
                },
            },
        }
    ]
    return round


@pytest.mark.parametrize("status", ["PASS", "NG"])
def test_predecessor_read_view_uses_confirmed_fact_receipts(status):
    frozen = checked_round("UNABLE")
    finding = frozen["findings"][0]
    rule = frozen["inputs"][0]["rule"]
    row = ("round-1", "completed", frozen["coverage"], None, "draft-1", 1, None, None, False, None, [], False, "owner", None, None)
    file = ("target", "version-a", "file-a", "原件.xlsx", "ready", rule["id"], rule["title"], rule["body"], "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", 100, "sha", None)
    finding_row = (finding["item_key"], "检测", finding["item"], "P0", "UNABLE", "待人工确认", finding["locator"], None)
    result = {"item_key": finding["item_key"], "status": status, "suggestions": "按原件事实复算", "confirmed_by": ["张三"], "confirmed_at": "2026-11-17T08:00:00+00:00", "sources": []}
    conn = MagicMock()

    def execute(sql, params):
        query = MagicMock()
        if "FROM product.original_fact_answers" in sql:
            assert params == ("round-1",)
            query.fetchall.return_value = [({"results": [result]},)]
        elif "FROM product.audit_rounds a" in sql:
            query.fetchone.return_value = row
        elif "FROM product.round_inputs" in sql:
            query.fetchall.return_value = [file]
        elif "FROM product.findings" in sql:
            query.fetchall.return_value = [finding_row]
        elif "FROM engine.jobs" in sql:
            query.fetchone.return_value = None
        else:
            query.fetchall.return_value = []
        return query

    conn.execute.side_effect = execute
    body = AuthStore._round_public(MagicMock(), conn, "round-1", read_view=True)
    assert "fact_results" not in body
    assert body["findings"][0]["status"] == "UNABLE"
    view = body["read_view"]
    audit = view["files"][0]["audit"]
    assert audit["checks"][0]["outcome"] == audit["confirmed_conclusion"] == status


class TaskRoundViewTests(unittest.TestCase):
    def test_correction_history_in_a_partial_view_only_quotes_the_current_visible_original(self):
        from audit.models import EvidenceSource, ExcelCell
        from audit.proofs import ClauseProof, Met
        from product.store.task_view import public_finding

        cell = EvidenceSource(file_version_id="current", kind="structure", locator=ExcelCell(sheet="Sheet", cell="C1"), excerpt="P-1")
        proof = ClauseProof(outcomes=(Met(witnesses=(cell,), summary="原件零件号为 P-1"),))
        review = {"decision": "corrected", "status": "PASS", "program_status": "UNABLE", "program_reason": "原程序引用旧参照", "reason": "复核记录引用旧参照"}
        semantic = {"clause_proof": proof.model_dump(mode="json"), "diagnostic_schema_version": "2", "sources": [cell.model_dump(mode="json")], "deep_review": review}
        finding = {"status": "PASS", "suggestions": "深度复核订正（程序原结论 无法判断：原程序引用旧参照）：原件零件号为 P-1。", "locator": {"semantic": semantic}}
        partial = public_finding(finding, {"current"}, full_round=False)
        self.assertNotIn("旧参照", str(partial))
        self.assertEqual(partial["suggestions"], "深度复核订正（程序原结论 无法判断）：" + proof.derive_reason())
        self.assertEqual(public_finding(finding, {"current", "ref"})["suggestions"], finding["suggestions"])

    def test_actions_bind_to_this_frozen_rule_and_only_reveal_visible_operands(self):
        data = checked_round()
        data["inputs"].append({"file_version_id": "version-ref", "role": "reference", "rule": None})
        task = task_input()
        task["files"].append({"file": {"id": "version-ref"}, "selection": "selected"})
        semantic = data["findings"][0]["locator"]["semantic"]
        first = semantic["sources"][0]
        second = {**first, "file_version_id": "version-ref", "excerpt": "另一个值"}
        semantic["sources"].append(second)
        semantic.update(
            diagnostic_schema_version="1",
            diagnostic_points=[
                {
                    "kind": "mismatch",
                    "point_id": "frequency",
                    "field": "检验频次",
                    "expected_role": "计划",
                    "actual_role": "记录",
                    "expected": first["excerpt"],
                    "actual": second["excerpt"],
                    "sources": [first, second],
                }
            ],
        )
        semantic["deep_review"] = {"decision": "amended", "program_status": "NG", "reason": f"对照到{second['excerpt']}", "patches": [{"original_source": second}]}
        before = deepcopy(data)
        current = task_round_view(task, data)["files"][0]["audit"]["checks"][0]
        archived = round_read_view(data, {"version-a": {"id": "version-a"}, "version-ref": {"id": "version-ref"}})["files"][0]["audit"]["checks"][0]
        actions = current["diagnostic_actions"]
        self.assertEqual(archived["diagnostic_actions"], actions)
        self.assertNotIn("diagnostic_points", current["finding"]["locator"]["semantic"])
        self.assertEqual([(a["kind"], a["action_kind"], a["sources"]) for a in actions], [("mismatch", "verify", current["evidence"])])
        self.assertEqual(data, before)

        # No counts, actions or suggestion of which value to change when one side is outside the task view.
        narrower = round_file_audits(data, {"version-a"})["version-a"]["checks"][0]
        self.assertNotIn("diagnostic_actions", narrower)
        self.assertIn("另一个值", current["finding"]["locator"]["semantic"]["deep_review"]["reason"])
        self.assertNotIn("另一个值", str(narrower))
        self.assertEqual(narrower["outcome"], current["outcome"])
        semantic["rule_version_id"] = "older-rule"
        self.assertNotIn("diagnostic_actions", task_round_view(task, data)["files"][0]["audit"]["checks"][0])

    def test_study_can_point_to_another_target_without_collapsing_either_verdict(self):
        round = checked_round()
        owner = round["findings"][0]["locator"]["semantic"]
        cell = {**owner["sources"][0], "excerpt": "件号："}
        owner.update(sources=[cell], diagnostic_schema_version="1", diagnostic_points=[{"kind": "missing_required_field", "point_id": "part", "field": "件号", "sources": [cell]}])
        frozen = deepcopy(round["inputs"][0])
        frozen.update(file_version_id="study", rule={"id": "study-rule", "body": {"rules": [{"id": "compare", "rule_to_check": "按件号比较", "category": "研究报告"}]}})
        round["inputs"].append(frozen)
        round["findings"].append(
            {
                "item_key": "study:compare",
                "status": "UNABLE",
                "locator": {
                    "file_version_id": "study",
                    "rule_item_id": "compare",
                    "semantic": {
                        "rule_version_id": "study-rule",
                        "clause_id": "compare",
                        "sources": [cell],
                        "diagnostic_schema_version": "1",
                        "diagnostic_points": [{"kind": "blocked_by", "point_id": "pair", "dependency_clause_id": "clause-a", "dependency_point_id": "part", "sources": [cell]}],
                    },
                },
            }
        )
        task = task_input()
        task["files"].append({"file": {"id": "study"}, "selection": "selected"})
        views = [task_round_view(task, round), round_read_view(round, {"version-a": {"id": "version-a"}, "study": {"id": "study"}})]
        for view in views:
            a, b = [row["audit"]["checks"][0] for row in view["files"]]
            self.assertEqual((a["outcome"], b["outcome"]), ("NG", "UNABLE"))
            self.assertEqual(a["diagnostic_actions"][0]["action_kind"], "complete_field")
            action = b["diagnostic_actions"][0]
            self.assertEqual((action["action_kind"], action["dependency_file_version_id"], action["dependency_point_id"]), ("blocked", "version-a", "part"))

    def test_checker_diagnostics_remain_when_a_source_is_outside_the_round(self):
        round = frozen_round()
        round["coverage"]["rule_items"][0].update(
            coverage="executed",
            verification_scope="checker_execution",
            status="UNABLE",
            rule_version_id="rule-a",
            rule_item_id="clause-a",
            item_key="version-a:rule:clause-a",
            rule_to_check="核对检验频次",
            checks_performed=1,
        )
        round["findings"] = [
            {
                "item_key": "version-a:rule:clause-a",
                "item": "核对检验频次",
                "status": "UNABLE",
                "suggestions": "未能读取",
                "review": None,
                "locator": {
                    "file_version_id": "version-a",
                    "rule_item_id": "clause-a",
                    "semantic": {
                        "rule_version_id": "rule-a",
                        "clause_id": "clause-a",
                        "rule_text": "核对检验频次",
                        "verification_scope": "checker_execution",
                        "checks_performed": 1,
                        "diagnostics": [{"code": "page_location_failed", "message": "第3页未能定位表格"}],
                        "sources": [{"file_version_id": "not-in-round", "locator": {"kind": "xlsx_cell", "sheet": "S", "cell": "A1"}, "excerpt": ""}],
                    },
                },
            }
        ]
        check = task_round_view(task_input(), round)["files"][0]["audit"]["checks"][0]
        self.assertIn("有来源不在本轮冻结文件中", check["scope_notice"])
        self.assertIn("第3页未能定位表格", check["scope_notice"])
        # Diagnostic codes, assertion counts and provenance wording are internal (#331 AC-16).
        for internal in ("page_location_failed", "次断言", "trace"):
            self.assertNotIn(internal, check["scope_notice"])

    def test_pdf_cell_is_preserved_in_task_and_historical_evidence(self):
        for page, row, column in ((1, 1, 1), (3, 12, 4)):
            with self.subTest(page=page, row=row, column=column):
                round = checked_round()
                locator = {"kind": "pdf_cell", "page": page, "row": row, "column": column}
                round["findings"][0]["locator"]["semantic"]["sources"][0]["locator"] = locator
                before = deepcopy(round)
                audit = task_round_view(task_input(), round)["files"][0]["audit"]
                check = audit["checks"][0]
                self.assertEqual(check["evidence"][0]["locator"], locator)
                self.assertIsNone(check["evidence"][0]["location_gap"])
                self.assertEqual(check["evidence"][0]["rendition"], "original")
                self.assertEqual((check["finding"]["status"], audit["conclusion"]), ("NG", "NG"))
                self.assertEqual(round_read_view(round, {"version-a": {"id": "version-a"}})["files"][0]["audit"], audit)
                self.assertEqual(round, before)

    def test_checker_pdf_page_stays_visible(self):
        round = checked_round("UNABLE")
        locator = {"kind": "pdf_page", "page": 3, "region": [0, 12, 400, 700]}
        round["findings"][0]["status"] = "UNABLE"
        round["coverage"]["rule_items"][0]["status"] = "UNABLE"
        round["findings"][0]["locator"]["semantic"]["sources"] = [{"file_version_id": "version-a", "kind": "structure", "locator": locator}]
        audit = task_round_view(task_input(), round)["files"][0]["audit"]
        check = audit["checks"][0]
        self.assertEqual(check["evidence"][0]["locator"], locator)
        self.assertIsNone(check["evidence"][0]["location_gap"])
        self.assertIsNone(check["verification_scope"])
        partial = {"kind": "pdf_page", "page": 4, "region": [None, 10.5, None, 80.25]}
        round["findings"][0]["locator"]["semantic"]["sources"][0]["locator"] = partial
        partial_check = task_round_view(task_input(), round)["files"][0]["audit"]["checks"][0]
        self.assertEqual(partial_check["evidence"][0]["locator"], partial)
        self.assertIsNone(partial_check["evidence"][0]["location_gap"])
        self.assertEqual(check["finding"]["status"], "UNABLE")

    def test_checker_cells_from_both_files_stay_visible(self):
        round = checked_round("NG")
        round["coverage"]["rule_items"][0]["verification_scope"] = "checker_execution"
        round["inputs"].append({"role": "reference", "file_version_id": "related-version", "rule": None})
        round["findings"][0]["locator"]["semantic"].pop("scope", None)
        round["findings"][0]["locator"]["semantic"]["verification_scope"] = "checker_execution"
        round["findings"][0]["locator"]["semantic"]["sources"] = [
            {"file_version_id": "version-a", "kind": "structure", "locator": {"kind": "xlsx_cell", "sheet": "过程流程图", "cell": "A2"}},
            {"file_version_id": "related-version", "kind": "structure", "locator": {"kind": "xlsx_cell", "sheet": "特殊特性清单", "cell": "B2"}},
        ]
        audit = task_round_view(task_input(), round)["files"][0]["audit"]
        check = audit["checks"][0]
        self.assertEqual(
            [(item["file_version_id"], item["locator"], item["location_gap"]) for item in check["evidence"]],
            [
                ("version-a", {"kind": "xlsx_cell", "sheet": "过程流程图", "cell": "A2"}, None),
                ("related-version", {"kind": "xlsx_cell", "sheet": "特殊特性清单", "cell": "B2"}, None),
            ],
        )
        self.assertEqual(check["verification_scope"], "checker_execution")
        self.assertEqual(check["finding"]["status"], "NG")

    def test_a_finished_checker_scan_keeps_its_row_counts(self):
        round = checked_round("PASS")
        round["coverage"]["rule_items"][0]["verification_scope"] = "checker_execution"
        semantic = round["findings"][0]["locator"]["semantic"]
        semantic["verification_scope"] = "checker_execution"
        semantic["scope"] = {"total": 2, "checked": 2, "unknown": 0}
        semantic["checks_performed"] = 4
        audit = task_round_view(task_input(), round)["files"][0]["audit"]
        check = audit["checks"][0]
        self.assertEqual(check["scope"], {"total": 2, "checked": 2, "unknown": 0})
        self.assertIsNone(check["scope_notice"])

    def test_writeback_rejects_an_unresolved_cell_and_keeps_a_pdf_page(self):
        from product.feishu_writeback import writeback_state

        def body(locator: dict) -> dict:
            return {
                "executor": "ppap-deep",
                "execution": "completed",
                "inputs": [
                    {
                        "role": "target",
                        "file_version_id": "target-v",
                        "original_filename": "flow.pdf",
                        "rule_version_id": "rule-v",
                        "rule": {"body": {"rules": [{"id": "R1", "rule_to_check": "页码保留"}]}},
                    }
                ],
                "findings": [
                    {
                        "item": "页码保留",
                        "status": "UNABLE",
                        "suggestions": "已看到页面",
                        "locator": {
                            "file_version_id": "target-v",
                            "semantic": {
                                "rule_version_id": "rule-v",
                                "clause_id": "R1",
                                "rule_text": "页码保留",
                                "scope": {"total": 1, "checked": 1, "unknown": 0},
                                "sources": [
                                    {
                                        "file_version_id": "target-v",
                                        "filename": "flow.pdf",
                                        "role": "target",
                                        "locator": locator,
                                        "excerpt": "流程",
                                    }
                                ],
                            },
                        },
                    }
                ],
            }

        ready = body({"kind": "pdf_page", "page": 3, "region": [0, 12, 400, 700]})
        self.assertEqual(writeback_state(ready), "ready")
        self.assertEqual(writeback_state(body({"kind": "xlsx_cell", "sheet": "过程流程图", "cell": "A0"})), "round_incomplete")

    def test_unresolved_coordinates_are_location_gaps_without_changing_the_verdict(self):
        invalid = (
            {"kind": "xlsx_cell", "sheet": "过程流程图", "cell": "A0"},
            {"kind": "xlsx_range", "sheet": "过程", "start": "a1", "end": "B2"},
            {"kind": "docx_paragraph", "paragraph": 0},
            {"kind": "pdf_block", "page": 1, "block": 0},
            {"kind": "docx_cell", "table": 0, "row": 1, "column": 1},
            {"kind": "pdf_page", "page": 2, "region": [True, 0, 1, 1]},
        )
        for candidate in invalid:
            with self.subTest(locator=candidate):
                round = checked_round("PASS")
                round["findings"][0]["locator"]["semantic"]["sources"][0]["locator"] = candidate
                audit = task_round_view(task_input(), round)["files"][0]["audit"]
                check = audit["checks"][0]
                self.assertIsNone(check["evidence"][0]["locator"])
                self.assertIsNone(check["evidence"][0]["label"])
                self.assertTrue(check["evidence"][0]["location_gap"])
                self.assertEqual(check["finding"]["status"], "PASS")

    def test_invalid_pdf_cell_is_a_location_gap_without_changing_the_verdict(self):
        locator = {"kind": "pdf_cell", "page": 1, "row": 1, "column": 1}
        invalid = [{**locator, field: value} for field in ("page", "row", "column") for value in (None, True, "1", 1.5, 0, -1)]
        invalid.extend({key: value for key, value in locator.items() if key != field} for field in ("page", "row", "column"))
        invalid.extend(({**locator, "table": 1}, {**locator, "bbox": [0, 0, 1, 1]}))
        for candidate in invalid:
            with self.subTest(locator=candidate):
                round = checked_round("PASS")
                round["findings"][0]["locator"]["semantic"]["sources"][0]["locator"] = candidate
                audit = task_round_view(task_input(), round)["files"][0]["audit"]
                check = audit["checks"][0]
                self.assertIsNone(check["evidence"][0]["locator"])
                self.assertTrue(check["evidence"][0]["location_gap"])
                self.assertEqual((check["finding"]["status"], audit["conclusion"], audit["counts"]["pass_count"]), ("PASS", "PASS", 1))
                self.assertTrue(report_eligible(audit["checks"], False, audit["unmapped_findings"]))

    def test_execution_fault_projection_keeps_round_state_and_valid_verdicts_separate(self):
        for coverage in ("unsupported", "executed", "execution_error"):
            for status in (None, "PASS", "NG", "NA", "UNABLE", "ERR"):
                with self.subTest(coverage=coverage, status=status):
                    round = frozen_round()
                    row = round["coverage"]["rule_items"][0]
                    row.update(coverage=coverage, item_key="version-a:rule:clause-a")
                    if status:
                        round["findings"] = [{"item_key": row["item_key"], "status": status, "locator": {"file_version_id": "version-a", "rule_item_id": "clause-a"}, "review": None}]
                    before = deepcopy(round)
                    view = task_round_view(task_input(), round)
                    audit = view["files"][0]["audit"]
                    failed = status == "ERR" or status is None and coverage == "execution_error"
                    self.assertEqual(view["execution"], "completed")
                    self.assertEqual(view["has_execution_error"], failed)
                    self.assertEqual(audit["execution"], "review_failed" if failed else "completed")
                    self.assertEqual(audit["checks"][0]["execution"], "failed" if failed else "completed")
                    self.assertEqual(audit["checks"][0]["finding"]["status"] if status else audit["checks"][0]["finding"], status)
                    self.assertEqual(audit["counts"]["error_count"], int(failed))
                    self.assertEqual(round, before)
        self.assertTrue(has_execution_error("failed", {}, []))
        self.assertFalse(has_execution_error("running", {"rule_items": [{"coverage": "execution_error"}]}, []))
        round = checked_round("PASS")
        round["coverage"]["rule_items"][0].update(coverage="execution_error", item_key="legacy-coverage-key")
        view = task_round_view(task_input(), round)
        self.assertFalse(view["has_execution_error"])
        self.assertEqual(view["files"][0]["audit"]["checks"][0]["finding"]["status"], "PASS")
        round["execution"] = "running"
        round["findings"] = []
        running = task_round_view(task_input(), round)
        self.assertFalse(running["has_execution_error"])
        self.assertEqual(running["files"][0]["audit"]["checks"][0]["execution"], "running")
        for duplicate in ("coverage", "findings"):
            with self.subTest(duplicate=duplicate):
                round = checked_round("PASS")
                round["coverage"]["rule_items"][0]["coverage"] = "execution_error"
                rows = round["coverage"]["rule_items"] if duplicate == "coverage" else round["findings"]
                rows.append(deepcopy(rows[0]))
                ambiguous = task_round_view(task_input(), round)
                self.assertFalse(ambiguous["has_execution_error"])
                self.assertEqual(ambiguous["files"][0]["audit"]["execution"], "completed")
                self.assertEqual(ambiguous["files"][0]["audit"]["checks"][0]["coverage"], "unsupported")
                self.assertEqual((ambiguous["files"][0]["audit"]["conclusion"], ambiguous["files"][0]["audit"]["report"]["state"]), ("UNKNOWN", "not_eligible"))

    def test_frozen_reference_does_not_prevent_completion_or_create_an_audit(self):
        round = frozen_round()
        round["inputs"].append({"role": "reference", "file_version_id": "reference-v1", "rule": None})
        task = task_input()
        task["files"].append({"file": {"id": "reference-v1"}, "selection": "selected", "match": {"state": "reference", "rule": None}})
        view = task_round_view(task, round)
        self.assertEqual(view["state"], "completed")
        self.assertEqual(view["progress"], {"completed": 1, "total": 1})
        self.assertEqual(view["files"][1]["selection"], "selected")
        self.assertIsNone(view["files"][1]["audit"])

    def test_missing_optional_evidence_preserves_actual_results_counts_and_report_eligibility(self):
        for status in ("PASS", "NG"):
            with self.subTest(status=status):
                round = checked_round(status)
                round["findings"][0]["locator"].pop("semantic")
                before = deepcopy(round)
                view = task_round_view(task_input(), round)
                audit = view["files"][0]["audit"]
                self.assertEqual(view["state"], "completed")
                self.assertEqual(audit["conclusion"], status)
                self.assertEqual(audit["counts"]["pass_count" if status == "PASS" else "ng_count"], 1)
                self.assertEqual(audit["counts"]["unknown_count"], 0)
                self.assertEqual(audit["checks"][0]["evidence"], [])
                self.assertIn("结果缺少可核对的证据记录", audit["checks"][0]["scope_notice"])
                self.assertTrue(report_eligible(audit["checks"], False, audit["unmapped_findings"]))
                self.assertEqual(round, before)

    def test_only_not_applicable_results_do_not_become_a_file_pass(self):
        round = checked_round("NA")
        audit = task_round_view(task_input(), round)["files"][0]["audit"]
        self.assertEqual(audit["checks"][0]["finding"]["status"], "NA")
        self.assertEqual(audit["conclusion"], "UNKNOWN")
        self.assertEqual(audit["counts"]["pass_count"], 0)
        self.assertEqual(audit["counts"]["ng_count"], 0)
        self.assertEqual(audit["counts"]["na_count"], 1)

    def test_scope_gap_is_informational_and_an_uncovered_clause_stays_pending_in_the_report(self):
        round = checked_round()
        round["findings"][0]["locator"]["semantic"]["scope"] = {"total": 3, "checked": 2, "unknown": 1}
        audit = task_round_view(task_input(), round)["files"][0]["audit"]
        self.assertEqual((audit["conclusion"], audit["counts"]["ng_count"]), ("NG", 1))
        self.assertEqual(audit["report"]["state"], "not_eligible")
        self.assertEqual(audit["report"]["reason"], "正式报告暂不可用")
        self.assertTrue(report_eligible(audit["checks"], False, audit["unmapped_findings"]))
        round["inputs"][0]["rule"]["body"]["rules"].append({"id": "clause-b", "category": "其他", "rule_to_check": "另一项要求"})
        audit = task_round_view(task_input(), round)["files"][0]["audit"]
        self.assertEqual((audit["conclusion"], audit["counts"]["not_covered_count"]), ("NG", 1))
        self.assertEqual(audit["report"]["state"], "not_eligible")
        # 未覆盖 is 待审核 (PRD IL-12.08): the report lists it in chapter 6 instead of being withheld.
        self.assertTrue(report_eligible(audit["checks"], False, audit["unmapped_findings"]))
        self.assertEqual(pending_count(audit), 1)

    def test_optional_scope_gap_does_not_change_pass_and_human_review_does_not_replace_unable(self):
        round = checked_round("PASS")
        audit = task_round_view(task_input(), round)["files"][0]["audit"]
        self.assertEqual((audit["conclusion"], audit["counts"]["pass_count"]), ("PASS", 1))
        self.assertEqual(audit["report"]["reason"], "正式报告暂不可用")
        round["findings"][0]["locator"]["semantic"]["scope"]["unknown"] = 1
        round["findings"][0]["review"] = {"judgment": "manual-satisfied", "rationale": "人工意见", "next_step": "", "version": 1, "citations": []}
        audit = task_round_view(task_input(), round)["files"][0]["audit"]
        self.assertEqual((audit["conclusion"], audit["counts"]["pass_count"], audit["counts"]["unknown_count"]), ("PASS", 1, 0))
        self.assertTrue(report_eligible(audit["checks"], False, audit["unmapped_findings"]))
        round["findings"][0]["status"] = "UNABLE"
        audit = task_round_view(task_input(), round)["files"][0]["audit"]
        self.assertEqual((audit["conclusion"], audit["counts"]["unknown_count"]), ("UNKNOWN", 1))
        self.assertEqual(audit["report"]["state"], "not_eligible")
        # An undecided clause stays 无法判断 in the formal report; it never makes the file conform.
        self.assertTrue(report_eligible(audit["checks"], False, audit["unmapped_findings"]))
        round["findings"][0]["status"] = "ERR"
        audit = task_round_view(task_input(), round)["files"][0]["audit"]
        self.assertFalse(report_eligible(audit["checks"], False, audit["unmapped_findings"]))

    def test_a_pass_beside_an_undecided_clause_is_a_pass_with_one_pending_clause(self):
        round = checked_round("PASS")
        round["inputs"][0]["rule"]["body"]["rules"].append({"id": "clause-b", "category": "控制计划", "rule_to_check": "核对检验方法"})
        coverage, finding = deepcopy(round["coverage"]["rule_items"][0]), deepcopy(round["findings"][0])
        coverage.update(id="clause-b", rule_item_id="clause-b", item_key="version-a:rule:clause-b", status="UNABLE", rule_to_check="核对检验方法")
        finding.update(item_key="version-a:rule:clause-b", item="核对检验方法", status="UNABLE")
        finding["locator"].update(rule_item_id="clause-b")
        finding["locator"]["semantic"].update(clause_id="clause-b", rule_text="核对检验方法")
        round["coverage"]["rule_items"].append(coverage)
        round["findings"].append(finding)
        audit = task_round_view(task_input(), round)["files"][0]["audit"]
        self.assertEqual((audit["counts"]["pass_count"], audit["counts"]["unknown_count"]), (1, 1))
        self.assertTrue(report_eligible(audit["checks"], False, audit["unmapped_findings"]))
        # PRD IL-12.08: the file label aggregates the reviewed clauses; the undecided one stays 待审核, never PASS.
        self.assertEqual((audit["conclusion"], audit["confirmed_conclusion"]), ("PASS", "PASS"))
        self.assertEqual([check["outcome"] for check in audit["checks"]], ["PASS", "UNABLE"])
        self.assertEqual((pending_count(audit), pending_count(audit, confirmed=False)), (1, 1))
        # The round is not settled while a clause is pending: writeback and release never read it as PASS.
        view = task_round_view(task_input(), round)
        self.assertEqual((view["conclusion"], view["machine_conclusion"]), ("UNKNOWN", "UNKNOWN"))
        # Every clause pending: no reviewed clause, so no file label.
        for row in round["findings"]:
            row["status"] = "UNABLE"
        audit = task_round_view(task_input(), round)["files"][0]["audit"]
        self.assertEqual((audit["conclusion"], pending_count(audit)), ("UNKNOWN", 2))

    def test_a_global_execution_error_fails_targets_without_assigning_an_unrelated_error(self):
        round = frozen_round()
        round["inputs"].append({**round["inputs"][0], "file_version_id": "version-b"})
        task = task_input()
        task["files"].append({"file": {"id": "version-b"}, "selection": "selected"})
        round["findings"] = [{"item_key": "unassigned", "status": "ERR", "locator": None, "review": None}]
        self.assertTrue(all(row["audit"]["execution"] == "completed" for row in task_round_view(task, round)["files"]))
        round["findings"][0]["item_key"] = "execution"
        before = deepcopy(round)
        view = task_round_view(task, round)
        self.assertEqual([row["audit"]["execution"] for row in view["files"]], ["review_failed", "review_failed"])
        self.assertTrue(all(row["audit"]["checks"][0]["execution"] == "failed" for row in view["files"]))
        self.assertEqual(view["progress"], {"completed": 2, "total": 2})
        self.assertEqual(round, before)

    def test_a_clause_error_marks_only_its_file_abnormal_and_preserves_completed_checks(self):
        round = frozen_round()
        round["inputs"][0]["rule"]["body"]["rules"].append({"id": "clause-b", "category": "基本信息", "rule_to_check": "核对零件号"})
        round["findings"] = [
            {"item_key": "version-a:rule:clause-a", "status": "ERR", "locator": {"file_version_id": "version-a", "rule_item_id": "clause-a"}, "review": None},
            {"item_key": "version-a:rule:clause-b", "status": "PASS", "locator": {"file_version_id": "version-a", "rule_item_id": "clause-b"}, "review": None},
        ]
        before = deepcopy(round)
        audit = task_round_view(task_input(), round)["files"][0]["audit"]
        self.assertEqual(audit["execution"], "review_failed")
        self.assertEqual([check["execution"] for check in audit["checks"]], ["failed", "completed"])
        self.assertEqual([check["finding"]["status"] for check in audit["checks"]], ["ERR", "PASS"])
        self.assertEqual((audit["counts"]["error_count"], audit["counts"]["pass_count"], audit["counts"]["unknown_count"]), (1, 1, 0))
        self.assertEqual(round, before)

    def test_a_file_execution_failure_does_not_mark_the_other_frozen_file_failed_or_finished_without_results(self):
        round = frozen_round()
        round["inputs"].append({**round["inputs"][0], "file_version_id": "version-b"})
        round["findings"] = [
            {"item_key": "version-a:execution", "status": "ERR", "suggestions": "无法读取本轮冻结原件。", "locator": {"file_version_id": "version-a"}, "review": None},
            {"item_key": "healthy", "status": "NG", "locator": {"file_version_id": "version-b", "rule_item_id": "clause-a"}, "review": None},
        ]
        task = task_input()
        task["files"].append({"file": {"id": "version-b"}, "selection": "selected"})
        view = task_round_view(task, round)
        broken, healthy = [row["audit"] for row in view["files"]]
        self.assertEqual(broken["execution"], "review_failed")
        self.assertEqual(broken["checks"][0]["execution"], "failed")
        self.assertEqual((broken["counts"]["error_count"], broken["failure"]["retryable"]), (1, False))
        self.assertEqual((healthy["execution"], healthy["checks"][0]["finding"]["status"]), ("completed", "NG"))
        self.assertEqual(view["progress"], {"completed": 2, "total": 2})
        self.assertEqual((broken["report"]["state"], healthy["report"]["state"]), ("not_eligible", "not_eligible"))

    def test_review_key_requires_an_existing_finding_or_nonexecuted_coverage_record(self):
        round = frozen_round()
        round["coverage"] = {}
        check = task_round_view(task_input(), round)["files"][0]["audit"]["checks"][0]
        self.assertNotIn("review_item_key", check)
        round["coverage"] = {"rule_items": [{"file_version_id": "version-a", "id": "clause-a", "coverage": "executed"}]}
        self.assertNotIn("review_item_key", task_round_view(task_input(), round)["files"][0]["audit"]["checks"][0])
        round["coverage"]["rule_items"][0]["coverage"] = "unsupported"
        self.assertEqual(task_round_view(task_input(), round)["files"][0]["audit"]["checks"][0]["review_item_key"], "coverage:version-a:clause-a")
        self.assertNotIn("review_item_key", task_round_view(task_input(), frozen_round("running"))["files"][0]["audit"]["checks"][0])

    def test_conflicting_historical_file_identities_remain_unassigned(self):
        round = frozen_round()
        round["inputs"].append({**round["inputs"][0], "file_version_id": "version-b"})
        finding = {"item_key": "version-a:engine:1", "status": "ERR", "locator": {"file_version_id": "version-b"}, "review": None}
        round["findings"] = [finding]
        view = round_read_view(round, {key: {"id": key} for key in ("version-a", "version-b")})
        self.assertEqual(view["unassigned_findings"], [finding])
        self.assertTrue(all(not row["audit"]["unmapped_findings"] for row in view["files"]))
        self.assertTrue(all(row["audit"]["execution"] == "completed" for row in view["files"]))

    def test_unmapped_engine_errors_mark_the_file_abnormal_without_inventing_clause_results(self):
        round = frozen_round()
        finding = {"item_key": "version-a:engine:1", "status": "ERR", "locator": {"file_version_id": "version-a"}, "review": None}
        round["findings"] = [finding]
        before = deepcopy(round)
        audit = task_round_view(task_input(), round)["files"][0]["audit"]
        self.assertEqual(audit["execution"], "review_failed")
        self.assertEqual(audit["unmapped_findings"], [finding])
        self.assertIsNone(audit["checks"][0]["finding"])
        self.assertEqual(audit["counts"]["not_covered_count"], 1)
        self.assertEqual(audit["report"]["state"], "not_eligible")
        self.assertEqual(round, before)

    def test_task_and_round_readers_share_the_same_frozen_file_projection(self):
        round = frozen_round()
        direct = round_read_view(round, {"version-a": {"id": "version-a"}})
        task = task_round_view(task_input(), round)
        self.assertEqual(direct["files"][0]["audit"], task["files"][0]["audit"])

    def test_round_reader_preserves_unmapped_engine_presence_and_unassigned_records_without_creating_rule_items(self):
        round = frozen_round()
        presence = {"id": "presence-rule", "title": "文件存在", "body": {"kind": "presence"}}
        round["inputs"].append({"role": "target", "file_version_id": "version-b", "rule": presence})
        review = {"judgment": "disagree", "rationale": "旧记录人工意见", "next_step": "", "version": 1, "citations": []}
        round["findings"] = [
            {"item_key": "version-a:engine:1", "status": "PASS", "locator": {"file_version_id": "version-a"}, "review": review},
            {"item_key": "target:version-b", "status": "NG", "locator": {"file_version_id": "version-b"}, "review": None},
            {"item_key": "execution", "status": "ERR", "locator": None, "review": None},
        ]
        versions = {key: {"id": key, "original_filename": key + ".xlsx"} for key in ("version-a", "version-b")}
        before = deepcopy(round)
        view = round_read_view(round, versions)
        self.assertEqual([row["file"]["id"] for row in view["files"]], ["version-a", "version-b"])
        first, second = view["files"]
        self.assertEqual(first["audit"]["unmapped_findings"], [round["findings"][0]])
        self.assertEqual(second["audit"]["unmapped_findings"], [round["findings"][1]])
        self.assertEqual(view["unassigned_findings"], [round["findings"][2]])
        self.assertEqual(first["audit"]["checks"][0]["review"], None)
        self.assertEqual((first["audit"]["conclusion"], first["audit"]["report"]["state"]), ("UNKNOWN", "not_eligible"))
        self.assertEqual(second["audit"]["checks"], [])
        self.assertEqual(round, before)

    def test_finished_unsupported_check_ends_task_without_fabricating_pass_or_report(self):
        view = task_round_view(task_input(), frozen_round())
        self.assertEqual((view["state"], view["completion_reason"], view["progress"]), ("completed", "processed", {"completed": 1, "total": 1}))
        audit = view["files"][0]["audit"]
        self.assertEqual((audit["execution"], audit["progress"], audit["conclusion"]), ("completed", {"completed": 1, "total": 1}, "UNKNOWN"))
        self.assertEqual(audit["counts"], {"pass_count": 0, "ng_count": 0, "na_count": 0, "unknown_count": 0, "not_covered_count": 1, "error_count": 0})
        self.assertEqual((audit["checks"][0]["coverage"], audit["checks"][0]["finding"]), ("unsupported", None))
        self.assertEqual(audit["report"]["state"], "not_eligible")

    def test_findings_keep_per_file_identity_and_human_review_without_semantic_evidence(self):
        task, round = task_input(), frozen_round()
        second = deepcopy(round["inputs"][0])
        second.update(file_version_id="version-b", rule={**second["rule"], "id": "rule-b"})
        round["inputs"].append(second)
        task["files"].append({"file": {"id": "version-b"}, "selection": "selected"})
        saved_review = {"judgment": "disagree", "rationale": "人工核对为不符合", "next_step": "补正", "version": 2, "citations": []}
        round["coverage"]["rule_items"] = [{"file_version_id": "version-b", "id": "clause-a", "coverage": "mapped", "item_key": "original-b"}]
        round["findings"] = [
            {"item_key": "original-b", "status": "NG", "locator": None, "review": None},
            {"item_key": "original-a", "status": "PASS", "locator": {"file_version_id": "version-a", "rule_item_id": "clause-a"}, "review": saved_review},
        ]
        before = deepcopy(round)
        result = task_round_view(task, round)
        first, second = [row["audit"] for row in result["files"]]
        self.assertEqual([first["checks"][0]["review_item_key"], second["checks"][0]["review_item_key"]], ["original-a", "original-b"])
        self.assertEqual([first["checks"][0]["finding"]["status"], second["checks"][0]["finding"]["status"]], ["PASS", "NG"])
        self.assertEqual(first["checks"][0]["finding"]["item_key"], "clause-a")
        self.assertEqual(first["checks"][0]["review"], saved_review)
        self.assertEqual((first["conclusion"], second["conclusion"]), ("PASS", "NG"))
        self.assertEqual((first["counts"]["pass_count"], first["counts"]["unknown_count"]), (1, 0))
        self.assertEqual((second["counts"]["ng_count"], second["counts"]["unknown_count"]), (1, 0))
        self.assertEqual((first["checks"][0]["evidence"], second["checks"][0]["evidence"]), ([], []))
        self.assertIn("结果缺少可核对的证据记录", first["checks"][0]["scope_notice"])
        self.assertEqual(round, before)

    def test_running_and_failed_execution_do_not_look_queued_or_keep_task_open(self):
        running = task_round_view(task_input(), frozen_round("running"))
        self.assertEqual((running["state"], running["files"][0]["audit"]["execution"], running["files"][0]["audit"]["checks"][0]["execution"]), ("reviewing", "running", "running"))
        self.assertEqual(running["progress"], {"completed": 0, "total": 1})
        failed_round = frozen_round("failed")
        failed_round["failure"] = {"code": "missing_file", "message": "无法读取冻结文件", "retryable": False}
        failed = task_round_view(task_input(), failed_round)
        audit = failed["files"][0]["audit"]
        self.assertEqual((failed["state"], failed["completion_reason"], failed["progress"]), ("completed", "processed", {"completed": 1, "total": 1}))
        self.assertEqual((audit["execution"], audit["checks"][0]["execution"], audit["counts"]["error_count"]), ("review_failed", "failed", 1))
        self.assertEqual(audit["failure"], failed_round["failure"])
        self.assertEqual(audit["report"]["state"], "not_eligible")

    def test_coverage_only_human_review_stays_separate_from_machine_results(self):
        round = frozen_round()
        review = {
            "judgment": "manual-satisfied",
            "rationale": "人工按原件核对",
            "next_step": "",
            "version": 1,
            "citations": [{"file_version_id": "version-a", "location": "Sheet1 A1", "excerpt": "每班"}],
        }
        round["coverage"]["rule_items"][0]["review"] = review
        before = deepcopy(round)
        audit = task_round_view(task_input(), round)["files"][0]["audit"]
        check = audit["checks"][0]
        self.assertEqual((check["review_item_key"], check["review"]), ("coverage:version-a:clause-a", review))
        self.assertIsNone(check["finding"])
        self.assertEqual((check["coverage"], check["evidence"]), ("unsupported", []))
        self.assertEqual((audit["counts"]["pass_count"], audit["counts"]["not_covered_count"], audit["conclusion"], audit["report"]["state"]), (0, 1, "UNKNOWN", "not_eligible"))
        self.assertEqual(round, before)

    def test_semantic_evidence_keeps_frozen_source_locations_without_claiming_read_time_verification(self):
        round = frozen_round()
        round["inputs"].append({"role": "reference", "file_version_id": "version-reference", "rule": None})
        round["coverage"]["rule_items"][0]["coverage"] = "executed"
        round["findings"] = [
            {
                "item_key": "version-a:rule:clause-a",
                "status": "NG",
                "review": None,
                "locator": {
                    "file_version_id": "version-a",
                    "rule_item_id": "clause-a",
                    "semantic": {
                        "rule_version_id": "rule-a",
                        "clause_id": "clause-a",
                        "scope": {"total": 2, "checked": 2, "unknown": 0},
                        "sources": [
                            {"file_version_id": "version-reference", "locator": {"kind": "xlsx_cell", "sheet": "参数", "cell": "B2"}, "excerpt": "每小时"},
                            {"file_version_id": "not-in-round", "locator": {"kind": "xlsx_cell", "sheet": "参数", "cell": "C2"}, "excerpt": "不得进入本轮的内容"},
                        ],
                    },
                },
            }
        ]
        audit = task_round_view(task_input(), round)["files"][0]["audit"]
        check = audit["checks"][0]
        self.assertEqual(check["scope"], {"total": 2, "checked": 2, "unknown": 0})
        self.assertEqual(
            check["evidence"],
            [
                {
                    "file_version_id": "version-reference",
                    "locator": {"kind": "xlsx_cell", "sheet": "参数", "cell": "B2"},
                    "label": "工作表「参数」B2",
                    "excerpt": "每小时",
                    "location_gap": None,
                    "rendition": "original",
                    "derived_file_version_id": None,
                }
            ],
        )
        self.assertEqual((audit["counts"]["ng_count"], audit["counts"]["unknown_count"], audit["conclusion"], audit["report"]["state"]), (1, 0, "NG", "not_eligible"))

    def test_task_progress_does_not_claim_completion_for_a_selected_file_without_a_frozen_result(self):
        task = task_input()
        task["files"].extend([{"file": {"id": "missing-version"}, "selection": "selected"}, {"file": {"id": "removed-version"}, "selection": "removed", "removal_reason": "未匹配"}])
        view = task_round_view(task, frozen_round())
        self.assertEqual((view["state"], view["completion_reason"], view["progress"]), ("reviewing", None, {"completed": 1, "total": 2}))
        self.assertEqual(view["files"][2]["removal_reason"], "未匹配")
        self.assertIsNone(view["files"][1].get("audit"))


class RoundStandingTests(unittest.TestCase):
    """The round's standing is defined once, in the task view, for every reader."""

    def confirmed(self, status):
        return {
            "version-a:rule:clause-a": {
                "item_key": "version-a:rule:clause-a",
                "status": status,
                "suggestions": "按原件事实复算",
                "confirmed_by": ["张三"],
                "confirmed_at": "2026-11-17T08:00:00+00:00",
                "sources": [],
            }
        }

    def test_confirmed_original_facts_settle_an_undecided_clause_beside_the_machine_result(self):
        round = checked_round("UNABLE")
        view = task_round_view(task_input(), round)
        check, audit = view["files"][0]["audit"]["checks"][0], view["files"][0]["audit"]
        self.assertEqual((check["outcome"], check["attention"], audit["conclusion"], audit["confirmed_conclusion"]), ("UNABLE", True, "UNKNOWN", "UNKNOWN"))
        self.assertEqual((view["conclusion"], view["machine_conclusion"], view["objection"]), ("UNKNOWN", "UNKNOWN", False))
        round["fact_results"] = self.confirmed("PASS")
        view = task_round_view(task_input(), round)
        check, audit = view["files"][0]["audit"]["checks"][0], view["files"][0]["audit"]
        # The machine result and conclusion stay as found; the confirmed one is stated beside them.
        self.assertEqual(check["finding"]["status"], "UNABLE")
        self.assertEqual((check["outcome"], check["attention"], check["confirmation"]["confirmed_by"]), ("PASS", False, ["张三"]))
        self.assertEqual((audit["conclusion"], audit["confirmed_conclusion"]), ("UNKNOWN", "PASS"))
        self.assertEqual((view["conclusion"], view["machine_conclusion"]), ("PASS", "UNKNOWN"))

    def test_a_confirmed_fact_never_overrides_a_decided_machine_result(self):
        round = checked_round("NG")
        round["fact_results"] = self.confirmed("PASS")
        view = task_round_view(task_input(), round)
        check = view["files"][0]["audit"]["checks"][0]
        self.assertNotIn("confirmation", check)
        self.assertEqual((check["outcome"], view["conclusion"]), ("NG", "NG"))

    def test_an_objection_needs_a_person_without_changing_any_conclusion(self):
        round = checked_round("PASS")
        round["findings"][0]["review"] = {"judgment": "disagree"}
        view = task_round_view(task_input(), round)
        check = view["files"][0]["audit"]["checks"][0]
        self.assertEqual((check["outcome"], check["objected"], check["attention"]), ("PASS", True, True))
        self.assertEqual((view["conclusion"], view["objection"]), ("PASS", True))

    def test_a_failed_or_unfinished_round_never_reads_as_a_conclusion(self):
        self.assertEqual(task_round_view(task_input(), frozen_round("running"))["conclusion"], None)
        failed = checked_round("PASS")
        failed["execution"] = "failed"
        self.assertEqual(task_round_view(task_input(), failed)["conclusion"], "ERROR")


def test_a_running_round_names_the_task_under_way_and_each_files_place():
    from product.store.task_view import run_view

    inputs = [{"file_version_id": name, "role": "target"} for name in ("a", "b", "c")] + [{"file_version_id": "ref", "role": "reference"}]
    deep = {"execution": "running", "deep_mode": True, "inputs": inputs}
    # A deep round prepares every file first ...
    preparing = {**deep, "progress": {"phase": "checking", "stage": "check", "target": "b", "finished": ["a"]}}
    assert run_view(preparing) == ({"stage": "prepare", "file_version_id": "b", "index": 2, "total": 3}, {"a": "prepared", "b": "processing", "c": "pending"})
    # ... then audits each one; every file is prepared by then.
    auditing = {**deep, "progress": {"phase": "checking", "stage": "review", "target": "a", "finished": []}}
    assert run_view(auditing) == ({"stage": "audit", "file_version_id": "a", "index": 1, "total": 3}, {"a": "processing", "b": "prepared", "c": "prepared"})
    # Two reviews overlap. The second finishes first; the first stays in progress even on a fresh page read.
    parallel = {**deep, "progress": {"phase": "checking", "stage": "review", "target": "b", "active": ["a", "b"], "finished": []}}
    assert run_view(parallel)[1] == {"a": "processing", "b": "processing", "c": "prepared"}
    late = {**deep, "progress": {"phase": "checking", "stage": "review", "target": "b", "active": ["a"], "finished": ["b"]}}
    assert run_view(late) == ({"stage": "audit", "file_version_id": "a", "index": 2, "total": 3}, {"a": "processing", "b": "done", "c": "prepared"})
    # A standard round audits each file once.
    standard = {"execution": "running", "deep_mode": False, "inputs": inputs, "progress": {"phase": "checking", "stage": "check", "target": "c", "finished": ["a", "b"]}}
    assert run_view(standard) == ({"stage": "audit", "file_version_id": "c", "index": 3, "total": 3}, {"a": "done", "b": "done", "c": "processing"})
    summarizing = {**deep, "progress": {"phase": "validating"}}
    assert run_view(summarizing) == ({"stage": "summary"}, dict.fromkeys("abc", "done"))
    # Nothing is shown before the first file, for an unknown file, or once the round ended.
    for round in ({**deep, "progress": {"phase": "checking"}}, {**deep, "progress": {"phase": "checking", "stage": "check", "target": "ref"}}, {**preparing, "execution": "completed"}):
        assert run_view(round) == (None, {})


def test_a_finished_audit_whose_reports_are_still_being_made_is_summarizing():
    reports = {"version-a": {"state": "generating"}}
    summarizing = task_round_view(task_input(), checked_round(), reports)
    assert (summarizing["state"], summarizing["run"]) == ("reviewing", {"stage": "summary"})
    # Once the reports are made the task is over; a failed round never shows the summary.
    assert "run" not in task_round_view(task_input(), checked_round(), {"version-a": {"state": "ready"}})
    assert "run" not in task_round_view(task_input(), frozen_round("failed"), reports)


@pytest.mark.parametrize(("deep", "stage", "ended"), [(True, "check", 0), (True, "review", 1), (False, "check", 1)])
def test_running_progress_counts_only_reviews_that_have_ended(deep, stage, ended):
    task, audit = task_input(), frozen_round("running")
    task["files"].append({"file": {"id": "version-b"}, "selection": "selected"})
    audit["inputs"].append({**audit["inputs"][0], "file_version_id": "version-b"})
    audit["deep_mode"] = deep
    audit["progress"] = {"phase": "checking", "stage": stage, "target": "version-b", "active": ["version-a"], "finished": ["version-b"]}
    view = task_round_view(task, audit)
    assert view["state"] == "reviewing" and view["conclusion"] is None
    assert view["progress"] == {"completed": ended, "total": 2}
    assert [row["run_state"] for row in view["files"]] == ["processing", "prepared" if not ended else "done"]


@pytest.mark.parametrize(
    "review",
    [
        {"decision": "confirmed"},
        {"decision": "rejected", "rejection": "inspection_failed", "pi_unreviewed": "未核对参照件 B3"},
        {"decision": "corrected", "status": "NG", "interruption": "inspection_timeout", "pi_unreviewed": "未核对参照件 B3"},
    ],
)
def test_partial_review_exposes_progress_without_quoting_an_uncited_reference(review):
    from documents.diagnostic_actions import interrupted_review

    data = checked_round()
    data["inputs"].append({"file_version_id": "version-ref", "role": "reference", "rule": None})
    data["findings"][0]["locator"]["semantic"]["deep_review"] = {**review, "program_status": "NG", "reason": "参照件 B2 是每周"}
    partial = round_file_audits(data, {"version-a"})["version-a"]["checks"][0]["finding"]
    full = round_file_audits(data, {"version-a", "version-ref"})["version-a"]["checks"][0]["finding"]
    assert "参照件" not in str(partial) and "参照件 B2" in str(full)
    assert partial["status"] == full["status"] == "NG"
    assert partial["locator"]["semantic"]["deep_review"]["decision"] == review["decision"]
    assert interrupted_review(partial) == interrupted_review(full) == ("pi_unreviewed" in review)
    if "pi_unreviewed" in review:
        assert review["pi_unreviewed"] in full["locator"]["semantic"]["deep_review"]["reason"]


def test_public_finding_strips_schema_v2_proof_operands_and_redacts_hidden_cross_file_values():
    from product.store.task_view import public_finding

    target_src = {"file_version_id": "target", "kind": "structure", "locator": {"kind": "xlsx_cell", "sheet": "Sheet", "cell": "B2"}, "excerpt": "P-02", "filename": "target.xlsx", "role": "target"}
    auth_src = {"file_version_id": "reference", "kind": "structure", "locator": {"kind": "xlsx_cell", "sheet": "Sheet", "cell": "B2"}, "excerpt": "P-01", "filename": "ref.xlsx", "role": "reference"}
    finding = {
        "item_key": "target:rule:L02:1",
        "status": "NG",
        "suggestions": "零件号实际为「P-02」，应与图纸的值「P-01」一致。",
        "locator": {
            "kind": "file_version",
            "file_version_id": "target",
            "rule_item_id": "L02:1",
            "semantic": {
                "rule_version_id": "rev-1",
                "clause_id": "L02:1",
                "rule_text": "结果必须填写有效值。",
                "sources": [target_src, auth_src],
                "diagnostic_schema_version": "2",
                "clause_proof": {"outcomes": []},
                "fact_evaluation": {"description": "internal"},
                "fact_questions": [{"when_false": {"field": "internal"}}],
                "proof_points": [{"point_id": "part", "authority_value": "P-01"}],
            },
        },
    }
    narrow = public_finding(finding, {"target"}, full_round=False)
    narrow_sem = narrow["locator"]["semantic"]
    assert {"clause_proof", "proof_points", "fact_evaluation", "fact_questions"}.isdisjoint(narrow_sem)
    assert "P-01" not in str(narrow)
