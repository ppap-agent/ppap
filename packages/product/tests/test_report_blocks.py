import unittest
from unittest.mock import Mock

import httpx
from product.feishu_writeback import FeishuWritebackError, append_report_blocks, create_report_document, report_blocks, writeback_state


def text_of(block: dict) -> str:
    return "".join(part["text_run"]["content"] for value in block.values() if isinstance(value, dict) for part in value["elements"])


class ReportBlocksTests(unittest.TestCase):
    def test_resume_verifies_each_page_and_sends_only_the_unwritten_suffix(self):
        blocks = [{"block_type": 2, "text": {"elements": [{"text_run": {"content": str(i)}}]}} for i in range(101)]
        http = Mock()

        def ok(**data):
            return httpx.Response(200, json={"code": 0, "data": data})

        revision = ok(document={"document_id": "doc123", "revision_id": 7})
        http.get.side_effect = [revision, ok(items=blocks[:47], has_more=True, page_token="next"), ok(items=blocks[47:100], has_more=False)]
        http.post.return_value = ok(document_revision_id=8)
        # The first batch was recorded, the second landed but the reply was lost.
        append_report_blocks(http, "test-token", "doc123", blocks, "claim", resume_from=50)
        http.post.assert_called_once()
        self.assertEqual(http.post.call_args.kwargs["json"]["children"], blocks[100:])
        self.assertEqual(http.post.call_args.kwargs["params"]["document_revision_id"], 7)
        self.assertEqual(http.get.call_args.kwargs["params"]["page_token"], "next")

        # A modified prefix, deleted batch, partial result or ambiguous pagination is never a safe append.
        for other in [ok(items=blocks[1:51], has_more=False), ok(items=[], has_more=False), ok(items=blocks[:51], has_more=False), ok(items=blocks[:50], has_more=True), ok(has_more=False)]:
            http.reset_mock()
            http.get.side_effect = [revision, other]
            with self.assertRaises(FeishuWritebackError):
                append_report_blocks(http, "test-token", "doc123", blocks, "claim", resume_from=50)
            http.post.assert_not_called()

    def test_loss_of_ownership_stops_further_batches(self):
        http = Mock()
        http.post.return_value = httpx.Response(200, json={"code": 0})
        with self.assertRaisesRegex(FeishuWritebackError, "lease_lost"):
            append_report_blocks(http, "token", "doc123", [{"block_type": 2}] * 51, "claim", checkpoint=lambda count: count == 0)
        self.assertEqual(http.post.call_count, 1)

    def test_missing_user_consent_is_a_definite_rejection_even_with_http_400(self):
        http = Mock()
        http.post.return_value = httpx.Response(400, json={"code": 99991679})
        with self.assertRaisesRegex(FeishuWritebackError, "feishu_report_create_rejected:99991679"):
            create_report_document(http, "test-token", "报告")
        self.assertEqual(http.post.call_count, 1)

    def test_permission_rejection_retains_public_error_code(self):
        http = Mock()
        http.post.return_value = httpx.Response(403, json={"code": 99991672, "msg": "private provider details"})
        with self.assertRaisesRegex(FeishuWritebackError, "feishu_report_create_rejected:99991672") as raised:
            create_report_document(http, "test-token", "报告")
        self.assertNotIn("private provider details", str(raised.exception))
        self.assertEqual(http.post.call_count, 1)

    def test_document_creation_and_ordered_batches(self):
        http = Mock()
        http.post.return_value.status_code = 200
        http.post.return_value.json.return_value = {"code": 0, "data": {"document": {"document_id": "doc123"}}}
        self.assertEqual(create_report_document(http, "test-token", "报告"), "doc123")
        http.reset_mock()
        blocks = [{"block_type": 2}] * 101
        append_report_blocks(http, "test-token", "doc123", blocks, "operation1")
        self.assertEqual([len(call.kwargs["json"]["children"]) for call in http.post.call_args_list], [50, 50, 1])
        self.assertEqual(len({call.kwargs["params"]["client_token"] for call in http.post.call_args_list}), 3)

    def test_ambiguous_creation_is_not_retried(self):
        http = Mock()
        http.post.side_effect = TimeoutError()
        with self.assertRaisesRegex(FeishuWritebackError, "create_unknown"):
            create_report_document(http, "test-token", "报告")
        self.assertEqual(http.post.call_count, 1)

    def body(self):
        return {
            "execution": "completed",
            "inputs": [
                {"role": "target", "file_version_id": "v1", "original_filename": "audit.xlsx", "rule_version_id": "rule1", "rule": {"title": "客户规则"}},
                {"role": "reference", "file_version_id": "v2", "original_filename": "reference.xlsx"},
            ],
            "findings": [
                {
                    "status": "NG",
                    "item": "签字",
                    "classification": "资料",
                    "priority": "P0",
                    "suggestions": "缺少签字",
                    "locator": {
                        "file_version_id": "v1",
                        "rule_item_id": "R1",
                        "semantic": {
                            "rule_version_id": "rule1",
                            "clause_id": "R1",
                            "rule_text": "签字",
                            "scope": {"total": 1, "checked": 1, "unknown": 0},
                            "sources": [
                                {"file_version_id": "v1", "filename": "audit.xlsx", "role": "target", "locator": {"kind": "xlsx_cell", "sheet": "Sheet1", "cell": "A1"}, "excerpt": "缺少签字"},
                                {"file_version_id": "v2", "filename": "reference.xlsx", "role": "reference", "locator": {"kind": "xlsx_cell", "sheet": "签字页", "cell": "B2"}, "excerpt": "签字栏"},
                            ],
                        },
                    },
                    "review": {"judgment": "接受", "rationale": "已核实", "next_step": "补签"},
                }
            ],
        }

    def package(self):
        """The frozen package report content of the round in ``body``, as the package report PDF renders it."""
        return {
            "version": 1,
            "filename": "PPAP-20261214-001-整包审核报告.pdf",
            "task_number": "PPAP-20261214-001",
            "round_number": 1,
            "execution": "completed",
            "backfilled": False,
            "conclusion": "NG",
            "audited_at": "2026-12-14T02:00:00+00:00",
            "rule_group": "联电科技/UAES",
            "recognition": {key: {"values": [], "unread": 1} for key in ("customer", "project", "model", "part")} | {"part_number": {"values": [{"value": "L120-01", "files": 1}], "unread": 0}},
            "scope": {"targets": 1, "references": 1},
            "counts": {"findings": 1, "fixes": 0, "missing": 1, "checks": 0},
            "missing": {
                "documents": [{"number": "1-1", "problem": "缺少零件号 L120-01 的《采购件质量计划》（《控制计划》要用到）", "fix": "补交。"}],
                "not_submitted": [{"name": "reference.xlsx", "stage": "uploaded", "reason": "比对资料，不单独审核"}, {"name": "备份.rar", "stage": "selection", "reason": "请先解压"}],
                "no_result": [],
                "absent_types": {"version": "V3.33", "types": [{"code": "T17", "name": "零件提交保证书"}]},
                "pending": 0,
            },
            "previous": None,
            "files": [
                {
                    "file_version_id": "v1",
                    "name": "audit.xlsx",
                    "type": "控制计划",
                    "role": "target",
                    "conclusion": "NG",
                    "rating": "不通过",
                    "ng": 1,
                    "pending": 0,
                    "facts": False,
                    "differs": False,
                    "report": {"filename": "audit.xlsx-审核报告.pdf", "reason": None},
                },
                {
                    "file_version_id": "v2",
                    "name": "reference.xlsx",
                    "type": None,
                    "role": "reference",
                    "conclusion": None,
                    "rating": None,
                    "ng": 0,
                    "pending": 0,
                    "facts": False,
                    "differs": False,
                    "report": {"filename": None, "reason": "比对资料，不单独审核"},
                },
            ],
            "findings": [
                {
                    "level": "A",
                    "file": "audit.xlsx",
                    "file_version_id": "v1",
                    "clause": "R1",
                    "title": "签字",
                    "problem": "缺少零件号 L120-01 的《采购件质量计划》",
                    "fixes": ["1-1"],
                    "checks": [],
                }
            ],
            "checks": [],
            "details": [],
        }

    def test_document_quotes_the_same_comparisons_and_gaps_as_the_frozen_package(self):
        package = self.package()
        package["comparisons"] = [{"title": "测量 · 量具覆盖与分析结果", "rows": [["MSA:6 待审核", "质量计划.xlsx · 工作表「PGQP1」 第 4 行", "A4 壁厚 / B4 千分尺"]], "note": "证据不足，请核对。"}]
        text = "\n".join(text_of(block) for block in report_blocks(self.body(), package=package))
        details = text.split("问题明细\n", 1)[1]
        self.assertIn("测量 · 量具覆盖与分析结果", details)
        self.assertIn("MSA:6 待审核 · 质量计划.xlsx · 工作表「PGQP1」 第 4 行 · A4 壁厚 / B4 千分尺", details)
        self.assertIn("证据不足，请核对。", details)

    def test_with_the_package_report_the_body_is_its_four_chapters_and_the_review_records(self):
        """F1: the document says what the package report PDF says across all four chapters, keeps its top and the people's reviews."""
        blocks = report_blocks(self.body(), "https://example.test/tasks/t1?report=package", customer="UAES", package=self.package())
        lines = [text_of(block) for block in blocks]
        self.assertEqual(lines[:3], ["PPAP 审核报告", "机器初审结果，以人工确认和签发为准。", "交付时未签发。"])
        headings = [lines.index(title) for title in ("整包结论与缺失", "逐文件结果", "问题简表", "待核对项 · 0 项", "问题明细", "人工复核记录")]
        self.assertEqual(headings, sorted(headings))
        text = "\n".join(lines)
        for expected in (
            "整包结论：不符合。需供应商整改 1 项（含补交文件 1 份）。",
            "客户规则：联电科技/UAES；送审 1 份，比对资料 1 份；审核日期 2026-12-14。本报告不代表客户批准。",
            "检查程序证实的缺件：1 份",
            "1-1）缺少零件号 L120-01 的《采购件质量计划》（《控制计划》要用到） → 补交。",
            "未送审的文件：2 份",
            "未传输 1 份",
            "已上传 1 份",
            "备份.rar（未传输）：请先解压",
            "reference.xlsx（已上传）：比对资料，不单独审核",
            "客户类型集合（V3.33）里本包没有的类型：1 类，未提交，是否必交以本次提交等级为准，不计入缺件数",
            "audit.xlsx（控制计划）：结论 NG，总评 不通过；不符合 1 条，待审核 0 项；单份报告 audit.xlsx-审核报告.pdf；规则：客户规则",
            "reference.xlsx：比对资料，不单独审核",
            "A · audit.xlsx · R1 · 签字：缺少零件号 L120-01 的《采购件质量计划》（整改项 1-1，谁处理：供应商）",
            "audit.xlsx · R1 · 资料：人工复核 接受",
            "理由：已核实",
            "下一步：补签",
        ):
            self.assertIn(expected, text)
        self.assertEqual(lines[-1], "查看审核与原件：https://example.test/tasks/t1?report=package")
        # The round summary and each file's clause texts give way to the package's chapters.
        for gone in ("本轮摘要", "匹配规则", "本轮已发布规则有效正文", "来源：", "零缺失"):
            self.assertNotIn(gone, text)
        self.assertNotIn("v1", text.replace("audit.xlsx", ""))

    def test_what_is_missing_is_worded_as_in_the_package_report_pdf(self):
        """#385 F3, F7: an empty kind never reads as nothing missing; a type set every type of which has a file is one
        neutral sentence."""
        package = self.package()
        package["missing"].update(documents=[], not_submitted=[], absent_types={"version": "V3.33", "types": []})
        package["counts"].update(missing=0)
        lines = [text_of(block) for block in report_blocks(self.body(), package=package)]
        start = lines.index("检查程序证实的缺件：0 份")
        self.assertEqual(
            lines[start : start + 8],
            [
                "检查程序证实的缺件：0 份",
                "检查程序没有单独给出缺少的文件；条款里写到的缺件见问题简表。",
                "未送审的文件：0 份",
                "本轮没有未送审的文件。",
                "已送审但无法判断的文件：0 份",
                "每份送审文件都取得了结果。",
                "客户类型集合（V3.33）",
                "本轮被审文件和比对资料对应了客户类型集合中的各个类型；是否必交以本次提交等级为准。",
            ],
        )
        text = "\n".join(lines)
        for wrong in ("0 类", "不计入缺件数", "零缺失", "资料齐全"):
            self.assertNotIn(wrong, text)

    def test_a_findings_checks_and_a_file_settled_by_facts_are_worded_as_in_the_package_report_pdf(self):
        """#385 content2-1, content2-3: the items and the checks of a finding apart, with who acts on each; a file whose
        figures count confirmed original facts says so, as the PDF's table 2-1 does."""
        package = self.package()
        package["findings"][0]["checks"] = ["1-S1"]
        package["findings"].append({**package["findings"][0], "level": None, "clause": "R2", "fixes": [], "checks": ["1-S2"]})
        package["files"][0]["facts"] = True
        text = "\n".join(text_of(block) for block in report_blocks(self.body(), package=package))
        self.assertIn("A · audit.xlsx · R1 · 签字：缺少零件号 L120-01 的《采购件质量计划》（整改项 1-1，待核对 1-S1，谁处理：供应商；审核员核对）", text)
        self.assertIn("未定级 · audit.xlsx · R2 · 签字：缺少零件号 L120-01 的《采购件质量计划》（待核对 1-S2，谁处理：审核员）", text)
        self.assertNotIn("1-1、1-S1", text)
        self.assertIn("结论 NG，总评 不通过；不符合 1 条，待审核 0 项（已按确认的原件事实计数）；单份报告", text)
        self.assertIn("没有标注的文件，结论、总评和各项计数与该文件单份报告的第一章一致；标「已按确认的原件事实计数」的，审核后确认的原件事实定了它的部分条款，单份报告不含这些事实；", text)

    def test_delivered_document_names_only_the_file_that_kept_its_standard_result(self):
        package = self.package()
        target = package["files"][0]
        package["files"].insert(1, {**target, "file_version_id": "v3", "name": "flow.pdf", "deep_review": {"state": "completed"}})
        target["deep_review"] = {"state": "degraded", "reason": "deep_timeout"}
        lines = [text_of(block) for block in report_blocks(self.body(), package=package)]
        affected = [line for line in lines if "深度复核未完成，已保留标准审核结果" in line]
        self.assertEqual(len(affected), 1)
        self.assertIn("audit.xlsx", affected[0])
        self.assertIn("结论 NG", affected[0])
        self.assertNotIn("deep_timeout", "".join(lines))

    def test_a_report_counted_otherwise_and_a_failed_file_are_worded_as_in_the_package_report_pdf(self):
        """#385 content3-1, content3-2: flag different counts and show unavailable figures for a failed file."""
        package = self.package()
        package["files"][0]["differs"] = True
        package["files"].insert(
            1,
            {
                **package["files"][0],
                "file_version_id": "v3",
                "name": "flow.pdf",
                "type": "过程流程图",
                "conclusion": "未取得完整结果",
                "rating": "未取得完整结果",
                "ng": None,
                "pending": None,
                "differs": False,
                "report": {"filename": None, "reason": "本文件审核执行失败，未取得完整结果。"},
            },
        )
        text = "\n".join(text_of(block) for block in report_blocks(self.body(), package=package))
        self.assertIn("audit.xlsx（控制计划）：结论 NG，总评 不通过；不符合 1 条，待审核 0 项（与单份报告的数字不同：单份报告按当时的口径生成）；单份报告 audit.xlsx-审核报告.pdf", text)
        self.assertIn("flow.pdf（过程流程图）：结论 未取得完整结果，总评 未取得完整结果；不符合 — 条，待审核 — 项；单份报告 无正式报告：本文件审核执行失败，未取得完整结果。", text)
        self.assertIn("标「与单份报告的数字不同」的，本表按本轮的结果计数，单份报告是本轮结束时按当时的口径生成的；", text)
        self.assertNotIn("预检警告", text)

    def test_problem_details_include_supplier_fixes_locations_and_recheck_basis_in_feishu_document(self):
        package = self.package()
        package["details"] = [
            {
                "file": "audit.xlsx",
                "file_version_id": "v1",
                "type": "控制计划",
                "clauses": [
                    {
                        "clause": "CP:1",
                        "title": "签字与日期",
                        "level": "A",
                        "text": "必须填写签字与日期",
                        "fix": None,
                        "rows": [{"number": "1-2", "problem": "批准签字为空", "fix": "在工作表「封面」B4补齐批准签字。", "location": "工作表「封面」B4"}],
                        "checks": ["1-S1"],
                        "recheck": "重审时重新核对《控制计划》CP:1",
                    },
                    {
                        "clause": "IR:1",
                        "title": "尺寸公差",
                        "level": "B",
                        "text": "实测值须在公差内",
                        "fix": "核对实测值并按图纸公差修正后重新送检。",
                        "rows": [
                            {"number": "1-3", "problem": "序号 12 实测 14.05 超出 (14.1, 14.2)", "fix": "", "location": "工作表「检验」B12、D12"},
                            {"number": "1-4", "problem": "序号 13 实测 14.02 超出 (14.1, 14.2)", "fix": "", "location": "工作表「检验」B13、D13"},
                        ],
                        "checks": [],
                        "recheck": "重审时重新核对《控制计划》IR:1",
                    },
                ],
            }
        ]
        lines = [text_of(block) for block in report_blocks(self.body(), package=package)]
        detail_text = "\n".join(lines[lines.index("问题明细") :])
        for expected in (
            "audit.xlsx（控制计划）",
            "CP:1 · 签字与日期（A）",
            "1-2 · 工作表「封面」B4：批准签字为空 → 在工作表「封面」B4补齐批准签字。",
            "另需审核员核对：1-S1（见待核对项）。",
            "复验依据：重审时重新核对《控制计划》CP:1。",
            "IR:1 · 尺寸公差（B）",
            "怎么改：核对实测值并按图纸公差修正后重新送检。",
            "1-3 · 工作表「检验」B12、D12：序号 12 实测 14.05 超出 (14.1, 14.2)",
            "1-4 · 工作表「检验」B13、D13：序号 13 实测 14.02 超出 (14.1, 14.2)",
            "复验依据：重审时重新核对《控制计划》IR:1。",
        ):
            self.assertIn(expected, detail_text)
        self.assertNotIn("v1", detail_text.replace("audit.xlsx", ""))

    def test_the_report_opens_with_what_it_is_and_the_signoff_at_delivery(self):
        """#357: the machine's result stands only as confirmed and signed; the document says whether it was signed when delivered."""

        def opening(body):
            blocks = report_blocks(body, package=self.package())
            return [part["text_run"]["content"] for block in blocks[1:3] for value in block.values() if isinstance(value, dict) for part in value["elements"]]

        self.assertEqual(opening(self.body()), ["机器初审结果，以人工确认和签发为准。", "交付时未签发。"])
        signed = {**self.body(), "signoff": {"state": "signed", "signed_at": "2026-11-22T06:05:00+00:00", "signer": "曹阳"}}
        self.assertEqual(opening(signed), ["机器初审结果，以人工确认和签发为准。", "交付时已签发 · 曹阳 · 2026 年 11 月 22 日 06:05（UTC）"])
        withdrawn = {**self.body(), "signoff": {"state": "unsigned", "signed_at": None, "signer": None}}
        self.assertEqual(opening(withdrawn)[1], "交付时未签发。")

    def test_the_document_is_named_by_task_number_and_part_never_an_internal_id(self):
        from product.feishu_writeback import report_title

        def row(part, selection="selected"):
            return {"selection": selection, "match": {"metadata": {"part": part}}}

        task = {"id": "6b34b769-20ea-5f83-ae34-4788db23cbf2", "number": "PPAP-20261123-008", "files": [row("壳体", "unselected"), row(None), row("支架壳体")]}
        self.assertEqual(report_title(task), "PPAP 审核报告 · PPAP-20261123-008 · 支架壳体")
        self.assertEqual(report_title({**task, "files": []}), "PPAP 审核报告 · PPAP-20261123-008")
        self.assertEqual(report_title(None), "PPAP 审核报告")

    def test_the_report_says_whose_rules_and_which_mode_beside_the_signoff(self):
        """#361: the document's top says what the round stands on, as the result page does."""

        def basis(body, customer=""):
            block = report_blocks(body, customer=customer, package=self.package())[3]
            return "".join(part["text_run"]["content"] for value in block.values() if isinstance(value, dict) for part in value["elements"])

        self.assertEqual(basis(self.body(), "UAES"), "客户：联电科技/UAES · 标准模式 · 规则：受理时冻结的版本，每份文件的规则见下文")
        self.assertTrue(basis({**self.body(), "deep_mode": True}, "UAES").startswith("客户：联电科技/UAES · 深度模式"))
        self.assertEqual(basis(self.body()), "标准模式 · 规则：受理时冻结的版本，每份文件的规则见下文")

    def test_no_complete_report_from_error_or_missing_results(self):
        for findings in ([], [{"status": "ERR", "locator": {"file_version_id": "v1"}}]):
            body = self.body()
            body["findings"] = findings
            with self.assertRaises(FeishuWritebackError):
                report_blocks(body, package=self.package())

    def test_a_source_whose_pdf_cell_cannot_be_found_again_is_not_delivered(self):
        body = self.body()
        body["inputs"][0]["original_filename"] = "audit.pdf"
        locator = {"kind": "pdf_cell", "page": 3, "row": 12, "column": 4}
        source = {"file_version_id": "v1", "filename": "audit.pdf", "role": "target", "locator": locator, "excerpt": "缺少签字"}
        body["findings"][0]["locator"] = {
            "file_version_id": "v1",
            "semantic": {"rule_version_id": "rule1", "scope": {"total": 1, "checked": 1, "unknown": 0}, "sources": [source]},
        }
        self.assertEqual(writeback_state(body), "ready")
        invalid = [{**locator, field: value} for field in ("page", "row", "column") for value in (None, True, "1", 1.5, 0, -1)]
        invalid.extend({key: value for key, value in locator.items() if key != field} for field in ("page", "row", "column"))
        invalid.extend(({**locator, "table": 1}, {**locator, "bbox": [0, 0, 1, 1]}))
        for candidate in invalid:
            with self.subTest(locator=candidate), self.assertRaises(FeishuWritebackError):
                source["locator"] = candidate
                report_blocks(body, package=self.package())

    def test_a_deep_round_whose_clause_or_source_is_not_the_frozen_one_is_not_delivered(self):
        body = {
            "executor": "ppap-deep",
            "execution": "completed",
            "inputs": [
                {
                    "role": "target",
                    "file_version_id": "v1",
                    "original_filename": "plan.xlsx",
                    "rule_version_id": "rv1",
                    "rule": {"title": "客户规则", "source_file_version_id": "original-rule-v", "body": {"rules": [{"id": "R1", "rule_to_check": "修订后的频次要求"}]}},
                },
                {"role": "reference", "file_version_id": "v2", "original_filename": "flow.pdf"},
            ],
            "findings": [
                {
                    "status": "UNABLE",
                    "item": "频次检查",
                    "suggestions": "关系未明",
                    "locator": {
                        "file_version_id": "v1",
                        "semantic": {
                            "rule_version_id": "rv1",
                            "clause_id": "R1",
                            "rule_text": "修订后的频次要求",
                            "diagnostic": "unresolved_relation",
                            "scope": {"total": 4, "checked": 2, "unknown": 2},
                            "sources": [{"file_version_id": "v2", "filename": "flow.pdf", "role": "reference", "locator": {"kind": "pdf_block", "page": 3, "block": 2}, "excerpt": "流程记录"}],
                        },
                    },
                }
            ],
        }
        self.assertEqual(writeback_state(body), "ready")
        body["findings"][0]["locator"]["semantic"]["rule_text"] = "原件中的旧要求"
        self.assertEqual(writeback_state(body), "round_incomplete")
        body["findings"][0]["locator"]["semantic"]["rule_text"] = "修订后的频次要求"
        body["findings"][0]["locator"]["semantic"]["sources"][0]["file_version_id"] = "another-version"
        self.assertEqual(writeback_state(body), "round_incomplete")

    def test_schema_v2_read_scope_with_unread_gaps_within_checked_slots_is_ready(self):
        for scope, expected in (
            ({"total": 6, "checked": 6, "unknown": 6}, "ready"),
            ({"total": 1, "checked": 1, "unknown": 2}, "ready"),
            ({"total": 2, "checked": 3, "unknown": 0}, "round_incomplete"),
        ):
            body = self.body()
            body["executor"] = "ppap-checker-core"
            body["inputs"][0]["rule"]["body"] = {"rules": [{"id": "R1", "rule_to_check": "签字"}]}
            body["findings"][0]["status"] = "UNABLE"
            body["findings"][0]["locator"]["semantic"].update(
                verification_scope="checker_execution",
                diagnostic_schema_version="2",
                checks_performed=scope["checked"],
                scope=scope,
            )
            self.assertEqual(writeback_state(body), expected, scope)
