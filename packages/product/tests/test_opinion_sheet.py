"""The opinion sheet is a pure projection of a frozen round: who must act, where, on what basis, and since when."""

import re
from copy import deepcopy
from io import BytesIO
from zipfile import ZipFile

from openpyxl import load_workbook
from product.opinion_sheet import BASIS_CHARS, GENERIC_FIX, build_opinion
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


def opinion(round, files, required=(), *, number=1, previous=None, customer="UAES"):
    return build_opinion(number=number, customer=customer, required_types=list(required), previous=previous, **bundle(round, files))


def missing_field(fid, point_id, field, source):
    return {"point_id": point_id, "kind": "missing_required_field", "field": field, "sources": [source]}


def table(markdown, title):
    """The body rows of one Markdown section, split into cells."""
    section = markdown.split(f"### {title}\n", 1)[1].split("\n### ", 1)[0]
    rows = [line for line in section.splitlines() if line.startswith("|")][2:]
    return [[value.strip() for value in line.strip("|").split(" | ")] for line in rows]


def sheet_rows(data):
    sheet = load_workbook(BytesIO(data)).active
    return [[value for value in row] for row in sheet.iter_rows(values_only=True)]


def section(rows, title):
    """The data rows under one section title of the workbook, up to the next blank row."""
    start = next(index for index, row in enumerate(rows) if row[0] == title)
    body = []
    for row in rows[start + 2 :]:
        if row[0] is None:
            break
        body.append([value for value in row if value is not None])
    return body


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
    assert (first["severity"], first["problem"], first["fix"], first["location"]) == ("A", "检验频次写成每天，条款要求每班", GENERIC_FIX, "工作表「CP」D5")
    assert first["basis"] == f"《控制计划》第 2 条：{LONG}"
    # A verified action: the problem from its operands, the fix in its own words, nothing read back from prose.
    assert (second["severity"], second["problem"], second["fix"], second["location"]) == ("B", "缺少件号", "在所示原件位置写明件号。", "工作表「CP」C12")
    assert sheet.counts == {"required": 1, "submitted": 1, "supplier": 2, "customer": 0, "technical": 0, "resolved": 0, "new": 0, "unchanged": 0, "uncomparable": 0}
    assert sheet.files == [{"required": "控制计划", "file": "控制计划.xlsx", "result": "不符合"}]
    assert sheet.summary == "第 1 轮：应交 1 份，已交 1 份；需修改 2 处，需客户判断 0 处。"
    # Markdown cuts the clause text; the workbook keeps it whole.
    basis = table(sheet.markdown, "需要供应商处理")[0][5]
    assert basis.endswith("…") and LONG[:BASIS_CHARS] in basis and LONG not in basis
    assert "PPAP 未能完成的检查" not in sheet.markdown and "没有需要客户判断的项。" in sheet.markdown


def test_one_missing_document_across_files_is_one_row_with_every_basis_and_the_highest_level():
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

    supply, *fields = sheet.supplier
    # The same document for the same part is one obligation (INV-07), at its most urgent level (INV-08), with every basis (INV-09).
    assert supply["file"] == "控制计划.xlsx；过程流程图.pdf" and supply["severity"] == "A"
    assert supply["problem"] == "缺少零件号 L120-01 的《潜在过程失效模式及后果分析》"
    assert supply["fix"].startswith("补交零件号 L120-01 的《潜在过程失效模式及后果分析》。")
    assert supply["basis"] == "《控制计划》第 1 条：须与 PFMEA 一致；《过程流程图》第 1 条：须与 PFMEA 一致"
    # The same field in two files is two obligations (INV-05). A PDF is located to its page only.
    assert [(row["file"], row["location"], row["problem"]) for row in fields] == [("过程流程图.pdf", "第 2 页", "缺少件号"), ("控制计划.xlsx", "工作表「CP」B2", "缺少件号")]
    assert sheet.counts["supplier"] == 3 and sheet.conclusion == "NG"


def test_a_required_type_nobody_submitted_is_the_first_supplier_item_and_every_file_is_listed():
    round = frozen([target("plan", "控制计划", [("CP:1", "须写明件号")])], [result("plan", "CP:1", "PASS")])
    files = [
        file_row("plan", "控制计划.xlsx", "控制计划"),
        file_row("old", "旧版控制计划.xlsx", "控制计划", selection="removed", removal_reason="已从飞书文件夹移除"),
        file_row("pgqp", "PGQP1.xlsx", "E12", match={"state": "reference", "document_type": "E12"}),
        file_row("ir", "全功能检验报告.pdf", "全功能检验报告", match={"state": "unmatched", "document_type": "全功能检验报告"}),
        file_row("misc", "说明.docx", "其他", match={"state": "unmatched", "document_type": None}),
    ]
    sheet = opinion(round, files, ["T11", "T10"])

    assert sheet.conclusion == "NG"
    (missing,) = sheet.supplier
    assert (missing["file"], missing["location"], missing["problem"], missing["fix"]) == ("潜在过程失效模式及后果分析", "—", "未提交", "补交《潜在过程失效模式及后果分析》。")
    assert (sheet.counts["required"], sheet.counts["submitted"]) == (2, 1)
    assert sheet.summary.startswith("第 1 轮：应交 2 份，已交 1 份；需修改 1 处")
    assert [(row["required"], row["file"], row["result"]) for row in sheet.files] == [
        ("潜在过程失效模式及后果分析", "—", "未提交"),
        ("控制计划", "控制计划.xlsx", "符合"),
        ("—", "旧版控制计划.xlsx", "已从飞书文件夹移除"),
        ("—", "PGQP1.xlsx", "作为比对资料，未单独审核"),
        ("—", "全功能检验报告.pdf", "不是应交文件类型，未审核"),
        ("—", "说明.docx", "未能识别文件类型，未审核"),
    ]


def test_what_the_machine_cannot_decide_goes_to_the_customer_with_why_and_what_to_check():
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
    assert [(row["location"], row["reason"], row["check"]) for row in sheet.customer] == [
        ("第 1 页", "未能读出签字栏：扫描页模糊。", "第 1 页签字栏是否有供应商负责人签字？"),
        ("第 3 页", "条款写法需要澄清：按哪一级色差判断？", "《零件提交保证书》第 2 条：外观颜色相近"),
        ("第 3 页", "未能确认图纸版本是否为最新", "《零件提交保证书》第 3 条：须注明图纸版本"),
        ("—", "未登记检查程序，暂未检查。", "《零件提交保证书》第 4 条：须写明重量"),
    ]
    assert sheet.files[0]["result"] == "待审核"
    assert "没有需要供应商修改的地方。" in sheet.markdown and len(table(sheet.markdown, "需要客户判断")) == 4


def test_a_check_ppap_could_not_finish_is_never_a_pass_and_never_a_supplier_item():
    clauses = [("CP:1", "须写明件号"), ("CP:2", "须有批准签字")]
    partial = frozen([target("plan", "控制计划", clauses)], [result("plan", "CP:1", "PASS"), result("plan", "CP:2", "ERR")])
    sheet = opinion(partial, [file_row("plan", "控制计划.xlsx", "控制计划")], ["T11"])
    assert (sheet.conclusion, sheet.supplier, sheet.customer) == ("UNKNOWN", [], [])
    assert sheet.technical == [{"number": 1, "file": "控制计划.xlsx", "note": "检查没有完成；《控制计划》第 2 条：须有批准签字"}]
    assert sheet.summary.endswith("另有 1 项检查 PPAP 未能完成，不需要修改文件。")
    assert "### PPAP 未能完成的检查" in sheet.markdown and "不需要修改文件" in sheet.markdown
    assert sheet.files[0]["result"] == "审核出错"

    failed = frozen([target("plan", "控制计划", clauses)], [], execution="failed")
    whole = opinion(failed, [file_row("plan", "控制计划.xlsx", "控制计划")], ["T11"])
    assert whole.conclusion == "UNKNOWN" and [row["note"] for row in whole.technical] == ["这份文件的检查没有完成。"]

    with_ng = frozen([target("plan", "控制计划", clauses)], [result("plan", "CP:1", "NG", suggestions="件号为空"), result("plan", "CP:2", "ERR")])
    assert opinion(with_ng, [file_row("plan", "控制计划.xlsx", "控制计划")], ["T11"]).conclusion == "NG"


def test_everything_settled_and_submitted_is_a_pass():
    round = frozen(
        [target("plan", "控制计划", [("CP:1", "须写明件号")]), target("chart", "过程流程图", [("PFD:1", "须有工序号"), ("PFD:2", "仅适用于外协")])],
        [result("plan", "CP:1", "PASS"), result("chart", "PFD:1", "PASS"), result("chart", "PFD:2", "NA")],
    )
    sheet = opinion(round, [file_row("plan", "控制计划.xlsx", "控制计划"), file_row("chart", "过程流程图.pdf", "过程流程图")], ["T09", "T11"])
    assert sheet.conclusion == "PASS"
    assert (sheet.supplier, sheet.customer, sheet.technical) == ([], [], [])
    assert sheet.summary == "第 1 轮：应交 2 份，已交 2 份；需修改 0 处，需客户判断 0 处。"
    assert [row["result"] for row in sheet.files] == ["符合", "符合"]
    assert "结论：**符合**" in sheet.markdown and "PPAP 未能完成的检查" not in sheet.markdown


def test_comparison_with_the_previous_round_is_by_type_and_clause_where_each_round_has_one_document():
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

    # 过程特殊特性清单 is still missing; CP:1 is still NG; CP:3 is new; one FMEA now against two before cannot be paired.
    assert [(row["file"], row["change"]) for row in sheet.supplier] == [("过程特殊特性清单", "unchanged"), ("控制计划.xlsx", "unchanged"), ("控制计划.xlsx", "new"), ("PFMEA.xlsx", "uncomparable")]
    # CP:2 now passes and the missing flow chart was submitted: resolved. The two-FMEA clause is still open, counted once.
    assert {key: sheet.counts[key] for key in ("resolved", "new", "unchanged", "uncomparable")} == {"resolved": 2, "new": 1, "unchanged": 2, "uncomparable": 1}
    assert sheet.summary == "第 2 轮：应交 4 份，已交 3 份；需修改 4 处，需客户判断 0 处。比上一轮：已解决 2 处，新增 1 处，仍未改 2 处。另有 1 处无法与上一轮对照。"

    # A clause whose wording changed is no longer the same requirement.
    changed = deepcopy(previous)
    changed["round_inputs"][0]["rule"]["body"]["rules"][2]["rule_to_check"] = "须写明检验频次和检验方法"
    for check in changed["audits"]["plan-1"]["checks"]:
        if check["rule_item"]["id"] == "CP:3":
            check["rule_item"]["rule_to_check"] = "须写明检验频次和检验方法"
    rows = opinion(now, files, required, number=2, previous=changed).supplier
    assert [row["change"] for row in rows] == ["unchanged", "unchanged", "uncomparable", "uncomparable"]

    first = opinion(now, files, required, number=1)
    assert "比上一轮" not in first.summary and all(row["change"] is None for row in first.supplier)


def test_text_from_originals_and_checkers_cannot_become_a_link_mention_html_or_a_broken_cell():
    hostile = "A|B `code` <img src=x onerror=alert(1)> @所有人 [点我](https://evil.example/x) www.evil.example\n| --- | 新行 <!-- mention:{} -->"
    name = "控制计划|v2 <b>@张三</b>.xlsx"
    round = frozen([target("plan", "控制计划", [("CP:1", "须写明件号 <u>[见附录]</u>")])], [result("plan", "CP:1", "NG", suggestions=hostile, sources=[cell("plan", "C3")])])
    sheet = opinion(round, [file_row("plan", name, "控制计划")], ["T11"])

    for title, width in (("需要供应商处理", 6), ("文件清单", 3)):
        for row in table(sheet.markdown, title):
            assert len(row) == width
    body = sheet.markdown.split("### 需要供应商处理", 1)[1]
    for raw in ("<", ">", "`", "@", "[", "]", "://", "www.", "\n| --- | 新行"):
        assert raw not in body.replace("|---|", "")
    assert "A｜B ｀code｀ ＜img src=x onerror=alert(1)＞ ＠所有人 ［点我］(https：//evil.example/x) www．evil.example ｜ --- ｜ 新行" in body
    # The workbook keeps the text as written, on one line, and a formula-like text stays text.
    assert sheet.supplier[0]["problem"] == hostile.replace("\n", " ")
    assert sheet.supplier[0]["file"] == name


def test_workbook_has_the_same_sections_and_rows_and_the_same_input_gives_the_same_bytes():
    formula = '=HYPERLINK("https://evil.example","点此")'
    round = frozen(
        [control_plan()],
        [
            result("plan", "CP:1", "NG", suggestions=formula, sources=[cell("plan", "C12")], severity="B"),
            result("plan", "CP:2", "UNABLE", suggestions="未能读取检验频次", sources=[cell("plan", "D5")]),
            result("plan", "CP:3", "ERR"),
        ],
    )
    files = [file_row("plan", "控制计划.xlsx", "控制计划")]
    sheet = opinion(round, files, ["T11", "T12"])
    rows = sheet_rows(sheet.xlsx)

    assert rows[0][0] == sheet.summary and rows[1][0] == "结论：不符合"
    assert section(rows, "需要供应商处理") == [[row["number"], row["file"], row["location"], row["problem"], row["fix"], row["basis"]] for row in sheet.supplier]
    assert section(rows, "需要客户判断")[1:] == [[row["number"], row["file"], row["location"], row["reason"], row["check"]] for row in sheet.customer]
    assert section(rows, "PPAP 未能完成的检查")[1:] == [[row["number"], row["file"], row["note"]] for row in sheet.technical]
    assert section(rows, "文件清单") == [[row["required"], row["file"], row["result"]] for row in sheet.files]
    assert f"《控制计划》第 2 条：{LONG}" in [row["check"] for row in sheet.customer]
    workbook = load_workbook(BytesIO(sheet.xlsx))
    (formula_cell,) = [cell for row in workbook.active.iter_rows() for cell in row if cell.value == formula]
    assert formula_cell.data_type == "s"

    again = opinion(deepcopy(round), deepcopy(files), ["T12", "T11"])
    assert (again.markdown, again.xlsx, again.supplier, again.customer, again.files) == (sheet.markdown, sheet.xlsx, sheet.supplier, sheet.customer, sheet.files)
    with ZipFile(BytesIO(sheet.xlsx)) as archive:
        assert {info.date_time for info in archive.infolist()} == {(1980, 1, 1, 0, 0, 0)}
        assert re.findall(r"<dcterms:modified[^>]*>([^<]+)<", archive.read("docProps/core.xml").decode()) == ["2000-01-01T00:00:00Z"]


def test_a_finding_that_only_waits_on_another_files_fix_is_named_on_that_row_not_listed_again():
    span = cell("plan", "A2", "件号：")
    owner = missing_field("plan", "part", "件号", span)
    waits = {"point_id": "pair", "kind": "blocked_by", "dependency_clause_id": "CP:1", "dependency_point_id": "part", "sources": [span]}
    round = frozen(
        [target("plan", "控制计划", [("CP:1", "须写明件号")]), target("msa", "测量系统分析评价", [("MSA:2", "按件号与控制计划比对")])],
        [result("plan", "CP:1", "NG", sources=[span], points=[owner], severity="B"), result("msa", "MSA:2", "UNABLE", sources=[span], points=[waits])],
    )
    sheet = opinion(round, [file_row("plan", "控制计划.xlsx", "控制计划"), file_row("msa", "MSA.xlsx", "测量系统分析评价")], ["T07", "T11"])

    (row,) = sheet.supplier
    assert row["fix"] == "在所示原件位置写明件号。改好后将一并重新核对《测量系统分析评价》第 2 条"
    assert sheet.customer == [] and sheet.conclusion == "NG"
    assert [entry["result"] for entry in sheet.files] == ["待审核", "不符合"]


def test_a_clause_settled_by_a_confirmed_original_fact_reads_as_that_confirmation():
    round = frozen([target("psw", "零件提交保证书", [("PSW:1", "须有供应商负责人签字")])], [result("psw", "PSW:1", "UNABLE", suggestions="签字栏为扫描件，未能读出", sources=[block("psw", 1)])])
    confirmed = {"status": "NG", "suggestions": "人工确认原件存在不满足项：签字栏为空", "confirmed_by": "SQE", "confirmed_at": "2026-12-10T00:00:00Z", "sources": []}
    round["fact_results"] = {"psw:rule:PSW:1": confirmed}
    sheet = opinion(round, [file_row("psw", "PSW.pdf", "零件提交保证书")], ["T17"])
    assert sheet.conclusion == "NG" and sheet.customer == []
    assert [(row["problem"], row["location"]) for row in sheet.supplier] == [("人工确认原件存在不满足项：签字栏为空", "第 1 页")]
