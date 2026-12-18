"""The opinion is a pure projection of a frozen round: who must act, where and on what basis."""

from copy import deepcopy

import pytest
from audit.proofs import ClauseProof, SupplyDefect, Violated
from product.opinion_sheet import (
    GENERIC_FIX,
    LEAD,
    Check,
    Group,
    Row,
    SeeAlso,
    Sheet,
    build_opinion,
    project_round,
    render,
    render_checks,
    sheet_from_json,
    sheet_json,
)
from product.store.task_view import round_file_audits

LONG = "控制计划须写明每道工序的检验频次，频次须与过程流程图一致，并按特殊特性符号标注客户指定的特殊特性，缺一不可。" * 2


def cell(fid, ref, excerpt="", sheet="CP"):
    return {"file_version_id": fid, "locator": {"kind": "xlsx_cell", "sheet": sheet, "cell": ref}, "excerpt": excerpt}


def block(fid, page, number=1, excerpt=""):
    return {"file_version_id": fid, "locator": {"kind": "pdf_block", "page": page, "block": number}, "excerpt": excerpt}


def target(fid, document_type, clauses):
    rules = [{"id": cid, "category": "类别", "rule_to_check": text} for cid, text in clauses]
    return {"role": "target", "file_version_id": fid, "rule": {"id": f"rule-{fid}", "title": f"{document_type}要求", "body": {"kind": "engine", "type": document_type, "rules": rules}}}


def result(fid, cid, status, *, suggestions="", sources=(), points=None, complete=True, severity=None, questions=None):
    return {"fid": fid, "cid": cid, "status": status, "suggestions": suggestions, "sources": list(sources), "points": points, "complete": complete, "severity": severity, "questions": questions}


def frozen(inputs, results, execution="completed"):
    """A frozen round the way the Worker records it: one coverage row and one finding per executed clause."""
    texts = {(item["file_version_id"], rule["id"]): rule["rule_to_check"] for item in inputs if item["role"] == "target" for rule in item["rule"]["body"]["rules"]}
    coverage, findings = [], []
    for row in results:
        fid, cid, status = row["fid"], row["cid"], row["status"]
        if status is None:
            coverage.append({"file_version_id": fid, "id": cid, "coverage": "unsupported", "reason": "未登记检查程序，暂未检查。"})
            continue
        key = f"{fid}:rule:{cid}"
        coverage.append({"file_version_id": fid, "id": cid, "coverage": "executed", "item_key": key})
        points = row["points"]
        if points is None and status in {"NG", "UNABLE", "ERR"}:
            points = [{"kind": "execution_failed" if status == "ERR" else "diagnostic_unavailable", "point_id": "execution", "sources": []}]
        semantic = {"rule_version_id": f"rule-{fid}", "clause_id": cid, "rule_text": texts[fid, cid], "sources": row["sources"], "diagnostic_schema_version": "1"}
        if points is not None:
            semantic.update(diagnostic_points=points, diagnostic_complete=row["complete"])
        if row["severity"]:
            semantic["severity"] = row["severity"]
        if row["questions"]:
            semantic["fact_questions"] = row["questions"]
        locator = {"file_version_id": fid, "rule_item_id": cid, "semantic": semantic}
        findings.append({"item_key": key, "item": texts[fid, cid], "status": status, "suggestions": row["suggestions"], "review": None, "locator": locator})
    return {"id": "round", "execution": execution, "result_attempt": 1, "failure": None, "coverage": {"rule_items": coverage}, "findings": findings, "inputs": inputs}


def file_row(fid, name, document_type, selection="selected", **extra):
    match = {"state": "matched", "document_type": document_type}
    return {"file": {"id": fid, "original_filename": name}, "selection": selection, "removal_reason": extra.pop("removal_reason", None), "match": match, **extra}


def bundle(round, files):
    audits = round_file_audits(round, {item["file_version_id"] for item in round["inputs"]}, for_report=True)
    return {"audits": audits, "files": files, "round_inputs": round["inputs"]}


def opinion(round, files, *, number=1, customer="UAES", **extra):
    return build_opinion(number=number, customer=customer, execution=round["execution"], **bundle(round, files), **extra)


def missing_field(fid, point_id, field, source):
    return {"point_id": point_id, "kind": "missing_required_field", "field": field, "sources": [source]}


def control_plan():
    a = "plan"
    return target(a, "控制计划", [("CP:1", "须写明件号"), ("CP:2", LONG), ("CP:3", "须有批准签字")])


def items(sheet):
    """Every numbered supplier item of an opinion, in the order the record lists them."""
    return [row for group in sheet.sheet.groups for row in group.rows if isinstance(row, Row)]


def located(fid, locator):
    return {"file_version_id": fid, "locator": locator, "excerpt": ""}


def test_ng_without_actions_keeps_the_checkers_words_and_ng_with_actions_uses_them():
    clause_cell, frequency = cell("plan", "C12"), cell("plan", "D5", "每天")
    round = frozen(
        [control_plan()],
        [
            result("plan", "CP:1", "NG", suggestions="件号栏为空", sources=[clause_cell], points=[missing_field("plan", "part", "件号", clause_cell)], severity="B"),
            result("plan", "CP:2", "NG", suggestions="检验频次写成每天，条款要求每班", sources=[frequency], severity="A"),
            result("plan", "CP:3", "PASS"),
        ],
    )
    sheet = opinion(round, [file_row("plan", "控制计划.xlsx", "控制计划")])

    assert sheet.conclusion == "NG"
    first, second = items(sheet)
    # D5 comes before C12 by its place in the sheet; without a verified action an item keeps the checker's words and
    # the static fix, never a sentence cut from the clause. No level is shown.
    need = GENERIC_FIX
    assert first == Row("1-1", "工作表「CP」D5", "检验频次写成每天，条款要求每班", need, "《控制计划》第 2 条")
    # A verified action: the problem from its operands, the fix in its own words, nothing read back from prose.
    assert second == Row("1-2", "工作表「CP」C12", "“件号”没有填写", "需要：“件号”填写实际内容。", "《控制计划》第 1 条")
    assert sheet.counts == {"supplier": 2, "customer": 0, "rule": 0, "technical": 0, "files": 1}
    # One paragraph per item under its file; the conclusion is the field's alone and is never repeated here.
    assert sheet.summary == "PPAP 第 1 轮意见 · 需修改 2 处"
    assert sheet.markdown == (
        "**PPAP 第 1 轮意见 · 需修改 2 处**\n\n" + LEAD + "\n\n**控制计划（控制计划.xlsx）· 2 处**\n\n"
        f"1-1）工作表「CP」D5：检验频次写成每天，条款要求每班 → {need}（《控制计划》第 2 条）\n\n"
        "1-2）工作表「CP」C12：“件号”没有填写 → 需要：“件号”填写实际内容。（《控制计划》第 1 条）\n"
    )
    assert sheet.checks_markdown == "**第 1 轮没有待核对项。**\n"


def test_one_missing_document_across_files_is_one_item_under_the_missing_documents_with_no_place_and_no_basis():
    plan_cell, chart_block = cell("plan", "B2", "件号："), block("chart", 2, 3, "件号：")
    document = {"point_id": "pfmea", "kind": "missing_document", "document": "潜在过程失效模式及后果分析", "part_number": "L120-01", "checked_versions": ["plan", "chart"], "sources": [plan_cell]}
    round = frozen(
        [target("plan", "控制计划", [("CP:1", "须与 PFMEA 一致")]), target("chart", "过程流程图", [("PFD:1", "须与 PFMEA 一致")])],
        [
            result("plan", "CP:1", "NG", sources=[plan_cell], points=[dict(document), missing_field("plan", "part", "件号", plan_cell)], severity="B"),
            result("chart", "PFD:1", "NG", sources=[chart_block, plan_cell], points=[dict(document), missing_field("chart", "part", "件号", chart_block)], severity="A"),
        ],
    )
    files = [file_row("plan", "控制计划.xlsx", "控制计划"), file_row("chart", "过程流程图.pdf", "过程流程图")]
    sheet = opinion(round, files)

    plan, chart, missing = sheet.sheet.groups
    # Groups follow the files' order; the same field in two files is two obligations (INV-05). A PDF is located to its
    # page.
    assert [(group.key, group.kind, group.document, group.file, group.count) for group in (plan, chart, missing)] == [
        ("g1", "file", "控制计划", "控制计划.xlsx", 1),
        ("g2", "file", "过程流程图", "过程流程图.pdf", 1),
        ("missing", "missing", "缺少的文件", None, 1),
    ]
    assert plan.rows == (Row("1-1", "工作表「CP」B2", "“件号”没有填写", "需要：“件号”填写实际内容。", "《控制计划》第 1 条"),)
    assert chart.rows == (Row("1-2", "第 2 页", "“件号”没有填写", "需要：“件号”填写实际内容。", "《过程流程图》第 1 条"),)
    # The same document for the same part is one obligation (INV-07), only under the missing documents: no place, no
    # basis and no 「另见」 in the files that reported it.
    # It says which documents need it, by type, no clause cited, and the file the part number was read from (the point's
    # source): both checks read it from the control plan, so the flow chart is not said to write it.
    assert missing.rows == (Row("1-3", "", "缺少零件号 L120-01 的《潜在过程失效模式及后果分析》（《控制计划》《过程流程图》要用到；控制计划.xlsx 写的零件号是 L120-01）", "补交。", ""),)
    # It fixes both clauses (INV-01): what the package report counts behind it, never shown in the records.
    assert project_round(number=1, customer="UAES", **bundle(round, files)).findings["1-3"] == (("plan", "CP:1"), ("chart", "PFD:1"))
    assert sheet.markdown.split(LEAD)[0] == "**PPAP 第 1 轮意见 · 需修改 3 处（改 2 处、补交 1 份文件）**\n\n控制计划 1 处 · 过程流程图 1 处 · 缺少的文件 1 份\n\n"
    assert "**缺少的文件 · 1 份**\n\n1-3）缺少零件号 L120-01 的《潜在过程失效模式及后果分析》（《控制计划》《过程流程图》要用到；控制计划.xlsx 写的零件号是 L120-01） → 补交。\n" in sheet.markdown
    assert sheet.counts["files"] == 2 and sheet.conclusion == "NG"


def test_a_document_type_nobody_handed_in_is_no_item_and_only_a_checker_says_a_document_is_missing():
    round = frozen([target("plan", "控制计划", [("CP:1", "须写明件号")])], [result("plan", "CP:1", "PASS")])
    files = [
        file_row("plan", "控制计划.xlsx", "控制计划"),
        file_row("old", "旧版控制计划.xlsx", "控制计划", selection="removed", removal_reason="已从飞书文件夹移除"),
        file_row("pgqp", "PGQP1.xlsx", "E12", match={"state": "reference", "document_type": "E12"}),
        file_row("ir", "全功能检验报告.pdf", "全功能检验报告", match={"state": "unmatched", "document_type": "全功能检验报告"}),
    ]
    sheet = opinion(round, files)

    # PPAP keeps no list of documents that must be handed in (ADR 0003): whatever the round holds, the types it does
    # not hold are no item, and neither is a file that was removed, only compared against, or matched no type.
    assert (sheet.conclusion, sheet.sheet.groups, sheet.sheet.checks) == ("PASS", (), ())
    assert sheet.markdown == "**PPAP 第 1 轮意见 · 无需修改**\n" and sheet.counts == {"supplier": 0, "customer": 0, "rule": 0, "technical": 0, "files": 0}

    # A checker whose clause needs another document says that one is missing: the one group without a file.
    needed = {"point_id": "pfmea", "kind": "missing_document", "document": "潜在过程失效模式及后果分析", "part_number": "", "checked_versions": ["plan"], "sources": []}
    asked = opinion(frozen([target("plan", "控制计划", [("CP:1", "须与 PFMEA 一致")])], [result("plan", "CP:1", "NG", points=[needed])]), files)
    (missing,) = asked.sheet.groups
    assert (asked.conclusion, missing.kind) == ("NG", "missing")
    assert missing.rows == (Row("1-1", "", "缺少《潜在过程失效模式及后果分析》（《控制计划》要用到）", "补交。", ""),)
    # One group: no tally line.
    assert asked.markdown == "**PPAP 第 1 轮意见 · 需修改 1 处（补交 1 份文件）**\n\n" + LEAD + "\n\n**缺少的文件 · 1 份**\n\n1-1）缺少《潜在过程失效模式及后果分析》（《控制计划》要用到） → 补交。\n"


def test_what_the_audit_cannot_decide_is_the_sqe_s_in_its_own_record_and_the_supplier_s_says_only_how_many():
    signature, drawing = block("psw", 1, 4, "签字："), block("psw", 3, 1, "")
    unread = {"point_id": "sign", "kind": "unread", "scope": "签字栏", "reason": "扫描页模糊。", "sources": [signature]}
    question = {"file_version_id": "psw", "field": "签字", "prompt": "第 1 页签字栏是否有供应商负责人签字？", "answer_type": "boolean", "locator": {"kind": "pdf_page", "page": 1}}
    unclear = {"point_id": "color", "kind": "rule_underspecified", "rule_quote": "颜色相近", "question": "按哪一级色差判断？", "sources": [drawing]}
    clauses = [("PSW:1", "须有供应商负责人签字"), ("PSW:2", "外观颜色须相近"), ("PSW:3", "须注明图纸版本"), ("PSW:4", "须写明重量")]
    round = frozen(
        [target("psw", "零件提交保证书", clauses)],
        [
            result("psw", "PSW:4", None),
            result("psw", "PSW:3", "UNABLE", suggestions="未能确认图纸版本是否为最新", sources=[drawing]),
            result("psw", "PSW:2", "UNABLE", sources=[drawing], points=[unclear]),
            result("psw", "PSW:1", "UNABLE", sources=[signature], points=[unread], questions=[question]),
        ],
    )
    sheet = opinion(round, [file_row("psw", "PSW.pdf", "零件提交保证书")])

    assert sheet.conclusion == "UNKNOWN" and items(sheet) == []
    assert "无需修改" in sheet.markdown and "另有 4 项待判断。" in sheet.markdown
    # In the SQE's words, by place in the file (the same place in frozen order); what has no place comes last.
    assert sheet.checks_markdown == (
        "**第 1 轮有 4 项待判断。**\n\n"
        "1-S1）零件提交保证书（PSW.pdf）第 1 页：第 1 页签字栏是否有供应商负责人签字？\n\n"
        "1-S2）零件提交保证书（PSW.pdf）第 3 页：请规则负责人澄清「颜色相近」：按哪一级色差判断？\n\n"
        "1-S3）零件提交保证书（PSW.pdf）第 3 页：核对《零件提交保证书》第 3 条\n\n"
        "1-S4）零件提交保证书（PSW.pdf）：核对《零件提交保证书》第 4 条\n"
    )
    assert sheet.counts == {"supplier": 0, "customer": 4, "rule": 0, "technical": 0, "files": 0}


def test_a_check_ppap_could_not_finish_is_for_the_sqe_and_a_round_that_did_not_run_to_its_end_is_incomplete():
    clauses = [("CP:1", "须写明件号"), ("CP:2", "须有批准签字")]
    partial = frozen([target("plan", "控制计划", clauses)], [result("plan", "CP:1", "PASS"), result("plan", "CP:2", "ERR")])
    sheet = opinion(partial, [file_row("plan", "控制计划.xlsx", "控制计划")])
    # One check that did not finish in a round that ran to its end: never a pass, never the supplier's.
    assert (sheet.conclusion, items(sheet)) == ("INCOMPLETE", [])
    assert [(check.number, check.document, check.file, check.location, check.check) for check in sheet.sheet.checks] == [("1-S1", "控制计划", "控制计划.xlsx", "", "核对《控制计划》第 2 条")]
    assert sheet.checks_markdown.endswith("\n\n1-S1）控制计划（控制计划.xlsx）：核对《控制计划》第 2 条\n")
    assert sheet.counts["technical"] == 1

    with_ng = frozen([target("plan", "控制计划", clauses)], [result("plan", "CP:1", "NG", suggestions="件号为空"), result("plan", "CP:2", "ERR")])
    interrupted = opinion(with_ng, [file_row("plan", "控制计划.xlsx", "控制计划")])
    assert interrupted.conclusion == "INCOMPLETE" and interrupted.counts["supplier"] == 1

    # A round that did not run to its end has no conclusion and no items, whatever it found: the supplier submits again.
    for findings in ([], [result("plan", "CP:1", "NG", suggestions="件号为空")]):
        whole = opinion(frozen([target("plan", "控制计划", clauses)], findings, execution="failed"), [file_row("plan", "控制计划.xlsx", "控制计划")])
        assert whole.conclusion == "INCOMPLETE" and whole.summary == "PPAP 第 1 轮没有审完，请重新提交" and whole.sheet is None
        assert whole.markdown == "**PPAP 第 1 轮没有审完，请重新提交**\n\n没有审完的文件：控制计划.xlsx。\n"
        assert whole.checks_markdown == "**PPAP 第 1 轮没有审完，请重新提交**\n"


def test_everything_settled_and_submitted_is_a_pass():
    round = frozen(
        [target("plan", "控制计划", [("CP:1", "须写明件号")]), target("chart", "过程流程图", [("PFD:1", "须有工序号"), ("PFD:2", "仅适用于外协")])],
        [result("plan", "CP:1", "PASS"), result("chart", "PFD:1", "PASS"), result("chart", "PFD:2", "NA")],
    )
    sheet = opinion(round, [file_row("plan", "控制计划.xlsx", "控制计划"), file_row("chart", "过程流程图.pdf", "过程流程图")])
    assert (sheet.conclusion, sheet.sheet.groups, sheet.sheet.checks) == ("PASS", (), ())
    assert sheet.markdown == "**PPAP 第 1 轮意见 · 无需修改**\n" and sheet.checks_markdown == "**第 1 轮没有待核对项。**\n"


def test_items_follow_their_place_in_the_original():
    plan = target("plan", "控制计划", [(f"CP:{index}", f"第 {index} 项") for index in range(1, 8)])
    chart = target("chart", "过程流程图", [(f"PFD:{index}", f"第 {index} 项") for index in range(1, 5)])
    word = target("word", "零件追溯说明", [("E10:1", "第 1 项"), ("E10:2", "第 2 项")])
    whole = located("plan", {"kind": "file_version"})
    findings = [
        # A workbook: its sheets in the order they first come up in frozen order, then row, then column as a number.
        result("plan", "CP:1", "NG", suggestions="一", sources=[cell("plan", "AA12", sheet="控制计划")]),
        result("plan", "CP:2", "NG", suggestions="二", sources=[cell("plan", "A1", sheet="封面")]),
        result("plan", "CP:3", "NG", suggestions="三", sources=[cell("plan", "B12", sheet="控制计划")]),
        result("plan", "CP:4", "NG", suggestions="四", sources=[cell("plan", "D5", sheet="控制计划")]),
        result("plan", "CP:5", "NG", suggestions="五"),
        result("plan", "CP:6", "NG", suggestions="六", sources=[cell("plan", "D5", sheet="控制计划")]),
        result("plan", "CP:7", "NG", suggestions="七", sources=[whole]),
        # A PDF: page by page, the page itself before a paragraph before a table cell.
        result("chart", "PFD:1", "NG", suggestions="一", sources=[block("chart", 2, 1)]),
        result("chart", "PFD:2", "NG", suggestions="二", sources=[located("chart", {"kind": "pdf_cell", "page": 1, "row": 3, "column": 2})]),
        result("chart", "PFD:3", "NG", suggestions="三", sources=[block("chart", 1, 9)]),
        result("chart", "PFD:4", "NG", suggestions="四", sources=[located("chart", {"kind": "pdf_page", "page": 1})]),
        # A Word file: paragraphs before tables, whatever their numbers.
        result("word", "E10:1", "NG", suggestions="一", sources=[located("word", {"kind": "docx_cell", "table": 1, "row": 1, "column": 1})]),
        result("word", "E10:2", "NG", suggestions="二", sources=[located("word", {"kind": "docx_paragraph", "paragraph": 30})]),
    ]
    files = [file_row("plan", "控制计划.xlsx", "控制计划"), file_row("chart", "过程流程图.pdf", "过程流程图"), file_row("word", "追溯.docx", "零件追溯说明")]
    sheet = opinion(frozen([plan, chart, word], findings), files)

    plan_group, chart_group, word_group = sheet.sheet.groups
    assert [row.problem for row in plan_group.rows] == ["七", "四", "六", "三", "一", "二", "五"]
    assert [row.location for row in plan_group.rows][:2] == ["整份文件", "工作表「控制计划」D5"]
    assert [row.problem for row in chart_group.rows] == ["四", "三", "二", "一"]
    assert [row.problem for row in word_group.rows] == ["二", "一"]
    # Numbered once across groups, in the order listed.
    assert [row.number for row in items(sheet)] == [f"1-{index}" for index in range(1, 14)]


def test_an_item_of_several_files_is_numbered_in_the_first_and_every_other_file_it_names_says_see_also():
    psw = located("psw", {"kind": "pdf_page", "page": 1})
    wrong = {
        "point_id": "wrong",
        "kind": "wrong_document",
        "document": "零件提交保证书",
        "part_number": "A100",
        "found_part_number": "B200",
        "checked_versions": ["plan", "fmea", "psw"],
        "sources": [psw],
    }
    round = frozen(
        [
            target("plan", "控制计划", [("CP:1", "零件号一致"), ("CP:2", "须写明件号")]),
            target("fmea", "潜在过程失效模式及后果分析", [("FM:1", "零件号一致")]),
            target("psw", "零件提交保证书", [("PSW:1", "须有签字")]),
        ],
        [
            result("plan", "CP:1", "NG", sources=[psw], points=[dict(wrong)]),
            result("plan", "CP:2", "NG", suggestions="件号为空", sources=[cell("plan", "C3")]),
            result("fmea", "FM:1", "NG", sources=[psw], points=[dict(wrong)]),
            result("psw", "PSW:1", "PASS"),
        ],
    )
    files = [file_row("plan", "CP-1.xlsx", "控制计划"), file_row("fmea", "PFMEA.xlsx", "潜在过程失效模式及后果分析"), file_row("psw", "PSW.pdf", "零件提交保证书")]
    sheet = opinion(round, files)

    plan, fmea, psw_group = sheet.sheet.groups
    # In the first file's group, after the items placed in that file (it has no place there).
    assert [(row.number, row.problem) for row in plan.rows] == [("1-1", "件号为空"), ("1-2", "提交的《零件提交保证书》零件号为 B200，不是 A100")]
    assert plan.rows[1].location == "PSW.pdf 第 1 页" and plan.rows[1].basis == "《控制计划》第 1 条；《潜在过程失效模式及后果分析》第 1 条"
    assert (fmea.count, fmea.rows) == (0, (SeeAlso("1-2", "g1", "控制计划"),))
    # The file it points to has nothing of its own wrong, yet whoever replaces it is pointed to the item.
    assert (psw_group.document, psw_group.count, psw_group.rows) == ("零件提交保证书", 0, (SeeAlso("1-2", "g1", "控制计划"),))
    # Only the numbered items count; a group of 「另见」 alone shows no count and is not tallied.
    assert sheet.summary == "PPAP 第 1 轮意见 · 需修改 2 处" and sheet.counts["supplier"] == 2
    assert "**潜在过程失效模式及后果分析（PFMEA.xlsx）**\n\n另见 1-2（控制计划）\n" in sheet.markdown
    assert sheet.markdown.endswith("**零件提交保证书（PSW.pdf）**\n\n另见 1-2（控制计划）\n")
    assert "\n\n控制计划 " not in sheet.markdown


def test_frozen_wrong_part_proofs_yield_one_replacement_and_keep_all_clause_findings():
    document = "过程特殊特性清单"
    sources = [dict(cell("scl", "A3", "P-999", sheet="特殊特性清单"), kind="structure")]
    found = [("plan", "N03:8"), ("plan", "N03:10"), ("flow", "N05:9")]
    round = frozen(
        [
            target("plan", "控制计划", [("N03:8", "覆盖清单特性"), ("N03:10", "清单控制措施一致")]),
            target("flow", "过程流程图", [("N05:9", "覆盖清单特性")]),
            target("scl", document, [("N04:1", "须写明零件号")]),
        ],
        [*(result(fid, cid, "NG", sources=sources) for fid, cid in found), result("scl", "N04:1", "PASS")],
    )
    for finding in round["findings"]:
        if finding["status"] != "NG":
            continue
        semantic = finding["locator"]["semantic"]
        defect = SupplyDefect.model_validate(
            {
                "point_id": f"{semantic['clause_id']}:wrong-scl",
                "merge_scope": "batch",
                "mode": "wrong_part",
                "document": document,
                "part_number": "P-100",
                "found_part_number": "P-999",
                "checked_versions": ["flow", "plan", "scl"],
                "sources": sources,
            }
        )
        proof = ClauseProof(outcomes=(Violated(defect=defect),))
        del semantic["diagnostic_points"], semantic["diagnostic_complete"]
        semantic.update(diagnostic_schema_version="2", clause_proof=proof.model_dump(mode="json"), proof_points=[defect.model_dump(mode="json")])

    files = [file_row("plan", "控制计划.xlsx", "控制计划"), file_row("flow", "过程流程图.xlsx", "过程流程图"), file_row("scl", "特殊特性清单.xlsx", document)]
    projection = project_round(number=1, customer="蔚来", **bundle(round, files))
    sheet = opinion(round, files, customer="蔚来")
    (replacement,) = items(sheet)
    plan, flow, scl = sheet.sheet.groups
    assert sheet.counts["supplier"] == 1
    assert "P-999" in replacement.problem and "换成零件号 P-100" in replacement.fix
    assert projection.findings == {replacement.number: tuple(found)}
    assert flow.rows == scl.rows == (SeeAlso(replacement.number, plan.key, plan.document),)
    assert f"另见 {replacement.number}（控制计划）" in sheet.markdown


def test_real_checker_wrong_part_proofs_merge_into_one_package_replacement(tmp_path):
    from pathlib import Path

    from audit.checkers.nio.N03 import checker as nio_plan
    from audit.checkers.nio.N05 import checker as nio_flow
    from audit.contracts import AuditInput, GroupContextInput
    from documents.diagnostic_actions import project_diagnostic_actions
    from documents.original import Original
    from openpyxl import Workbook

    def write_book(name, title, *rows):
        path = tmp_path / name
        wb = Workbook()
        ws = wb.active
        ws.title = title
        for row in rows:
            ws.append(row)
        wb.save(path)
        wb.close()
        return path

    plan_path = write_book(
        "plan.xlsx",
        "控制计划",
        ("零件号/最新更改水平", "P-100/A"),
        ("零件/工序号", "工序名称", "产品", "过程", "特殊特性分类", "控制方法", "频率", "数量"),
        (10, "注塑", "直径", None, "SC", "目视", "每班", 5),
    )
    flow_path = write_book(
        "flow.xlsx",
        "过程流程图",
        ("零件号", "P-100"),
        ("工序号", "工序名称", "操作描述", "产品特殊特性", "产品特性类别", "过程特殊特性", "过程特性类别"),
        (10, "注塑", "执行注塑", "直径：10 mm", "SC", None, None),
    )
    scl_path = write_book(
        "scl.xlsx",
        "特殊特性清单",
        ("零件编号", "零件名称", "特性分类", "特性描述", "特性值", "特性类别", "特殊特性种类", "控制方法", "频率", "样本数"),
        ("P-999", "支架", "产品", "直径", "10 mm", "尺寸", "SC", "目视", "每班", 5),
    )
    items_by_id = {
        "plan": AuditInput(audit_id="plan", file_url=str(plan_path)),
        "flow": AuditInput(audit_id="flow", file_url=str(flow_path)),
        "scl": AuditInput(audit_id="scl", file_url=str(scl_path)),
    }
    batch = GroupContextInput(
        by_audit_id=items_by_id,
        by_doc_type={"控制计划": [items_by_id["plan"]], "过程流程图": [items_by_id["flow"]], "过程特殊特性清单": [items_by_id["scl"]]},
    )
    audits: dict[str, dict] = {"plan": {"checks": []}, "flow": {"checks": []}}
    for fid, checker in (("plan", nio_plan.clause_8), ("plan", nio_plan.clause_10), ("flow", nio_flow.clause_9)):
        result_item = checker(Original(fid, Path(items_by_id[fid].file_url)), batch)
        assert result_item.proof is not None
        proof = result_item.proof
        check = {
            "rule_item": {"id": checker.identifier},
            "outcome": proof.status,
            "finding": {
                "status": proof.status,
                "locator": {"semantic": {"diagnostic_schema_version": "2", "proof_points": [p.model_dump(mode="json") for p in proof.proof_points()]}},
            },
            "evidence": [s.model_dump(mode="json") for s in proof.cited_sources()],
        }
        check["diagnostic_actions"] = project_diagnostic_actions(check, visible_file_ids=items_by_id, target_file_version_id=fid)
        audits[fid]["checks"].append(check)

    files = [
        file_row("plan", "plan.xlsx", "控制计划"),
        file_row("flow", "flow.xlsx", "过程流程图"),
        file_row("scl", "scl.xlsx", "过程特殊特性清单"),
    ]
    inputs = [{"file_version_id": fid, "role": "target" if fid in audits else "reference"} for fid in items_by_id]
    projection = project_round(number=1, customer="蔚来", audits=audits, files=files, round_inputs=inputs)
    assert projection.counts["supplier"] == 1
    assert projection.findings == {"1-1": (("plan", "N03:8"), ("plan", "N03:10"), ("flow", "N05:9"))}


def test_an_item_placed_in_another_file_too_names_every_file_its_own_first_and_is_pointed_to_from_there():
    round = frozen(
        [target("plan", "控制计划", [("CP:1", "特殊特性一致")]), target("chart", "过程流程图", [("PFD:1", "须有工序号")])],
        [
            result("plan", "CP:1", "NG", suggestions="特殊特性与流程图不一致", sources=[cell("chart", "I14", sheet="PFD"), cell("plan", "D12", sheet="CP"), cell("plan", "C3", sheet="CP")]),
            result("chart", "PFD:1", "NG", suggestions="缺工序号", sources=[cell("chart", "A2", sheet="PFD")]),
        ],
    )
    files = [file_row("chart", "PFD.xlsx", "过程流程图"), file_row("plan", "CP.xlsx", "控制计划")]
    sheet = opinion(round, files)

    chart, plan = sheet.sheet.groups
    # Numbered with the file whose check raised it, even though the other file comes first.
    assert [row.number for row in plan.rows if isinstance(row, Row)] == ["1-2"]
    # The group's own file comes first, without its name (the group names it); another file's places after its name.
    assert plan.rows[0].location == "工作表「CP」C3、D12；PFD.xlsx 工作表「PFD」I14"
    assert chart.rows == (chart.rows[0], SeeAlso("1-2", "g2", "控制计划"))
    assert chart.rows[0].location == "工作表「PFD」A2" and chart.count == 1
    assert "1-2）工作表「CP」C3、D12；PFD.xlsx 工作表「PFD」I14：特殊特性与流程图不一致" in sheet.markdown


def test_a_place_names_each_file_and_sheet_once_and_a_check_reads_its_places_the_same_way():
    many = [cell("plan", f"D{row}") for row in (22, 26, 78, 79, 80)] + [cell("plan", "B4"), cell("plan", "A1", sheet="封面"), cell("plan", "$D$26")]
    pages = [located("chart", {"kind": "pdf_page", "page": page}) for page in (5, 1, 2, 3)]
    question = {"file_version_id": "chart", "field": "签字", "prompt": "签字是否齐全？", "answer_type": "boolean", "locator": {"kind": "pdf_page", "page": 2}}
    round = frozen(
        [target("plan", "控制计划", [("CP:1", "频次一致")]), target("chart", "过程流程图", [("PFD:1", "须有签字。签字须清晰。")])],
        [
            result("plan", "CP:1", "NG", suggestions="频次不一致", sources=many),
            result("chart", "PFD:1", "UNABLE", sources=[cell("plan", "C9"), *pages]),
        ],
    )
    files = [file_row("plan", "CP.xlsx", "控制计划"), file_row("chart", "PFD.pdf", "过程流程图")]
    sheet = opinion(round, files)
    # Cells in reading order, three in a row down a column as a range, a cell written two ways once; sheets as they come.
    assert items(sheet)[0].location == "工作表「CP」B4、D22、D26、D78:D80、工作表「封面」A1"
    # A check reads its places as an item does: the file it is listed under first, pages as a span.
    (check,) = sheet.sheet.checks
    assert (check.file, check.location) == ("PFD.pdf", "第 1～3、5 页；CP.xlsx 工作表「CP」C9")
    assert check.check == "核对《过程流程图》第 1 条"
    # A check the checker asks as a question is where the question is, not every cell read on the way.
    round["findings"][1]["locator"]["semantic"]["fact_questions"] = [question]
    (asked,) = opinion(round, files).sheet.checks
    assert (asked.location, asked.check) == ("第 2 页", "签字是否齐全？")


def test_files_of_one_type_sit_together_in_the_order_the_types_first_come_up():
    inputs = [target("cp1", "控制计划", [("CP:1", "须写明件号")]), target("pfd", "过程流程图", [("PFD:1", "须有工序号")]), target("cp2", "控制计划", [("CP:1", "须写明件号")])]
    round = frozen(inputs, [result(fid, cid, "NG", suggestions="缺") for fid, cid in (("cp1", "CP:1"), ("pfd", "PFD:1"), ("cp2", "CP:1"))])
    files = [file_row("cp1", "CP-1.xlsx", "控制计划"), file_row("pfd", "PFD.xlsx", "过程流程图"), file_row("cp2", "CP-2.xlsx", "控制计划")]
    # Types as they first come up, a type's files together in upload order.
    assert [group.file for group in opinion(round, files).sheet.groups] == ["CP-1.xlsx", "CP-2.xlsx", "PFD.xlsx"]


def test_a_see_also_names_the_file_when_the_round_has_two_of_its_type():
    round = frozen(
        [target("one", "控制计划", [("CP:1", "特殊特性一致")]), target("two", "控制计划", [("CP:1", "须写明件号")])],
        [
            result("one", "CP:1", "NG", suggestions="特殊特性不一致", sources=[cell("one", "C3"), cell("two", "D4")]),
            result("two", "CP:1", "NG", suggestions="件号为空", sources=[cell("two", "A1")]),
        ],
    )
    sheet = opinion(round, [file_row("one", "CP-1.xlsx", "控制计划"), file_row("two", "CP-2.xlsx", "控制计划")])
    assert sheet.sheet.groups[1].rows[-1] == SeeAlso("1-1", "g1", "控制计划 · CP-1.xlsx")
    assert "另见 1-1（控制计划 · CP-1.xlsx）" in sheet.markdown


def test_the_tally_names_the_file_when_two_groups_share_a_type():
    round = frozen(
        [target("one", "控制计划", [("CP:1", "须写明件号")]), target("two", "控制计划", [("CP:1", "须写明件号")])],
        [result("one", "CP:1", "NG", suggestions="件号为空"), result("two", "CP:1", "NG", suggestions="件号为空")],
    )
    sheet = opinion(round, [file_row("one", "CP-1.xlsx", "控制计划"), file_row("two", "CP-2.xlsx", "控制计划")])
    assert "\n\n控制计划（CP-1.xlsx）1 处 · 控制计划（CP-2.xlsx）1 处\n\n" in sheet.markdown


def test_technical_values_are_copyable_even_next_to_markdown_links():
    values = "允许值 [G]、[Z]"
    message = f"{values} [说明](/doc) [编号]: /doc"
    row = Row("1-1", "C3", message, "改为 [Z]", "")
    check = Check("1-S1", "控制计划", "CP.xlsx", "C3", message, file_version_id="plan")
    sheet = Sheet((Group("g1", "file", "控制计划", "CP.xlsx", (row,), 1, file_version_id="plan"),), (check,))

    for text in (render(sheet, "审核意见"), render_checks(1, sheet)):
        assert values in text
        assert "](" not in text and "]:" not in text
        assert "说明" in text and "编号" in text


def test_text_from_originals_and_checkers_cannot_become_a_link_mention_html_or_another_line():
    hostile = "A|B `code` <img src=x onerror=alert(1)> @所有人 [点我](https://evil.example/x) www.evil.example\n1. 新行 <!-- mention:{} -->"
    name = "控制计划|v2 <b>@张三</b>.xlsx"
    round = frozen([target("plan", "控制计划", [("CP:1", "须写明件号 <u>[见附录]</u>")])], [result("plan", "CP:1", "NG", suggestions=hostile, sources=[cell("plan", "C3")])])
    sheet = opinion(round, [file_row("plan", name, "控制计划")])

    title, *body = sheet.markdown.splitlines()
    assert title == "**PPAP 第 1 轮意见 · 需修改 1 处**" and [line for line in body if line] == [
        LEAD,
        "**控制计划（控制计划｜v2 ＜b＞＠张三＜/b＞.xlsx）· 1 处**",
        "1-1）工作表「CP」C3：A｜B ｀code｀ ＜img src=x onerror=alert(1)＞ ＠所有人 ［点我］(https：//evil.example/x) www．evil.example 1. 新行 ＜!-- mention:{} --＞"
        " → 按依据条款修改后重新提交。（《控制计划》第 1 条）",
    ]
    # The sheet keeps the text as written, on one line: the control shows it as plain text.
    (group,) = sheet.sheet.groups
    assert group.rows[0].problem == hostile.replace("\n", " ") and group.file == name
    assert sheet_json(sheet.sheet)["groups"][0]["rows"][0]["problem"] == hostile.replace("\n", " ")


def test_the_sheet_kept_as_json_renders_the_same_records():
    psw = located("psw", {"kind": "pdf_page", "page": 1})
    wrong = {
        "point_id": "wrong",
        "kind": "wrong_document",
        "document": "零件提交保证书",
        "part_number": "A100",
        "found_part_number": "B200",
        "checked_versions": ["plan", "fmea", "psw"],
        "sources": [psw],
    }
    round = frozen(
        [target("plan", "控制计划", [("CP:1", "零件号一致")]), target("fmea", "潜在过程失效模式及后果分析", [("FM:1", "零件号一致")]), target("psw", "零件提交保证书", [("PSW:1", "须有签字")])],
        [result("plan", "CP:1", "NG", sources=[psw], points=[dict(wrong)]), result("fmea", "FM:1", "NG", sources=[psw], points=[dict(wrong)]), result("psw", "PSW:1", "UNABLE", sources=[psw])],
    )
    files = [file_row("plan", "CP-1.xlsx", "控制计划"), file_row("fmea", "PFMEA.xlsx", "潜在过程失效模式及后果分析"), file_row("psw", "PSW.pdf", "零件提交保证书")]
    sheet = opinion(round, files, number=3)
    kept = sheet_from_json(sheet_json(sheet.sheet))
    assert kept == sheet.sheet
    assert render(kept, sheet.summary) == sheet.markdown and render_checks(3, kept) == sheet.checks_markdown
    assert sheet_json(sheet.sheet) == {
        "groups": [
            {
                "key": "g1",
                "kind": "file",
                "document": "控制计划",
                "file": "CP-1.xlsx",
                "file_version_id": "plan",
                "count": 1,
                "rows": [
                    {
                        "kind": "item",
                        "number": "3-1",
                        "location": "PSW.pdf 第 1 页",
                        "problem": "提交的《零件提交保证书》零件号为 B200，不是 A100",
                        "fix": "换成零件号 A100 的《零件提交保证书》。",
                        "basis": "《控制计划》第 1 条；《潜在过程失效模式及后果分析》第 1 条",
                    }
                ],
            },
            {
                "key": "g2",
                "kind": "file",
                "document": "潜在过程失效模式及后果分析",
                "file": "PFMEA.xlsx",
                "file_version_id": "fmea",
                "count": 0,
                "rows": [{"kind": "see_also", "number": "3-1", "target": "g1", "target_document": "控制计划"}],
            },
            {
                "key": "g3",
                "kind": "file",
                "document": "零件提交保证书",
                "file": "PSW.pdf",
                "file_version_id": "psw",
                "count": 0,
                "rows": [{"kind": "see_also", "number": "3-1", "target": "g1", "target_document": "控制计划"}],
            },
        ],
        "checks": [
            {
                "number": "3-S1",
                "category": "customer",
                "document": "零件提交保证书",
                "file": "PSW.pdf",
                "file_version_id": "psw",
                "location": "第 1 页",
                "check": "核对《零件提交保证书》第 1 条",
            }
        ],
    }


def test_the_same_input_keeps_all_numbers_across_document_groups():
    plan = target("plan", "控制计划", [(f"CP:{index}", f"第 {index} 项要求") for index in range(1, 61)])
    psw = target("psw", "零件提交保证书", [("PSW:1", "须有签字"), ("PSW:2", "须写明重量")])
    findings = [result("plan", f"CP:{index}", "NG", suggestions="检验频次与流程图不一致。" * 6, sources=[cell("plan", f"C{index}")]) for index in range(1, 61)]
    findings += [result("psw", "PSW:1", "NG", suggestions="签字栏为空"), result("psw", "PSW:2", "UNABLE", suggestions="重量看不清")]
    round = frozen([plan, psw], findings)
    files = [file_row("plan", "控制计划.xlsx", "控制计划"), file_row("psw", "PSW.pdf", "零件提交保证书")]
    whole = opinion(round, files)
    assert opinion(deepcopy(round), deepcopy(files)) == whole

    listed = [line.split("）", 1)[0] for line in whole.markdown.splitlines() if line.startswith("1-")]
    assert listed == [f"1-{index}" for index in range(1, 62)]


def test_a_long_record_keeps_cross_references_and_their_target():
    psw = located("psw", {"kind": "pdf_page", "page": 1})
    wrong = {
        "point_id": "wrong",
        "kind": "wrong_document",
        "document": "零件提交保证书",
        "part_number": "A100",
        "found_part_number": "B200",
        "checked_versions": ["plan", "fmea", "psw"],
        "sources": [psw],
    }
    plan = target("plan", "控制计划", [("CP:0", "零件号一致"), *((f"CP:{index}", f"第 {index} 项") for index in range(1, 21))])
    round = frozen(
        [plan, target("fmea", "潜在过程失效模式及后果分析", [("FM:1", "零件号一致")]), target("psw", "零件提交保证书", [("PSW:1", "须有签字")])],
        [
            result("plan", "CP:0", "NG", sources=[psw], points=[dict(wrong)]),
            *(result("plan", f"CP:{index}", "NG", suggestions="检验频次与流程图不一致。" * 180, sources=[cell("plan", f"C{index}")]) for index in range(1, 21)),
            result("fmea", "FM:1", "NG", sources=[psw], points=[dict(wrong)]),
            result("psw", "PSW:1", "PASS"),
        ],
    )
    files = [file_row("plan", "CP-1.xlsx", "控制计划"), file_row("fmea", "PFMEA.xlsx", "潜在过程失效模式及后果分析"), file_row("psw", "PSW.pdf", "零件提交保证书")]
    whole = opinion(round, files)
    assert "另见 1-21（控制计划）" in whole.markdown
    assert "1-21）" in whole.markdown and "PFMEA.xlsx" in whole.markdown


def test_long_records_keep_every_instruction_and_only_show_checks_to_reviewers():
    rows = tuple(Row(f"3-{i}", f"C{i}", f"问题{i}：" + "原件" * 60, f"改法{i}。", f"依据{i}。") for i in range(1, 481))
    checks = tuple(Check(f"3-S{i}", "控制计划", "CP.xlsx", row.location, f"内部判断{i}：" + "核对" * 50, file_version_id="plan") for i, row in enumerate(rows, 1))
    sheet = Sheet((Group("g1", "file", "控制计划", "CP.xlsx", rows, len(rows), file_version_id="plan"),), checks)
    supplier, reviewer = render(sheet, "第 3 轮"), render_checks(3, sheet)
    for row, check in zip(rows, checks, strict=True):
        assert all(value in supplier for value in (row.number, row.location, row.problem, row.fix, row.basis))
        assert check.number in reviewer and check.check in reviewer and check.check not in supplier


def test_a_finding_that_only_waits_on_another_files_fix_is_named_on_that_item_not_listed_again():
    span = cell("plan", "A2", "件号：")
    owner = missing_field("plan", "part", "件号", span)
    waits = {"point_id": "pair", "kind": "blocked_by", "dependency_clause_id": "CP:1", "dependency_point_id": "part", "sources": [span]}
    round = frozen(
        [target("plan", "控制计划", [("CP:1", "须写明件号")]), target("msa", "测量系统分析评价", [("MSA:2", "按件号与控制计划比对")])],
        [result("plan", "CP:1", "NG", sources=[span], points=[owner], severity="B"), result("msa", "MSA:2", "UNABLE", sources=[span], points=[waits])],
    )
    sheet = opinion(round, [file_row("plan", "控制计划.xlsx", "控制计划"), file_row("msa", "MSA.xlsx", "测量系统分析评价")])

    (row,) = items(sheet)
    assert row.fix == "需要：“件号”填写实际内容。改好后将一并重新核对《测量系统分析评价》第 2 条。"
    assert sheet.sheet.checks == () and sheet.conclusion == "NG"


def test_a_clause_settled_by_a_confirmed_original_fact_reads_as_that_confirmation():
    round = frozen([target("psw", "零件提交保证书", [("PSW:1", "须有供应商负责人签字")])], [result("psw", "PSW:1", "UNABLE", suggestions="签字栏为扫描件，未能读出", sources=[block("psw", 1)])])
    confirmed = {"status": "NG", "suggestions": "人工确认原件存在不满足项：签字栏为空", "confirmed_by": "SQE", "confirmed_at": "2026-12-10T00:00:00Z", "sources": []}
    round["fact_results"] = {"psw:rule:PSW:1": confirmed}
    sheet = opinion(round, [file_row("psw", "PSW.pdf", "零件提交保证书")])
    assert sheet.conclusion == "NG" and sheet.sheet.checks == ()
    assert [(row.problem, row.location) for row in items(sheet)] == [("人工确认原件存在不满足项：签字栏为空", "第 1 页")]


def test_a_clause_settled_ng_by_answered_facts_does_not_ask_its_questions_again():
    ask = [{"file_version_id": "psw", "field": "signature", "prompt": "签字栏是否有手写签字？", "answer_type": "boolean"}]
    round = frozen([target("psw", "零件提交保证书", [("PSW:1", "须有供应商负责人签字")])], [result("psw", "PSW:1", "UNABLE", sources=[block("psw", 1)], questions=ask)])
    confirmed = {"status": "NG", "suggestions": "人工确认原件存在不满足项：签字栏为空", "confirmed_by": "SQE", "confirmed_at": "2026-12-10T00:00:00Z", "sources": []}
    round["fact_results"] = {"psw:rule:PSW:1": confirmed}
    sheet = opinion(round, [file_row("psw", "PSW.pdf", "零件提交保证书")])
    assert sheet.conclusion == "NG" and sheet.sheet.checks == ()


def test_sqe_checks_show_only_questions_still_needed_by_the_confirmed_proof():
    questions = [
        {**cell("psw", ref), "field": field, "prompt": prompt, "answer_type": "boolean"}
        for ref, field, prompt in [("A2", "signature", "负责人是否签字？"), ("B2", "stamp", "是否有盖章？"), ("C2", "date", "批准日期是否完整？")]
    ]
    round = frozen([target("psw", "零件提交保证书", [("PSW:1", "须签字或盖章，并填写批准日期")])], [result("psw", "PSW:1", "UNABLE", questions=questions)])
    report = bundle(round, [file_row("psw", "PSW.xlsx", "零件提交保证书")])
    check = report["audits"]["psw"]["checks"][0]
    semantic = check["finding"]["locator"]["semantic"]
    semantic.update(diagnostic_schema_version="2", clause_proof={"fact_questions": semantic.pop("fact_questions")})
    initial = build_opinion(number=1, customer="UAES", **report).checks_markdown
    assert all(question["prompt"].rstrip("？") in initial for question in questions)
    check["confirmation"] = {"status": "UNABLE", "sources": [{"file_version_id": "psw", "field": "signature"}], "fact_questions": [questions[2]]}
    text = build_opinion(number=1, customer="UAES", **report).checks_markdown
    assert "批准日期是否完整" in text and "C2" in text
    assert "负责人是否签字" not in text and "是否有盖章" not in text and "B2" not in text

    check["confirmation"]["fact_questions"] = []
    text = build_opinion(number=1, customer="UAES", **report).checks_markdown
    assert all(question["prompt"].rstrip("？") not in text for question in questions)

    del check["confirmation"]["fact_questions"]  # A historical receipt records only the answered field.
    text = build_opinion(number=1, customer="UAES", **report).checks_markdown
    assert "负责人是否签字" not in text and "是否有盖章" in text and "批准日期是否完整" in text


def test_a_pending_signature_is_one_sqe_decision_at_its_own_original_position():
    site = cell("trial", "A6")
    question = {**site, "field": "signature:质量", "prompt": "质量栏是否已签署？", "answer_type": "boolean"}
    rule = [("TA:1", "工艺、质量签署")]
    report = bundle(frozen([target("trial", "试装单", rule)], [result("trial", "TA:1", "UNABLE")]), [file_row("trial", "trial.xlsx", "试装单")])
    check = report["audits"]["trial"]["checks"][0]
    check["finding"]["locator"]["semantic"]["diagnostic_schema_version"] = "2"
    check["confirmation"] = {"status": "UNABLE", "fact_questions": [question]}
    gap = {"point_id": "signature:质量", "action_kind": "reread", "kind": "unread_gap", "instruction": "重读签署栏", "sources": [site]}
    check["diagnostic_actions"] = [gap]
    opinion = build_opinion(number=1, customer="UAES", **report)
    assert [(c.check, c.location) for c in opinion.sheet.checks] == [(question["prompt"], "工作表「CP」A6")]

    # Neither a different point at A6 nor an additional original location is answered by this question.
    for different in ({"point_id": "date"}, {"sources": [site, cell("trial", "A7")]}, {"sources": [cell("other", "A6")]}):
        check["diagnostic_actions"] = [{**gap, **different}]
        opinion = build_opinion(number=1, customer="UAES", **report)
        assert {c.check for c in opinion.sheet.checks} == {gap["instruction"], question["prompt"]}


def test_a_failed_condition_or_two_values_that_disagree_say_each_thing_once():
    stamp, left, right = block("flow", 1), cell("flow", "B2", "A01", sheet="封面"), cell("flow", "B9", "A02", sheet="封面")
    clauses = [("PFD:3", "原件上有可辨识的受控章"), ("PFD:5", "封面与页脚版本一致")]
    condition = {"point_id": "stamp", "kind": "condition_failed", "requirement": "原件上有可辨识的受控章。", "observation": "已逐页查看原件全部1页，未见受控章。", "sources": [stamp]}
    mismatch = {"point_id": "version", "kind": "mismatch", "field": "版本", "expected": "A01", "actual": "A02", "expected_role": "封面", "actual_role": "页脚", "sources": [left, right]}
    round = frozen(
        [target("flow", "过程流程图", clauses)],
        [result("flow", "PFD:3", "NG", sources=[stamp], points=[condition]), result("flow", "PFD:5", "NG", sources=[left, right], points=[mismatch])],
    )
    by_problem = {row.problem: row.fix for row in items(opinion(round, [file_row("flow", "流程图.pdf", "过程流程图")]))}

    # The problem is what the original shows; the fix is what to make true. No requirement restated, no doubled stop.
    assert by_problem == {"已逐页查看原件全部1页，未见受控章": "需要：原件上有可辨识的受控章。", "版本不一致：封面为「A01」，页脚为「A02」": "核对封面和页脚，改成一致。"}


def test_a_value_out_of_range_states_the_limits_and_file_names_stay_searchable():
    point = {"point_id": "hole", "kind": "out_of_range", "rule_quote": "孔径≤10.1 mm", "field": "孔径", "value": "10.2", "unit": "mm", "upper": "10.1", "upper_inclusive": True}
    point["sources"] = [cell("pce", "D9")]
    round = frozen([target("pce", "初始过程能力研究", [("PCE:1", "孔径≤10.1 mm")])], [result("pce", "PCE:1", "NG", sources=[cell("pce", "D9")], points=[point])])
    sheet = opinion(round, [file_row("pce", "PCE_v2_final.xlsx", "初始过程能力研究")])
    (row,) = items(sheet)
    assert (row.problem, row.fix) == ("孔径为 10.2 mm，条款要求≤ 10.1 mm", "核对后改正。")
    # Feishu Project leaves an underscore inside a word alone; one at a word's edge would start emphasis.
    assert "（PCE_v2_final.xlsx）· 1 处**" in sheet.markdown and "＿" not in sheet.markdown


def needs(point_id, document, versions, part=None):
    """A document the round does not have, as a checker that looked through ``versions`` reports it."""
    return {"point_id": point_id, "kind": "missing_document", "document": document, "part_number": part, "checked_versions": list(versions), "sources": []}


def test_a_document_asked_for_by_many_checks_is_handed_in_once_and_says_which_documents_need_it():
    files = [file_row("plan", "CP.xlsx", "控制计划"), file_row("msa", "MSA.xls", "测量系统分析评价"), file_row("pce", "CPK.xlsx", "过程能力研究")]
    seen = ["plan", "msa", "pce"]
    written = cell("pce", "B3", "F01RD0Y776", sheet="目录")
    round = frozen(
        [
            target("plan", "控制计划", [("CP:1", "须与图纸一致"), ("CP:2", "须与图纸一致"), ("CP:3", "须与 PGQP1 一致"), ("CP:4", "须与采购件质量计划一致"), ("CP:5", "须有 PFMEA")]),
            target("msa", "测量系统分析评价", [("MSA:3", "须覆盖 PGQP1 的特性")]),
            target("pce", "过程能力研究", [("PCE:4", "须覆盖 PGQP1 的特性")]),
        ],
        [
            result("plan", "CP:1", "NG", points=[needs("drawing", "图纸", seen)], complete=False),
            result("plan", "CP:2", "NG", points=[needs("drawing", "图纸", seen)]),
            result("plan", "CP:3", "NG", points=[needs("pgqp", "采购件质量计划（PGQP1）", seen)]),
            result("plan", "CP:4", "NG", points=[needs("plan", "采购件质量计划", seen)]),
            result("plan", "CP:5", "NG", points=[needs("pfmea", "潜在过程失效模式及后果分析", seen)]),
            result("msa", "MSA:3", "NG", points=[needs("pgqp", "采购件质量计划（PGQP1）", seen)]),
            # The same document for another part is another document: listed apart.
            result("pce", "PCE:4", "NG", sources=[written], points=[dict(needs("pgqp", "采购件质量计划（PGQP1）", seen, part="F01RD0Y776"), sources=[written])]),
        ],
    )
    sheet = opinion(round, files)

    (missing,) = sheet.sheet.groups
    # One row per document and part, exactly as named: a look-alike name is another document.
    assert [(row.number, row.problem, row.fix) for row in missing.rows] == [
        # A document is handed in whole: no 「本条还有其他要求」, though the clause asking for it has more.
        ("1-1", "缺少《图纸》（《控制计划》要用到）", "补交。"),
        ("1-2", "缺少《采购件质量计划（PGQP1）》（《控制计划》《测量系统分析评价》要用到）", "补交。"),
        ("1-3", "缺少《采购件质量计划》（《控制计划》要用到）", "补交。"),
        ("1-4", "缺少《潜在过程失效模式及后果分析》（《控制计划》要用到）", "补交。"),
        ("1-5", "缺少零件号 F01RD0Y776 的《采购件质量计划（PGQP1）》（《过程能力研究》要用到；CPK.xlsx 写的零件号是 F01RD0Y776）", "补交。"),
    ]
    assert all(row.location == row.basis == "" for row in missing.rows)
    # 补交 counts documents, not the checks that asked for them.
    assert sheet.summary == "PPAP 第 1 轮意见 · 需修改 5 处（补交 5 份文件）" and sheet.counts["supplier"] == 5
    assert "**缺少的文件 · 5 份**" in sheet.markdown


def test_the_same_finding_on_the_same_places_from_each_file_of_a_type_is_one_item_and_the_other_files_point_to_it():
    clause = [("MSA:1", "须有测量系统分析计划表")]
    plan_text = "计划表没有分析类型列"
    shared = [cell("msa1", "A6", sheet="目录"), cell("msa2", "A6", sheet="目录")]
    round = frozen(
        [target(fid, "测量系统分析评价", clause) for fid in ("msa1", "msa2", "msa3")],
        # Each file reports the batch's one plan, on the same cells: one thing.
        [result(fid, "MSA:1", "NG", suggestions=plan_text, sources=shared) for fid in ("msa1", "msa2", "msa3")],
    )
    files = [file_row(fid, f"MSA-{index}.xls", "测量系统分析评价") for index, fid in enumerate(("msa1", "msa2", "msa3"), 1)]
    sheet = opinion(round, files)

    first, second, third = sheet.sheet.groups
    # A file with no place of its own in it is named all the same, so its 「另见」 points to an item that names it.
    assert first.rows == (Row("1-1", "工作表「目录」A6；MSA-2.xls 工作表「目录」A6；MSA-3.xls", plan_text, GENERIC_FIX, "《测量系统分析评价》第 1 条"),)
    assert (second.count, second.rows) == (0, (SeeAlso("1-1", "g1", "测量系统分析评价 · MSA-1.xls"),))
    assert (third.count, third.rows) == (0, (SeeAlso("1-1", "g1", "测量系统分析评价 · MSA-1.xls"),))
    assert sheet.summary == "PPAP 第 1 轮意见 · 需修改 1 处" and sheet.counts == {"supplier": 1, "customer": 0, "rule": 0, "technical": 0, "files": 3}

    # The same words on each file's own copy are as many places to fix, each counted where it is.
    own = frozen(
        [target(fid, "测量系统分析评价", clause) for fid in ("msa1", "msa2")],
        [result(fid, "MSA:1", "NG", suggestions=plan_text, sources=[cell(fid, "A6", sheet="目录")]) for fid in ("msa1", "msa2")],
    )
    apart = opinion(own, files[:2])
    assert [(row.number, row.location) for row in items(apart)] == [("1-1", "工作表「目录」A6"), ("1-2", "工作表「目录」A6")]
    assert apart.summary == "PPAP 第 1 轮意见 · 需修改 2 处"

    # Other words or another clause are another thing; so are two places of one file the checker keeps apart.
    twice = {"point_id": "a", "kind": "condition_failed", "requirement": "写明频次", "observation": "频次为空", "sources": [cell("cp1", "D5")]}
    again = dict(twice, point_id="b", sources=[cell("cp1", "D9")])
    other = dict(twice, sources=[cell("cp2", "D5")])
    kept = frozen(
        [target("cp1", "控制计划", [("CP:1", "须写明频次")]), target("cp2", "控制计划", [("CP:1", "须写明频次"), ("CP:2", "须写明频次")])],
        [
            result("cp1", "CP:1", "NG", sources=[cell("cp1", "D5"), cell("cp1", "D9")], points=[twice, again]),
            result("cp2", "CP:1", "NG", sources=[cell("cp2", "D5")], points=[other]),
            result("cp2", "CP:2", "NG", suggestions="件号为空"),
        ],
    )
    apart = opinion(kept, [file_row("cp1", "CP-1.xlsx", "控制计划"), file_row("cp2", "CP-2.xlsx", "控制计划")])
    assert [(row.number, row.location) for row in items(apart)] == [("1-1", "工作表「CP」D5"), ("1-2", "工作表「CP」D9"), ("1-3", "工作表「CP」D5"), ("1-4", "")]


def test_a_files_see_also_is_one_line_each_group_pointed_to_once():
    shared = [("CP:1", "一"), ("CP:2", "二"), ("CP:3", "三")]
    round = frozen(
        [target("plan", "控制计划", shared), target("fmea", "潜在过程失效模式及后果分析", [("FM:1", "四")]), target("chart", "过程流程图", [("PFD:1", "五")])],
        [
            *(result("plan", cid, "NG", suggestions=f"与流程图不一致{cid}", sources=[cell("plan", f"B{index}"), cell("chart", "A1", sheet="PFD")]) for index, (cid, _text) in enumerate(shared, 1)),
            result("fmea", "FM:1", "NG", suggestions="与流程图不一致", sources=[cell("fmea", "C1", sheet="FM"), cell("chart", "A2", sheet="PFD")]),
            result("chart", "PFD:1", "NG", suggestions="缺工序号", sources=[cell("chart", "A3", sheet="PFD")]),
        ],
    )
    files = [file_row("plan", "CP.xlsx", "控制计划"), file_row("fmea", "PFMEA.xlsx", "潜在过程失效模式及后果分析"), file_row("chart", "PFD.xlsx", "过程流程图")]
    sheet = opinion(round, files)

    chart = sheet.sheet.groups[-1]
    # The kept sheet still has one 「另见」 per item, for the control; the record reads them as one line.
    assert [row.number for row in chart.rows if isinstance(row, SeeAlso)] == ["1-1", "1-2", "1-3", "1-4"]
    assert "\n\n**过程流程图（PFD.xlsx）· 1 处**\n\n1-5）工作表「PFD」A3：缺工序号" in sheet.markdown
    assert sheet.markdown.endswith("\n\n另见 1-1～1-3（控制计划）、1-4（潜在过程失效模式及后果分析）\n")
    assert sheet.markdown.count("另见") == 1


def test_the_same_check_on_the_same_places_from_each_file_is_one_check_and_a_clause_fallback_never_merges():
    clause = [("MSA:6", "须覆盖全部特殊特性")]
    lists = [cell("scl1", "B5", sheet="特殊特性清单"), cell("scl2", "B5", sheet="特殊特性清单")]
    which = [{"file_version_id": "scl1", "field": "清单", "prompt": "按哪一份清单核对？", "answer_type": "text"}]
    lists_in = [target(fid, "过程特殊特性清单", [("SCL:1", "须有编号")]) for fid in ("scl1", "scl2")]
    lists_pass = [result(fid, "SCL:1", "PASS") for fid in ("scl1", "scl2")]
    round = frozen(
        [*(target(fid, "测量系统分析评价", clause) for fid in ("msa1", "msa2")), *lists_in],
        [*(result(fid, "MSA:6", "UNABLE", sources=lists, questions=which) for fid in ("msa1", "msa2")), *lists_pass],
    )
    files = [
        file_row("msa1", "MSA-1.xls", "测量系统分析评价"),
        file_row("msa2", "MSA-2.xls", "测量系统分析评价"),
        file_row("scl1", "SCL-1.xlsx", "过程特殊特性清单"),
        file_row("scl2", "SCL-2.xlsx", "过程特殊特性清单"),
    ]
    sheet = opinion(round, files)

    # A check has no 「另见」: a file with no place of its own in it is named bare, and another file's places are set
    # apart from the check's own file name.
    (check,) = sheet.sheet.checks
    assert (check.number, check.file, check.location, check.check) == (
        "1-S1",
        "MSA-1.xls",
        "；MSA-2.xls；SCL-1.xlsx 工作表「特殊特性清单」B5；SCL-2.xlsx 工作表「特殊特性清单」B5",
        "按哪一份清单核对？",
    )
    assert "1-S1）测量系统分析评价（MSA-1.xls）；MSA-2.xls；SCL-1.xlsx 工作表「特殊特性清单」B5" in sheet.checks_markdown

    # Only the clause's own words, on each file's own places: as many checks as files.
    bare = frozen(
        [*(target(fid, "测量系统分析评价", clause) for fid in ("msa1", "msa2")), *lists_in],
        [*(result(fid, "MSA:6", "UNABLE", sources=lists) for fid in ("msa1", "msa2")), *lists_pass],
    )
    assert [check.number for check in opinion(bare, files).sheet.checks] == ["1-S1", "1-S2"]


def test_a_batch_question_is_one_check_whatever_the_files_and_an_ng_check_keeps_its_question():
    # A question the checker marks as about the whole batch is one check, its places joined; on an NG check the
    # question still reaches the SQE beside the supplier's item.
    clause = [("MSA:6", "须覆盖全部特殊特性")]
    ask = [{"file_version_id": fid, "field": "feature-list", "merge_scope": "batch", "prompt": "按哪一份清单核对？", "answer_type": "text"} for fid in ("msa1", "msa2")]
    gauges = {"file_version_id": "msa1", "field": "control-plan-gauges", "merge_scope": "batch", "prompt": "其中哪些是量具？", "answer_type": "text"}
    missing = {"point_id": "row", "kind": "condition_failed", "requirement": "计划表设行", "observation": "没有行", "sources": [cell("msa1", "B2", sheet="计划")]}
    round = frozen(
        [target(fid, "测量系统分析评价", [*clause, ("MSA:1", "须有计划")]) for fid in ("msa1", "msa2")],
        [
            result("msa1", "MSA:6", "UNABLE", sources=[cell("msa1", "B5", sheet="研究")], questions=[ask[0]]),
            result("msa2", "MSA:6", "UNABLE", sources=[cell("msa2", "C7", sheet="研究")], questions=[ask[1]]),
            result("msa1", "MSA:1", "NG", sources=[cell("msa1", "B2", sheet="计划")], points=[missing], questions=[gauges]),
            result("msa2", "MSA:1", "PASS"),
        ],
    )
    sheet = opinion(round, [file_row("msa1", "MSA-1.xls", "测量系统分析评价"), file_row("msa2", "MSA-2.xls", "测量系统分析评价")])
    assert sorted(check.check for check in sheet.sheet.checks) == sorted(["其中哪些是量具？", "按哪一份清单核对？"])
    assert len(items(sheet)) == 1


def test_only_same_batch_text_field_shares_one_sqe_answer_across_originals():
    kind = "测量系统分析评价"
    ids = ("msa1", "msa2")
    files = [file_row(fid, f"{fid}.xlsx", kind) for fid in ids]

    def count(version, answer_type, *, fields=("feature-list", "feature-list")):
        results = []
        for fid, field in zip(ids, fields, strict=True):
            question = {**cell(fid, "B2"), "field": field, "prompt": "核对清单", "answer_type": answer_type}
            if version == "1":
                question["field"] = "batch:" + field
            else:
                question["merge_scope"] = "batch"
            results.append(result(fid, "MSA:6", "UNABLE", questions=[question]))
        round = frozen([target(fid, kind, [("MSA:6", "须覆盖全部特殊特性")]) for fid in ids], results)
        if version == "2":
            for finding in round["findings"]:
                semantic = finding["locator"]["semantic"]
                semantic.update(diagnostic_schema_version="2", clause_proof={"fact_questions": semantic.pop("fact_questions")})
        return len(opinion(round, files).sheet.checks)

    for version in ("1", "2"):
        assert count(version, "text") == 1
        assert count(version, "boolean") == 2
        assert count(version, "text", fields=("feature-list", "gauge-list")) == 2


def test_a_batch_question_beside_a_files_own_question_is_asked_once_and_the_own_one_per_file():
    clause = [("SCL:2", "须填写四类栏")]

    def asks(fid, cell_ref):
        at = {"kind": "xlsx_cell", "sheet": "清单", "cell": cell_ref}
        return [
            {"file_version_id": fid, "field": "part-number", "merge_scope": "batch", "prompt": "本次送审的是哪个零件号？", "answer_type": "text", "locator": at},
            {"file_version_id": fid, "field": "part-rows", "prompt": f"{fid}筛出的行都填了吗？", "answer_type": "text", "locator": at},
        ]

    round = frozen(
        [target(fid, "过程特殊特性清单", clause) for fid in ("l1", "l2")],
        [result("l1", "SCL:2", "UNABLE", questions=asks("l1", "B5")), result("l2", "SCL:2", "UNABLE", questions=asks("l2", "B6"))],
    )
    sheet = opinion(round, [file_row("l1", "清单1.xlsx", "过程特殊特性清单"), file_row("l2", "清单2.xlsx", "过程特殊特性清单")])
    assert sorted(check.check for check in sheet.sheet.checks) == ["l1筛出的行都填了吗？", "l2筛出的行都填了吗？", "本次送审的是哪个零件号？"]


def test_a_question_with_the_default_merge_scope_is_not_merged_across_files_with_different_places():
    clause = [("MSA:6", "须覆盖全部特殊特性")]
    at = {"msa1": {"kind": "xlsx_cell", "sheet": "目录", "cell": "B4"}, "msa2": {"kind": "xlsx_cell", "sheet": "目录", "cell": "C9"}}
    ask = {fid: [{"file_version_id": fid, "field": "feature-list", "prompt": "按哪一份清单核对？", "answer_type": "text", "locator": locator}] for fid, locator in at.items()}
    round = frozen([target(fid, "测量系统分析评价", clause) for fid in at], [result(fid, "MSA:6", "UNABLE", questions=ask[fid]) for fid in at])
    sheet = opinion(round, [file_row("msa1", "MSA-1.xls", "测量系统分析评价"), file_row("msa2", "MSA-2.xls", "测量系统分析评价")])
    assert sorted(check.file for check in sheet.sheet.checks) == ["MSA-1.xls", "MSA-2.xls"]


def test_a_batch_question_is_led_by_a_file_it_has_a_place_in_and_names_a_whole_file_one():
    clause = [("MSA:6", "须覆盖全部特殊特性")]
    at = {"kappa": {"kind": "file_version"}, "msa1": {"kind": "xlsx_cell", "sheet": "目录", "cell": "B4"}}
    ask = {fid: [{"file_version_id": fid, "field": "feature-list", "merge_scope": "batch", "prompt": "按哪一份清单核对？", "answer_type": "text", "locator": locator}] for fid, locator in at.items()}
    round = frozen([target(fid, "测量系统分析评价", clause) for fid in at], [result(fid, "MSA:6", "UNABLE", questions=ask[fid]) for fid in at])
    sheet = opinion(round, [file_row("kappa", "Kappa.xls", "测量系统分析评价"), file_row("msa1", "MSA-1.xls", "测量系统分析评价")])
    (check,) = sheet.sheet.checks
    assert (check.file, check.location) == ("MSA-1.xls", "工作表「目录」B4；Kappa.xls")


def test_joined_words_end_a_sentence_once_and_never_ask_for_nothing():
    clauses = [("PFD:1", "须有受控章"), ("PFD:2", "须有签字")]
    joined = {"point_id": "stamp", "kind": "condition_failed", "requirement": "原件上有受控章", "observation": "未见受控章。；另有两页未盖章", "sources": [block("flow", 1)]}
    empty = {"point_id": "sign", "kind": "condition_failed", "requirement": "；", "observation": "签字栏为空", "sources": [block("flow", 2)]}
    round = frozen(
        [target("flow", "过程流程图", clauses)],
        [result("flow", "PFD:1", "NG", sources=[block("flow", 1)], points=[joined]), result("flow", "PFD:2", "NG", sources=[block("flow", 2)], points=[empty])],
    )
    stamp, sign = items(opinion(round, [file_row("flow", "流程图.pdf", "过程流程图")]))
    assert (stamp.problem, stamp.fix) == ("未见受控章。另有两页未盖章", "需要：原件上有受控章。")
    # A requirement with no words in it: the static fix.
    assert (sign.problem, sign.fix) == ("签字栏为空", GENERIC_FIX)


def test_a_missing_documents_part_number_is_said_of_the_file_it_was_read_from_never_of_the_file_needing_it():
    files = [file_row("msa", "MSA.xls", "测量系统分析评价"), file_row("pgqp", "PGQP1.xlsx", "采购件质量计划"), file_row("pce", "CPK.xlsx", "过程能力研究")]
    seen = ["msa", "pgqp", "pce"]
    header = cell("pgqp", "C2", "F01R10Y776", sheet="PGQP1")
    round = frozen(
        [target("msa", "测量系统分析评价", [("MSA:3", "须有 Kappa 报告")]), target("pgqp", "采购件质量计划", [("PG:1", "须写零件号")]), target("pce", "过程能力研究", [("PCE:4", "须有 Kappa 报告")])],
        [
            result("pgqp", "PG:1", "PASS"),
            # The MSA file needs the report; the part number is the PGQP1's, read at its header.
            result("msa", "MSA:3", "NG", sources=[header], points=[dict(needs("kappa", "Kappa报告", seen, part="F01R10Y776"), sources=[header])]),
            # Without a source nobody is said to write it: the number may come from any file.
            result("pce", "PCE:4", "NG", points=[needs("other", "Kappa报告", seen, part="F01R10Y777")]),
        ],
    )
    (missing,) = [group for group in opinion(round, files).sheet.groups if group.kind == "missing"]
    assert [row.problem for row in missing.rows] == [
        "缺少零件号 F01R10Y776 的《Kappa报告》（《测量系统分析评价》要用到；PGQP1.xlsx 写的零件号是 F01R10Y776）",
        "缺少零件号 F01R10Y777 的《Kappa报告》（《过程能力研究》要用到）",
    ]


def test_a_clause_with_more_to_check_says_so_once_after_its_last_item_in_the_file():
    rows = [cell("plan", f"D{n}") for n in (5, 6)]
    points = [{"point_id": f"p{n}", "kind": "condition_failed", "requirement": f"第{n}行写明频次", "observation": "频次空着", "sources": [source]} for n, source in enumerate(rows)]
    round = frozen([control_plan()], [result("plan", "CP:2", "NG", sources=rows, points=points, complete=False)])
    (plan,) = opinion(round, [file_row("plan", "CP.xlsx", "控制计划")]).sheet.groups
    assert [row.fix for row in plan.rows] == ["需要：第0行写明频次。", "需要：第1行写明频次。本条还有其他要求，改好后会一并重新判定。"]


# --- Schema 2 proofs reach the opinion through the same projection (#393) ----------------------------------------


def proved(round):
    """The round as a schema 2 ClauseProof records it: the points are ``proof_points``."""
    for finding in round["findings"]:
        semantic = finding["locator"]["semantic"]
        if "diagnostic_points" in semantic:
            semantic["proof_points"] = semantic.pop("diagnostic_points")
            semantic["diagnostic_schema_version"] = "2"
    return round


def proof_source(fid, ref, excerpt=""):
    return {**cell(fid, ref, excerpt), "kind": "structure"}


def test_a_proven_defect_the_opinion_cannot_list_leaves_its_clause_marked_unfinished():
    """INV-04: the supplier is never told a clause needs less than its proof found."""
    from audit.models import EvidenceSource
    from audit.proofs import NonEmptyExpect, TargetDefect

    def blank(name, field, ref):
        source = EvidenceSource(**cell("plan", ref), kind="structure")
        return TargetDefect(point_id=name, field=field, source=source, actual="", expect=NonEmptyExpect(), rule_quote="须填写").model_dump(mode="json")

    points = [blank("part", "件号", "A2"), blank("frequency", "频次", "D5")]

    def rows(sources):
        round = proved(frozen([control_plan()], [result("plan", "CP:1", "NG", sources=sources, points=points)]))
        return items(opinion(round, [file_row("plan", "CP.xlsx", "控制计划")]))

    both = rows([cell("plan", "A2"), cell("plan", "D5")])
    assert [row.problem for row in both] == ["“件号”没有填写", "“频次”没有填写"] and not any("本条还有其他要求" in row.fix for row in both)
    # The frozen round kept no evidence row for the second place: nothing authorizes showing that defect.
    (only,) = rows([cell("plan", "A2")])
    assert only.problem == "“件号”没有填写" and "本条还有其他要求" in only.fix


def test_an_unlocated_gap_never_borrows_a_sibling_points_pages():
    from audit.models import EvidenceSource, PdfPage
    from audit.proofs import Met, Undetermined, UnreadGap

    sites = tuple(EvidenceSource(file_version_id="scan", locator=PdfPage(page=page), kind="visual", excerpt="9") for page in (1, 18))
    proof = ClauseProof(
        outcomes=(
            Met(point_id="severity", witnesses=sites),
            Undetermined(gap=UnreadGap(point_id="header", scope_label="探测度列", reason="没有定位表头")),
            Undetermined(gap=UnreadGap(point_id="date", scope_label="目标日期", reason="水印遮挡", sources=sites[1:])),
        )
    )
    clause = target("scan", "潜在过程失效模式及后果分析", [("PFMEA:2", "核查评分和措施")])
    row = result("scan", "PFMEA:2", proof.status, sources=[s.model_dump(mode="json") for s in sites], points=[p.model_dump(mode="json") for p in proof.proof_points()])
    round = proved(frozen([clause], [row]))
    round["findings"][0]["locator"]["semantic"]["clause_proof"] = proof.model_dump(mode="json")
    checks = opinion(round, [file_row("scan", "PFMEA.pdf", "潜在过程失效模式及后果分析")]).sheet.checks
    assert len(checks) == 2
    assert any("探测度列" in check.check and not check.location for check in checks)
    assert any("目标日期" in check.check and check.location == "第 18 页" for check in checks)


@pytest.mark.parametrize(("missing_part", "signed"), [(True, False), (False, False), (False, True)])
def test_interrupted_read_keeps_independent_findings_and_questions_after_a_fact_answer(missing_part, signed):
    from audit.models import EvidenceSource
    from audit.proofs import BooleanFactEvaluation, FactQuestion, NonEmptyExpect, ReadFailure, RuleGap, TargetDefect, TextReading, Undetermined, UnreadGap, proof_all
    from product.store.fact_answers import _questions, _recompute

    def source(ref, text="", kind="structure"):
        return EvidenceSource(**cell("plan", ref, text), kind=kind)

    rule = "应有件号，颜色相近，按期检查，应签字并标明日期。"
    missing = TargetDefect(point_id="part", field="件号", source=source("A2"), actual="", expect=NonEmptyExpect(), rule_quote="应有件号")
    color = RuleGap(point_id="color", rule_quote="颜色相近", question="按哪一级色差判断？", sources=(source("B2", "蓝色"),))
    frequency = UnreadGap(point_id="frequency", scope_label="频率", reason=ReadFailure.TIMEOUT.reason, failure=ReadFailure.TIMEOUT, sources=(source("C2", "定期"),))
    date = UnreadGap(point_id="date", scope_label="日期", reason="扫描模糊", sources=(source("E2", kind="visual"),))
    findings = [Violated(defect=missing)] if missing_part else []
    plan = ClauseProof(outcomes=(*findings, Undetermined(gap=color), Undetermined(gap=frequency), Undetermined(gap=date)))
    signature = source("D2", "签字区", "visual")
    unsigned = TargetDefect(point_id="sig", field="签字", source=signature, actual="", expect=NonEmptyExpect(), rule_quote="应签字")
    question = FactQuestion(file_version_id="plan", field="sig", prompt="签字区是否已签字？", answer_type="boolean", locator=signature.locator, when_false=unsigned)
    sign = ClauseProof(
        outcomes=(Undetermined(gap=UnreadGap(point_id="sig", scope_label="签字", reason="待确认", sources=(signature,))),),
        fact_questions=(question,),
        fact_evaluation=BooleanFactEvaluation(file_version_id="plan", facts={"sig": None}, description="签字", when_false={"sig": unsigned}),
    )
    reading = TextReading(operation="frequency", spans={"C2": "定期"}, facts={}, failure=ReadFailure.TIMEOUT)
    proof = proof_all(plan, sign).model_copy(update={"text_readings": (reading,)})
    row = result("plan", "CP:1", proof.status, sources=[s.model_dump(mode="json") for s in proof.cited_sources()], points=[p.model_dump(mode="json") for p in proof.proof_points()])
    round = proved(frozen([target("plan", "控制计划", [("CP:1", rule)])], [row]))
    round["findings"][0]["locator"]["semantic"]["clause_proof"] = proof.model_dump(mode="json")
    round["coverage"]["rule_items"][0]["execution_gap"] = proof.execution_gap
    files = [file_row("plan", "控制计划.xlsx", "控制计划")]
    before = opinion(round, files)
    (pending,) = _questions(round["findings"], {"plan"})
    answer = {**pending, "value": signed, "operation_id": "op", "answered_by": "SQE", "answered_at": "2026-12-11T00:00:00Z"}
    assert not _recompute(round["findings"], pending, [{**answer, "locator": date.sources[0].locator.model_dump(mode="json")}])
    (receipt,) = _recompute(round["findings"], pending, [answer], allowed_versions={"plan"})
    recomputed = ClauseProof.model_validate(receipt["clause_proof"])
    assert recomputed.text_readings == (reading,) and recomputed.execution_gap == proof.execution_gap
    round["fact_results"] = {receipt["item_key"]: receipt}
    after = opinion(round, files)
    assert {row.location for row in items(before)} == ({"工作表「CP」A2"} if missing_part else set())
    assert {row.location for row in items(after)} == {row.location for row in items(before)} | (set() if signed else {"工作表「CP」D2"})
    for sheet, unanswered in [(before, True), (after, False)]:
        assert sheet.conclusion == "INCOMPLETE"
        # The interrupted read and the blurred date are PPAP's to finish, the colour criterion the rule owner's,
        # the signature the SQE's until it is answered.
        assert (sheet.counts["customer"], sheet.counts["rule"], sheet.counts["technical"]) == (int(unanswered), 1, 2)
        checks = {item.location: item.check for item in sheet.sheet.checks}
        assert color.question in checks["工作表「CP」B2"]
        assert ReadFailure.TIMEOUT.reason in checks["工作表「CP」C2"]
        assert checks.get("工作表「CP」D2") == (question.prompt if unanswered else None)
        assert date.reason in checks["工作表「CP」E2"]


def test_inspection_rereads_each_measurement_once_and_links_both_applicable_clauses(tmp_path):
    from audit.checkers.uaes.U01.checker import clause_1, clause_2
    from audit.presets import preset_clause_text
    from documents.original import Original
    from openpyxl import Workbook

    workbook = Workbook()
    for index, name in enumerate(("尺寸报告", "材料报告", "功能报告", "可靠性报告")):
        sheet = workbook.active if index == 0 else workbook.create_sheet()
        sheet.title = name
        sheet.append(["零件号：A1", "零件名称：壳体"])
        sheet.append(["No.", "Requirements/要求", "Actual-Value Supplier/供应商实测值", None, None, "Evaluation"])
        sheet.merge_cells("C2:E2")
        sheet.append([1, "10±0.2", 10.5 if index == 0 else 10, 10, 10, "OK"])
        if index == 0:
            for serial in range(2, 27):
                sheet.append([serial, "10±0.2", "约10", 10, 10, "OK"])
        sheet.append(["Supplier responsible signature", None, None, "Customer"])
    path = tmp_path / "IR.xlsx"
    workbook.save(path)
    workbook.close()

    rules, results = [], []
    for clause in (clause_1, clause_2):
        rules.append((clause.identifier, preset_clause_text("UAES", clause.identifier)))
        item = clause(Original("ir", path))
        assert item.status == "NG" and item.proof is not None
        sources = [s.model_dump(mode="json") for s in item.proof.cited_sources()]
        points = [p.model_dump(mode="json") for p in item.proof.proof_points()]
        results.append(result("ir", clause.identifier, item.status, sources=sources, points=points))

    round = proved(frozen([target("ir", "E01", rules)], results))
    projection = project_round(number=1, customer="UAES", **bundle(round, [file_row("ir", path.name, "E01")]))
    assert projection.conclusion == "NG"
    # A reading that cannot be compared and asks nobody anything is PPAP's unfinished check, not the customer's.
    assert projection.counts["technical"] == len(projection.sheet.checks) == 25 and {check.category for check in projection.sheet.checks} == {"technical"}
    for row, check in enumerate(projection.sheet.checks, 4):
        assert "尺寸报告" in check.location and f"B{row}" in check.location and f"C{row}" in check.location
        assert set(projection.findings[check.number]) == {("ir", "IR:1"), ("ir", "IR:2")}


def test_contiguous_uncomputed_formulas_have_one_sqe_check(tmp_path):
    from audit.checkers.li.L02.checker import clause_6
    from audit.presets import preset_clause_text
    from documents.original import Original
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "试验项目"
    sheet.append(["序号", "试验项目", "实际试验结果"])
    for serial in range(1, 21):
        sheet.append([serial, "强度", "=1+1"])
    path = tmp_path / "DVP.xlsx"
    workbook.save(path)
    workbook.close()
    item = clause_6(Original("dvp", path))
    assert item.status == "UNABLE" and item.proof is not None
    sources = [source.model_dump(mode="json") for source in item.proof.cited_sources()]
    points = [point.model_dump(mode="json") for point in item.proof.proof_points()]
    rule = (clause_6.identifier, preset_clause_text("理想", clause_6.identifier))
    round = proved(frozen([target("dvp", "零部件设计验证计划和报告", [rule])], [result("dvp", rule[0], item.status, sources=sources, points=points)]))
    built = opinion(round, [file_row("dvp", path.name, "零部件设计验证计划和报告")], customer="li")
    (check,) = built.sheet.checks
    assert check.number == "1-S1" and "C2:C21" in check.location and "共20处" in check.check


def test_msa_batch_list_selection_is_asked_once_beside_an_independent_reread(tmp_path):
    from audit.checkers.uaes.U05.checker import clause_6
    from audit.contracts import AuditInput, GroupContextInput
    from audit.customer_leaves import leaf_rules
    from audit.models import EvidenceSource, ExcelCell
    from audit.proofs import ClauseProof, Undetermined, UnreadGap, proof_all
    from documents.original import Original
    from openpyxl import Workbook

    def workbook(fid, title, labels, values):
        book = Workbook()
        book.active.title = title
        book.active.append(labels)
        book.active.append(values)
        path = tmp_path / f"{fid}.xlsx"
        book.save(path)
        book.close()
        return AuditInput(audit_id=fid, file_url=str(path))

    kind = "测量系统分析评价"
    plans = [workbook(fid, "计划", ["序号", "零件号", "测量特性", "量具名称", "量具编号", "分析类型"], [1, "PART-A1", "尺寸", "卡尺", "Gauge-X", "GR&R"]) for fid in ("msa1", "msa2")]
    lists = [workbook(fid, "特殊特性清单", ["零件号", "特殊特性"], ["PART-A1", "尺寸"]) for fid in ("scl1", "scl2")]
    batch = GroupContextInput(by_doc_type={kind: plans, "过程特殊特性清单": lists}, by_audit_id={doc.audit_id: doc for doc in plans + lists})
    proofs = {doc.audit_id: clause_6(Original(doc.audit_id, tmp_path / f"{doc.audit_id}.xlsx"), batch).proof for doc in plans}
    source = EvidenceSource(file_version_id="msa1", kind="structure", locator=ExcelCell(sheet="计划", cell="E2"))
    independent = UnreadGap(point_id="gauge", scope_label="量具编号", reason="量具编号无法核对", sources=(source,))
    proofs["msa1"] = proof_all(proofs["msa1"], ClauseProof(outcomes=(Undetermined(gap=independent),)))
    rule = next(row["rule_to_check"] for row in leaf_rules("UAES", "U05")["rules"] if row["id"] == "MSA:6")
    round = proved(
        frozen(
            [target(fid, kind, [("MSA:6", rule)]) for fid in proofs],
            [
                result(fid, "MSA:6", proof.status, sources=[s.model_dump(mode="json") for s in proof.cited_sources()], points=[p.model_dump(mode="json") for p in proof.proof_points()])
                for fid, proof in proofs.items()
            ],
        )
    )
    for finding in round["findings"]:
        locator = finding["locator"]
        locator["semantic"]["clause_proof"] = proofs[locator["file_version_id"]].model_dump(mode="json")
    sheet = opinion(round, [file_row(fid, f"{fid}.xlsx", kind) for fid in proofs])
    selection, reread = sheet.sheet.checks
    assert selection.check == proofs["msa1"].fact_questions[0].prompt
    assert selection.location.count("B2") == 2 and "msa2.xlsx" in selection.location
    assert "量具编号" in reread.check and reread.location == "工作表「计划」E2"
    assert not items(sheet)


def test_a_proved_defect_reaches_the_opinion_in_the_projections_words_and_a_gap_in_its_instruction():
    blank, unclear = proof_source("plan", "B2"), proof_source("plan", "C3", "颜色")
    defect = {
        "kind": "target_defect",
        "point_id": "part",
        "merge_scope": "clause",
        "field": "件号",
        "source": blank,
        "actual": "",
        "expect": {"kind": "non_empty"},
        "rule_quote": "须写明件号",
        "unit_sources": [],
    }
    gap = {"kind": "rule_gap", "point_id": "color", "merge_scope": "clause", "rule_quote": "颜色相近", "question": "按哪一级色差判断？", "sources": [unclear]}
    round = proved(
        frozen(
            [target("plan", "控制计划", [("CP:1", "须写明件号"), ("CP:2", "颜色须相近"), ("CP:3", "须有签字")])],
            [
                result("plan", "CP:1", "NG", sources=[blank], points=[defect]),
                result("plan", "CP:2", "UNABLE", sources=[unclear], points=[gap]),
                result("plan", "CP:3", "UNABLE"),
            ],
        )
    )
    sheet = opinion(round, [file_row("plan", "控制计划.xlsx", "控制计划")])
    assert items(sheet) == [Row("1-1", "工作表「CP」B2", "“件号”没有填写", "需要：“件号”填写实际内容。", "《控制计划》第 1 条")]
    # What the checker could not decide says what to look at; without it, the clause alone. Neither is a supplier item.
    assert [(check.location, check.check) for check in sheet.sheet.checks] == [("工作表「CP」C3", "请规则负责人澄清「颜色相近」：按哪一级色差判断？"), ("", "核对《控制计划》第 3 条")]
    assert [check.category for check in sheet.sheet.checks] == ["rule", "customer"]
    assert sheet.counts == {"supplier": 1, "customer": 1, "rule": 1, "technical": 0, "files": 1}


def test_explicit_manual_review_reaches_the_sqe_with_the_original_location_and_question():
    source = proof_source("plan", "C3", "OP10")
    point = {"kind": "rule_gap", "mode": "review", "point_id": "flow", "rule_quote": "由人工核对", "question": "请核对两表中的 OP10。", "sources": [source]}
    round = proved(frozen([target("plan", "控制计划", [("CP:1", "由人工核对")])], [result("plan", "CP:1", "UNABLE", sources=[source], points=[point])]))
    sheet = opinion(round, [file_row("plan", "控制计划.xlsx", "控制计划")])
    assert items(sheet) == []
    assert [(row.location, row.check) for row in sheet.sheet.checks] == [("工作表「CP」C3", "请核对两表中的 OP10。")]
    assert sheet.counts == {"supplier": 0, "customer": 1, "rule": 0, "technical": 0, "files": 0}


def test_one_proved_missing_document_across_files_is_one_item_with_the_part_number_read_from_its_files():
    def missing(fid):
        return {
            "kind": "supply_defect",
            "point_id": "doc",
            "merge_scope": "batch",
            "mode": "missing",
            "document": "PFMEA",
            "part_number": "P1",
            "checked_versions": [fid],
            "sources": [proof_source(fid, "B2", "P1")],
        }

    round = proved(
        frozen(
            [target(fid, "控制计划", [("CP:1", "须有 PFMEA")]) for fid in ("one", "two")],
            [result(fid, "CP:1", "NG", sources=[proof_source(fid, "B2", "P1")], points=[missing(fid)]) for fid in ("one", "two")],
        )
    )
    sheet = opinion(round, [file_row("one", "CP-1.xlsx", "控制计划"), file_row("two", "CP-2.xlsx", "控制计划")])
    (group,) = [group for group in sheet.sheet.groups if group.kind == "missing"]
    (row,) = group.rows
    assert (row.problem, row.fix) == ("缺少零件号 P1 的《PFMEA》（《控制计划》要用到；CP-1.xlsx、CP-2.xlsx 写的零件号是 P1）", "补交。")


def test_a_resolved_dependent_waits_on_its_prerequisite_and_an_unresolved_one_stays_for_the_sqe():
    a = proof_source("plan", "A2")
    owner = {"kind": "target_defect", "point_id": "part", "merge_scope": "clause", "field": "件号", "source": a, "actual": "", "expect": {"kind": "non_empty"}, "rule_quote": "q", "unit_sources": []}

    def blocked(point):
        return {"kind": "blocked_gap", "point_id": "select", "merge_scope": "clause", "dependency_clause_id": "CP:1", "dependency_point_id": point, "sources": [a]}

    def run(point):
        round = proved(
            frozen(
                [target("plan", "控制计划", [("CP:1", "须写明件号"), ("CP:2", "按件号选样")])],
                [result("plan", "CP:1", "NG", sources=[a], points=[owner]), result("plan", "CP:2", "UNABLE", sources=[a], points=[blocked(point)])],
            )
        )
        return opinion(round, [file_row("plan", "控制计划.xlsx", "控制计划")])

    resolved = run("part")
    (row,) = items(resolved)
    assert row.fix == "需要：“件号”填写实际内容。改好后将一并重新核对《控制计划》第 2 条。" and resolved.sheet.checks == ()
    loose = run("other")
    assert [check.check for check in loose.sheet.checks] == ["前提尚未确认，本项暂不能完成核对；前提明确后重新检查本项。"]


@pytest.mark.parametrize(("report_number", "supplier_count", "review_count"), [("T-1", 1, 0), (None, 2, 0), ("=1+1", 1, 1)])
def test_dvp_structure_fix_names_all_rechecks_and_keeps_other_sheet_results(tmp_path, report_number, supplier_count, review_count):
    from audit.checker_lib.dvp import DVPR_COLUMNS
    from audit.checkers.li.L02 import checker
    from audit.presets import preset_clause_text
    from documents.original import Original
    from openpyxl import Workbook

    workbook = Workbook()
    broken = workbook.active
    broken.title = "试验项目缺序号"
    columns = tuple(DVPR_COLUMNS)
    broken.append(columns[1:])
    valid = workbook.create_sheet("试验项目已提交")
    valid.append(columns)
    values = {
        "序号": 1,
        "试验类型": "DV",
        "计划开始": "2026-01-02",
        "计划结束": "2026-01-03",
        "试验实际开始日期": "2026-01-02",
        "试验实际结束日期": "2026-01-03",
        "实际试验结果": "合格",
        "试验报告编号": report_number,
    }
    valid.append([values.get(role, "已填写") for role in columns])
    path = tmp_path / "DVP.xlsx"
    workbook.save(path)

    rules, findings = [], []
    original = Original("dvp", path)
    for entry in (checker.clause_2, checker.clause_3, checker.clause_4, checker.clause_5, checker.clause_6, checker.clause_7):
        item = entry(original)
        assert item.proof is not None, item.suggestions
        rules.append((entry.identifier, preset_clause_text("理想", entry.identifier)))
        sources = [source.model_dump(mode="json") for source in item.proof.cited_sources()]
        points = [point.model_dump(mode="json") for point in item.proof.proof_points()]
        findings.append(result("dvp", entry.identifier, item.status, sources=sources, points=points))

    round = proved(frozen([target("dvp", "零部件设计验证计划和报告", rules)], findings))
    built = opinion(round, [file_row("dvp", path.name, "零部件设计验证计划和报告")], customer="li")
    rows = items(built)
    assert len(rows) == supplier_count
    structural = rows[0]
    assert "缺少必需列序号" in structural.problem
    assert "改好后将一并重新核对《" in structural.fix
    for number in range(3, 8):
        assert f"《零部件设计验证计划和报告》第 {number} 条" in structural.fix
    if supplier_count == 2:
        assert "试验报告编号" in rows[1].problem
    assert len(built.sheet.checks) == review_count
    if review_count:
        assert all(check.location == "工作表「试验项目已提交」P2" and "尚无计算结果的公式" in check.check for check in built.sheet.checks)


def test_ng_clause_with_both_supplier_defect_and_sqe_gap_emits_both_lists():
    a = {"file_version_id": "plan", "kind": "structure", "locator": {"kind": "xlsx_cell", "sheet": "CP", "cell": "B2"}, "excerpt": ""}
    defect = {
        "kind": "target_defect",
        "point_id": "part",
        "merge_scope": "clause",
        "field": "件号",
        "source": a,
        "actual": "",
        "expect": {"kind": "non_empty"},
        "rule_quote": "须写明件号",
        "unit_sources": [],
    }
    unread = {"kind": "unread_gap", "point_id": "signoff", "merge_scope": "clause", "scope_label": "签署栏签字", "reason": "扫描页模糊未核实", "sources": [a]}
    round = proved(frozen([target("plan", "控制计划", [("CP:1", "须写明件号并由负责人签字")])], [result("plan", "CP:1", "NG", sources=[a], points=[defect, unread])]))
    built = opinion(round, [file_row("plan", "控制计划.xlsx", "控制计划")])
    assert built.conclusion == "NG"
    assert [row.problem for row in items(built)] == ["“件号”没有填写"]
    assert [(check.check, check.category) for check in built.sheet.checks] == [("未能核对签署栏签字：扫描页模糊未核实。", "technical")]


def test_a_shared_rule_name_keeps_the_document_type_of_the_selected_customer():
    source = "全功能检验报告"
    files = [file_row("input", "report.pdf", source)]
    batch = frozen([target("input", source, [("IR:1", "填写测量值")])], [result("input", "IR:1", "NG", suggestions="填写测量值")])
    for customer, name in (("li", "全功能检验报告"), ("nio", "测量报告")):
        (group,) = opinion(batch, files, customer=customer).sheet.groups
        assert group.document == name and group.file_version_id == "input"


# --- What the package report reads from the same projection (#385) ------------------------------------------------


def test_one_item_stands_for_every_clause_it_fixes_and_a_result_without_a_clause_is_still_a_finding():
    # #366: the control plan's CP:7 and CP:8 both need the PGQP1: one document to hand in, two findings behind it.
    seen = ["plan"]
    round = frozen(
        [target("plan", "控制计划", [("CP:7", "须与 PGQP1 一致"), ("CP:8", "须覆盖 PGQP1 的特性")])],
        [
            result("plan", "CP:7", "NG", points=[needs("pgqp", "采购件质量计划（PGQP1）", seen)], severity="B"),
            result("plan", "CP:8", "NG", points=[needs("pgqp", "采购件质量计划（PGQP1）", seen)], severity="A"),
        ],
    )
    round["findings"].append({"item_key": "plan:extra", "item": "", "status": "NG", "suggestions": "封面缺少版本号", "review": None, "locator": {"file_version_id": "plan"}})
    projection = project_round(number=1, customer="UAES", **bundle(round, [file_row("plan", "CP.xlsx", "控制计划")]))
    plan, missing = projection.sheet.groups
    assert [(row.number, row.problem) for row in plan.rows] == [("1-1", "封面缺少版本号")]
    assert [row.number for row in missing.rows] == ["1-2"]
    assert projection.findings == {"1-1": (("plan", ""),), "1-2": (("plan", "CP:7"), ("plan", "CP:8"))}
    # The records read as before: no level, no clause list of the findings.
    kept = sheet_json(projection.sheet)
    assert not any({"level", "findings"} & set(row) for group in kept["groups"] for row in group["rows"])


def test_a_round_that_did_not_run_to_its_end_has_no_items_as_its_opinion():
    clauses = [("CP:1", "须写明件号"), ("CP:2", "须有批准签字")]
    inputs = [target("plan", "控制计划", clauses), target("chart", "过程流程图", [("PFD:1", "须有工序号")])]
    failed = frozen(inputs, [], execution="failed")
    files = [file_row("plan", "控制计划.xlsx", "控制计划"), file_row("chart", "过程流程图.pdf", "过程流程图")]
    projection = project_round(number=2, customer="UAES", execution="failed", **bundle(failed, files))
    # Its opinion says to submit again and lists nothing: the package report of it lists nothing either.
    assert (projection.conclusion, projection.sheet.groups, projection.sheet.checks, projection.findings) == ("INCOMPLETE", (), (), {})
    assert projection.unfinished == ("控制计划.xlsx", "过程流程图.pdf")
    assert [name for _fid, name, _document in projection.files] == ["控制计划.xlsx", "过程流程图.pdf"]
    assert opinion(failed, files, number=2).sheet is None


def test_an_item_of_several_files_says_where_it_is_from_each_of_them():
    shared = [cell("msa1", "A6", sheet="目录"), cell("msa2", "A6", sheet="目录")]
    round = frozen(
        [target(fid, "测量系统分析评价", [("MSA:1", "须有测量系统分析计划表")]) for fid in ("msa1", "msa2", "msa3")],
        [result(fid, "MSA:1", "NG", suggestions="计划表没有分析类型列", sources=shared) for fid in ("msa1", "msa2", "msa3")],
    )
    files = [file_row(fid, f"MSA-{index}.xls", "测量系统分析评价") for index, fid in enumerate(("msa1", "msa2", "msa3"), 1)]
    projection = project_round(number=1, customer="UAES", **bundle(round, files))
    assert projection.locations == {
        ("1-1", "msa1"): "工作表「目录」A6；MSA-2.xls 工作表「目录」A6；MSA-3.xls",
        ("1-1", "msa2"): "工作表「目录」A6；MSA-1.xls 工作表「目录」A6；MSA-3.xls",
        ("1-1", "msa3"): "MSA-1.xls 工作表「目录」A6；MSA-2.xls 工作表「目录」A6",
    }


def test_file_and_batch_scoped_proof_points_merge_once_across_clauses_and_files_without_prose_false_merges(tmp_path):
    from audit.checkers.nio.N03.checker import clause_7, clause_9
    from audit.contracts import AuditInput, GroupContextInput
    from documents.original import Original
    from openpyxl import Workbook

    # 1. File-scoped reviewer gap shared across clauses (CP:7 & CP:9 on one file) -> 1 check standing for both clauses.
    s1, s2 = proof_source("cp1", "B2", "模糊"), proof_source("cp2", "B2", "模糊")
    shared_gap = {"kind": "unread_gap", "point_id": "pgqp1-table", "merge_scope": "file", "scope_label": "PGQP1表", "reason": "表格边界未确认", "sources": [s1]}
    batch_clarify_1 = {"kind": "rule_gap", "point_id": "tol", "merge_scope": "batch", "mode": "clarify", "rule_quote": "公差相近", "question": "按哪一级公差判定？", "sources": [s1]}
    batch_clarify_2 = {**batch_clarify_1, "sources": [s2]}
    round = proved(
        frozen(
            [
                target("cp1", "控制计划", [("CP:7", "PGQP1"), ("CP:9", "PGQP1"), ("CP:11", "公差相近")]),
                target("cp2", "控制计划", [("CP:11", "公差相近")]),
            ],
            [
                result("cp1", "CP:7", "UNABLE", sources=[s1], points=[shared_gap]),
                result("cp1", "CP:9", "UNABLE", sources=[s1], points=[shared_gap]),
                result("cp1", "CP:11", "UNABLE", sources=[s1], points=[batch_clarify_1]),
                result("cp2", "CP:11", "UNABLE", sources=[s2], points=[batch_clarify_2]),
            ],
        )
    )
    files = [file_row("cp1", "CP-1.xlsx", "控制计划"), file_row("cp2", "CP-2.xlsx", "控制计划")]
    projection = project_round(number=1, customer="UAES", **bundle(round, files))
    assert [check.category for check in projection.sheet.checks] == ["rule", "technical"]
    assert projection.findings["1-S1"] == (("cp1", "CP:11"), ("cp2", "CP:11"))
    assert projection.findings["1-S2"] == (("cp1", "CP:7"), ("cp1", "CP:9"))

    # 2. Two distinct Schema v2 point_ids on a shared cell are NOT false-merged even if their rendered prose matches.
    shared_cell = proof_source("ref", "A6", "空白")
    p_a = {
        "kind": "scope_defect",
        "point_id": "row-1",
        "merge_scope": "clause",
        "requirement": "写明频次",
        "observation": "频次未填",
        "rule_quote": "频次",
        "scope": {"total": 1, "checked": 1, "unread": []},
        "sources": [shared_cell],
    }
    p_b = {**p_a, "point_id": "row-2"}
    distinct_round = proved(
        frozen(
            [
                target("cp1", "控制计划", [("CP:1", "频次")]),
                target("cp2", "控制计划", [("CP:1", "频次")]),
                {"role": "reference", "file_version_id": "ref", "original_filename": "共用表.xlsx", "rule": None},
            ],
            [result("cp1", "CP:1", "NG", sources=[shared_cell], points=[p_a]), result("cp2", "CP:1", "NG", sources=[shared_cell], points=[p_b])],
        )
    )
    distinct_sheet = opinion(distinct_round, [*files, {"file": {"id": "ref", "original_filename": "共用表.xlsx"}, "match": None}])
    assert len(items(distinct_sheet)) == 2

    # 3. End-to-end kernel: N03:7 & N03:9 comparing one CP against a mismatched-part PFMEA merge into 1 supplier item.
    def make_xlsx(name, sheet_title, rows):
        wb = Workbook()
        wb.active.title = sheet_title
        for r in rows:
            wb.active.append(r)
        p = tmp_path / name
        wb.save(p)
        wb.close()
        return p

    cp_path = make_xlsx("cp.xlsx", "控制计划", [["零件号", "P-100"], ["零件/工序号", "工序名称/操作描述", "特殊特性分类", "评价测量技术"], ["10", "机加", "CC", "卡尺"]])
    pfmea_path = make_xlsx("pfmea.xlsx", "PFMEA", [["零件号", "P-200"], ["过程步骤", "特殊特性", "现行预防控制", "现行探测控制"], ["10 机加", "CC", "防错", "卡尺"]])
    pfmea_in = AuditInput(audit_id="pfmea", file_url=str(pfmea_path))
    batch = GroupContextInput(by_doc_type={"潜在过程失效模式及后果分析": [pfmea_in]}, by_audit_id={"pfmea": pfmea_in})
    r7 = clause_7(Original("cp", cp_path), batch)
    r9 = clause_9(Original("cp", cp_path), batch)
    nio_round = proved(
        frozen(
            [target("cp", "控制计划", [("N03:7", "分类一致"), ("N03:9", "措施一致")]), {"role": "reference", "file_version_id": "pfmea", "original_filename": "PFMEA.xlsx", "rule": None}],
            [
                result("cp", "N03:7", r7.status, sources=[s.model_dump(mode="json") for s in r7.proof.cited_sources()], points=[p.model_dump(mode="json") for p in r7.proof.proof_points()]),
                result("cp", "N03:9", r9.status, sources=[s.model_dump(mode="json") for s in r9.proof.cited_sources()], points=[p.model_dump(mode="json") for p in r9.proof.proof_points()]),
            ],
        )
    )
    nio_sheet = opinion(nio_round, [file_row("cp", "CP.xlsx", "控制计划"), {"file": {"id": "pfmea", "original_filename": "PFMEA.xlsx"}, "match": None}], customer="nio")
    assert len(items(nio_sheet)) == 1 and items(nio_sheet)[0].basis == "《控制计划》第 7 条；《控制计划》第 9 条"
