"""PDF bytes are derived from one frozen machine result, not another audit."""

import re
from copy import deepcopy
from uuid import UUID

import pymupdf
import pytest
from documents import report_layout
from documents.audit_pdf import render_audit_pdf


def report_source():
    return {
        "filename": "尺寸检验报告.xlsx",
        "generated_at": "2026-10-17T01:00:00+00:00",
        "originals": {"version-one": "尺寸检验报告.xlsx"},
        "audit": {
            "round_id": "round-one",
            "file_version_id": "version-one",
            "result_attempt": 1,
            "conclusion": "NG",
            "rule": {"id": "rule-one", "title": "客户尺寸要求", "body": {}},
            "counts": {"pass_count": 0, "ng_count": 1},
            "summary": None,
            "checks": [
                {
                    "rule_item": {"id": "1", "category": "零件号", "rule_to_check": "必须填写零件号"},
                    "finding": {"status": "NG", "suggestions": "已检查的零件号单元格为空。"},
                    "scope": {"total": 1, "checked": 1, "unknown": 0},
                    "evidence": [{"file_version_id": "version-one", "locator": {"kind": "xlsx_cell", "sheet": "检验", "cell": "A2"}, "excerpt": ""}],
                }
            ],
        },
    }


def test_a_pdf_contains_readable_chinese_rule_result_and_empty_cell_evidence():
    pdf = render_audit_pdf(report_source())
    assert pdf.startswith(b"%PDF-")
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        text = "".join("".join(page.get_text().split()) for page in document)
        assert "尺寸检验报告.xlsx" in text
        assert "客户尺寸要求" in text
        assert "必须填写零件号" in text
        assert "不符合" in text
        assert "该位置内容为空" in text
        assert "工作表「检验」A2" in text
        assert "深度" not in text
        assert "\ufffd" not in text
        assert document.metadata["title"] == "尺寸检验报告.xlsx-审核报告" and document.metadata["subject"] == "PPAP 审核报告"


def test_optional_evidence_and_scope_can_be_absent_without_losing_the_report_or_verdict():
    source = report_source()
    check = source["audit"]["checks"][0]
    check["scope"] = None
    check["scope_notice"] = "未提供具体定位与摘录。"
    check["evidence"] = [{"file_version_id": "version-one", "locator": None, "excerpt": "", "location_gap": "原件定位信息不完整。"}]
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        text = "".join("".join(page.get_text().split()) for page in document)
        assert "不符合" in text and "必须填写零件号" in text
        assert "原件定位信息不完整" in text
        assert "该位置内容为空" not in text


def test_pdf_table_cell_report_locates_the_original_page():
    source = report_source()
    source["filename"] = source["originals"]["version-one"] = "尺寸检验报告.pdf"
    source["audit"]["checks"][0]["evidence"][0]["locator"] = {"kind": "pdf_cell", "page": 3, "row": 12, "column": 4}
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        text = "".join("".join(page.get_text().split()) for page in document)
        assert "尺寸检验报告.pdf" in text
        assert "第3页" in text
        assert "表格第12行" not in text
        assert "不符合" in text
        assert "该位置内容为空" in text
        assert "Sheet" not in text
        assert "工作表" not in text


def test_a_finding_located_on_a_pdf_page_names_that_page():
    # A PDF checker cites the page it read, often with a region; the report says which page, not the region.
    source = report_source()
    source["filename"] = source["originals"]["version-one"] = "控制计划.pdf"
    source["audit"]["checks"][0]["evidence"][0]["locator"] = {"kind": "pdf_page", "page": 2, "region": [10, 20, 300, 400]}
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        text = "".join("".join(page.get_text().split()) for page in document)
        assert "控制计划.pdf·第2页" in text and "300" not in text


def test_a_page_without_an_excerpt_does_not_make_its_located_reading_blank():
    source = report_source()
    check = source["audit"]["checks"][0]
    check["finding"] = {"status": "PASS", "suggestions": "已核对。"}
    check["evidence"] = [
        {"file_version_id": "version-one", "locator": {"kind": "pdf_page", "page": 2}, "excerpt": ""},
        {"file_version_id": "version-one", "locator": {"kind": "pdf_cell", "page": 2, "row": 8, "column": 4}, "excerpt": "1.76"},
    ]
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        appendix = _chapter("".join(_pages(document)), "九、附录 · 检查项全量结果")
    assert "第2页未提供摘录" in appendix and "第2页第8行第4列1.76" in appendix
    assert "该位置内容为空" not in appendix


def test_long_reports_keep_every_clause_and_treat_embedded_markup_as_source_text():
    source = report_source()
    base = source["audit"]["checks"][0]
    source["audit"]["checks"] = []
    for number in range(1, 31):
        check = deepcopy(base)
        check["rule_item"].update(id=str(number), rule_to_check=f"第{number:02d}条要求：" + "测量值必须满足图纸公差。" * 6)
        check["evidence"][0]["excerpt"] = "<b>原件文字，不是 HTML</b>"
        source["audit"]["checks"].append(check)
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        assert len(document) > 2
        text = "".join("".join(page.get_text().split()) for page in document)
        for number in range(1, 31):
            assert f"第{number:02d}条要求" in text
        assert "<b>原件文字，不是HTML</b>" in text
        assert "不表示正式量产批准" in text
        # Chapter eight opens with what a machine result is (#357).
        assert _chapter(text, "八、结论作用域与局限性声明").removeprefix("八、结论作用域与局限性声明").startswith("·机器初审结果，以人工确认和签发为准。")


CHAPTERS = (
    "一、结论摘要",
    "二、提交范围与文件集",
    "三、问题总览",
    "四、A · B 类问题明细",
    "五、C 类问题明细",
    "六、状态登记",
    "七、整改建议汇总",
    "八、结论作用域与局限性声明",
    "九、附录 · 检查项全量结果",
    "十、附录 · 分则附加节",
)


def _pages(document) -> list[str]:
    return ["".join(page.get_text().split()) for page in document]


def _chapter_page(document, title: str) -> str:
    """The text of the first page of a chapter, found through the PDF outline."""
    page = next(page for _level, entry, page in document.get_toc() if entry == title)
    return "".join(document[page - 1].get_text().split())


def _chapter(text: str, title: str) -> str:
    """Body text of one chapter in the whitespace-free text of the whole report (after the contents page)."""
    index = CHAPTERS.index(title)
    flat = [chapter.replace(" ", "") for chapter in CHAPTERS]
    start = text.index(flat[index], text.index("目录") + 200)
    end = text.index(flat[index + 1], start) if index + 1 < len(flat) else len(text)
    return text[start:end]


def test_report_has_an_own_cover_a_contents_page_and_the_ten_chapters_in_order():
    source = report_source()
    # The cover's customer is the one the file writes, as written; the chosen rule set never stands in for it.
    source["recognition"] = {"customer": "联合汽车电子有限公司", "project": "项目A", "model": "M1", "part_number": "F01RD0Y776", "part": None}
    source["audited_at"] = "2026-11-10T17:30:00+00:00"
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        pages = _pages(document)
        cover = pages[0]
        assert "联电科技" not in cover
        expected = ("客户联合汽车电子有限公司", "项目项目A", "车型M1", "零件号F01RD0Y776", "零件名称—", "检查日期2026-11-11", "供应商名称", "PPAP版本", "SQE工程师")
        positions = [cover.index(text) for text in expected]
        assert positions == sorted(positions)
        assert "请下载后自行补充" in cover
        # The cover is not a chapter and has no running header or page number.
        assert not re.search(r"第\d+/\d+页", cover) and "结论摘要" not in cover
        assert pages[1].startswith("目录封面1") and all(chapter.replace(" ", "") in pages[1] for chapter in CHAPTERS)
        toc = document.get_toc()
        assert [entry for _level, entry, _page in toc] == ["封面", *CHAPTERS]
        starts = [page for _level, _entry, page in toc]
        assert starts[0] == 1 and starts[1:] == sorted(starts[1:]) and starts[1] == 3
        for (_level, title, page), number in zip(toc[1:], starts[1:], strict=True):
            assert pages[page - 1].startswith(title.replace(" ", "")), title
            # The contents page names the same page number as the outline and links there.
            assert f"{title.replace(' ', '')}{number}" in pages[1]
        assert {link["page"] for link in document[1].get_links()} == {page - 1 for page in starts}
        for number, page in enumerate(pages[1:], 2):
            assert page.endswith(f"尺寸检验报告.xlsx-审核报告PPAP审核报告2026-11-11第{number}/{len(pages)}页"), page
        assert "本章无附加节。" in _chapter_page(document, "十、附录 · 分则附加节")


def test_chapter_four_lists_each_ng_clause_as_a_block_of_its_actions_and_the_clause_text_only_in_the_appendix():
    source = _graded_source([("A", None), (None, None)])
    source["audit"]["checks"][0]["rule_item"]["rule_to_check"] = "零件号必须与图纸一致"
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        text = "".join(_pages(document))
        chapter = _chapter(text, "四、A · B 类问题明细")
        # Number, clause, result and level, then the action's own problem and fix and where it is.
        assert "1R1·类别1NGA问题怎么改位置第1项缺值需要：须填写本项。尺寸检验报告.xlsx·工作表「检验」A1" in chapter
        # An NG without a level stays in chapter four as 未定级, never a guessed one.
        assert "2R2·类别2NG未定级问题怎么改位置第2项缺值" in chapter and "级别为「未定级」的不符合项尚未定级" in chapter
        # No column that is always empty; the clause text is read in the appendix only.
        assert "问题性质" not in text and "零件号必须与图纸一致" not in chapter
        assert "零件号必须与图纸一致" in _chapter(text, "九、附录 · 检查项全量结果")
        assert "本次无C类问题。" in _chapter_page(document, "五、C 类问题明细")


def test_a_fix_every_row_shares_is_said_once_and_each_place_once_with_pages_in_a_row_as_a_span():
    source = report_source()
    source["filename"] = source["originals"]["version-one"] = "控制计划.pdf"
    check = source["audit"]["checks"][0]
    pages = [
        {"file_version_id": "version-one", "locator": {"kind": "pdf_block", "page": page, "block": block}, "excerpt": f"第{page}页第{block}块"} for page, block in ((2, 1), (3, 1), (4, 1), (2, 5))
    ]
    check["evidence"] = pages
    points = [
        {"kind": "condition_failed", "point_id": "stamp", "requirement": "每页盖受控章", "observation": "第 2～4 页没有受控章", "sources": pages},
        {"kind": "condition_failed", "point_id": "sign", "requirement": "每页盖受控章", "observation": "第 2 页的章不清晰", "sources": [pages[3]]},
        {"kind": "unread", "point_id": "date", "scope": "批准日期", "reason": "扫描页模糊", "sources": [pages[0]]},
    ]
    _typed(check, *points)
    check["finding"]["locator"]["semantic"]["diagnostic_complete"] = False
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        chapter = _chapter("".join(_pages(document)), "四、A · B 类问题明细")
    # The shared fix is said once, above the rows; each row is one action, its places merged.
    assert chapter.count("需要：每页盖受控章。") == 1 and "怎么改：需要：每页盖受控章。问题位置" in chapter
    assert "第2～4页没有受控章控制计划.pdf·第2～4页第2页的章不清晰控制计划.pdf·第2页" in chapter
    # What only the reviewer can check is a line under the block, not a row of the supplier's.
    assert "另需审核员核对：重新取证：批准日期。未读到的原因：扫描页模糊。" in chapter
    assert "上列整改只说明已定位的要点" in chapter


def test_chapter_six_lists_each_evidence_gap_of_a_pending_clause_and_its_scope_once():
    source = report_source()
    check = source["audit"]["checks"][0]
    gap = {"kind": "unread", "point_id": "sign", "scope": "签字栏", "reason": "扫描页模糊", "sources": check["evidence"]}
    _typed(check, gap, status="UNABLE")
    check["finding"]["suggestions"] = "签字未能确认。"
    check["scope"] = {"total": 3, "checked": 2, "unknown": 1}
    check["scope_notice"] = "检查范围说明：已检查 2/3，未知 1。"
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        register = _chapter("".join(_pages(document)), "六、状态登记")
    assert "1·零件号待审核签字未能确认。证据缺口见表6-2。检查范围说明：已检查2/3，未知1。尺寸检验报告.xlsx·工作表「检验」A2" in register
    assert register.count("2/3") == 1
    # Each gap is a row: what is open, what the reviewer does about it, where.
    assert "表6-2待审核项的证据缺口序号审核项问题怎么改位置11·零件号签字未能确认。重新取证：签字栏。未读到的原因：扫描页模糊。尺寸检验报告.xlsx·工作表「检验」A2" in register


def test_a_stand_in_for_a_missing_diagnostic_asks_the_reviewer_for_nothing_and_checks_read_as_one_sentence():
    # #385 F5: the opinion lists no check for a clause whose only diagnostic is a stand-in; neither does its report.
    source = report_source()
    _typed(source["audit"]["checks"][0], {"kind": "diagnostic_unavailable", "point_id": "execution", "sources": []})
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        chapter = _chapter("".join(_pages(document)), "四、A · B 类问题明细")
    assert "按依据条款修改后重新提交。" in chapter and "另需审核员核对" not in chapter and "不据此要求整改" not in chapter
    # #385 F12: several checks read as one sentence, never 「。；」.
    source = report_source()
    check = source["audit"]["checks"][0]
    sources = check["evidence"]
    _typed(
        check,
        {"kind": "missing_required_field", "point_id": "part", "field": "零件号", "sources": sources},
        {"kind": "unread", "point_id": "date", "scope": "批准日期", "reason": "扫描页模糊", "sources": sources},
        {"kind": "unread", "point_id": "sign", "scope": "签字栏", "reason": "扫描页模糊", "sources": sources},
    )
    check["finding"]["locator"]["semantic"]["diagnostic_complete"] = False
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        chapter = _chapter("".join(_pages(document)), "四、A · B 类问题明细")
    assert "另需审核员核对：重新取证：批准日期。未读到的原因：扫描页模糊；重新取证：签字栏。未读到的原因：扫描页模糊。" in chapter and "。；" not in chapter


def test_the_same_evidence_gap_twice_is_one_row_of_table_six_two():
    # #385 F12: two points that say the same thing on the same place are one gap.
    source = report_source()
    check = source["audit"]["checks"][0]
    gap = {"kind": "unread", "scope": "签字栏", "reason": "扫描页模糊", "sources": check["evidence"]}
    _typed(check, {**gap, "point_id": "sign"}, {**gap, "point_id": "sign-again"}, status="UNABLE")
    check["finding"]["suggestions"] = "签字未能确认。"
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        register = _chapter("".join(_pages(document)), "六、状态登记")
    row = "11·零件号签字未能确认。重新取证：签字栏。未读到的原因：扫描页模糊。尺寸检验报告.xlsx·工作表「检验」A2"
    assert register.count(row) == 1 and register.count("重新取证：签字栏") == 1


def test_repeated_rereads_keep_each_location_and_a_distinct_reason_separate():
    source = report_source()
    check = source["audit"]["checks"][0]
    cells = [(5, 4), (5, 6), (9, 4), (9, 6), (9, 8)]
    check["evidence"] = [{"file_version_id": "version-one", "locator": {"kind": "pdf_cell", "page": 3, "row": row, "column": column}, "excerpt": ""} for row, column in cells]
    gaps = [{"kind": "unread", "point_id": str(i), "scope": "签字栏", "reason": "扫描页模糊" if i < 4 else "有遮挡", "sources": [entry]} for i, entry in enumerate(check["evidence"])]
    _typed(check, *gaps, status="UNABLE")
    check["finding"]["suggestions"] = "签字未能确认。"
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        chapter = _chapter("".join(_pages(document)), "六、状态登记")
    assert chapter.count("扫描页模糊") == 1
    assert "扫描页模糊。尺寸检验报告.xlsx·第3页第5、9行第4、6列" in chapter
    assert "有遮挡。尺寸检验报告.xlsx·第3页第9行第8列" in chapter


def test_the_appendix_names_each_original_place_once_and_keeps_every_different_excerpt():
    source = report_source()
    check = source["audit"]["checks"][0]
    cell = {"kind": "xlsx_cell", "sheet": "检验", "cell": "A2"}
    check["evidence"] = [
        {"file_version_id": "version-one", "locator": cell, "excerpt": "甲"},
        {"file_version_id": "version-one", "locator": cell, "excerpt": "乙"},
        {"file_version_id": "version-one", "locator": cell, "excerpt": "甲"},
        {"file_version_id": "version-one", "locator": {**cell, "cell": "B3"}, "excerpt": ""},
    ]
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        appendix = _chapter("".join(_pages(document)), "九、附录 · 检查项全量结果")
    assert appendix.count("工作表「检验」A2") == 1 and "工作表「检验」A2甲乙尺寸检验报告.xlsx·工作表「检验」B3该位置内容为空。" in appendix


def test_large_shared_searches_keep_the_whole_index_with_clause_and_file_identity():
    source = report_source()
    source["originals"].update({"version-two": "同名.pdf", "version-three": "同名.pdf"})
    check = source["audit"]["checks"][0]
    check["finding"] = {"status": "PASS", "suggestions": "本件已核对。"}
    check["evidence"][0]["excerpt"] = "本件依据"
    for i in range(960):
        locator = {"kind": "pdf_cell", "page": i % 480 // 40 + 1, "row": i % 40 // 4 + 1, "column": i % 4 + 1}
        check["evidence"].append({"file_version_id": "version-two" if i < 480 else "version-three", "locator": locator, "excerpt": f"值{i:04d}"})
    second = deepcopy(check)
    second["rule_item"]["id"] = "2"
    second["evidence"].append({**check["evidence"][-1], "excerpt": "第二项独有"})
    source["audit"]["checks"].append(second)
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        pages = "".join(_pages(document))
        overview = _chapter(pages, "三、问题总览")
        appendix, index = _chapter(pages, "九、附录 · 检查项全量结果").split("表9-2来源证据索引", 1)
        assert "本件依据" in overview and "同轮另2份文件共960条" in overview and "值0959" not in overview
        assert "逐条见表9-2第1项" in appendix and "值0959" not in appendix
        assert all(word[2] <= report_layout.BODY.x1 + 0.5 for page in document for word in page.get_text("words"))
    assert sorted(re.findall("值[0-9]{4}", index)) == [f"值{i:04d}" for i in range(960)]
    assert "1、2文件2·第1页1行1列值0000" in index and "1、2文件3·第1页1行1列值0480" in index
    assert "2文件3·第12页10行4列第二项独有" in index
    assert "version-two" not in appendix and "version-three" not in appendix


def test_every_status_is_listed_in_chapter_nine_and_unknowns_are_registered_not_passed():
    source = report_source()
    base = source["audit"]["checks"][0]
    checks = []
    for number, status in enumerate(("PASS", "NA", "UNABLE", "ERR", "NG"), 1):
        check = deepcopy(base)
        check["rule_item"].update(id=f"R{number}", category=f"类别{number}")
        check["finding"] = {"status": status, "suggestions": f"第{number}项说明。"}
        checks.append(check)
    source["audit"]["checks"] = checks
    source["audit"]["counts"] = {"pass_count": 1, "ng_count": 1, "unknown_count": 2, "na_count": 1}
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        text = "".join(_pages(document))
        appendix = _chapter(text, "九、附录 · 检查项全量结果")
        for number, label in enumerate(("PASS", "不适用", "待审核", "技术错误", "NG"), 1):
            assert f"{number}R{number}·类别{number}{label}" in appendix, label
        register = _chapter(text, "六、状态登记")
        assert "R2·类别2不适用第2项说明。" in register and "R3·类别3待审核第3项说明。" in register and "R4·类别4技术错误" in register
        assert "R1·类别1" not in register and "R5·类别5" not in register


def test_long_tables_repeat_their_header_on_every_page_and_mark_continuations():
    source = report_source()
    base = source["audit"]["checks"][0]
    source["audit"]["checks"] = []
    for number in range(1, 61):
        check = deepcopy(base)
        check["rule_item"].update(id=f"R{number}", category=f"类别{number}")
        check["finding"] = {"status": "PASS", "suggestions": "已核实。"}
        source["audit"]["checks"].append(check)
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        pages = _pages(document)
        appendix = [page for page in pages if "表9-1检查项全量结果" in page]
        assert len(appendix) > 1
        assert all("序号审核项结果严重程度判定依据说明来源证据" in page for page in appendix)
        assert sum("表9-1检查项全量结果（续表）" in page for page in appendix) == len(appendix) - 1
        text = "".join(pages)
        assert all(f"R{number}·类别{number}PASS" in text for number in range(1, 61))


def test_running_header_and_footer_share_one_embedded_face_however_many_pages():
    # Loading the CJK face for every header and footer line held a copy per line: a thirty-page report took
    # gigabytes and was killed in a 2 GiB worker. The faces embedded stay the same few as pages grow.
    source = report_source()
    base = source["audit"]["checks"][0]
    source["audit"]["checks"] = []
    for number in range(1, 121):
        check = deepcopy(base)
        check["rule_item"].update(id=f"R{number}", category=f"类别{number}")
        source["audit"]["checks"].append(check)
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        assert len(document) > 10
        faces = {font[0] for index in range(len(document)) for font in document.get_page_fonts(index)}
        assert len(faces) <= 3, faces
        last = document[-1].get_text()
        assert f"第 {len(document)} / {len(document)} 页" in last and "PPAP 审核报告" in last


def test_every_character_the_layout_writes_is_in_the_cut_faces(monkeypatch):
    # The faces are cut to the report's characters before layout. Text the layout adds by itself (contents,
    # 续表, running lines, an ellipsis) must end up in them too, never drawn from a fallback font.
    from documents import report_layout

    cuts = []
    original = report_layout._subset

    def recorded(face, characters):
        cuts.append(set(characters))
        return original(face, characters)

    monkeypatch.setattr(report_layout, "_subset", recorded)
    monkeypatch.setattr(report_layout, "LAYOUT_TEXT", "")  # as if the list of layout text had gaps
    source = report_source()
    source["filename"] = source["originals"]["version-one"] = "很长的文件名" * 12 + ".pdf"
    base = source["audit"]["checks"][0]
    source["audit"]["checks"] = []
    for number in range(1, 80):
        check = deepcopy(base)
        check["rule_item"].update(id=f"R{number}", category=f"类别{number}")
        source["audit"]["checks"].append(check)
    # A character missing from the cut faces is not an empty box: it is drawn, and read back, as another
    # character. So the layout's own words must come out exactly as written.
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        pages = ["".join(page.get_text().split()) for page in document]
        total = len(document)
    assert pages[1].startswith("目录封面1") and f"第{total}/{total}页" in pages[-1]
    assert any("（续表）" in page for page in pages)
    assert {ord(char) for char in "封面目录续表第页"} <= cuts[-1]


def test_new_pdfs_carry_no_internal_identity_or_checker_sample_verification():
    identity = "1ff467a2-fa00-4a10-8abc-ff12abcd3456"
    source = report_source()
    audit = source["audit"]
    audit.update(round_id="5d1b0c3e-7a51-4b4e-9d43-6c0e5c3f6a10", file_version_id="0a9a40f2-28a1-4a4b-9f1c-0f6b62a0e0b1", result_attempt=7)
    audit["rule"]["id"] = "8b7c5c1a-3f0e-4d55-9a2e-3b1d2f4e5a6c"
    source["originals"] = {audit["file_version_id"]: "尺寸检验报告.xlsx"}
    audit["checks"][0]["evidence"][0]["file_version_id"] = audit["file_version_id"]
    audit["checks"][0]["finding"] = {"status": "UNABLE", "suggestions": "签字区域未能读取，需人工复核。"}
    audit["counts"] = {"pass_count": 0, "ng_count": 0, "unknown_count": 1}
    audit["conclusion"] = "UNKNOWN"
    notice = f"本轮采用未经验证的检查版本。检查版本：第 3 版（{identity}）。"
    audit["checker_verification"] = {"suite_revision_id": identity, "suite_revision_number": 3, "status": "unverified", "samples_not_rerun": False, "notice": notice}
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        text = "".join(_pages(document))
        properties = " ".join(str(value) for value in document.metadata.values()) + (document.get_xml_metadata() or "")
        outline = " ".join(entry for _level, entry, _page in document.get_toc())
        annotations = " ".join(str(annotation.info) for page in document for annotation in page.annots())
        for secret in (identity, audit["round_id"], audit["file_version_id"], audit["rule"]["id"], "检查版本", "样本验证", "未经验证的检查版本", "PyMuPDF", "MuPDF"):
            assert secret not in text and secret not in properties and secret not in outline and secret not in annotations, secret
        assert document.embfile_count() == 0
        assert set(document.metadata.get(key) for key in ("author", "keywords", "creator", "producer")) == {""}
        # Customer-facing risk stays: the unknown clause is named, located and not counted as met.
        assert "待审核1项" in text and "签字区域未能读取，需人工复核。" in text and "「待审核」项未计为PASS" in text


def test_one_cjk_font_family_is_embedded_as_a_subset():
    with pymupdf.open(stream=render_audit_pdf(report_source()), filetype="pdf") as document:
        fonts = {(font[3], font[1]) for page in document for font in page.get_fonts(full=True)}
    names = {name.split("+", 1)[-1] for name, _ext in fonts}
    assert len({name.removesuffix(" Bold").removesuffix(" Regular").removesuffix("-Bold").removesuffix("-Regular") for name in names}) == 1, names
    assert all(ext != "n/a" for _name, ext in fonts), fonts
    report_layout.report_fonts.cache_clear()
    regular, _bold = report_layout.report_fonts()
    family = pymupdf.Font(fontbuffer=regular).name
    assert any(family.split()[0] in name for name in names)
    assert family.startswith("Sarasa UI SC")


def test_the_report_font_is_the_pinned_sarasa_ui_sc_release():
    # The files are the v1.0.43 unhinted release; a change of font is a deliberate change of these digests.
    import hashlib

    digests = {name: hashlib.sha256((report_layout.FONT_DIR / name).read_bytes()).hexdigest() for name in report_layout.FONT_FILES}
    assert digests == {
        "SarasaUiSC-Regular.ttf": "f5d4abd5a4b01084598590f01c084cc86794603674a6899b190c9225b754a213",
        "SarasaUiSC-Bold.ttf": "00199abc2b5e839e6ba68f26338532d60415a5f2407fa4218f71c4217b27c200",
    }


def _on_page(document, needle: str) -> bool:
    found = False
    for page in document:
        for hit in page.search_for(needle):
            assert page.rect.contains(hit)
            found = True
    return found


def _spans(document) -> list[str]:
    return [span["text"] for page in document for block in page.get_text("dict")["blocks"] for line in block.get("lines", []) for span in line["spans"]]


def test_copied_pdf_text_preserves_ascii_ff_fi_fl_identities_and_a_different_identifier():
    source = report_source()
    # Legal UUID-shaped part identity: hex only, with ASCII ff. fi/fl/ffi/ffl cannot appear in it.
    identity = "1ff467a2-fa00-4a10-8abc-ff12abcd3456"
    distinct = "9aa467a2-ab00-4b10-8def-aa12abcd7890"
    assert str(UUID(identity)) == identity
    assert str(UUID(distinct)) == distinct
    assert identity != distinct
    excerpt = "evidence excerpt keeps original ascii [fi] [fl] [ffi] [ffl]"
    suggestions = "suggestion keeps original ascii (fi) (fl) (ffi) (ffl)"
    preserved_ligatures = "9ﬀaaaa-9ﬁbbbb-9ﬂcccc-9ﬃdddd-9ﬄeeee"
    source["recognition"] = {"customer": None, "project": None, "model": None, "part_number": identity, "part": None}
    audit = source["audit"]
    audit["conclusion"] = "PASS"
    audit["counts"] = {"pass_count": 1, "ng_count": 0}
    audit["rule"]["title"] = preserved_ligatures
    check = audit["checks"][0]
    check["finding"]["status"] = "PASS"
    check["finding"]["suggestions"] = suggestions
    check["evidence"][0]["excerpt"] = excerpt
    folded_identity = identity.replace("ff", "ﬀ")
    expanded_ligatures = preserved_ligatures.replace("ﬃ", "ffi").replace("ﬄ", "ffl").replace("ﬀ", "ff").replace("ﬁ", "fi").replace("ﬂ", "fl")
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        # Table cells wrap, so source text is compared without the line breaks the layout adds.
        copied = "".join("".join(page.get_text().split()) for page in document)
        visible = "".join("".join(span.split()) for span in _spans(document))

        def flat(value: str) -> str:
            return "".join(value.split())

        # Cover values and the rule title are not wrapped: they are found on the page as one piece.
        assert identity in copied and identity in visible and _on_page(document, identity)
        assert preserved_ligatures in copied and preserved_ligatures in visible and _on_page(document, preserved_ligatures)
        assert flat(excerpt) in copied and flat(excerpt) in visible
        assert flat(suggestions) in copied and flat(suggestions) in visible
        for token, ligature in (("fi", "\ufb01"), ("fl", "\ufb02"), ("ffi", "\ufb03"), ("ffl", "\ufb04")):
            assert f"[{token}]" in copied and f"[{token}]" in visible
            assert f"({token})" in copied and f"({token})" in visible
            assert f"[{ligature}]" not in copied and f"[{ligature}]" not in visible
            assert f"({ligature})" not in copied and f"({ligature})" not in visible
        assert "\ufb00" not in copied.replace(preserved_ligatures, "") and "\ufb01" not in copied.replace(preserved_ligatures, "")
        assert distinct not in copied and distinct not in visible and not _on_page(document, distinct)
        assert folded_identity not in copied and folded_identity not in visible and not _on_page(document, folded_identity)
        assert expanded_ligatures not in copied and expanded_ligatures not in visible and not _on_page(document, expanded_ligatures)


def _typed(check, *points, status="NG"):
    finding = check.setdefault("finding", {})
    finding["status"] = status
    locator = finding.setdefault("locator", {})
    locator.setdefault("semantic", {}).update(diagnostic_schema_version="1", diagnostic_complete=True, diagnostic_points=list(points))


def _missing(document, part=None, *, scope=("version-one",)):
    return {
        "kind": "missing_document",
        "point_id": f"{document}:{part}",
        "checked_versions": list(scope),
        "document": document,
        "part_number": part,
        "sources": [],
    }


def _wrong(document, expected, actual, version, *, scope):
    return {
        "kind": "wrong_document",
        "point_id": version,
        "checked_versions": list(scope),
        "document": document,
        "part_number": expected,
        "found_part_number": actual,
        "sources": [{"file_version_id": version, "locator": {"kind": "xlsx_cell", "sheet": "表头", "cell": "B2"}, "excerpt": actual}],
    }


def test_every_check_is_listed_but_historical_free_text_cannot_authorize_a_repair():
    source = report_source()
    base = source["audit"]["checks"][0]
    checks = []
    for number in range(1, 46):
        check = deepcopy(base)
        check["rule_item"].update(id=f"R{number}", category=f"类别{number}")
        check["finding"] = {"status": "NG", "suggestions": f"第{number}项缺值。"} if number in {3, 7} else {"status": "PASS", "suggestions": "已核实。"}
        checks.append(check)
    source["audit"]["checks"] = checks
    source["audit"]["counts"] = {"pass_count": 43, "ng_count": 2, "unknown_count": 0}
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        text = "".join(_pages(document))
    appendix = _chapter(text, "九、附录 · 检查项全量结果")
    for number in range(1, 46):
        assert f"R{number}·" in appendix
    assert "第3项缺值" in appendix and "第7项缺值" in appendix
    remediation = _chapter(text, "七、整改建议汇总")
    assert "仍有不符合项" in remediation
    assert "补齐审核项" not in remediation and "增补" not in remediation


def test_one_clause_retains_two_independent_supply_obligations():
    source = report_source()
    check = deepcopy(source["audit"]["checks"][0])
    _typed(check, _missing("测量报告", "A"), _missing("测量报告", "B"))
    source["audit"]["checks"] = [check]
    source["audit"]["counts"] = {"pass_count": 0, "ng_count": 1, "unknown_count": 0}
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        text = "".join(_pages(document))
        assert "需补交或换交的关联文件：2份" in _chapter(text, "三、问题总览")
        for part in ("A", "B"):
            assert f"补交零件号{part}的《测量报告》" in _chapter(text, "六、状态登记")
            assert f"补交零件号{part}的《测量报告》" in _chapter(text, "七、整改建议汇总")


def test_all_pass_report_says_no_remediation_and_no_supply():
    source = report_source()
    audit = source["audit"]
    audit["conclusion"] = "PASS"
    audit["counts"] = {"pass_count": 1, "ng_count": 0}
    audit["checks"][0]["finding"] = {"status": "PASS", "suggestions": "已核实。"}
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        text = "".join(_pages(document))
        assert "本次未发现问题项，无需整改。" in text
        assert "本次没有需补交或换交的关联文件。" in text
        assert "本次无A·B类问题。" in text and "本次无C类问题。" in text
        assert "客户—" in text


def _graded_source(levels):
    source = report_source()
    base = source["audit"]["checks"][0]
    checks = []
    for number, (level, override) in enumerate(levels, 1):
        check = deepcopy(base)
        check["rule_item"].update(id=f"R{number}", category=f"类别{number}")
        semantic = {"severity": level} if level else {}
        if override:
            semantic["severity_override"] = override
        check["finding"] = {"status": "NG", "suggestions": f"第{number}项缺值。", "locator": {"semantic": semantic}}
        check["evidence"][0]["locator"] = {"kind": "xlsx_cell", "sheet": "检验", "cell": f"A{number}"}
        _typed(check, {"kind": "condition_failed", "point_id": check["rule_item"]["id"], "requirement": "须填写本项", "observation": check["finding"]["suggestions"], "sources": check["evidence"]})
        checks.append(check)
    source["audit"]["checks"] = checks
    source["audit"]["counts"] = {"pass_count": 0, "ng_count": len(checks)}
    return source


@pytest.mark.parametrize(
    ("levels", "rating"),
    [
        ([("C", None), ("C", None)], "有条件通过"),
        ([("C", None), ("B", None)], "不通过"),
        ([("C", None), (None, None)], "不通过"),
    ],
)
def test_rating_comes_only_from_final_levels_and_an_unleveled_ng_fails(levels, rating):
    with pymupdf.open(stream=render_audit_pdf(_graded_source(levels)), filetype="pdf") as document:
        assert f"总评：{rating}" in _chapter_page(document, "一、结论摘要")


def test_levels_order_remediation_and_overrides_are_explained():
    override = {"default": "C", "level": "A", "reason": "孔径超差会导致总装干涉"}
    source = _graded_source([("C", None), ("A", override), (None, None), ("B", None)])
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        text = "".join(_pages(document))
        assert "A类B类C类未定级1111" in text
        assert "规则默认C→判定A｜理由：孔径超差会导致总装干涉" in text
        assert "严重程度C（规则默认）" in text
        remediation = _chapter(text, "七、整改建议汇总")
        order = [remediation.index(f"第{number}项缺值") for number in (2, 4, 1, 3)]
        assert order == sorted(order)
        sections = [remediation.index(title) for title in ("P1立即整改（A类）", "P2限期整改（B类）", "P3建议整改（C类）", "未定级的不符合项")]
        assert sections == sorted(sections)
        assert "3个工作日" in remediation and "7个工作日" in remediation and "15个工作日" in remediation


def test_long_action_list_shares_one_location_but_keeps_every_step_and_its_basis():
    source = _graded_source([("A", None), ("A", None)])
    first, second = source["audit"]["checks"]
    second["evidence"] = first["evidence"]
    fields = [f"工序{n:02d}的测量记录" for n in range(1, 21)]
    for check, names in ((first, fields[:-1]), (second, fields[-1:])):
        _typed(check, *({"kind": "missing_required_field", "field": name, "point_id": name, "sources": check["evidence"]} for name in names))
    first["finding"]["suggestions"] = "计划中的量具也需核对。"
    first["finding"]["locator"]["semantic"]["diagnostic_complete"] = False
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        body = "".join(_pages(document))
    chapter = _chapter(body, "七、整改建议汇总")
    overview, detail = chapter.split("P1立即整改", 1)
    assert "20项" in overview and "工作表「检验」A1" in overview and "3个工作日" in overview
    assert all(chapter.count(name) == 1 for name in fields)
    assert detail.count("审核项R1") == detail.count("审核项R2") == 1
    assert detail.index("审核项R1") < detail.index(fields[-2]) < detail.index("审核项R2") < detail.index(fields[-1])
    assert detail.count("已对照原件补齐并复核该项") == 1
    appendix = _chapter(body, "九、附录 · 检查项全量结果")
    assert "计划中的量具也需核对" in appendix and "已定位" in appendix
    assert "第四章第1项" in appendix and fields[-2] not in appendix


def test_consecutive_multi_page_groups_keep_every_action_inside_the_printable_area():
    groups = [[f"组{i}项目{n:02d}校对" for n in range(1, 37)] for i in range(1, 9)]
    blocks = [f"<h3>整改要点 {i}</h3>" + "".join(f"<p>{name}{'检查量具测量系统相关参数' * 5}</p>" for name in names) for i, names in enumerate(groups, 1)]
    pdf = report_layout.render_report(cover="<p>测试</p>", chapters=[report_layout.Chapter("一、整改", blocks)], name="演示单", kind="报告", date="2026-01-01")
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        bodies = [page.get_text(clip=report_layout.BODY).strip() for page in document]
    visible = "".join("".join(bodies).split())
    assert re.findall(r"组\d+项目\d+校对", visible) == [name for group in groups for name in group]
    assert all(bodies)


def test_an_undecided_clause_is_counted_beside_the_rating_and_never_as_a_problem():
    source = _graded_source([("C", None)])
    undecided = deepcopy(source["audit"]["checks"][0])
    undecided["rule_item"] = {"id": "2", "category": "签字", "rule_to_check": "必须有签字"}
    undecided["finding"] = {"status": "UNABLE", "suggestions": "签字区域未能读取，需人工复核。"}
    source["audit"]["checks"].append(undecided)
    source["audit"]["counts"] = {"pass_count": 0, "ng_count": 1, "unknown_count": 1}
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        pages = _pages(document)
        summary = _chapter_page(document, "一、结论摘要")
    assert "待审核1项" in summary
    # The stat boxes repeat the same four values; 待审核 stays its own box, not PASS.
    assert "PASS0NG1待审核1不适用0" in summary
    # Owner's ruling on PRD §2.11 四: no A / B and a C passes with conditions; the pending clause is named beside it.
    assert "总评：有条件通过另1项待审核" in summary and "问题总数1项" in summary
    assert "签字区域未能读取，需人工复核。" in "".join(pages)


def test_every_embedded_report_font_is_a_subset():
    """A whole CJK face is ~17 MB; the report embeds only the glyphs it uses, whichever font the runtime has."""
    pdf = render_audit_pdf(report_source())
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        names = {font[3] for page in document for font in page.get_fonts(full=True)}
    assert names and all(re.match(r"^[A-Z]{6}\+", name) for name in names), names
    assert len(pdf) < 2_000_000


def test_copied_report_text_is_the_text_the_report_wrote():
    """Glyphs the CJK font shares (space/no-break space, -/no-break hyphen, ·/・, 一/⼀) copy as the ordinary character.

    Known gap: in the running header Noto may draw a digit with an alternate glyph that only a private-use
    code point names, so that digit copies as private use; this test does not cover it.
    """
    source = report_source()
    source["filename"] = "F01-R10 1号 一人日 控制计划.xlsx"
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        text = "".join(page.get_text() for page in document)
    assert "F01-R10 1号 一人日 控制计划" in text
    assert "四、A · B 类问题明细" in text
    variants = {char for char in text if char in "\u00a0\u2011\u30fb" or 0x2E80 <= ord(char) <= 0x2FDF or 0xF900 <= ord(char) <= 0xFAFF}
    assert not variants, variants


def test_a_pass_with_pending_clauses_passes_and_names_them_and_an_uncovered_clause_is_pending():
    source = report_source()
    audit = source["audit"]
    audit["conclusion"] = "PASS"
    audit["checks"][0]["finding"] = {"status": "PASS", "suggestions": "已核实。"}
    uncovered = deepcopy(audit["checks"][0])
    uncovered.update(finding=None, evidence=[], scope=None, scope_notice="本条要求未完成自动检查。")
    uncovered["rule_item"] = {"id": "2", "category": "签字", "rule_to_check": "必须有供应商签字"}
    audit["checks"].append(uncovered)
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        text = "".join(_pages(document))
        summary = _chapter_page(document, "一、结论摘要")
    assert "总评：通过另1项待审核文件结论：PASS" in summary and "问题总数0项" in summary
    assert "2·签字待审核本条要求未完成自动检查。" in _chapter(text, "六、状态登记")
    assert "2·签字待审核—必须有供应商签字" in _chapter(text, "九、附录 · 检查项全量结果")
    assert "本次未发现问题项，无需整改。" in _chapter(text, "七、整改建议汇总")


def test_a_row_taller_than_a_page_runs_on_over_pages_without_losing_evidence():
    source = report_source()
    check = source["audit"]["checks"][0]
    # A deep-review correction can cite many places; one such row is taller than a page.
    check["evidence"] = [{**check["evidence"][0], "excerpt": f"证据片段{number}：" + "很长的原文摘录" * 12} for number in range(1, 41)] if check.get("evidence") else []
    check["finding"] = {**(check.get("finding") or {}), "status": "NG", "suggestions": "逐条核对的说明。" * 80}
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        text = "".join(_pages(document))
    assert "逐条核对的说明。" in text
    if check["evidence"]:
        assert all(f"证据片段{number}" in text for number in (1, 40))


def test_same_typed_document_obligation_keeps_both_bases_and_highest_urgency():
    source = report_source()
    base = source["audit"]["checks"][0]
    checks = []
    for number, (level, document) in enumerate((("B", "图纸"), ("A", "图纸"), ("A", "过程流程图")), 1):
        check = deepcopy(base)
        check["rule_item"].update(id=f"R{number}", category=f"类别{number}")
        check["evidence"] = []
        check["finding"] = {"status": "NG", "suggestions": f"缺少{document}。", "locator": {"semantic": {"severity": level}}}
        _typed(check, _missing(document, "P1"))
        checks.append(check)
    source["audit"]["checks"] = checks
    source["audit"]["counts"] = {"pass_count": 0, "ng_count": 3, "unknown_count": 0}
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        remediation = _chapter("".join(_pages(document)), "七、整改建议汇总")
    overview = remediation.split("P1立即整改")[0]
    assert overview.count("补交零件号P1的《图纸》") == 1 and overview.count("补交零件号P1的《过程流程图》") == 1
    assert "依据：第1项·审核项R1（类别1）" in remediation and "依据：第2项·审核项R2（类别2）" in remediation
    assert "本次无P2项" in remediation


def test_same_obligation_across_clauses_is_counted_once_but_distinct_wrong_sources_are_not():
    source = report_source()
    source["originals"].update({"wrong-1": "旧提交甲.xlsx", "wrong-2": "旧提交乙.xlsx"})
    inventory = tuple(source["originals"])
    missing = _missing("采购件质量计划（PGQP1）", "A", scope=inventory)
    mismatches = [_wrong("测量报告", "A", part, version, scope=inventory) for part, version in (("B", "wrong-1"), ("C", "wrong-2"))]
    base = source["audit"]["checks"][0]
    checks = []
    for clause, cell in (("U:1", "A2"), ("U:2", "B9")):
        check = deepcopy(base)
        check["rule_item"]["id"] = clause
        check["evidence"][0]["locator"]["cell"] = cell
        check["finding"] = {
            "status": "NG",
            "suggestions": "缺计划，另有两个错件。",
        }
        check["evidence"].extend(point["sources"][0] for point in mismatches)
        _typed(check, missing, *mismatches)
        checks.append(check)
    source["audit"]["checks"] = checks
    source["audit"]["counts"] = {"pass_count": 0, "ng_count": 2, "unknown_count": 0}
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        text = "".join(_pages(document))
        assert "需补交或换交的关联文件：3份" in _chapter(text, "三、问题总览")
        status = _chapter(text, "六、状态登记")
        assert status.count("补交零件号A的《采购件质量计划（PGQP1）》") == 1
        for name, part in (("旧提交甲.xlsx", "B"), ("旧提交乙.xlsx", "C")):
            assert f"当前提交的零件号为{part}" in status
            assert f"{name}·工作表「表头」B2" in _chapter(text, "七、整改建议汇总")
        assert "依据：第2项·审核项U:2（零件号）相关证据位置：尺寸检验报告.xlsx·工作表「检验」B9" in _chapter(text, "七、整改建议汇总")
        appendix = _chapter(text, "九、附录 · 检查项全量结果")
        assert "U:1·" in appendix and "U:2·" in appendix


def test_cross_document_locations_support_the_clause_not_a_guessed_edit_target():
    source = report_source()
    check = source["audit"]["checks"][0]
    source["originals"]["reference"] = "对照表.xlsx"
    ref = {"file_version_id": "reference", "locator": {"kind": "xlsx_cell", "sheet": "规格", "cell": "K9"}, "excerpt": "B"}
    target = check["evidence"][0]
    check["evidence"] = [ref, target, target]
    check["rule_item"].update(category="标识要求", rule_to_check="两份原件的标识须一致")
    check["finding"]["suggestions"] = "两份原件的标识不一致。"
    _typed(check, {"kind": "mismatch", "point_id": "value", "field": "标识", "expected": "A", "actual": "B", "expected_role": "待审文件", "actual_role": "参考文件", "sources": [target, ref]})
    # A second clause has the same displayed category, message and positions, but no common bound obligation.
    other = deepcopy(check)
    other["rule_item"]["id"] = "2"
    source["audit"]["checks"].append(other)
    source["audit"]["counts"]["ng_count"] = 2
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        chapters = "".join(_pages(document))
    remediation = _chapter(chapters, "七、整改建议汇总")
    overview, detail = remediation.split("未定级的不符合项", 1)
    assert overview.count("两处不一致，尚不能确定应改哪一处") == 2
    assert "增补：在「对照表.xlsx" not in remediation
    assert "对照表.xlsx·工作表「规格」K9" in detail
    for clause in ("1", "2"):
        assert f"第{clause}项·审核项{clause}（标识要求）" in detail
    assert "尺寸检验报告.xlsx·工作表「检验」A2" in detail
    assert "相关证据位置" not in overview
    appendix = _chapter(chapters, "九、附录 · 检查项全量结果")
    assert "1·标识要求NG" in appendix and "2·标识要求NG" in appendix


def test_document_obligation_is_not_shown_if_the_checked_submission_is_not_visible():
    from documents.diagnostic_actions import project_diagnostic_actions

    check = report_source()["audit"]["checks"][0]
    _typed(check, _missing("图纸", "P1", scope=("version-one", "restricted")))
    assert project_diagnostic_actions(check, visible_file_ids={"version-one"}, target_file_version_id="version-one") == []
    assert len(project_diagnostic_actions(check, visible_file_ids={"version-one", "restricted"}, target_file_version_id="version-one")) == 1


def test_field_and_document_actions_are_both_visible_with_the_correct_field_location():
    source = report_source()
    check = source["audit"]["checks"][0]
    field_locator = {"kind": "xlsx_cell", "sheet": "封面", "cell": "A9"}
    check["evidence"].append({"file_version_id": "version-one", "locator": field_locator, "excerpt": "偏差认可"})
    _typed(check, _missing("偏差认可汇总清单", "P1"), {"kind": "missing_required_field", "point_id": "deadline", "field": "整改承诺的完成期限", "sources": [check["evidence"][-1]]})
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        remediation = _chapter("".join(_pages(document)), "七、整改建议汇总")
        assert "写明整改承诺的完成期限" in remediation
        assert "补交零件号P1的《偏差认可汇总清单》" in remediation
        assert "工作表「检验」A2」写明整改承诺" not in remediation


def test_typed_cea_field_and_document_remain_independent_in_report():
    source = report_source()
    check = source["audit"]["checks"][0]
    evidence = check["evidence"][0]
    field = {"kind": "missing_required_field", "field": "承诺期限"}
    _typed(check, {**field, "point_id": "deadline", "sources": [evidence]}, _missing("偏差清单", "P1"))
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        remediation = _chapter("".join(_pages(document)), "七、整改建议汇总")
        overview = remediation.split("P1立即整改")[0]
        assert overview.count("写明承诺期限") == 1
        assert overview.count("《偏差清单》") == 1
        assert "工作表「检验」A2" in overview


def test_blocked_clause_is_an_impact_not_another_supplier_action_or_a_promise_of_pass():
    source = report_source()
    check = source["audit"]["checks"][0]
    evidence = check["evidence"]
    check["rule_item"]["id"] = "MSA:1"
    check["finding"]["locator"] = {
        "semantic": {"diagnostic_schema_version": "1", "diagnostic_points": [{"point_id": "part", "kind": "missing_required_field", "field": "计划件号", "sources": evidence}]}
    }
    blocked = deepcopy(check)
    blocked["rule_item"]["id"] = "MSA:6"
    blocked["finding"] = {
        "status": "UNABLE",
        "locator": {
            "semantic": {
                "diagnostic_schema_version": "1",
                "diagnostic_points": [{"kind": "blocked_by", "point_id": "coverage", "dependency_clause_id": "MSA:1", "dependency_point_id": "part", "sources": evidence}],
            }
        },
    }
    source["audit"]["checks"].append(blocked)
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        chapters = "".join(_pages(document))
        assert "先处理「MSA:1」" in _chapter(chapters, "六、状态登记")
        remediation = _chapter(chapters, "七、整改建议汇总")
        assert "写明计划件号" in remediation and "MSA:6" not in remediation


@pytest.mark.parametrize("scope", ["clause", "file", "batch"])
def test_a_schema_2_proof_point_reaches_the_pdf_through_the_same_projection(scope):
    source = report_source()
    check = source["audit"]["checks"][0]
    evidence = check["evidence"][0]
    point = {
        "kind": "target_defect",
        "point_id": "part",
        "merge_scope": scope,
        "field": "计划件号",
        "source": {**evidence, "kind": "structure"},
        "actual": "",
        "expect": {"kind": "non_empty"},
        "rule_quote": "必须填写零件号",
        "unit_sources": [],
    }
    check["finding"]["locator"] = {"semantic": {"diagnostic_schema_version": "2", "proof_points": [point]}}
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        remediation = _chapter("".join(_pages(document)), "七、整改建议汇总")
        assert "补充填写有效的「计划件号」" in remediation and "工作表「检验」A2" in remediation
        assert evidence["file_version_id"] not in remediation
        assert "补齐审核项" not in remediation


def test_each_conflict_in_a_clause_names_only_its_own_two_original_cells():
    source = report_source()
    source["originals"]["list"] = "特性清单.xlsx"
    check = source["audit"]["checks"][0]
    points, evidence = [], []
    for operation, row in (("OP10", 2), ("OP20", 5)):
        left = {"file_version_id": "version-one", "kind": "structure", "locator": {"kind": "xlsx_cell", "sheet": "工序", "cell": f"B{row}"}, "excerpt": "3"}
        right = {"file_version_id": "list", "kind": "structure", "locator": {"kind": "xlsx_cell", "sheet": "样本", "cell": f"K{row}"}, "excerpt": "5"}
        evidence.extend((left, right))
        points.append(
            {
                "kind": "conflict_defect",
                "point_id": f"数量:{operation}",
                "field": "样本数量",
                "left_role": "报告",
                "right_role": "清单",
                "left_value": "3",
                "right_value": "5",
                "left_source": left,
                "right_source": right,
            }
        )
    check["evidence"] = evidence
    check["finding"]["locator"] = {"semantic": {"diagnostic_schema_version": "2", "proof_points": points}}
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        remediation = _chapter("".join(_pages(document)), "七、整改建议汇总")
    first, second = [detail.split("建议截止日", 1)[0] for detail in remediation.split("整改要点：")[1:]]
    for detail, own, other in ((first, 2, 5), (second, 5, 2)):
        assert f"尺寸检验报告.xlsx·工作表「工序」B{own}" in detail and f"特性清单.xlsx·工作表「样本」K{own}" in detail
        assert f"工序」B{other}" not in detail and f"样本」K{other}" not in detail
        assert "相关证据位置" not in detail


def test_unknown_structured_type_does_not_create_a_supplier_edit_or_erase_ng():
    source = report_source()
    check = source["audit"]["checks"][0]
    check["finding"]["locator"] = {"semantic": {"diagnostic_schema_version": "2", "diagnostic_points": [{"kind": "future"}]}}
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        chapters = "".join(_pages(document))
        assert "仍有不符合项" in _chapter(chapters, "七、整改建议汇总")
        assert "补齐审核项" not in chapters


def test_long_unspaced_ascii_locations_wrap_within_single_file_report_margins():
    source = report_source()
    long_file = "REF_PURCHASED_GOODS_QUALITY_PLAN_PGQP1_REVISION_20261214_SUPPLIER_SUBMISSION_V03_FINAL_APPROVED.xlsx"
    long_sheet = "S" * 85
    source["filename"] = long_file
    source["originals"]["version-one"] = long_file
    check = source["audit"]["checks"][0]
    evidence = {"file_version_id": "version-one", "kind": "structure", "locator": {"kind": "xlsx_cell", "sheet": long_sheet, "cell": "AB128"}, "excerpt": "value"}
    check["evidence"] = [evidence]
    check["finding"]["locator"] = {
        "semantic": {
            "diagnostic_schema_version": "2",
            "proof_points": [
                {
                    "kind": "target_defect",
                    "point_id": "part",
                    "merge_scope": "clause",
                    "field": "零件号",
                    "source": evidence,
                    "actual": "",
                    "expect": {"kind": "non_empty"},
                    "rule_quote": "必须填写零件号",
                    "unit_sources": [],
                }
            ],
        }
    }
    with pymupdf.open(stream=render_audit_pdf(source), filetype="pdf") as document:
        right = 595 - 51
        for page in document:
            assert all(word[2] <= right + 0.5 for word in page.get_text("words")), page.number
        flat = "".join("".join(page.get_text().split()) for page in document)
        assert long_file in flat and long_sheet in flat
