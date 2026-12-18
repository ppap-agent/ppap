"""The package report is a pure projection of a frozen round: one conclusion, what is missing, each file, what to fix."""

import json
from copy import deepcopy

import pymupdf
import pytest
from documents.audit_pdf import file_summary, render_audit_pdf
from documents.package_pdf import file_cells, files_note, problem_cells, render_package_report_pdf
from product.opinion_sheet import Row, SeeAlso, build_opinion
from product.package_report import build_package_input, package_summary
from product.store.task_view import has_execution_error, report_eligible, round_file_audits
from product.store.upload_preparation import transfer_exclusions

PLAN, CHART, MSA, DRAWING = "1f0c6a2e-0000-4000-8000-00000000a001", "1f0c6a2e-0000-4000-8000-00000000a002", "1f0c6a2e-0000-4000-8000-00000000a003", "1f0c6a2e-0000-4000-8000-00000000a004"
NAMES = {PLAN: "控制计划.xlsx", CHART: "过程流程图.pdf", MSA: "测量系统分析.xlsx", DRAWING: "图纸.pdf"}
TYPES = {PLAN: "控制计划", CHART: "过程流程图", MSA: "测量系统分析评价"}
CODES = {PLAN: "T11", CHART: "T09", MSA: "T07", DRAWING: None}


def cell(fid, ref, excerpt=""):
    return {"file_version_id": fid, "locator": {"kind": "xlsx_cell", "sheet": "CP", "cell": ref}, "excerpt": excerpt}


def target(fid, clauses):
    rules = [{"id": cid, "category": category, "rule_to_check": f"{category}须符合要求"} for cid, category in clauses]
    body = {"kind": "engine", "type": TYPES[fid], "rules": rules}
    return {"role": "target", "file_version_id": fid, "original_filename": NAMES[fid], "rule": {"id": f"rule-{fid}", "title": f"{TYPES[fid]}要求", "body": body}}


def reference(fid):
    return {"role": "reference", "file_version_id": fid, "original_filename": NAMES[fid], "rule": None}


def result(fid, cid, status, *, suggestions="", sources=(), points=None, severity=None):
    return {"fid": fid, "cid": cid, "status": status, "suggestions": suggestions, "sources": list(sources), "points": points, "severity": severity}


def needs(document, versions, part=None, point="document"):
    return {"point_id": point, "kind": "missing_document", "document": document, "part_number": part, "checked_versions": list(versions), "sources": []}


def blank(fid, field, source):
    return {"point_id": field, "kind": "missing_required_field", "field": field, "sources": [source]}


def unread(field, source):
    return {"point_id": f"{field}-unread", "kind": "unread", "scope": f"{field}所在单元格", "reason": "单元格是图片", "sources": [source]}


def fact(fid, cid, status, words):
    """A clause's result recomputed from confirmed original facts, as ``confirmed_results`` gives it."""
    key = f"{fid}:rule:{cid}"
    return key, {"item_key": key, "status": status, "suggestions": words, "confirmed_by": ["曹阳"], "confirmed_at": "2026-12-14T08:00:00+00:00", "sources": []}


def frozen(inputs, results, execution="completed", failure=None, unmapped=()):
    """A frozen round as the Worker records it, as the package report receives it."""
    coverage, findings = [], []
    texts = {(item["file_version_id"], rule["id"]): rule["rule_to_check"] for item in inputs if item["role"] == "target" for rule in item["rule"]["body"]["rules"]}
    for row in results:
        fid, cid, status = row["fid"], row["cid"], row["status"]
        key = f"{fid}:rule:{cid}"
        coverage.append({"file_version_id": fid, "id": cid, "coverage": "executed", "item_key": key})
        points = row["points"]
        if points is None and status in {"NG", "UNABLE", "ERR"}:
            points = [{"kind": "execution_failed" if status == "ERR" else "diagnostic_unavailable", "point_id": "execution", "sources": []}]
        semantic = {"rule_version_id": f"rule-{fid}", "clause_id": cid, "rule_text": texts[fid, cid], "sources": row["sources"], "diagnostic_schema_version": "1"}
        if points is not None:
            semantic.update(diagnostic_points=points, diagnostic_complete=True)
        if row["severity"]:
            semantic["severity"] = row["severity"]
        locator = {"file_version_id": fid, "rule_item_id": cid, "semantic": semantic}
        findings.append({"item_key": key, "item": texts[fid, cid], "status": status, "suggestions": row["suggestions"], "review": None, "locator": locator})
    findings += [{"item_key": f"{fid}:extra", "item": "", "status": "NG", "suggestions": words, "review": None, "locator": {"file_version_id": fid}} for fid, words in unmapped]
    return {"id": "round", "execution": execution, "result_attempt": 1, "failure": failure, "coverage": {"rule_items": coverage}, "findings": findings, "inputs": inputs}


def rows(round, labels=None):
    """The task's file rows as the round's opinion reads them: each one's recognized type, and a Feishu Project
    attachment's label."""
    labels = labels or {}
    return [
        {"file": {"id": fid, "original_filename": NAMES[fid]}, "match": {"document_type": TYPES.get(fid)}, **({"display_name": labels[fid]} if fid in labels else {})}
        for fid in (item["file_version_id"] for item in round["inputs"])
    ]


def made(round):
    """The file reports the round made when it ended, as ``store._queue_file_reports`` freezes them (no facts): each
    one's figures."""
    ended = {**round, "fact_results": None}
    audits = round_file_audits(ended, {item["file_version_id"] for item in round["inputs"]}, for_report=True)
    return {
        fid: file_summary({"audit": audit})
        for fid, audit in audits.items()
        if ended["execution"] == "completed" and report_eligible(audit["checks"], audit["execution"] != "completed", audit["unmapped_findings"])
    }


def package(round, *, previous=None, excluded=(), number=1, recognition=None, labels=None, reports=None, meego=False, backfilled=False):
    files = rows(round, labels)
    return build_package_input(
        round=round,
        files=files,
        customer="UAES",
        task_number="T2026121400001",
        round_number=number,
        audited_at="2026-12-14T10:00:00+08:00",
        excluded_files=list(excluded),
        recognition=recognition or {},
        type_codes={item["file_version_id"]: CODES[item["file_version_id"]] for item in round["inputs"]},
        previous=previous,
        file_reports=made(round) if reports is None else reports,
        meego=meego,
        backfilled=backfilled,
    )


@pytest.mark.parametrize("status", ["NG", "UNABLE"])
def test_unfinished_read_blocks_conclusion_without_turning_a_technical_gap_into_a_supplier_defect(status):
    source = cell(PLAN, "B2")
    points = [blank(PLAN, "件号", source)] if status == "NG" else []
    round = frozen(
        [target(PLAN, [("CP:1", "每行须有件号"), ("CP:2", "须签字")])],
        [result(PLAN, "CP:1", status, sources=[source], points=points), result(PLAN, "CP:2", "PASS")],
    )
    round["coverage"]["rule_items"][0]["execution_gap"] = "后续行读取超时"
    assert has_execution_error("completed", round["coverage"], round["findings"])
    audits = round_file_audits(round, {PLAN}, for_report=True)
    assert audits[PLAN]["execution"] == "review_failed"
    assert [c["outcome"] for c in audits[PLAN]["checks"]] == ["NG" if status == "NG" else "ERR", "PASS"]
    opinion = build_opinion(number=1, audits=audits, files=rows(round), round_inputs=round["inputs"], customer="UAES")
    report = package(round, meego=True)
    assert report["conclusion"] == opinion.conclusion == "INCOMPLETE"
    assert "后续行读取超时" in opinion.checks_markdown
    assert report["counts"]["findings"] == opinion.counts["supplier"] == int(status == "NG")
    assert opinion.counts["technical"] == 1 and not opinion.counts["customer"]
    with pymupdf.open(stream=render_package_report_pdf({**report, "generated_at": "2026-12-15T10:00:00+08:00"}), filetype="pdf") as doc:
        content = "".join("".join(page.get_text() for page in doc).split())
    assert "后续行读取超时" in content and "不给整包结论" in content
    if status == "NG":
        assert "B2" in content and "件号" in content


def test_only_the_file_that_fell_back_to_standard_carries_the_notice_in_both_pdfs():
    round = frozen(
        [target(PLAN, [("CP:7", "采购件质量")]), target(CHART, [("PFD:1", "工序号")]), reference(DRAWING)],
        [result(PLAN, "CP:7", "PASS"), result(CHART, "PFD:1", "PASS")],
    )
    before = package(round)
    round["coverage"]["checker_execution"] = {
        "analysis_mode": "deep",
        "targets": [
            {"file_version_id": CHART, "deep_review": {"state": "completed"}},
            {"file_version_id": PLAN, "deep_review": {"state": "degraded", "reason": "deep_timeout"}},
        ],
    }
    stamp = "2026-12-15T10:00:00+08:00"
    notice = "深度复核未完成，已保留标准审核结果"

    def read(data):
        with pymupdf.open(stream=data, filetype="pdf") as document:
            return "".join("".join(page.get_text() for page in document).split())

    audits = round_file_audits(round, {PLAN, CHART, DRAWING}, for_report=True)
    for fid in (PLAN, CHART):
        text = read(render_audit_pdf({"audit": audits[fid], "generated_at": stamp, "filename": NAMES[fid], "originals": {fid: NAMES[fid]}}))
        assert (notice in text) == (fid == PLAN)
    after = package(round)
    assert [file_cells(row) for row in after["files"]] == [file_cells(row) for row in before["files"]]
    text = read(render_package_report_pdf({**after, "generated_at": stamp}))
    assert text.count(notice) == 1
    assert text.index(NAMES[PLAN]) < text.index(notice) < text.index(NAMES[CHART])
    assert "deep_timeout" not in text
    round["findings"][0]["locator"]["semantic"]["deep_review"] = {"decision": "rejected", "rejection": "inspection_timeout"}
    partial = package(round)
    assert "补查未完成（CP:7）" in read(render_package_report_pdf({**partial, "generated_at": stamp}))


def test_one_missing_document_two_clauses_need_is_one_document_to_hand_in_and_two_findings():
    # #366: the control plan's CP:7 and CP:8 both need the PGQP1 of part L120-01.
    seen = [PLAN, CHART]
    round = frozen(
        [target(PLAN, [("CP:7", "采购件质量"), ("CP:8", "采购件特性")]), target(CHART, [("PFD:1", "工序号")])],
        [
            result(PLAN, "CP:7", "NG", points=[needs("采购件质量计划（PGQP1）", seen, "L120-01")], severity="B"),
            result(PLAN, "CP:8", "NG", points=[needs("采购件质量计划（PGQP1）", seen, "L120-01")], severity="A"),
            result(CHART, "PFD:1", "PASS"),
        ],
    )
    report = package(round)
    assert report["conclusion"] == "NG" and report["execution"] == "completed"
    assert report["counts"] == {"findings": 2, "fixes": 0, "missing": 1, "checks": 0}
    (document,) = report["missing"]["documents"]
    assert document == {"number": "1-1", "problem": "缺少零件号 L120-01 的《采购件质量计划（PGQP1）》（《控制计划》要用到）", "fix": "补交。"}
    # Both findings are kept, each pointing to the one item, the more urgent first.
    assert [(row["level"], row["clause"], row["fixes"], row["checks"]) for row in report["findings"]] == [("A", "CP:8", ["1-1"], []), ("B", "CP:7", ["1-1"], [])]
    assert [(entry["name"], entry["conclusion"], entry["rating"], entry["ng"], entry["report"]["filename"]) for entry in report["files"]] == [
        ("控制计划.xlsx", "NG", "不通过", 2, "控制计划.xlsx-审核报告.pdf"),
        ("过程流程图.pdf", "PASS", "通过", 0, "过程流程图.pdf-审核报告.pdf"),
    ]
    (detail,) = report["details"]
    assert [(clause["clause"], [row["number"] for row in clause["rows"]], clause["recheck"]) for clause in detail["clauses"]] == [
        ("CP:7", ["1-1"], "重审时重新核对《控制计划》CP:7"),
        ("CP:8", ["1-1"], "重审时重新核对《控制计划》CP:8"),
    ]
    # Types no input has are listed apart and never counted as missing.
    absent = report["missing"]["absent_types"]
    assert absent["version"] == "V3.33" and {"code": "T11", "name": "控制计划"} not in absent["types"] and {"code": "T17", "name": "零件提交保证书"} in absent["types"]


def test_the_same_document_of_different_part_numbers_is_two_documents_to_hand_in():
    seen = [PLAN]
    round = frozen(
        [target(PLAN, [("CP:1", "图纸一致"), ("CP:2", "图纸版本")])],
        [result(PLAN, "CP:1", "NG", points=[needs("图纸", seen, "A100")]), result(PLAN, "CP:2", "NG", points=[needs("图纸", seen, "A100-1")])],
    )
    report = package(round)
    assert [row["problem"] for row in report["missing"]["documents"]] == ["缺少零件号 A100 的《图纸》（《控制计划》要用到）", "缺少零件号 A100-1 的《图纸》（《控制计划》要用到）"]
    assert report["counts"]["missing"] == 2


def test_problems_are_listed_a_b_unleveled_c_and_a_result_without_a_clause_counts_once_for_its_file():
    clauses = [("CP:1", "件号"), ("CP:2", "频次"), ("CP:3", "签字"), ("CP:4", "日期")]
    round = frozen(
        [target(PLAN, clauses)],
        [
            result(PLAN, "CP:1", "NG", suggestions="件号写错", sources=[cell(PLAN, "B1")], severity="C"),
            result(PLAN, "CP:2", "NG", suggestions="频次写成每天", sources=[cell(PLAN, "B2")]),
            result(PLAN, "CP:3", "NG", suggestions="缺签字", sources=[cell(PLAN, "B3")], severity="A"),
            result(PLAN, "CP:4", "NG", points=[blank(PLAN, "日期", cell(PLAN, "B4")), blank(PLAN, "版本", cell(PLAN, "B5"))], sources=[cell(PLAN, "B4"), cell(PLAN, "B5")], severity="B"),
        ],
        unmapped=[(PLAN, "封面缺少版本号"), (PLAN, "封面缺少日期")],
    )
    report = package(round)
    assert [(row["level"], row["clause"], row["title"]) for row in report["findings"]] == [
        ("A", "CP:3", "签字"),
        ("B", "CP:4", "日期"),
        (None, "CP:2", "频次"),
        (None, "", "未对应条款"),
        ("C", "CP:1", "件号"),
    ]
    by_clause = {row["clause"]: row for row in report["findings"]}
    # Several rows of one clause summarize by typed defect kind without repeating the clause title; one row keeps its own words.
    assert by_clause["CP:4"]["problem"] == "必填项未填 2 处" and by_clause["CP:3"]["problem"] == "缺签字"
    assert by_clause[""]["problem"] == "不符合项 2 处" and len(by_clause[""]["fixes"]) == 2 and by_clause[""]["checks"] == []
    # The results that name no clause are one NG of the file, as they are one finding.
    assert report["counts"]["findings"] == 5 == report["files"][0]["ng"] and report["counts"]["fixes"] == 7
    # A fix every row of a clause shares is said once.
    detail = {clause["clause"]: clause for clause in report["details"][0]["clauses"]}
    assert detail["CP:4"]["fix"] is None and [row["fix"] for row in detail["CP:4"]["rows"]] == ["需要：“日期”填写实际内容。", "需要：“版本”填写实际内容。"]
    assert detail[""]["fix"] and {row["fix"] for row in detail[""]["rows"]} == {""}
    assert detail["CP:1"]["text"] == "件号须符合要求" and detail[""]["recheck"] == "重审时重新核对《控制计划》中未对应条款的问题"


def test_a_round_that_did_not_run_to_its_end_has_no_package_conclusion_and_names_every_file_without_a_result():
    failure = {"code": "execution_failed", "message": "审核执行失败，请重新审核。", "retryable": True}
    round = frozen([target(PLAN, [("CP:1", "件号"), ("CP:2", "频次")]), target(CHART, [("PFD:1", "工序号")]), reference(DRAWING)], [], execution="failed", failure=failure)
    report = package(round)
    assert (report["execution"], report["conclusion"], report["counts"]["findings"]) == ("failed", "INCOMPLETE", 0)
    assert report["missing"]["no_result"] == [{"name": "控制计划.xlsx", "reason": "审核执行失败，请重新审核。"}, {"name": "过程流程图.pdf", "reason": "审核执行失败，请重新审核。"}]
    # As its Feishu Project opinion, it lists nothing to check or fix: it is submitted again (#385 F8). No file says
    # 待审核 with nothing pending, and nothing points to a report the file does not have.
    assert (report["checks"], report["findings"], report["details"]) == ([], [], [])
    assert report["counts"] == {"findings": 0, "fixes": 0, "missing": 0, "checks": 0} and report["missing"]["pending"] is None
    assert [(entry["name"], entry["conclusion"], entry["rating"], entry["pending"], entry["report"]) for entry in report["files"]] == [
        ("控制计划.xlsx", "审核未完成", None, None, {"filename": None, "reason": "审核执行失败，请重新审核。"}),
        ("过程流程图.pdf", "审核未完成", None, None, {"filename": None, "reason": "审核执行失败，请重新审核。"}),
        ("图纸.pdf", None, None, 0, {"filename": None, "reason": "比对资料，不单独审核"}),
    ]
    assert report["scope"] == {"targets": 2, "references": 1}
    # A re-audit of it says it did not finish, never that it had nothing to fix.
    assert package_summary(report)["conclusion"] == "INCOMPLETE"


def test_a_file_whose_clause_could_not_be_checked_has_no_formal_report_and_says_why():
    round = frozen(
        [target(PLAN, [("CP:1", "件号")]), target(CHART, [("PFD:1", "工序号"), ("PFD:2", "签字")])],
        [result(PLAN, "CP:1", "PASS"), result(CHART, "PFD:1", "ERR"), result(CHART, "PFD:2", "UNABLE")],
    )
    report = package(round)
    assert report["missing"]["no_result"] == [{"name": "过程流程图.pdf", "reason": "本文件审核执行失败，未取得完整结果。"}]
    chart = report["files"][1]
    # #385 content3-2: no 待审核 file with nothing 待审核; it reads as a round that did not run to its end.
    assert (chart["report"]["filename"], chart["conclusion"], chart["rating"], chart["ng"], chart["pending"]) == (None, "未取得完整结果", "未取得完整结果", None, None)
    assert report["files"][0]["report"] == {"filename": "控制计划.xlsx-审核报告.pdf", "reason": None}
    assert report["missing"]["pending"] == 0


def test_exclusions_keep_each_files_receipt_status_separate_from_the_audited_files():
    round = frozen(
        [target(PLAN, [("CP:1", "件号")]), target(MSA, [("MSA:1", "分析")]), reference(DRAWING)], [result(PLAN, "CP:1", "NG", suggestions="件号写错", severity="C"), result(MSA, "MSA:1", "PASS")]
    )
    preparation = {
        "uploads": [
            {"request_id": "blocked", "name": "压缩包.rar", "removed": True, "failure_stage": "selection", "reason": "请先解压"},
            {"request_id": "failed", "name": "备份.pdf", "removed": True, "failure_stage": "transfer", "reason": "连接中断"},
            {"request_id": "lost", "name": "明细.pdf", "removed": True, "failure_stage": "receipt", "reason": "没有回执"},
            {"request_id": "cancelled", "name": "草图.pdf", "removed": True},
            {"request_id": CHART, "name": "说明.docx", "removed": True},
        ],
        "files": [{"file_version_id": CHART}],
    }
    excluded = transfer_exclusions(preparation) + [{"file_version_id": CHART, "name": "说明.docx", "reason": "本次未选择"}, {"name": "旧件.pdf", "reason": "用户排除"}]
    recognition = {PLAN: {"customer": "联电", "part_number": "L120-01"}, MSA: {"customer": "联电", "part_number": "L120-02 "}}
    report = package(round, excluded=excluded, recognition=recognition)
    # A later upload or rename cannot supply the missing evidence for this round.
    excluded[0].update(name="已解压.pdf", file_version_id="new")
    assert report["missing"]["not_submitted"] == [
        {"name": "压缩包.rar", "stage": "selection", "reason": "请先解压"},
        {"name": "备份.pdf", "stage": "transfer", "reason": "连接中断"},
        {"name": "明细.pdf", "stage": "receipt", "reason": "没有回执"},
        {"name": "草图.pdf", "stage": "receipt", "reason": "传输期间已排除"},
        {"name": "说明.docx", "stage": "uploaded", "reason": "本次未选择"},
        {"name": "旧件.pdf", "stage": "unknown", "reason": "用户排除"},
        {"name": "图纸.pdf", "stage": "uploaded", "reason": "比对资料，不单独审核"},
    ]
    assert report["scope"] == {"targets": 2, "references": 1}
    assert report["files"][0]["rating"] == "有条件通过"
    assert "warnings" not in report and "warnings" not in report["counts"]
    assert all("warnings" not in entry for entry in report["files"])
    assert [row["level"] for row in report["findings"]] == ["C"]
    # The files read in the opinion's order, the reference last.
    assert [entry["name"] for entry in report["files"]] == ["控制计划.xlsx", "测量系统分析.xlsx", "图纸.pdf"]
    # Each identity field as every audited file reads it: two part numbers are two parts, neither is the package's (#385 F4).
    identity = report["recognition"]
    assert identity["customer"] == {"values": [{"value": "联电", "files": 2}], "unread": 0}
    assert identity["part_number"] == {"values": [{"value": "L120-01", "files": 1}, {"value": "L120-02", "files": 1}], "unread": 0}
    assert identity["project"] == {"values": [], "unread": 2}
    assert report["rule_group"] == "联电科技/UAES" and report["filename"] == "T2026121400001-整包审核报告.pdf"


def test_a_re_audit_carries_the_counts_of_the_round_before():
    round = frozen([target(PLAN, [("CP:1", "件号")])], [result(PLAN, "CP:1", "NG", suggestions="件号写错", sources=[cell(PLAN, "B1")])])
    first = package(round)
    summary = package_summary(first)
    assert summary == {"task_number": "T2026121400001", "round_number": 1, "conclusion": "NG", "fixes": 1, "missing": 0, "checks": 0, "filename": "T2026121400001-整包审核报告.pdf"}
    second = package(frozen([target(PLAN, [("CP:1", "件号")])], [result(PLAN, "CP:1", "PASS")]), previous=summary, number=2)
    assert (second["previous"], second["conclusion"], second["counts"]["fixes"]) == (summary, "PASS", 0)


def test_no_internal_reference_is_written_outside_the_file_keys():
    round = frozen(
        [target(PLAN, [("CP:1", "件号"), ("CP:2", "图纸")]), target(MSA, [("MSA:1", "分析")]), reference(DRAWING)],
        [
            result(PLAN, "CP:1", "NG", points=[blank(PLAN, "件号", cell(PLAN, "B1"))], sources=[cell(PLAN, "B1")]),
            result(PLAN, "CP:2", "NG", points=[needs("图纸", [PLAN, MSA], "A100")]),
            result(MSA, "MSA:1", "UNABLE"),
        ],
    )
    report = package(round)

    def texts(value, key=None):
        if isinstance(value, dict):
            return [part for name, item in value.items() if name != "file_version_id" for part in texts(item, name)]
        if isinstance(value, list):
            return [part for item in value for part in texts(item)]
        return [str(value)]

    written = " ".join(texts(report))
    assert not any(fid in written for fid in NAMES) and "rule-" not in written and "round" not in written
    assert json.loads(json.dumps(report, ensure_ascii=False)) == report


def test_the_package_report_lists_each_item_of_the_rounds_opinion_in_its_words():
    # Convention 4: the same frozen round and file rows as the Feishu Project opinion (labels and confirmed facts
    # included) give, item by item, the same numbers, problems, places and fixes.
    seen = [PLAN, CHART]
    round = frozen(
        [target(PLAN, [("CP:1", "件号"), ("CP:2", "频次"), ("CP:3", "签字")]), target(CHART, [("PFD:1", "工序号"), ("PFD:2", "签字")]), reference(DRAWING)],
        [
            result(PLAN, "CP:1", "NG", points=[blank(PLAN, "件号", cell(PLAN, "B1")), blank(PLAN, "版本", cell(PLAN, "B5"))], sources=[cell(PLAN, "B1")], severity="B"),
            result(PLAN, "CP:2", "NG", suggestions="频次写成每天", sources=[cell(PLAN, "D2")], severity="A"),
            result(PLAN, "CP:3", "UNABLE", sources=[cell(PLAN, "F9")]),
            result(CHART, "PFD:1", "NG", points=[needs("采购件质量计划（PGQP1）", seen, "L120-01")]),
            result(CHART, "PFD:2", "PASS"),
        ],
        unmapped=[(CHART, "封面缺少版本号")],
    )
    round["fact_results"] = []
    labels = {PLAN: "控制计划（第 2 版）.xlsx"}
    files = rows(round, labels)
    audits = round_file_audits(round, {item["file_version_id"] for item in round["inputs"]}, for_report=True)
    opinion = build_opinion(number=1, audits=audits, files=files, round_inputs=round["inputs"], customer="UAES", execution=round["execution"])
    report = package(round, labels=labels)

    listed = {}
    for group in report["details"]:
        for clause in group["clauses"]:
            for row in clause["rows"]:
                listed[row["number"], group["file_version_id"]] = (row["problem"], clause["fix"] or row["fix"], row["location"])
    expected = {(row.number, group.file_version_id): (row.problem, row.fix, row.location) for group in opinion.sheet.groups if group.kind == "file" for row in group.rows if isinstance(row, Row)}
    assert expected and {key: value for key, value in listed.items() if key in expected} == expected
    # Every number of the opinion is in the package report, and nothing else.
    numbers = {row.number for group in opinion.sheet.groups for row in group.rows if not isinstance(row, SeeAlso)}
    assert numbers == {number for number, _fid in listed} | {row["number"] for row in report["missing"]["documents"]}
    missing = [group for group in opinion.sheet.groups if group.kind == "missing"]
    assert [(row["number"], row["problem"], row["fix"]) for row in report["missing"]["documents"]] == [(row.number, row.problem, row.fix) for group in missing for row in group.rows]
    assert [(row["number"], row["file"], row["location"], row["check"]) for row in report["checks"]] == [(check.number, check.file, check.location, check.check) for check in opinion.sheet.checks]
    # A file is named as its opinion names it; its report keeps the original's name, as the report itself is named.
    assert [entry["name"] for entry in report["files"]][:2] == ["控制计划（第 2 版）.xlsx", "过程流程图.pdf"]
    assert report["files"][0]["report"]["filename"] == "控制计划.xlsx-审核报告.pdf"
    assert report["counts"]["fixes"] + report["counts"]["missing"] == len(numbers)


def test_each_files_figures_count_the_same_outcomes_as_its_findings_with_confirmed_facts_and_results_without_a_clause():
    # #385 content2-1: the figures of table 2-1 and the problem table come from one set of clause outcomes, the facts
    # the round's frozen opinion counted included; an NG result that names no clause is one NG of its file.
    round = frozen(
        [target(PLAN, [("CP:1", "件号"), ("CP:2", "签字"), ("CP:3", "日期"), ("CP:4", "频次")]), target(CHART, [("PFD:1", "工序号")]), target(MSA, [("MSA:1", "分析")])],
        [
            result(PLAN, "CP:1", "NG", points=[blank(PLAN, "件号", cell(PLAN, "B1")), unread("图号", cell(PLAN, "C1"))], sources=[cell(PLAN, "B1"), cell(PLAN, "C1")], severity="B"),
            result(PLAN, "CP:2", "UNABLE", sources=[cell(PLAN, "B2")]),
            result(PLAN, "CP:3", "UNABLE", sources=[cell(PLAN, "B3")]),
            result(PLAN, "CP:4", "UNABLE", sources=[cell(PLAN, "B4")]),
            result(CHART, "PFD:1", "PASS"),
            result(MSA, "MSA:1", "UNABLE"),
        ],
        unmapped=[(CHART, "封面缺少版本号")],
    )
    machine = package(round)
    round["fact_results"] = dict([fact(PLAN, "CP:2", "NG", "人工确认原件：签字栏为空"), fact(PLAN, "CP:3", "PASS", "人工确认原件：日期已填写"), fact(MSA, "MSA:1", "PASS", "人工确认原件：分析完整")])
    report = package(round)
    targets = [entry for entry in report["files"] if entry["role"] == "target"]
    assert sum(entry["ng"] for entry in targets) == report["counts"]["findings"] == 3
    for entry in targets:
        listed = [row for row in report["findings"] if row["file_version_id"] == entry["file_version_id"]]
        assert entry["ng"] == len(listed) and (entry["conclusion"] == "NG") == bool(listed), entry["name"]
    # A file a fact settled is marked: its own report, frozen with the machine result, counts it otherwise.
    assert [(entry["name"], entry["conclusion"], entry["rating"], entry["ng"], entry["pending"], entry["facts"]) for entry in targets] == [
        ("控制计划.xlsx", "NG", "不通过", 2, 1, True),
        ("过程流程图.pdf", "NG", "不通过", 1, 0, False),
        ("测量系统分析.xlsx", "PASS", "通过", 0, 0, True),
    ]
    assert report["missing"]["pending"] == 1 == sum(entry["pending"] for entry in targets)
    # Facts say why such a file's figures are not its report's; nothing else does.
    assert not any(entry["differs"] for entry in report["files"])
    assert [(entry["conclusion"], entry["ng"], entry["pending"], entry["facts"]) for entry in machine["files"]] == [("NG", 1, 3, False), ("NG", 1, 0, False), ("待审核", 0, 1, False)]
    assert sum(entry["ng"] for entry in machine["files"]) == machine["counts"]["findings"] == 2
    # #385 content2-3: a finding's items and its checks apart, and who acts on each.
    by_clause = {row["clause"]: row for row in report["findings"]}
    plan = by_clause["CP:1"]
    assert plan["fixes"] and plan["checks"] and all("-S" not in number for number in plan["fixes"]) and all("-S" in number for number in plan["checks"])
    assert {row["number"] for row in report["checks"]} >= set(plan["checks"])
    assert [cells[4:] for cells in problem_cells(report) if cells[2] == "CP:1 · 件号"] == [("、".join(plan["fixes"]), "、".join(plan["checks"]), "供应商；审核员核对")]
    assert [cells[4:] for cells in problem_cells(report) if cells[2] == "CP:2 · 签字"] == [("、".join(by_clause["CP:2"]["fixes"]), "—", "供应商")]
    # A fact that settles the only open clause leaves nothing 待审核 beside a conclusion with nothing to check.
    alone = frozen([target(MSA, [("MSA:1", "分析")])], [result(MSA, "MSA:1", "UNABLE")])
    alone["fact_results"] = dict([fact(MSA, "MSA:1", "PASS", "人工确认原件：分析完整")])
    settled = package(alone)
    assert (settled["conclusion"], settled["counts"]["checks"], settled["missing"]["pending"], settled["files"][0]["conclusion"]) == ("PASS", 0, 0, "PASS")


def test_a_file_names_the_report_its_round_made_and_says_where_its_figures_are_not_that_reports():
    # #385 content3-1: a round that ended before today's rules made no report for a file with a clause without a
    # verdict (before 2026-11-11), and froze a PASS with such a clause as 待审核; a backfill reads what it made.
    round = frozen(
        [target(PLAN, [("CP:1", "件号"), ("CP:2", "签字")]), target(CHART, [("PFD:1", "工序号"), ("PFD:2", "签字")]), target(MSA, [("MSA:1", "分析")])],
        [result(PLAN, "CP:1", "PASS"), result(PLAN, "CP:2", "UNABLE"), result(CHART, "PFD:1", "PASS"), result(CHART, "PFD:2", "UNABLE"), result(MSA, "MSA:1", "UNABLE")],
    )
    today = made(round)
    assert set(today) == {PLAN, CHART, MSA}
    # The control plan's report as it was frozen then: the machine conclusion, no outcomes.
    then = deepcopy(round_file_audits(round, set(NAMES), for_report=True)[PLAN])
    then.update(conclusion="UNKNOWN", confirmed_conclusion=None)
    for check in then["checks"]:
        del check["outcome"]
    reports = {PLAN: file_summary({"audit": then}), MSA: today[MSA]}
    assert reports[PLAN] == {"conclusion": "待审核", "rating": "待审核", "ng": 0, "pending": 1}
    round["fact_results"] = dict([fact(MSA, "MSA:1", "PASS", "人工确认原件：分析完整")])
    report = package(round, reports=reports)
    files = report["files"]
    assert [(entry["name"], entry["report"]["filename"], entry["conclusion"], entry["rating"], entry["pending"], entry["facts"], entry["differs"]) for entry in files] == [
        ("控制计划.xlsx", "控制计划.xlsx-审核报告.pdf", "PASS", "通过", 1, False, True),
        ("过程流程图.pdf", None, "PASS", "通过", 1, False, False),
        ("测量系统分析.xlsx", "测量系统分析.xlsx-审核报告.pdf", "PASS", "通过", 0, True, False),
    ]
    # Never a report the round did not make: the file is listed with why it has none.
    assert report["missing"]["no_result"] == [{"name": "过程流程图.pdf", "reason": "这一轮结束时没有为它生成单份报告。"}]
    assert file_cells(files[1])[-1] == "无正式报告：这一轮结束时没有为它生成单份报告。"
    note = files_note(report)
    assert note.startswith("没有标注的文件，结论、总评和各项计数与该文件单份报告的第一章一致；标「已按确认的原件事实计数」的，")
    assert "标「与单份报告的数字不同」的，本表按本轮的结果计数，单份报告是本轮结束时按当时的口径生成的；" in note
    # A round that ends today made a report for each of them, counted as the package counts it: nothing is marked.
    del round["fact_results"]
    fresh = package(round)
    assert [(entry["report"]["filename"] is not None, entry["facts"], entry["differs"]) for entry in fresh["files"]] == [(True, False, False)] * 3
    assert fresh["missing"]["no_result"] == [] and files_note(fresh).startswith("结论、总评和各项计数与该文件单份报告的第一章一致；「不符合」")


def test_a_backfilled_report_never_claims_its_rows_read_as_the_file_reports_written_before_it():
    # r4content-1: a round that ended under earlier rules wrote its file reports' conclusions and ratings its own way,
    # which recounting the frozen content cannot see; made at completion, the two are written by the same code.
    round = frozen([target(PLAN, [("CP:1", "签字")]), target(CHART, [("PFD:1", "工序号")])], [result(PLAN, "CP:1", "NG", severity="C"), result(CHART, "PFD:1", "PASS")])
    backfilled = package(round, backfilled=True)
    assert backfilled["backfilled"] is True and not any(entry["differs"] or entry["facts"] for entry in backfilled["files"])
    note = files_note(backfilled)
    assert note.startswith("本报告在这一轮结束后补生成，各文件按本轮的结果计数；单份报告是本轮结束时按当时的口径写的，结论和总评的写法可能与本表不同；「不符合」")
    assert "一致" not in note.split("；「不符合」")[0]
    assert files_note(package(round)).startswith("结论、总评和各项计数与该文件单份报告的第一章一致；")


def test_a_file_whose_audit_failed_in_a_finished_round_has_no_figures_unless_it_has_an_ng():
    # #385 content3-2: a file the Worker could not run reads as a round that did not run to its end, never as 待审核
    # with nothing 待审核; one with an NG keeps its NG.
    round = frozen(
        [target(PLAN, [("CP:1", "件号"), ("CP:2", "签字")]), target(CHART, [("PFD:1", "工序号")]), target(MSA, [("MSA:1", "分析"), ("MSA:2", "签字")])],
        [result(PLAN, "CP:1", "PASS"), result(PLAN, "CP:2", "UNABLE"), result(MSA, "MSA:1", "NG", suggestions="分析缺失", severity="B"), result(MSA, "MSA:2", "ERR")],
    )
    round["findings"].append({"item_key": f"{CHART}:execution", "item": "", "status": "ERR", "suggestions": "", "review": None, "locator": {"file_version_id": CHART}})
    report = package(round)
    assert report["execution"] == "completed" and report["conclusion"] == "INCOMPLETE"
    assert [file_cells(entry)[2:6] for entry in report["files"]] == [
        ("PASS", "通过", "0", "1"),
        ("未取得完整结果", "未取得完整结果", "—", "—"),
        ("NG", "不通过", "1", "0"),
    ]
    assert report["missing"]["pending"] == 1
    assert [row["name"] for row in report["missing"]["no_result"]] == ["过程流程图.pdf", "测量系统分析.xlsx"]
    items = {number for finding in report["findings"] for number in finding["fixes"]}
    assert items and all(cells[4] == "—" or set(cells[4].split("、")) <= items for cells in problem_cells(report))


def test_schema_v2_problem_table_summarizes_multi_item_clauses_by_typed_proof_kinds_and_preserves_read_scope():
    b1 = {**cell(PLAN, "B1", ""), "kind": "structure"}
    b2 = {**cell(PLAN, "B2", "1.10"), "kind": "structure"}
    b3 = {**cell(PLAN, "B3", "1.20"), "kind": "structure"}
    c1 = {**cell(PLAN, "C1", "模糊"), "kind": "structure"}
    c2 = {**cell(PLAN, "C2", "相近"), "kind": "structure"}
    points_cp1 = [
        {
            "kind": "target_defect",
            "point_id": "p1",
            "merge_scope": "clause",
            "field": "Cpk",
            "source": b2,
            "actual": "1.10",
            "expect": {"kind": "in_bounds", "value": "1.10", "lower": "1.33", "lower_inclusive": True, "unit": "无量纲"},
            "rule_quote": "Cpk",
            "unit_sources": [],
        },
        {
            "kind": "target_defect",
            "point_id": "p2",
            "merge_scope": "clause",
            "field": "Ppk",
            "source": b3,
            "actual": "1.20",
            "expect": {"kind": "in_bounds", "value": "1.20", "lower": "1.67", "lower_inclusive": True, "unit": "无量纲"},
            "rule_quote": "Ppk",
            "unit_sources": [],
        },
        {"kind": "target_defect", "point_id": "p3", "merge_scope": "clause", "field": "件号", "source": b1, "actual": "", "expect": {"kind": "non_empty"}, "rule_quote": "件号", "unit_sources": []},
    ]
    points_cp2 = [
        {"kind": "unread_gap", "point_id": "u1", "merge_scope": "clause", "scope_label": "签署栏", "reason": "扫描模糊", "sources": [c1]},
        {"kind": "rule_gap", "point_id": "r1", "merge_scope": "clause", "mode": "clarify", "rule_quote": "相近", "question": "按哪级公差判断？", "sources": [c2]},
    ]
    round = frozen(
        [target(PLAN, [("CP:1", "能力指数与签署")])],
        [
            result(PLAN, "CP:1", "NG", points=[*points_cp1, *points_cp2], sources=[b1, b2, b3, c1, c2], severity="A"),
        ],
    )
    for finding in round["findings"]:
        semantic = finding["locator"]["semantic"]
        semantic["diagnostic_schema_version"] = "2"
        semantic["proof_points"] = semantic.pop("diagnostic_points")
        semantic["scope"] = {"total": 1, "checked": 1, "unknown": 2}
    audits = round_file_audits(round, {PLAN}, for_report=True)
    assert audits[PLAN]["checks"][0]["scope"] == {"total": 1, "checked": 1, "unknown": 2}
    report = package(round)
    by_clause = {row["clause"]: row for row in report["findings"]}
    assert by_clause["CP:1"]["problem"] == "数值超出范围 2 处、必填项未填 1 处"
    assert len(by_clause["CP:1"]["fixes"]) == 3 and len(by_clause["CP:1"]["checks"]) == 2

    # Confirmed-fact proof_points on an originally UNABLE v2 clause preserve their typed expect.kind in summaries.
    d1 = {**cell(PLAN, "D1", ""), "kind": "structure"}
    d2 = {**cell(PLAN, "D2", ""), "kind": "structure"}
    confirmed_points = [
        {"kind": "target_defect", "point_id": "f1", "merge_scope": "clause", "field": "签字", "source": d1, "actual": "", "expect": {"kind": "non_empty"}, "rule_quote": "签字", "unit_sources": []},
        {"kind": "target_defect", "point_id": "f2", "merge_scope": "clause", "field": "日期", "source": d2, "actual": "", "expect": {"kind": "non_empty"}, "rule_quote": "日期", "unit_sources": []},
    ]
    fact_round = frozen([target(PLAN, [("CP:2", "签署")])], [result(PLAN, "CP:2", "UNABLE", points=[], sources=[d1, d2])])
    fact_round["findings"][0]["locator"]["semantic"]["diagnostic_schema_version"] = "2"
    fact_round["findings"][0]["locator"]["semantic"]["proof_points"] = []
    key, confirmed = fact(PLAN, "CP:2", "NG", "人工确认未签字未填日期")
    confirmed["proof_points"] = confirmed_points
    fact_round["fact_results"] = {key: confirmed}
    fact_report = package(fact_round)
    assert fact_report["findings"][0]["problem"] == "必填项未填 2 处"


def test_dimension_comparison_only_shows_the_cited_row_with_its_original_verdict(monkeypatch):
    monkeypatch.setitem(CODES, PLAN, "E01")
    monkeypatch.setitem(TYPES, PLAN, "初始样品检验报告")
    cited = cell(PLAN, "D3", "11")
    selected = [cell(PLAN, "B3", "10±0.2 mm"), cell(PLAN, "C3", "9.9"), cited, cell(PLAN, "E3", "10.1")]
    other = [cell(PLAN, "F4", "下一行"), cell(DRAWING, "F3", "其他文件")]
    round = frozen(
        [target(PLAN, [("IR:1", "实测值"), ("IR:2", "判定")])],
        [
            result(PLAN, "IR:1", "NG", sources=[*selected, *other], points=[unread("签字", cited)]),
            result(PLAN, "IR:2", "PASS", sources=[*selected, cell(PLAN, "F3", "OK")]),
        ],
    )
    before = deepcopy(round)
    report = package(round)
    assert round == before
    [table] = report["comparisons"]
    [(_, place, excerpt)] = table["rows"]
    assert "CP" in place and "第 3 行" in place
    assert all(value in excerpt for value in ("B3", "10±0.2 mm", "C3", "9.9", "D3", "11", "E3", "10.1", "F3", "OK"))
    assert excerpt.count("D3") == 1
    assert "0.8" not in excerpt and "下一行" not in excerpt and "其他文件" not in excerpt
    assert "超差量" in table["note"]
    assert report["counts"]["findings"] == 1


@pytest.mark.parametrize(("fifth", "status"), [(None, "NG"), (10, "PASS"), ("待读", "UNABLE")])
def test_comparison_report_keeps_measurement_differences_separate_from_fixes(tmp_path, monkeypatch, fifth, status):
    from audit.checker_lib.uaes.measurement_comparison import comparison_tables
    from audit.checkers.uaes.U02.checker import clause_1
    from audit.kernel.measurement_comparison import prove_comparison
    from documents.original import Original
    from openpyxl import Workbook
    from product.feishu_writeback import report_blocks

    monkeypatch.setitem(CODES, PLAN, "E02")
    monkeypatch.setitem(TYPES, PLAN, "测量比较报告")
    monkeypatch.setitem(NAMES, PLAN, "对标.xlsx")
    book = Workbook()
    sheet = book.active
    sheet.title = "双方读数"
    sheet.append(["序号", "公差带", *(["UAES"] * 5), *(["供应商"] * 5), "双方测量差异 最大20%"])
    sheet.append([None, None, *range(1, 6), *range(1, 6)])
    for serial in range(1, 26):
        sheet.append([serial, 0.14, 10.028 if serial <= 5 else 10, 10, 10, 10, fifth, 10, 10, 10, 10, 10, "0%"])
    sheet["E6"], sheet["K6"], sheet["I7"] = 10.03, 9.97, 10.03
    path = tmp_path / NAMES[PLAN]
    book.save(path)
    book.close()
    proof = prove_comparison(comparison_tables(Original(PLAN, path)), clause_1.obligations.criterion)
    assert proof.status == status
    sources = [dict(s.model_dump(mode="json"), role="target", filename=NAMES[PLAN]) for s in proof.cited_sources()]
    saved = frozen([target(PLAN, [("MCMP:1", "测量对标")])], [result(PLAN, "MCMP:1", status, sources=sources)])
    semantic = saved["findings"][0]["locator"]["semantic"]
    saved["inputs"][0]["rule_version_id"] = semantic["rule_version_id"]
    semantic.update(
        verification_scope="checker_execution",
        diagnostic_schema_version="2",
        clause_proof=proof.model_dump(mode="json"),
        proof_points=[p.model_dump(mode="json") for p in proof.proof_points()],
    )
    report = package(saved)
    assert report["counts"]["findings"] == int(status == "NG")
    assert report["counts"]["fixes"] == (1 if status == "NG" else 0)
    if status == "NG":
        assert "共 25 处" in report["findings"][0]["problem"] and "G3:G27" in report["details"][0]["clauses"][0]["rows"][0]["location"]
    [table] = report["comparisons"]
    body = " ".join(" ".join(row) for row in table["rows"])
    assert body.count("超限") == body.count("共同查因") == body.count("21.43%") == 3
    assert body.count("偏差率 20%") == 5
    if status == "PASS":
        # A value at the same address in another file cannot authorize the missing side.
        original = next(s for s in sources if s["locator"].get("cell") == "E6")
        original["file_version_id"] = DRAWING
        filtered = json.dumps(package(saved)["comparisons"], ensure_ascii=False)
        assert "E6=10.03" not in filtered and "I7=10.03" in filtered
    elif status == "NG":
        with pymupdf.open(stream=render_package_report_pdf({**report, "generated_at": "2026-12-15T10:00:00+08:00"}), filetype="pdf") as pdf:
            pages = "".join(page.get_text() for page in pdf).replace("\u200b", "")
        document = report_blocks(saved, customer="UAES", package=report)
        blocks = "".join(part["text_run"]["content"] for block in document for value in block.values() if isinstance(value, dict) for part in value["elements"])
        for text in (pages, blocks):
            output = "".join(text.split())
            assert output.count("21.43%") == 3
            assert all(t in output for t in ("100对", "25对缺测", "E6=10.03", "J6=10", "第3件", "绝对差0.03", "共同查因"))

        key, answer = fact(PLAN, "MCMP:1", "NG", "已核实签章")
        saved["fact_results"] = {key: {**answer, "clause_proof": semantic.pop("clause_proof")}}
        assert package(saved)["comparisons"] == [table]
        public = round_file_audits(saved, {PLAN})[PLAN]["checks"][0]
        assert "clause_proof" not in public["confirmation"]


def test_capability_comparison_includes_both_the_failing_directory_and_the_passing_study(monkeypatch):
    monkeypatch.setitem(CODES, PLAN, "T08")
    monkeypatch.setitem(TYPES, PLAN, "过程能力研究")
    directory = [cell(PLAN, "A4", "外径"), cell(PLAN, "B4", "0.4"), cell(PLAN, "C4", "0"), cell(PLAN, "D4")]
    study = [cell(PLAN, "B5", "125"), cell(PLAN, "B6", "1.7"), cell(PLAN, "B7", "1.83")]
    for source in study:
        source["locator"]["sheet"] = "外径研究"
    round = frozen(
        [target(PLAN, [("PCE:1", "样本量"), ("PCE:2", "能力"), ("PCE:3", "措施")])],
        [
            result(PLAN, "PCE:1", "PASS", sources=study[:2]),
            result(PLAN, "PCE:2", "PASS", sources=study[-1:]),
            result(PLAN, "PCE:3", "NG", sources=directory, points=[blank(PLAN, "反应计划", directory[-1])]),
        ],
    )
    for finding, label, site in zip(round["findings"], ("Cpk", "Ppk"), study[1:]):
        finding["locator"]["semantic"]["clause_proof"] = {"target_checks": [{**site, "field": label}]}
    [table] = package(round)["comparisons"]
    directory, *studies = table["rows"]
    assert "NG" in directory[0] and "第 4 行" in directory[1] and "0.4" in directory[2] and "反应计划" in directory[2]
    assert all("PASS" in row[0] and "外径研究" in row[1] for row in studies)
    assert all(any(value in row[2] for row in studies) for value in ("125", "Cpk", "1.7", "Ppk", "1.83"))
    assert all(gap in table["note"] for gap in ("分组", "读数范围", "公差", "复算"))


def test_gauge_comparison_keeps_distinct_features_and_does_not_promote_pending_to_a_finding():
    requirement = [cell(PLAN, "A3", "外径"), cell(PLAN, "B3", "千分尺"), cell(PLAN, "A4", "壁厚"), cell(PLAN, "B4", "千分尺")]
    study = [cell(MSA, "B4", "卡尺"), cell(MSA, "B6", "41"), cell(MSA, "B7", "7")]
    round = frozen(
        [target(MSA, [("MSA:6", "覆盖"), ("MSA:2", "量具")]), reference(PLAN)],
        [
            result(MSA, "MSA:6", "UNABLE", sources=requirement, points=[unread("壁厚", requirement[2])]),
            result(MSA, "MSA:2", "NG", sources=study),
        ],
    )
    report = package(round)
    [table] = report["comparisons"]
    first, second, *studies = table["rows"]
    assert "外径" in first[2] and "壁厚" not in first[2] and "壁厚" in second[2] and "外径" not in second[2]
    assert all("待审核" in row[0] and NAMES[PLAN] in row[1] and "千分尺" in row[2] for row in (first, second))
    assert all("NG" in row[0] and "%GRR" not in row[2] for row in studies)
    assert all(any(value in row[2] for row in studies) for value in ("卡尺", "41", "7"))
    assert report["counts"]["findings"] == 1 and report["missing"]["pending"] == 1
    assert "统计依据" in table["note"]


def test_comparison_does_not_invent_locations_in_old_rounds_or_change_a_passing_report():
    inputs = [target(MSA, [("MSA:6", "测量覆盖")])]
    [table] = package(frozen(inputs, [result(MSA, "MSA:6", "NG")]))["comparisons"]
    assert table["rows"] == [] and "没有可展示的定位摘录" in table["note"]
    assert not package(frozen(inputs, [result(MSA, "MSA:6", "PASS")]))["comparisons"]


def test_legacy_measurement_text_is_not_reinterpreted_as_verified_pairs(monkeypatch):
    monkeypatch.setitem(CODES, PLAN, "E02")
    saved = frozen([target(PLAN, [("MCMP:1", "测量对标")])], [result(PLAN, "MCMP:1", "NG", suggestions="偏差率 21.43%，超限，请双方共同查因")])
    assert not package(saved)["comparisons"]


def test_dimension_comparison_only_cites_exact_pdf_cells_on_the_affected_row(monkeypatch):
    monkeypatch.setitem(CODES, PLAN, "E01")
    monkeypatch.setitem(TYPES, PLAN, "初始样品检验报告")
    monkeypatch.setitem(NAMES, PLAN, "尺寸.pdf")

    def reading(row, column, value, *, page=2, fid=PLAN, kind="structure"):
        return {"file_version_id": fid, "kind": kind, "locator": {"kind": "pdf_cell", "page": page, "row": row, "column": column}, "excerpt": value}

    cited = reading(3, 2, "11.7")
    irrelevant = [
        reading(3, 2, "其他页", page=3),
        reading(4, 2, "其他行"),
        reading(3, 2, "其他原件", fid=DRAWING),
        reading(3, 4, "模型转写", kind="visual"),
        {**cited, "locator": {"kind": "pdf_page", "page": 2}, "excerpt": "整页说明"},
        {**cited, "locator": {"kind": "pdf_page", "page": 9}, "excerpt": "无关页"},
    ]
    report = package(
        frozen(
            [target(PLAN, [("IR:1", "实测值"), ("IR:2", "判定")]), reference(DRAWING)],
            [
                result(PLAN, "IR:1", "NG", sources=[reading(3, 1, "10±0.2"), cited], points=[unread("签字", cited)]),
                result(PLAN, "IR:2", "PASS", sources=[*irrelevant, reading(3, 3, "OK")]),
            ],
        )
    )
    [table] = report["comparisons"]
    [(_, place, excerpt)] = table["rows"]
    assert "第 2 页" in place and "第 3 行" in place
    assert all(value in excerpt for value in ("第 1 列", "10±0.2", "第 2 列", "11.7", "第 3 列", "OK"))
    assert not any(item["excerpt"] in str(table) for item in irrelevant)


def test_gauge_comparison_keeps_plan_rows_separate_on_the_same_original():
    first = [cell(MSA, "A3", "外径"), cell(MSA, "B3", "量具甲")]
    second = [cell(MSA, "A4", "壁厚"), cell(MSA, "B4", "量具乙")]
    inputs = [target(MSA, [("MSA:6", "覆盖")])]
    [table] = package(frozen(inputs, [result(MSA, "MSA:6", "UNABLE", sources=[*first, *second])]))["comparisons"]
    [(_, outer, a), (_, wall, b)] = table["rows"]
    assert "第 3 行" in outer and "外径" in a and "量具甲" in a and "量具乙" not in a
    assert "第 4 行" in wall and "壁厚" in b and "量具乙" in b and "量具甲" not in b


def test_long_comparison_text_does_not_hide_later_readings_or_cut_a_number():
    values = [cell(MSA, "A3", "9" * 480), cell(MSA, "B3", "41"), cell(MSA, "C3", "7")]
    pending = {"kind": "unread_gap", "point_id": "unread", "scope_label": "复算", "reason": "读数缺失" * 160, "sources": []}
    inputs = [target(MSA, [("MSA:2", "量具")])]
    data = frozen(inputs, [result(MSA, "MSA:2", "UNABLE", sources=values, points=[])])
    data["findings"][0]["locator"]["semantic"].update(diagnostic_schema_version="2", proof_points=[pending])
    report = package(data)
    [table] = report["comparisons"]
    assert all(len(row[2]) <= 500 for row in table["rows"])
    assert "B3" in table["rows"][0][2] and "41" in table["rows"][0][2] and "7" in table["rows"][0][2]
    assert "999" not in str(table) and "部分摘录" in table["note"]
    assert "读数缺失" * 160 in str(report["checks"])


def _gauge_round(tmp_path, sheets):
    from audit.checkers.uaes.U05.checker import clause_5
    from audit.customer_leaves import leaf_rules
    from documents.original import Original
    from openpyxl import Workbook

    book = Workbook()
    book.remove(book.active)
    for title, grid in sheets.items():
        sheet = book.create_sheet(title)
        for row in grid:
            sheet.append(row)
    path = tmp_path / NAMES[MSA]
    book.save(path)
    book.close()
    checked = clause_5(Original(MSA, path))
    proof = checked.proof
    rule = next(rule for rule in leaf_rules("UAES", "U05")["rules"] if rule["id"] == "MSA:5")
    item = target(MSA, [])
    item["rule"]["body"]["rules"] = [rule]
    sources = [dict(s.model_dump(mode="json"), role="target", filename=NAMES[MSA]) for s in proof.cited_sources()]
    saved = frozen([item], [result(MSA, "MSA:5", proof.status, sources=sources)])
    semantic = saved["findings"][0]["locator"]["semantic"]
    item["rule_version_id"] = semantic["rule_version_id"]
    semantic.update(
        checks_performed=checked.checks_performed,
        verification_scope="checker_execution",
        diagnostic_schema_version="2",
        clause_proof=proof.model_dump(mode="json"),
        proof_points=[p.model_dump(mode="json") for p in proof.proof_points()],
    )
    return saved


def test_passing_gauge_readings_share_the_frozen_limit_and_original_rating_in_both_pdfs_and_feishu(tmp_path):
    from product.feishu_writeback import report_blocks

    saved = _gauge_round(tmp_path, {"能力": [["组别", "Cgk", "Cg", "判定"], ["直径", 1.51, 1.33, "OK"]]})
    report = package(saved)
    audit = round_file_audits(saved, {MSA}, for_report=True)[MSA]
    web = round_file_audits(saved, {MSA})[MSA]
    assert web["checks"][0]["outcome"] == audit["checks"][0]["outcome"] == "PASS"
    assert web["checks"][0]["evidence"] == audit["checks"][0]["evidence"]
    stamp = "2026-12-18T10:00:00+08:00"
    single = render_audit_pdf({"audit": audit, "generated_at": stamp, "filename": NAMES[MSA], "originals": {MSA: NAMES[MSA]}})
    bundle = render_package_report_pdf({**report, "generated_at": stamp})
    blocks = report_blocks(saved, customer="UAES", package=report)
    documents = [["".join(el["text_run"]["content"] for value in block.values() if isinstance(value, dict) for el in value["elements"]) for block in blocks]]
    for pdf in single, bundle:
        with pymupdf.open(stream=pdf, filetype="pdf") as doc:
            documents.append([page.get_text() for page in doc])
    for pages in documents:
        assert any(all(term in "".join(page.split()) for term in ("MSA:5PASS", "Cg1.33", "Cgk1.51", "≥1.33", "原判OK", "B2", "C2", "D2")) for page in pages)


def test_gauge_assessments_keep_each_declared_rating_and_do_not_stop_at_preview_limit(tmp_path):
    rows = [["组别", "Cg", "Cgk", "判定"], *[[i, 1.75, 1.49, "OK"] for i in range(31)], ["末项", 1.32, 1.87, "OK"]]
    saved = _gauge_round(tmp_path, {"短轴": rows, "长轴": [["Cg", 1.61], ["Cgk", 1.83]]})
    [table] = package(saved)["comparisons"]
    entries = table["rows"]
    assert len(entries) == 33 and all("MSA:5 NG" in entry[0] for entry in entries)
    [last] = [entry for entry in entries if "B33" in entry[2]]
    assert "短轴" in last[1] and all(word in last[2] for word in ("Cg 1.32", "Cgk 1.87", "原判 OK", "冲突"))
    [vertical] = [entry for entry in entries if "长轴" in entry[1]]
    assert all(word in vertical[2] for word in ("Cg 1.61", "Cgk 1.83", "B1", "B2", "未取得同组原判"))
    assert not any("冲突" in entry[2] for entry in entries if entry != last)


def test_conflicting_gauge_requirement_is_not_a_selected_threshold(tmp_path):
    saved = _gauge_round(tmp_path, {"量具": [["Cg", 1.6], ["Cgk", 1.7], ["要求：Cg 和 Cgk ≥ 2"]]})
    [table] = package(saved)["comparisons"]
    body = " ".join(" ".join(row) for row in table["rows"])
    assert all(word in body for word in ("待审核", "冲突", "客户裁决", "1.33", "2", "A3"))
    assert "适用门槛 · 两个指数均须" not in body and "PASS" not in body


def test_gauge_assessments_never_complete_a_pair_from_another_group_page_or_version(tmp_path):
    from documents.report_readings import gauge_rows

    saved = _gauge_round(tmp_path, {"能力": [["组别", "Cg", "Cgk", "判定"], ["直径", 1.64, 1.84, "OK"]]})
    check = round_file_audits(saved, {MSA}, for_report=True)[MSA]["checks"][0]
    original = check["finding"]["locator"]["semantic"]
    targets = original["clause_proof"]["target_checks"]
    cgk = next(item for item in targets if item["field"] == "Cgk")
    # Keep the original reading in the private proof, remove only the reader's access to it.
    visible = deepcopy(check)
    visible["evidence"] = [s for s in visible["evidence"] if s["excerpt"] != "1.84"]
    [row] = gauge_rows(visible, MSA)
    assert "Cg 1.64" in row[2] and "1.84" not in row[2] and "原判 OK" not in row[2]
    # Matching coordinates and a common header alone cannot bind different groups.
    point = cgk["point_id"]
    cgk["point_id"] = "另一组/Cgk"
    first, second = gauge_rows(check, MSA)
    assert all("未取得同组读数" in item[2] and "原判 OK" not in item[2] for item in (first, second))
    cgk["point_id"] = point
    for item in [*targets, *original["sources"], *check["evidence"]]:
        cell = item["locator"]["cell"]
        item["locator"] = {"kind": "pdf_cell", "page": 2 if cell == "C2" else 1, "row": int(cell[1]), "column": ord(cell[0]) - 64}
    first, second = gauge_rows(check, MSA)
    assert first[1] != second[1] and all("未取得同组读数" in item[2] for item in (first, second))
    cgk["file_version_id"] = CHART
    [row] = gauge_rows(check, MSA)
    assert "1.84" not in row[2] and "未取得同组读数" in row[2]


def test_confirmed_gauge_results_use_only_the_confirmed_readings_without_publishing_the_proof(tmp_path):
    saved = _gauge_round(tmp_path, {"能力": [["组别", "Cg", "Cgk", "判定"], ["直径", 1.26, 1.64, "NG"]]})
    after = _gauge_round(tmp_path, {"能力": [["组别", "Cg", "Cgk", "判定"], ["直径", 1.23, 1.61, "NG"]]})
    replacement = after["findings"][0]["locator"]["semantic"]
    key, answer = fact(MSA, "MSA:5", "NG", "已复核原件")
    saved["fact_results"] = {key: {**answer, "clause_proof": replacement["clause_proof"], "sources": replacement["sources"]}}
    [table] = package(saved)["comparisons"]
    [row] = table["rows"]
    assert "事实确认后" in row[0] and "Cg 1.23" in row[2] and "Cgk 1.61" in row[2] and "1.26" not in row[2]
    public = round_file_audits(saved, {MSA})[MSA]["checks"][0]
    assert "clause_proof" not in public["confirmation"] and public["outcome"] == "NG"


def test_vertical_gauge_ratings_follow_only_the_checks_own_visible_witnesses(tmp_path):
    from documents.report_readings import gauge_rows

    grid = [["C"], ["g =", 1.65], ["C"], ["gk =", 1.46, "合格"], ["C"], ["g =", 1.29], ["C"], ["gk =", 1.72, "不合格"]]
    saved = _gauge_round(tmp_path, {"能力": grid})
    [table] = package(saved)["comparisons"]
    first, second = table["rows"]
    assert all(value in first[2] for value in ("Cg 1.65（B2）", "Cgk 1.46（B4）", "原判 合格（C4）"))
    assert all(value in second[2] for value in ("Cg 1.29（B6）", "Cgk 1.72（B8）", "原判 不合格（C8）"))
    check = round_file_audits(saved, {MSA}, for_report=True)[MSA]["checks"][0]
    check["evidence"] = [s for s in check["evidence"] if s["locator"].get("cell") != "C4"]
    hidden, other = gauge_rows(check, MSA)
    assert "未取得同组原判" in hidden[2] and "合格" not in hidden[2] and other == second
