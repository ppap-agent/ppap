"""The opinion is a pure projection of a frozen round: who must act, where, on what basis, and since when."""

from copy import deepcopy

from product.opinion_sheet import GENERIC_FIX, LEAD, build_opinion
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


def opinion(round, files, required=(), *, number=1, previous=None, customer="UAES", **extra):
    return build_opinion(number=number, customer=customer, required_types=list(required), previous=previous, execution=round["execution"], **bundle(round, files), **extra)


def missing_field(fid, point_id, field, source):
    return {"point_id": point_id, "kind": "missing_required_field", "field": field, "sources": [source]}


def control_plan():
    a = "plan"
    return target(a, "控制计划", [("CP:1", "须写明件号"), ("CP:2", LONG), ("CP:3", "须有批准签字")])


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
    sheet = opinion(round, [file_row("plan", "控制计划.xlsx", "控制计划")], ["T11"])

    assert sheet.conclusion == "NG"
    first, second = sheet.supplier
    # The A-level clause comes first; without a verified action it keeps the checker's words and a generic fix.
    assert (first["severity"], first["problem"], first["fix"], first["location"], first["basis"]) == ("A", "检验频次写成每天，条款要求每班", GENERIC_FIX, "工作表「CP」D5", "《控制计划》第 2 条")
    # A verified action: the problem from its operands, the fix in its own words, nothing read back from prose.
    assert (second["severity"], second["problem"], second["fix"], second["location"]) == ("B", "缺少件号", "写明件号。", "工作表「CP」C12")
    assert sheet.counts == {"supplier": 2, "customer": 0, "technical": 0, "files": 1, "missing": 0}
    # One line per item, grouped by file; the conclusion is the field's alone and is never repeated here.
    assert sheet.summary == "PPAP 第 1 轮意见 · 需修改 2 处"
    assert sheet.markdown == (
        "**PPAP 第 1 轮意见 · 需修改 2 处**\n\n" + LEAD + "\n\n**控制计划：控制计划.xlsx**\n\n"
        "1）工作表「CP」D5：检验频次写成每天，条款要求每班 → 按依据条款修改后重新提交。（《控制计划》第 2 条）\n\n"
        "2）工作表「CP」C12：缺少件号 → 写明件号。（《控制计划》第 1 条）\n"
    )


def test_one_missing_document_across_files_is_one_item_under_the_missing_documents_with_every_basis():
    plan_cell, chart_block = cell("plan", "B2", "件号："), block("chart", 2, 3, "件号：")
    document = {"point_id": "pfmea", "kind": "missing_document", "document": "潜在过程失效模式及后果分析", "part_number": "L120-01", "checked_versions": ["plan", "chart"], "sources": []}
    round = frozen(
        [target("plan", "控制计划", [("CP:1", "须与 PFMEA 一致")]), target("chart", "过程流程图", [("PFD:1", "须与 PFMEA 一致")])],
        [
            result("plan", "CP:1", "NG", sources=[plan_cell], points=[dict(document), missing_field("plan", "part", "件号", plan_cell)], severity="B"),
            result("chart", "PFD:1", "NG", sources=[chart_block], points=[dict(document), missing_field("chart", "part", "件号", chart_block)], severity="A"),
        ],
    )
    sheet = opinion(round, [file_row("plan", "控制计划.xlsx", "控制计划"), file_row("chart", "过程流程图.pdf", "过程流程图")], ["T09", "T11"])

    # Groups follow the files' order; the same field in two files is two obligations (INV-05). A PDF is located to its page.
    *fields, supply = sheet.supplier
    expected = [("控制计划：控制计划.xlsx", "工作表「CP」B2", "缺少件号", 1), ("过程流程图：过程流程图.pdf", "第 2 页", "缺少件号", 2)]
    assert [(row["group"], row["location"], row["problem"], row["number"]) for row in fields] == expected
    # The same document for the same part is one obligation (INV-07), at its most urgent level (INV-08), with every basis (INV-09).
    assert (supply["group"], supply["file"], supply["severity"], supply["number"]) == ("缺少的文件", "控制计划.xlsx、过程流程图.pdf", "A", 3)
    assert supply["problem"] == "缺少零件号 L120-01 的《潜在过程失效模式及后果分析》"
    assert supply["fix"] == "补交。"
    assert supply["basis"] == "《控制计划》第 1 条；《过程流程图》第 1 条"
    # Numbering runs on across groups; each group's list starts at its own number.
    assert "**过程流程图：过程流程图.pdf**\n\n2）第 2 页：缺少件号" in sheet.markdown and "**缺少的文件**\n\n3）缺少零件号 L120-01" in sheet.markdown
    assert sheet.counts["files"] == 2 and sheet.summary == "PPAP 第 1 轮意见 · 需修改 3 处（改 2 处、补交 1 份文件）" and sheet.conclusion == "NG"


def test_a_required_type_nobody_submitted_is_listed_under_the_missing_documents_without_a_basis():
    round = frozen([target("plan", "控制计划", [("CP:1", "须写明件号")])], [result("plan", "CP:1", "PASS")])
    files = [
        file_row("plan", "控制计划.xlsx", "控制计划"),
        file_row("old", "旧版控制计划.xlsx", "控制计划", selection="removed", removal_reason="已从飞书文件夹移除"),
        file_row("pgqp", "PGQP1.xlsx", "E12", match={"state": "reference", "document_type": "E12"}),
        file_row("ir", "全功能检验报告.pdf", "全功能检验报告", match={"state": "unmatched", "document_type": "全功能检验报告"}),
    ]
    sheet = opinion(round, files, ["T11", "T10"])

    assert sheet.conclusion == "NG"
    (missing,) = sheet.supplier
    assert (missing["group"], missing["location"], missing["problem"], missing["fix"], missing["basis"]) == ("缺少的文件", "", "潜在过程失效模式及后果分析", "补交。", "")
    # Only files handed in count as files to fix; no file list is repeated in the opinion.
    assert sheet.markdown == "**PPAP 第 1 轮意见 · 需修改 1 处（补交 1 份文件）**\n\n" + LEAD + "\n\n**缺少的文件**\n\n1）潜在过程失效模式及后果分析 → 补交。\n"


def test_what_the_audit_cannot_decide_is_for_the_sqe_with_what_to_check_and_no_reasons_from_the_checker():
    signature, drawing = block("psw", 1, 4, "签字："), block("psw", 3, 1, "")
    unread = {"point_id": "sign", "kind": "unread", "scope": "签字栏", "reason": "扫描页模糊。", "sources": [signature]}
    question = {"file_version_id": "psw", "field": "签字", "prompt": "第 1 页签字栏是否有供应商负责人签字？", "answer_type": "boolean", "locator": {"kind": "pdf_page", "page": 1}}
    unclear = {"point_id": "color", "kind": "rule_underspecified", "rule_quote": "颜色相近", "question": "按哪一级色差判断？", "sources": [drawing]}
    clauses = [("PSW:1", "须有供应商负责人签字"), ("PSW:2", "外观颜色相近"), ("PSW:3", "须注明图纸版本"), ("PSW:4", "须写明重量")]
    round = frozen(
        [target("psw", "零件提交保证书", clauses)],
        [
            result("psw", "PSW:1", "UNABLE", sources=[signature], points=[unread], questions=[question]),
            result("psw", "PSW:2", "UNABLE", sources=[drawing], points=[unclear]),
            result("psw", "PSW:3", "UNABLE", suggestions="未能确认图纸版本是否为最新", sources=[drawing]),
            result("psw", "PSW:4", None),
        ],
    )
    sheet = opinion(round, [file_row("psw", "PSW.pdf", "零件提交保证书")], ["T17"])

    assert sheet.conclusion == "UNKNOWN" and sheet.supplier == []
    assert sheet.markdown == (
        "**PPAP 第 1 轮意见 · 无需修改**\n\n另有 4 项由 SQE 在审批时核对，你不用处理：\n\n"
        "- PSW.pdf 第 1 页：第 1 页签字栏是否有供应商负责人签字？\n"
        "- PSW.pdf 第 3 页：核对《零件提交保证书》第 2 条（外观颜色相近）\n"
        "- PSW.pdf 第 3 页：核对《零件提交保证书》第 3 条（须注明图纸版本）\n"
        "- PSW.pdf：核对《零件提交保证书》第 4 条（须写明重量）\n"
    )
    assert sheet.counts == {"supplier": 0, "customer": 4, "technical": 0, "files": 0, "missing": 0}


def test_a_check_ppap_could_not_finish_is_for_the_sqe_and_a_round_that_did_not_run_to_its_end_is_incomplete():
    clauses = [("CP:1", "须写明件号"), ("CP:2", "须有批准签字")]
    partial = frozen([target("plan", "控制计划", clauses)], [result("plan", "CP:1", "PASS"), result("plan", "CP:2", "ERR")])
    sheet = opinion(partial, [file_row("plan", "控制计划.xlsx", "控制计划")], ["T11"])
    # One check that did not finish in a round that ran to its end: never a pass, never the supplier's.
    assert (sheet.conclusion, sheet.supplier) == ("UNKNOWN", [])
    assert sheet.customer == [{"file": "控制计划.xlsx", "location": "", "check": "《控制计划》第 2 条，这一项需要 SQE 核对"}]
    assert sheet.markdown.endswith("另有 1 项由 SQE 在审批时核对，你不用处理：\n\n- 控制计划.xlsx：《控制计划》第 2 条，这一项需要 SQE 核对\n")
    assert sheet.counts["technical"] == 1

    with_ng = frozen([target("plan", "控制计划", clauses)], [result("plan", "CP:1", "NG", suggestions="件号为空"), result("plan", "CP:2", "ERR")])
    assert opinion(with_ng, [file_row("plan", "控制计划.xlsx", "控制计划")], ["T11"]).conclusion == "NG"

    # A round that did not run to its end has no conclusion, whatever it found: the supplier submits again.
    for findings in ([], [result("plan", "CP:1", "NG", suggestions="件号为空")]):
        whole = opinion(frozen([target("plan", "控制计划", clauses)], findings, execution="failed"), [file_row("plan", "控制计划.xlsx", "控制计划")], ["T11"])
        assert whole.conclusion == "INCOMPLETE" and whole.summary == "PPAP 第 1 轮没有审完，请重新提交预审"
        assert whole.markdown == "**PPAP 第 1 轮没有审完，请重新提交预审**\n\n没有审完的文件：控制计划.xlsx。\n"


def test_everything_settled_and_submitted_is_a_pass():
    round = frozen(
        [target("plan", "控制计划", [("CP:1", "须写明件号")]), target("chart", "过程流程图", [("PFD:1", "须有工序号"), ("PFD:2", "仅适用于外协")])],
        [result("plan", "CP:1", "PASS"), result("chart", "PFD:1", "PASS"), result("chart", "PFD:2", "NA")],
    )
    sheet = opinion(round, [file_row("plan", "控制计划.xlsx", "控制计划"), file_row("chart", "过程流程图.pdf", "过程流程图")], ["T09", "T11"])
    assert (sheet.conclusion, sheet.supplier, sheet.customer) == ("PASS", [], [])
    assert sheet.markdown == "**PPAP 第 1 轮意见 · 无需修改**\n"


def test_an_item_the_previous_round_raised_already_says_so_by_type_and_clause_where_each_round_has_one_document():
    clauses = [("CP:1", "须写明件号"), ("CP:2", "须有批准签字"), ("CP:3", "须写明检验频次")]
    fmea = [("PF:1", "须列出失效模式")]
    before = frozen(
        [target("plan-1", "控制计划", clauses), target("fmea-1", "潜在过程失效模式及后果分析", fmea), target("fmea-2", "潜在过程失效模式及后果分析", fmea)],
        [
            result("plan-1", "CP:1", "NG", suggestions="件号为空"),
            result("plan-1", "CP:2", "NG", suggestions="无签字"),
            result("plan-1", "CP:3", "PASS"),
            result("fmea-1", "PF:1", "NG", suggestions="失效模式为空"),
            result("fmea-2", "PF:1", "PASS"),
        ],
    )
    before_files = [file_row("plan-1", "控制计划.xlsx", "控制计划"), file_row("fmea-1", "PFMEA-1.xlsx", "PFMEA"), file_row("fmea-2", "PFMEA-2.xlsx", "PFMEA")]
    required = ["T09", "T10", "T11", "T12"]
    previous = {**bundle(before, before_files), "required_types": required}
    now = frozen(
        [target("plan-2", "控制计划", clauses), target("chart-2", "过程流程图", [("PFD:1", "须有工序号")]), target("fmea-3", "潜在过程失效模式及后果分析", fmea)],
        [
            result("plan-2", "CP:1", "NG", suggestions="件号为空"),
            result("plan-2", "CP:2", "PASS"),
            result("plan-2", "CP:3", "NG", suggestions="未写检验频次"),
            result("chart-2", "PFD:1", "PASS"),
            result("fmea-3", "PF:1", "NG", suggestions="失效模式为空"),
        ],
    )
    files = [file_row("plan-2", "控制计划.xlsx", "控制计划"), file_row("chart-2", "过程流程图.pdf", "过程流程图"), file_row("fmea-3", "PFMEA.xlsx", "PFMEA")]
    sheet = opinion(now, files, required, number=2, previous=previous)

    # CP:1 is still NG; CP:3 is new; one FMEA now against two before cannot be paired; 过程特殊特性清单 is still missing.
    plan, fmea = "控制计划：控制计划.xlsx", "潜在过程失效模式及后果分析：PFMEA.xlsx"
    assert [(row["group"], row["change"]) for row in sheet.supplier] == [(plan, "unchanged"), (plan, "new"), (fmea, "uncomparable"), ("缺少的文件", "unchanged")]
    assert sheet.summary == "PPAP 第 2 轮意见 · 需修改 4 处（改 3 处、补交 1 份文件）"
    assert "1）件号为空 → 按依据条款修改后重新提交。（《控制计划》第 1 条）〔上一轮已提出〕" in sheet.markdown
    assert sheet.markdown.count("〔上一轮已提出〕") == 2

    # A clause whose wording changed is no longer the same requirement.
    changed = deepcopy(previous)
    changed["round_inputs"][0]["rule"]["body"]["rules"][2]["rule_to_check"] = "须写明检验频次和检验方法"
    for check in changed["audits"]["plan-1"]["checks"]:
        if check["rule_item"]["id"] == "CP:3":
            check["rule_item"]["rule_to_check"] = "须写明检验频次和检验方法"
    rows = opinion(now, files, required, number=2, previous=changed).supplier
    assert [row["change"] for row in rows] == ["unchanged", "uncomparable", "uncomparable", "unchanged"]

    first = opinion(now, files, required, number=1)
    assert "〔上一轮已提出〕" not in first.markdown and all(row["change"] is None for row in first.supplier)


def test_text_from_originals_and_checkers_cannot_become_a_link_mention_html_or_another_line():
    hostile = "A|B `code` <img src=x onerror=alert(1)> @所有人 [点我](https://evil.example/x) www.evil.example\n1. 新行 <!-- mention:{} -->"
    name = "控制计划|v2 <b>@张三</b>.xlsx"
    round = frozen([target("plan", "控制计划", [("CP:1", "须写明件号 <u>[见附录]</u>")])], [result("plan", "CP:1", "NG", suggestions=hostile, sources=[cell("plan", "C3")])])
    sheet = opinion(round, [file_row("plan", name, "控制计划")], ["T11"])

    title, *body = sheet.markdown.splitlines()
    assert title == "**PPAP 第 1 轮意见 · 需修改 1 处**" and [line for line in body if line] == [
        LEAD,
        "**控制计划：控制计划｜v2 ＜b＞＠张三＜/b＞.xlsx**",
        "1）工作表「CP」C3：A｜B ｀code｀ ＜img src=x onerror=alert(1)＞ ＠所有人 ［点我］(https：//evil.example/x) www．evil.example 1. 新行 ＜!-- mention:{} --＞"
        " → 按依据条款修改后重新提交。（《控制计划》第 1 条）",
    ]
    # The rows keep the text as written, on one line.
    assert sheet.supplier[0]["problem"] == hostile.replace("\n", " ") and sheet.supplier[0]["file"] == name


def test_the_same_input_gives_the_same_text_and_a_text_too_long_drops_the_last_items_of_the_longest_group():
    plan = target("plan", "控制计划", [(f"CP:{index}", f"第 {index} 项要求") for index in range(1, 61)])
    psw = target("psw", "零件提交保证书", [("PSW:1", "须有签字"), ("PSW:2", "须写明重量")])
    findings = [result("plan", f"CP:{index}", "NG", suggestions="检验频次与流程图不一致。" * 6, sources=[cell("plan", f"C{index}")]) for index in range(1, 61)]
    findings += [result("psw", "PSW:1", "NG", suggestions="签字栏为空"), result("psw", "PSW:2", "UNABLE", suggestions="重量看不清")]
    round = frozen([plan, psw], findings)
    files = [file_row("plan", "控制计划.xlsx", "控制计划"), file_row("psw", "PSW.pdf", "零件提交保证书")]
    whole = opinion(round, files, ["T11", "T17"])
    assert opinion(deepcopy(round), deepcopy(files), ["T17", "T11"]) == whole

    short = opinion(round, files, ["T11", "T17"], limit=3000)
    assert len(short.markdown) <= 3000 < len(whole.markdown)
    assert short.markdown.startswith("**PPAP 第 1 轮意见 · 需修改 61 处**\n") and short.counts == whole.counts
    listed = [line for line in short.markdown.splitlines() if line[:1].isdigit()]
    unlisted = int(short.markdown.split("另有 ", 1)[1].split(" 处未列出", 1)[0])
    assert len(listed) + unlisted == 61 and "改好其余各处后重新提交预审可看到。" in short.markdown
    # The longest group lost its last items; the shorter one and the SQE's item stand, numbered on.
    assert listed[-1].startswith(f"{len(listed)}）签字栏为空") and "- PSW.pdf：核对《零件提交保证书》第 2 条（须写明重量）" in short.markdown


def test_a_finding_that_only_waits_on_another_files_fix_is_named_on_that_item_not_listed_again():
    span = cell("plan", "A2", "件号：")
    owner = missing_field("plan", "part", "件号", span)
    waits = {"point_id": "pair", "kind": "blocked_by", "dependency_clause_id": "CP:1", "dependency_point_id": "part", "sources": [span]}
    round = frozen(
        [target("plan", "控制计划", [("CP:1", "须写明件号")]), target("msa", "测量系统分析评价", [("MSA:2", "按件号与控制计划比对")])],
        [result("plan", "CP:1", "NG", sources=[span], points=[owner], severity="B"), result("msa", "MSA:2", "UNABLE", sources=[span], points=[waits])],
    )
    sheet = opinion(round, [file_row("plan", "控制计划.xlsx", "控制计划"), file_row("msa", "MSA.xlsx", "测量系统分析评价")], ["T07", "T11"])

    (row,) = sheet.supplier
    assert row["fix"] == "写明件号。改好后将一并重新核对《测量系统分析评价》第 2 条。"
    assert sheet.customer == [] and sheet.conclusion == "NG"


def test_a_clause_settled_by_a_confirmed_original_fact_reads_as_that_confirmation():
    round = frozen([target("psw", "零件提交保证书", [("PSW:1", "须有供应商负责人签字")])], [result("psw", "PSW:1", "UNABLE", suggestions="签字栏为扫描件，未能读出", sources=[block("psw", 1)])])
    confirmed = {"status": "NG", "suggestions": "人工确认原件存在不满足项：签字栏为空", "confirmed_by": "SQE", "confirmed_at": "2026-12-10T00:00:00Z", "sources": []}
    round["fact_results"] = {"psw:rule:PSW:1": confirmed}
    sheet = opinion(round, [file_row("psw", "PSW.pdf", "零件提交保证书")], ["T17"])
    assert sheet.conclusion == "NG" and sheet.customer == []
    assert [(row["problem"], row["location"]) for row in sheet.supplier] == [("人工确认原件存在不满足项：签字栏为空", "第 1 页")]


def test_a_failed_condition_or_two_values_that_disagree_say_each_thing_once():
    stamp, left, right = block("flow", 1), cell("flow", "B2", "A01", sheet="封面"), cell("flow", "B9", "A02", sheet="封面")
    clauses = [("PFD:3", "原件上有可辨识的受控章"), ("PFD:5", "封面与页脚版本一致")]
    condition = {"point_id": "stamp", "kind": "condition_failed", "requirement": "原件上有可辨识的受控章。", "observation": "已逐页查看原件全部1页，未见受控章。", "sources": [stamp]}
    mismatch = {"point_id": "version", "kind": "mismatch", "field": "版本", "expected": "A01", "actual": "A02", "expected_role": "封面", "actual_role": "页脚", "sources": [left, right]}
    round = frozen(
        [target("flow", "过程流程图", clauses)],
        [result("flow", "PFD:3", "NG", sources=[stamp], points=[condition]), result("flow", "PFD:5", "NG", sources=[left, right], points=[mismatch])],
    )
    stamp_row, version_row = opinion(round, [file_row("flow", "流程图.pdf", "过程流程图")]).supplier

    # The problem is what the original shows; the fix is what to make true. No requirement restated, no doubled stop.
    assert (stamp_row["problem"], stamp_row["fix"]) == ("已逐页查看原件全部1页，未见受控章", "需要：原件上有可辨识的受控章。")
    assert (version_row["problem"], version_row["fix"]) == ("版本不一致：封面为「A01」，页脚为「A02」", "核对封面和页脚，改成一致。")


def test_a_later_round_says_how_many_of_the_previous_rounds_items_are_fixed_and_which_files_to_change():
    clauses = [("CP:1", "须写明件号"), ("CP:2", "须有批准签字")]
    before = frozen([target("plan-1", "控制计划", clauses)], [result("plan-1", "CP:1", "NG", suggestions="件号为空"), result("plan-1", "CP:2", "NG", suggestions="无签字")])
    previous = bundle(before, [file_row("plan-1", "控制计划.xlsx", "控制计划")])
    now = frozen([target("plan-2", "控制计划", clauses)], [result("plan-2", "CP:1", "NG", suggestions="件号为空"), result("plan-2", "CP:2", "PASS")])
    sheet = opinion(now, [file_row("plan-2", "控制计划.xlsx", "控制计划")], number=2, previous=previous)
    assert sheet.markdown.split("\n\n")[1:3] == ["上一轮提出的 2 处，已改好 1 处。", LEAD]
    assert sheet.fix_files == ("plan-2",)

    still = frozen([target("plan-2", "控制计划", clauses)], [result("plan-2", "CP:1", "NG", suggestions="件号为空"), result("plan-2", "CP:2", "NG", suggestions="无签字")])
    assert "上一轮提出的 2 处都还没有改好。" in opinion(still, [file_row("plan-2", "控制计划.xlsx", "控制计划")], number=2, previous=previous).markdown
    done = frozen([target("plan-2", "控制计划", clauses)], [result("plan-2", "CP:1", "PASS"), result("plan-2", "CP:2", "PASS")])
    passed = opinion(done, [file_row("plan-2", "控制计划.xlsx", "控制计划")], number=2, previous=previous)
    assert passed.markdown == "**PPAP 第 2 轮意见 · 无需修改**\n\n上一轮提出的 2 处都已改好。\n" and passed.fix_files == ()


def test_a_value_out_of_range_states_the_limits_and_file_names_stay_searchable():
    point = {"point_id": "hole", "kind": "out_of_range", "rule_quote": "孔径≤10.1 mm", "field": "孔径", "value": "10.2", "unit": "mm", "upper": "10.1", "upper_inclusive": True}
    point["sources"] = [cell("pce", "D9")]
    round = frozen([target("pce", "初始过程能力研究", [("PCE:1", "孔径≤10.1 mm")])], [result("pce", "PCE:1", "NG", sources=[cell("pce", "D9")], points=[point])])
    sheet = opinion(round, [file_row("pce", "PCE_v2_final.xlsx", "初始过程能力研究")])
    (row,) = sheet.supplier
    assert (row["problem"], row["fix"]) == ("孔径为 10.2 mm，条款要求≤ 10.1 mm", "核对后改正。")
    # Feishu Project leaves an underscore inside a word alone; one at a word's edge would start emphasis.
    assert "：PCE_v2_final.xlsx**" in sheet.markdown and "＿" not in sheet.markdown


def test_a_previous_round_that_did_not_finish_listed_nothing_so_nothing_compares_with_it():
    clauses = [("CP:1", "须写明件号")]
    before = frozen([target("plan-1", "控制计划", clauses)], [result("plan-1", "CP:1", "NG", suggestions="件号为空")], execution="failed")
    previous = {**bundle(before, [file_row("plan-1", "控制计划.xlsx", "控制计划")]), "required_types": ["T09", "T11"], "execution": "failed"}
    now = frozen([target("plan-2", "控制计划", clauses)], [result("plan-2", "CP:1", "NG", suggestions="件号为空")])
    sheet = opinion(now, [file_row("plan-2", "控制计划.xlsx", "控制计划")], ["T09", "T11"], number=2, previous=previous)
    assert "上一轮" not in sheet.markdown and all(row["change"] is None for row in sheet.supplier)
