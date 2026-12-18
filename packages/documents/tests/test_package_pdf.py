"""The package report PDF renders one frozen package_input: its conclusion and what is missing, each file, the problems."""

import re
from copy import deepcopy

import pymupdf
from documents.package_pdf import numbers_text, render_package_report_pdf

CHAPTERS = ("一、整包结论与缺失", "二、逐文件结果", "三、问题简表", "四、问题明细")
PLAN, CHART, DRAWING = "1f0c6a2e-0000-4000-8000-00000000a001", "1f0c6a2e-0000-4000-8000-00000000a002", "1f0c6a2e-0000-4000-8000-00000000a004"
PGQP = "缺少零件号 L120-01 的《采购件质量计划（PGQP1）》（《控制计划》要用到；控制计划.xlsx 写的零件号是 L120-01）"
# The body's right edge: page width less the right margin.
RIGHT = 595 - 51


def identity(*values, unread=0):
    return {"values": [{"value": value, "files": files} for value, files in values], "unread": unread}


def package():
    """#366: the control plan's CP:7 and CP:8 both need one PGQP1; one document to hand in, two findings."""
    clause = {
        "level": "A",
        "title": "采购件特性",
        "text": "控制计划须覆盖采购件质量计划的特性",
        "fix": None,
        "checks": [],
        "rows": [{"number": "1-1", "problem": PGQP, "fix": "补交。", "location": ""}],
    }
    return {
        "version": 1,
        "filename": "T2026121400001-整包审核报告.pdf",
        "task_number": "T2026121400001",
        "round_number": 1,
        "execution": "completed",
        "meego": False,
        "backfilled": False,
        "conclusion": "NG",
        "audited_at": "2026-12-14T02:00:00+00:00",
        "generated_at": "2026-12-14T02:05:00+00:00",
        "rule_group": "联电科技/UAES",
        "recognition": {
            "customer": identity(("联电", 2)),
            "project": identity(("项目A", 2)),
            "model": identity(unread=2),
            "part_number": identity(("L120-01", 2)),
            "part": identity(("支架", 2)),
        },
        "scope": {"targets": 2, "references": 1},
        "counts": {"findings": 3, "fixes": 1, "missing": 1, "checks": 1},
        "missing": {
            "documents": [{"number": "1-1", "problem": PGQP, "fix": "补交。"}],
            "not_submitted": [{"name": "说明.docx", "stage": "uploaded", "reason": "不属于本次提交的文件类型"}, {"name": "图纸.pdf", "stage": "uploaded", "reason": "比对资料，不单独审核"}],
            "no_result": [],
            "absent_types": {"version": "V3.33", "types": [{"code": "T17", "name": "零件提交保证书"}, {"code": "E01", "name": "初始样品检验报告"}]},
            "pending": 1,
        },
        "previous": None,
        "files": [
            {
                "file_version_id": PLAN,
                "name": "控制计划.xlsx",
                "type": "控制计划",
                "role": "target",
                "conclusion": "NG",
                "rating": "不通过",
                "ng": 2,
                "pending": 0,
                "facts": False,
                "differs": False,
                "report": {"filename": "控制计划.xlsx-审核报告.pdf", "reason": None},
            },
            {
                "file_version_id": CHART,
                "name": "过程流程图.pdf",
                "type": "过程流程图",
                "role": "target",
                "conclusion": "NG",
                "rating": "有条件通过",
                "ng": 1,
                "pending": 1,
                "facts": False,
                "differs": False,
                "report": {"filename": "过程流程图.pdf-审核报告.pdf", "reason": None},
            },
            {
                "file_version_id": DRAWING,
                "name": "图纸.pdf",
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
            {"level": "A", "file": "控制计划.xlsx", "file_version_id": PLAN, "clause": "CP:8", "title": "采购件特性", "problem": PGQP, "fixes": ["1-1"], "checks": []},
            {"level": "B", "file": "控制计划.xlsx", "file_version_id": PLAN, "clause": "CP:7", "title": "采购件质量", "problem": PGQP, "fixes": ["1-1"], "checks": []},
            {"level": "C", "file": "过程流程图.pdf", "file_version_id": CHART, "clause": "PFD:2", "title": "签字", "problem": "核对签字", "fixes": [], "checks": ["1-S1"]},
        ],
        "checks": [{"number": "1-S1", "file": "过程流程图.pdf", "location": "第 2 页", "check": "核对签字"}],
        "details": [
            {
                "file": "控制计划.xlsx",
                "file_version_id": PLAN,
                "type": "控制计划",
                "clauses": [
                    {**deepcopy(clause), "clause": "CP:7", "level": "B", "title": "采购件质量", "recheck": "重审时重新核对《控制计划》CP:7"},
                    {**clause, "clause": "CP:8", "recheck": "重审时重新核对《控制计划》CP:8"},
                ],
            },
            {
                "file": "过程流程图.pdf",
                "file_version_id": CHART,
                "type": "过程流程图",
                "clauses": [{"clause": "PFD:2", "title": "签字", "level": "C", "text": "须有批准签字", "fix": None, "rows": [], "checks": ["1-S1"], "recheck": "重审时重新核对《过程流程图》PFD:2"}],
            },
        ],
    }


def _pages(document) -> list[str]:
    return ["".join(page.get_text().split()) for page in document]


def _overflow(document) -> list[tuple[int, float, str]]:
    """Every piece of text that runs past the body's right edge, as (page, right edge, text)."""
    return [
        (number, span["bbox"][2], span["text"])
        for number, page in enumerate(document, 1)
        for block in page.get_text("dict")["blocks"]
        for line in block.get("lines", ())
        for span in line["spans"]
        if span["text"].strip() and span["bbox"][2] > RIGHT + 0.5
    ]


def _crossing(document) -> list[tuple[int, str]]:
    """Every piece of text that runs across a table cell's border, as (page, text)."""
    found = []
    for number, page in enumerate(document, 1):
        edges = [(x, rect.y0, rect.y1) for drawing in page.get_drawings() for item in drawing["items"] if item[0] == "re" for rect in (item[1],) for x in (rect.x0, rect.x1)]
        for block in page.get_text("dict")["blocks"]:
            for line in block.get("lines", ()):
                for span in line["spans"]:
                    x0, y0, x1, y1 = span["bbox"]
                    if span["text"].strip() and any(x0 + 1 < x < x1 - 1 and top < (y0 + y1) / 2 < bottom for x, top, bottom in edges):
                        found.append((number, span["text"]))
    return found


def _chapter(text: str, title: str) -> str:
    index = CHAPTERS.index(title)
    start = text.index(CHAPTERS[index], text.index("目录") + 60)
    end = text.index(CHAPTERS[index + 1], start) if index + 1 < len(CHAPTERS) else len(text)
    return text[start:end]


def test_the_package_report_has_a_cover_a_contents_page_and_four_chapters_in_order():
    with pymupdf.open(stream=render_package_report_pdf(package()), filetype="pdf") as document:
        pages = _pages(document)
        cover = pages[0]
        expected = ("PPAP整包审核报告", "T2026121400001-整包审核报告", "任务号T2026121400001", "审核轮次第1轮", "客户规则联电科技/UAES", "审核日期2026-12-14", "零件号L120-01", "整包结论不符合")
        assert [cover.index(value) for value in expected] == sorted(cover.index(value) for value in expected)
        assert "机器初审，以人工确认和签发为准，不代表客户批准" in cover and not re.search(r"第\d+/\d+页", cover)
        toc = document.get_toc()
        assert [entry for _level, entry, _page in toc] == ["封面", *CHAPTERS]
        for _level, title, page in toc[1:]:
            assert pages[page - 1].startswith(title), title
        for number, page in enumerate(pages[1:], 2):
            assert page.endswith(f"T2026121400001-整包审核报告PPAP整包审核报告2026-12-14第{number}/{len(pages)}页"), page
        assert document.metadata["title"] == "T2026121400001-整包审核报告" and document.metadata["subject"] == "PPAP 整包审核报告"
        assert set(document.metadata.get(key) for key in ("author", "keywords", "creator", "producer")) == {""}
        properties = " ".join(str(value) for value in document.metadata.values()) + (document.get_xml_metadata() or "")
        text = "".join(pages)
        for secret in (PLAN, CHART, DRAWING, "file_version_id", "PyMuPDF"):
            assert secret not in text and secret not in properties, secret


def test_one_missing_document_two_clauses_need_is_one_document_to_hand_in_and_both_findings_stay():
    with pymupdf.open(stream=render_package_report_pdf(package()), filetype="pdf") as document:
        text = "".join(_pages(document))
    first = _chapter(text, "一、整包结论与缺失")
    assert "整包结论：不符合。需供应商整改2项（含补交文件1份），另有1项待核对。" in first
    assert "客户规则：联电科技/UAES；送审2份，比对资料1份；审核日期2026-12-14。机器初审" in first
    # The four kinds of what is missing are counted apart; types nobody handed in are never "nothing missing".
    for title in (
        "检查程序证实的缺件：1份",
        "未送审的文件：2份（已上传2份）",
        "已送审但无法判断的文件：0份",
        "客户类型集合（V3.33）里本包没有的类型：2类，未提交，是否必交以本次提交等级为准，不计入缺件数",
    ):
        assert title in first, title
    # The two counts of what a person still looks at, each with what it counts (#385 F9).
    assert "另有待审核项1项：各文件里没有结论的条款（逐文件结果「待审核」列之和），有单份报告的见该报告第六章。它与待核对项口径不同" in first
    assert first.count(PGQP.replace(" ", "")) == 1 and "零件提交保证书" in first and "零缺失" not in text
    problems = _chapter(text, "三、问题简表")
    assert "整改项2项（含补交文件1份），待核对1项" in problems
    # Both findings name the one item; A, B, then C.
    assert problems.count("1-1—供应商") == 2
    rows = ("A控制计划.xlsxCP:8·采购件特性", "B控制计划.xlsxCP:7·采购件质量", "C过程流程图.pdfPFD:2·签字核对签字—1-S1审核员")
    assert [problems.index(row) for row in rows] == sorted(problems.index(row) for row in rows)
    assert "预检警告" not in text
    assert "表3-2待核对项编号文件位置核对内容1-S1过程流程图.pdf第2页核对签字" in problems
    details = _chapter(text, "四、问题明细")
    assert "控制计划.xlsx·CP:7·采购件质量B条款：控制计划须覆盖采购件质量计划的特性编号问题怎么改位置1-1" in details
    # The same clause text once: the next block points to it (#385 F10).
    assert details.count("控制计划须覆盖采购件质量计划的特性") == 1
    assert "控制计划.xlsx·CP:8·采购件特性A条款：全文见本章「控制计划.xlsx·CP:7·采购件质量」。" in details
    assert "复验依据：重审时重新核对《控制计划》CP:8。" in details
    assert "本条没有供应商整改项。另需审核员核对：1-S1（见表3-2）。" in details
    files = _chapter(text, "二、逐文件结果")
    assert "1控制计划.xlsx类型：控制计划单份报告：控制计划.xlsx-审核报告.pdfNG不通过20" in files and "图纸.pdf比对资料，不单独审核比对资料———" in files


def test_excluded_transfers_and_unknown_receipts_are_not_counted_as_uploaded():
    source = package()
    source["missing"]["not_submitted"].extend(
        [
            {"name": "附件.rar", "stage": "selection", "reason": "请先解压"},
            {"name": "计划.pdf", "stage": "transfer", "reason": "连接中断"},
            {"name": "记录.pdf", "stage": "receipt", "reason": "回执超时"},
            {"name": "历史.pdf", "reason": "本次未选择"},
        ]
    )
    with pymupdf.open(stream=render_package_report_pdf(source), filetype="pdf") as document:
        text = "".join(_pages(document))
        assert not _overflow(document) and not _crossing(document)
    first = _chapter(text, "一、整包结论与缺失")
    for count in ("未送审的文件：6份", "未传输1份", "传输失败1份", "接收未确认2份", "已上传2份"):
        assert count in first
    for row in (
        "附件.rar未传输请先解压",
        "计划.pdf传输失败连接中断",
        "记录.pdf接收未确认回执超时",
        "历史.pdf接收未确认本次未选择",
        "说明.docx已上传不属于本次提交的文件类型",
        "图纸.pdf已上传比对资料，不单独审核",
    ):
        assert row in first
    assert "附件.rar" not in _chapter(text, "二、逐文件结果")


def incomplete():
    source = package()
    reason = "审核执行失败，请重新审核。"
    source.update(execution="failed", conclusion="INCOMPLETE", findings=[], details=[], checks=[])
    source["counts"] = {"findings": 0, "fixes": 0, "missing": 0, "checks": 0}
    source["missing"].update(documents=[], no_result=[{"name": "控制计划.xlsx", "reason": reason}, {"name": "过程流程图.pdf", "reason": reason}], pending=None)
    for entry in source["files"][:2]:
        entry.update(conclusion="审核未完成", rating=None, ng=None, pending=None, report={"filename": None, "reason": reason})
    return source


def test_a_round_that_did_not_run_to_its_end_says_to_submit_again_as_its_opinion_and_lists_no_items():
    reason = "审核执行失败，请重新审核。"
    with pymupdf.open(stream=render_package_report_pdf(incomplete()), filetype="pdf") as document:
        text = "".join(_pages(document))
    assert "整包结论审核未完成，不给整包结论" in text
    first = _chapter(text, "一、整包结论与缺失")
    assert "审核未完成，本轮不给整包结论，请重新提交。2份送审文件没有取得结果" in first and "整包结论：" not in first
    assert "已送审但无法判断的文件：2份" in first and f"1控制计划.xlsx{reason}2过程流程图.pdf{reason}" in first
    # Nothing points to a report the files do not have, and no file says 待审核 with nothing pending (#385 F8).
    assert "第六章" not in text and "待审核项" not in first
    assert "检查程序证实的缺件：0份审核未完成，检查程序没有给出缺件结果。" in first and "见问题简表" not in first
    files = _chapter(text, "二、逐文件结果")
    assert f"1控制计划.xlsx类型：控制计划无正式报告：{reason}审核未完成———" in files
    problems = _chapter(text, "三、问题简表")
    assert "本轮审核未完成，没有问题简表和待核对项；请按第一章重新提交。" in problems and "1-S" not in problems and "飞书项目审核意见" not in problems
    assert "本轮审核未完成，没有问题明细。" in _chapter(text, "四、问题明细")


def test_a_re_audit_says_the_counts_of_both_rounds_and_never_which_problems_are_solved():
    source = package()
    source["round_number"] = 2
    source["previous"] = {"task_number": "T2026121400001", "round_number": 1, "conclusion": "NG", "fixes": 5, "missing": 2, "checks": 3, "filename": "T2026121400001-整包审核报告.pdf"}
    with pymupdf.open(stream=render_package_report_pdf(source), filetype="pdf") as document:
        first = _chapter("".join(_pages(document)), "一、整包结论与缺失")
    assert (
        "本轮是对任务T2026121400001第1轮的重审：上一轮整改项7项、待核对3项，本轮整改项2项、待核对1项。系统不逐项判断上一轮问题是否已解决，请对照上一轮整包报告（T2026121400001-整包审核报告.pdf）。"
        in first
    )


def test_a_long_problem_table_runs_over_pages_with_its_header_repeated():
    source = package()
    finding = source["findings"][0]
    source["findings"] = [{**finding, "clause": f"CP:{index}", "problem": f"第 {index} 处问题：" + "控制计划的检验频次与过程流程图不一致。" * 3} for index in range(1, 81)]
    with pymupdf.open(stream=render_package_report_pdf(source), filetype="pdf") as document:
        start = next(page for _level, entry, page in document.get_toc() if entry == "三、问题简表")
        later = _pages(document)[start]
    assert later.startswith("表3-1问题简表（续表）级别文件条款问题整改项待核对谁处理")


def test_recurring_instructions_and_check_files_remain_identifiable_on_each_page():
    source = package()
    fixes = ["按记录更新检验频次", "核对工序对应的工装编号"]
    rows = [{"number": f"1-{i}", "problem": f"工序{i}数据不符", "fix": fixes[i % 2], "location": f"第{i}行"} for i in range(1, 151)]
    source["details"][0]["clauses"][0]["rows"] = rows
    source["checks"] = [{"number": f"1-S{i}", "file": "工装核对.pdf" if i <= 80 else "频次核对.pdf", "location": f"第{i}页", "check": f"核对记录{i}内容"} for i in range(1, 161)]
    original = deepcopy(source)
    with pymupdf.open(stream=render_package_report_pdf(source), filetype="pdf") as document:
        pages = _pages(document)
        assert not _overflow(document)
    assert source == original
    for row in rows:
        token = row["number"] + row["problem"]
        [page] = [part for part in pages if token in part]
        assert row["location"] in page and row["fix"] in page
    for check in source["checks"]:
        [page] = [part for part in pages if check["check"] in part]
        assert all(check[field] in page for field in ("file", "number", "location"))
    # A common instruction and a shared source should not consume a column on every line.
    for value in (*fixes, "工装核对.pdf", "频次核对.pdf"):
        assert 0 < sum(page.count(value) for page in pages) < 75


def test_a_re_audit_of_a_round_that_did_not_finish_says_so_and_gives_it_no_counts():
    source = package()
    source["round_number"] = 2
    source["previous"] = {"task_number": "T2026121400001", "round_number": 1, "conclusion": "INCOMPLETE", "fixes": 0, "missing": 0, "checks": 0, "filename": "T2026121400001-整包审核报告.pdf"}
    with pymupdf.open(stream=render_package_report_pdf(source), filetype="pdf") as document:
        first = _chapter("".join(_pages(document)), "一、整包结论与缺失")
    # #385 F11: never 「上一轮整改项 0 项」, which reads as a round with nothing to fix.
    assert "本轮是对任务T2026121400001第1轮的重审：上一轮审核未完成，本轮整改项2项、待核对1项。请对照上一轮整包报告（T2026121400001-整包审核报告.pdf）。" in first
    assert "上一轮整改项" not in first


def test_what_is_missing_never_reads_as_nothing_missing():
    source = package()
    source["missing"].update(documents=[], not_submitted=[], absent_types={"version": "V3.33", "types": []})
    source["counts"].update(missing=0)
    with pymupdf.open(stream=render_package_report_pdf(source), filetype="pdf") as document:
        first = _chapter("".join(_pages(document)), "一、整包结论与缺失")
    # #385 F3: a checker gave no missing document by file; the clauses' own words may still name one.
    assert "检查程序证实的缺件：0份检查程序没有单独给出缺少的文件；条款里写到的缺件见问题简表。" in first
    # #385 F7: every type of the set has a file: one neutral sentence, no 「0 类，未提交」 and no note on listed types.
    assert "客户类型集合（V3.33）本轮被审文件和比对资料对应了客户类型集合中的各个类型；是否必交以本次提交等级为准。" in first
    for wrong in ("0类", "未提交，是否必交", "不计入缺件数", "没有证实缺少", "都有", "零缺失", "资料齐全"):
        assert wrong not in first, wrong


def test_a_round_without_problems_lists_no_nonconforming_clauses():
    source = package()
    source["conclusion"] = "PASS"
    source["counts"].update(findings=0, fixes=0, missing=0, checks=0)
    source["missing"].update(documents=[], pending=0)
    source.update(findings=[], checks=[], details=[])
    with pymupdf.open(stream=render_package_report_pdf(source), filetype="pdf") as document:
        text = "".join(_pages(document))
    first = _chapter(text, "一、整包结论与缺失")
    assert "整包结论：符合。没有不符合的条款，也没有待核对项。" in first
    assert "本轮没有不符合的条款。" in _chapter(text, "三、问题简表")


def test_the_cover_names_a_part_only_when_every_audited_file_reads_it():
    source = package()
    source["recognition"]["part_number"] = identity(("L120-02", 8), ("L120-01", 2), unread=3)
    source["recognition"]["project"] = identity(("项目A", 1), unread=1)
    with pymupdf.open(stream=render_package_report_pdf(source), filetype="pdf") as document:
        cover = _pages(document)[0]
    # #385 F4: different part numbers are different parts; none is picked for the package.
    assert "零件号各文件不同：L120-02（8份）、L120-01（2份）；3份未识别" in cover
    assert "项目项目A（1份）；1份未识别" in cover and "车型未识别" in cover and "零件名称支架" in cover


def test_a_finding_with_many_items_and_long_file_names_stays_within_the_page():
    source = package()
    # #385 F1: one finding behind 51 items, and items that do not follow each other.
    numbers = [f"1-{index}" for index in range(10, 61)]
    scattered = [f"2-{index}" for index in range(1, 120, 2)]
    source["findings"][0].update(fixes=numbers, checks=[f"1-S{index}" for index in range(1, 60, 2)])
    source["findings"][1]["fixes"] = scattered
    # #385 F2: names with no space to break at, and a long type name next to them.
    long = "PPAP_Submission_Package_Control_Plan_Rev12_Final_Approved_Version_20261201.xlsx"
    source["files"][0].update(name=long, type="潜在过程失效模式及后果分析", report={"filename": long + "-审核报告.pdf", "reason": None})
    source["files"][1].update(report={"filename": None, "reason": "本文件审核执行失败，未取得完整结果。" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" * 2})
    source["findings"][0]["file"] = long
    # A hyphen after a CJK character: MuPDF never breaks before it, though it sizes the column as if it could.
    source["findings"][2]["file"] = "控制计划-776.xlsx"
    source["files"][1]["type"] = "采购件质量计划（PGQP1）"
    source["checks"][0].update(file=long, location="Sheet_Control_Plan_Process_Characteristics_Rev12!AA1200:AZ1300")
    source["details"][0]["file"] = long
    source["details"][0]["clauses"][0]["rows"][0]["location"] = "工作表「Control_Plan_Process_Characteristics_Rev12」AA1200:AZ1300"
    with pymupdf.open(stream=render_package_report_pdf(source), filetype="pdf") as document:
        assert _overflow(document) == [] and _crossing(document) == []
        text = "".join(_pages(document))
    assert "1-10～1-60" + "、".join(f"1-S{index}" for index in range(1, 60, 2)) + "供应商；审核员核对" in _chapter(text, "三、问题简表")
    assert "、".join(scattered) in _chapter(text, "三、问题简表")
    # Each long name is still read whole once the breaks are taken out (the text layer reads a space at each).
    assert long + "-审核报告.pdf" in _chapter(text, "二、逐文件结果")
    assert "潜在过程失效模式及后果分析" in _chapter(text, "二、逐文件结果")


def test_a_file_name_in_a_narrow_column_stays_inside_its_cell():
    # #385 F2: next to long problems the file column is narrow; 「划-776.xlsx」 cannot break before its hyphen.
    source = package()
    for finding in source["findings"]:
        finding.update(file="控制计划-776.xlsx", problem="控制计划的检验频次与过程流程图不一致，" * 6)
    with pymupdf.open(stream=render_package_report_pdf(source), filetype="pdf") as document:
        assert _crossing(document) == [] and _overflow(document) == []


def test_item_numbers_in_a_row_are_one_span():
    assert numbers_text(["1-1", "1-2", "1-3", "1-5", "1-6", "1-S1", "1-S2", "1-S3", "2-4"]) == "1-1～1-3、1-5、1-6、1-S1～1-S3、2-4"
    assert numbers_text([]) == ""


def test_a_findings_checks_are_named_apart_from_its_items_and_only_the_reviewer_checks_them():
    # #385 content2-3: 「1-62、1-S52」 under 整改项 with 「供应商」 read as one more item for the supplier to fix.
    source = package()
    source["findings"][0]["checks"] = ["1-S1"]
    with pymupdf.open(stream=render_package_report_pdf(source), filetype="pdf") as document:
        assert _overflow(document) == [] and _crossing(document) == []
        problems = _chapter("".join(_pages(document)), "三、问题简表")
        lines = {"".join(span["text"] for span in line["spans"]).strip() for page in document for block in page.get_text("dict")["blocks"] for line in block.get("lines", ())}
    # Each number, each header and who acts stay whole on a line: never 「1-」「S1」 or 「供应」「商」.
    assert {"整改项", "待核对", "谁处理", "1-1", "1-S1", "供应商；", "审核员核对", "供应商", "审核员"} <= lines
    assert problems.startswith("三、问题简表发现3条（一份文件里一条不符合的条款；没有对应条款的不符合结果按文件计一条），整改项2项")
    # Items, checks and who acts on each: the supplier fixes 1-1, the reviewer checks 1-S1.
    assert "A控制计划.xlsxCP:8·采购件特性" + PGQP.replace(" ", "") + "1-11-S1供应商；审核员核对" in problems
    assert "B控制计划.xlsxCP:7·采购件质量" + PGQP.replace(" ", "") + "1-1—供应商" in problems
    assert "C过程流程图.pdfPFD:2·签字核对签字—1-S1审核员" in problems and "1-1、1-S1" not in problems


def test_a_file_settled_by_confirmed_original_facts_says_its_figures_are_not_its_reports():
    # #385 content2-1: counted from the same outcomes as the problem table, such a file no longer reads as its report.
    source = package()
    with pymupdf.open(stream=render_package_report_pdf(source), filetype="pdf") as document:
        files = _chapter("".join(_pages(document)), "二、逐文件结果")
    assert "已按确认的原件事实计数" not in files and "结论、总评和各项计数与该文件单份报告的第一章一致；「不符合」与问题简表的发现同一口径。" in files
    source["files"][1]["facts"] = True
    with pymupdf.open(stream=render_package_report_pdf(source), filetype="pdf") as document:
        assert _overflow(document) == [] and _crossing(document) == []
        files = _chapter("".join(_pages(document)), "二、逐文件结果")
    assert "2过程流程图.pdf类型：过程流程图单份报告：过程流程图.pdf-审核报告.pdf已按确认的原件事实计数NG有条件通过11" in files
    assert files.count("已按确认的原件事实计数") == 2
    assert "没有标注的文件，结论、总评和各项计数与该文件单份报告的第一章一致；标「已按确认的原件事实计数」的，审核后确认的原件事实定了它的部分条款，单份报告不含这些事实；「不符合」" in files


def test_only_a_feishu_project_round_says_its_numbers_are_its_opinions():
    # #385 server3-2: a round of a web task has no opinion to share numbers with.
    source = package()
    with pymupdf.open(stream=render_package_report_pdf(source), filetype="pdf") as document:
        problems = _chapter("".join(_pages(document)), "三、问题简表")
    assert "按A、B、未定级、C排序。「整改项」由供应商整改；" in problems and "飞书项目" not in problems
    source["meego"] = True
    with pymupdf.open(stream=render_package_report_pdf(source), filetype="pdf") as document:
        problems = _chapter("".join(_pages(document)), "三、问题简表")
    assert "连续的编号写成「1-10～1-60」。整改项和待核对编号沿用飞书项目审核意见的编号。" in problems


def test_a_file_names_only_the_report_its_round_made_and_marks_figures_its_report_counts_otherwise():
    # #385 content3-1: a backfilled round's report froze under the rules of its day; a file it made none for says so.
    # #385 content3-2: a file whose audit failed without an NG has no figures.
    source = package()
    source["files"][0]["differs"] = True
    source["files"][1].update(conclusion="未取得完整结果", rating="未取得完整结果", ng=None, pending=None, report={"filename": None, "reason": "这一轮结束时没有为它生成单份报告。"})
    with pymupdf.open(stream=render_package_report_pdf(source), filetype="pdf") as document:
        assert _overflow(document) == [] and _crossing(document) == []
        files = _chapter("".join(_pages(document)), "二、逐文件结果")
    assert "1控制计划.xlsx类型：控制计划单份报告：控制计划.xlsx-审核报告.pdf与单份报告的数字不同：单份报告按当时的口径生成NG不通过20" in files
    assert "2过程流程图.pdf类型：过程流程图无正式报告：这一轮结束时没有为它生成单份报告。未取得完整结果未取得完整结果——" in files
    assert files.count("与单份报告的数字不同") == 2 and "已按确认的原件事实计数" not in files
    assert "没有标注的文件，结论、总评和各项计数与该文件单份报告的第一章一致；标「与单份报告的数字不同」的，本表按本轮的结果计数，单份报告是本轮结束时按当时的口径生成的；「不符合」" in files


def test_chapter_four_preserves_quoted_comparisons_and_evidence_gaps_without_overflow():
    source = package()
    source["comparisons"] = [
        {"title": "工件 <A&B> · 实测值与原判", "rows": [["IR:2 NG", "工作表「尺寸」 第 3 行", "B3 10±0.2 mm / D3 11 / F3 OK"]], "note": "未列出的超差量请查原件。"},
        {"title": "能力 · 能力汇总与研究页", "rows": [], "note": "未取得计算依据。"},
    ]
    with pymupdf.open(stream=render_package_report_pdf(source), filetype="pdf") as document:
        details = _chapter("".join(_pages(document)), CHAPTERS[-1])
        assert _overflow(document) == [] and _crossing(document) == []
    assert all(value in details for value in ("工件<A&B>", "IR:2NG", "工作表「尺寸」第3行", "B310±0.2mm", "D311", "F3OK", "未列出的超差量请查原件。", "未取得计算依据。"))


def test_downloaded_node_report_names_its_scope_without_claiming_a_whole_work_item():
    source = package()
    source["scope"]["node_name"] = "联电特定要求确认"
    source["filename"] = "T2026121400001-节点审核报告.pdf"
    with pymupdf.open(stream=render_package_report_pdf(source), filetype="pdf") as document:
        pages = _pages(document)
        assert "联电特定要求确认" in pages[0] and "本节点结论不符合" in pages[0]
        assert "整包结论" not in "".join(pages)
        assert not _overflow(document)
