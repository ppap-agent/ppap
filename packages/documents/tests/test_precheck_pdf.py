import pymupdf
import pytest
from documents.precheck_pdf import render_precheck_pdf

CHAPTERS = ("封面", "一、结论摘要与文件集", "二、文件级受理阻断", "三、快速预审发现的问题", "四、待正式审核核实范围与说明")
TARGET = {"file_version_id": "internal-plan-id", "filename": "控制计划.xlsx", "level": "ok", "document_type": "T08", "customer": "UAES"}
RESULT = {"outline_version": "clause-precheck v1", "conclusion": "pass", "files": [TARGET], "blocks": [], "warnings": [], "statuses": [], "unreviewed": 0}
SOURCE = {
    "task_number": "PPAP-1",
    "generated_at": "2026-11-12 10:00",
    "recognition": {"customer": "联合汽车电子有限公司", "project": "项目A", "model": None, "part_number": "F01RD0Y776", "part": "支架"},
    "type_names": {"T08": "控制计划"},
}


def render(**result):
    return render_precheck_pdf({**SOURCE, "precheck": {**RESULT, **result}})


def pages_of(document):
    return ["".join(page.get_text().split()) for page in document]


def chapters_of(document):
    pages = pages_of(document)
    chapters = document.get_toc()
    starts = [page - 1 for _, _, page in chapters]
    return ["".join(pages[start:end]) for start, end in zip(starts, [*starts[1:], len(pages)], strict=True)]


def finding(number, code, title, *, scope="file", location=None, evidence, problem, action, **fields):
    return {
        "number": number,
        "code": code,
        "title": title,
        "scope": scope,
        "filename": TARGET["filename"],
        "location": location or TARGET["filename"],
        "evidence": evidence,
        "problem": problem,
        "action": action,
        **fields,
    }


def test_clean_precheck_has_a_cover_linked_contents_and_four_chapters():
    with pymupdf.open(stream=render(), filetype="pdf") as document:
        pages = pages_of(document)
        toc = document.get_toc()
        assert tuple(title for _, title, _ in toc) == CHAPTERS
        assert pages[1].startswith("目录封面1")
        assert [link["page"] for link in document[1].get_links()] == [page - 1 for _, _, page in toc]
        for _, title, page in toc[1:]:
            assert pages[page - 1].startswith(title)
        cover = pages[0]
        assert cover.startswith("PPAP快速预检报告审核任务PPAP-1")
        fields = ("客户联合汽车电子有限公司", "项目项目A", "车型—", "零件号F01RD0Y776", "零件名称支架", "检查日期2026-11-12", "供应商名称", "PPAP版本", "SQE工程师")
        positions = [cover.index(field) for field in fields]
        assert positions == sorted(positions) and "第1/" not in cover
        assert "总评：通过" in cover and "总评：通过能否进入正式审核：是" in pages[2]
        assert "文件级阻断0项快速预审问题0项待正式审核核实0条" in pages[2]
        assert "控制计划.xlsxUAES控制计划可送审" in pages[2] and "合规" not in pages[2] and "T08" not in pages[2]
        assert "无文件级受理阻断" in pages[3] and "零模型快速预审未发现确定性问题" in pages[4]
        assert pages[2].endswith(f"PPAP-1-预检报告PPAP预检报告2026-11-12第3/{len(pages)}页")
        metadata = document.metadata
        assert metadata["title"] == "PPAP-1-预检报告" and metadata["subject"] == "PPAP 预检报告"
        assert all(not metadata[key] for key in ("author", "keywords", "creator", "producer", "creationDate", "modDate"))
        assert not document.get_xml_metadata()
        assert all("internal-plan-id" not in page for page in pages)


def test_deferred_clauses_are_not_passes_even_without_a_warning():
    reason = "此条款不在快速预检范围内，待正式审核核实"
    clause = {"criterion_id": "CP:7", "criterion": "工序覆盖", "result": "待正式审核", "location": "", "reason": reason, "unread": True}
    with pymupdf.open(stream=render(files=[{**TARGET, "criteria": [clause]}], unreviewed=1), filetype="pdf") as document:
        cover, summary, _, _, remaining = chapters_of(document)
    assert "总评：通过" not in cover + summary
    assert "可以进入正式审核" in cover and "待正式审核核实1条" in summary
    assert "CP:7" in remaining and reason in remaining


def test_content_warnings_include_the_full_mismatch_card_and_file_notices_go_with_deferred_checks():
    content = finding(
        "W-01", "CP:1", "控制计划类型", scope="content", location="工作表「控制计划」A1", evidence="类型栏为空", problem="控制计划类型缺失", action="填写控制计划类型", action_kind="complete_field"
    )
    mismatch = finding(
        "W-02",
        "CP:2",
        "图纸零件号",
        scope="content",
        location="图纸.xlsx › 工作表「原图」B3",
        evidence="B75-X",
        problem="图纸零件号不一致",
        action="提供零件号 b75-X 的图纸",
        action_kind="supply",
        mismatch_file_version_id="internal-drawing-id",
    )
    scan = finding("W-03", "SCAN", "局部或全文无文字层", filename="扫描件.pdf", evidence="第 1 页无文字层", problem="预检未读取第 1 页", action="提供文字版 PDF")
    read = finding("W-04", "READ", "原件文字读取提示", evidence="文字未完整读取", problem="需核对原件", action="提供可编辑原件")
    status = {"code": "S07", "scope": "content", "filename": TARGET["filename"], "note": "比对源零件号不一致，该项无法比对。"}
    criteria = [{"criterion_id": "CP:3", "criterion": "签字", "result": "待正式审核", "location": "", "reason": "需正式审核调用模型核实原件事实"}]
    with pymupdf.open(stream=render(files=[{**TARGET, "level": "warn", "criteria": criteria}], warnings=[content, mismatch, scan, read], statuses=[status], unreviewed=1), filetype="pdf") as document:
        cover, summary, blocks, problems, remaining = chapters_of(document)
    assert "总评：发现预审问题2项，可以进入正式审核" in cover and "能否进入正式审核：是" in summary
    assert "文件级阻断0项快速预审问题2项待正式审核核实1条" in summary and "无文件级受理阻断" in blocks
    assert all(value in problems for value in ("W-01｜CP:1", "位置：工作表「控制计划」A1", "证据：类型栏为空", "整改方法：填写控制计划类型"))
    assert all(value in problems for value in ("W-02｜CP:2", "位置：图纸.xlsx›工作表「原图」B3", "证据：B75-X", "整改方法：提供零件号b75-X的图纸", status["note"]))
    assert all(value not in problems for value in ("SCAN", "READ", "internal-drawing-id"))
    assert all(value in remaining for value in ("待正式审核核实1条", "W-03｜SCAN", "W-04｜READ", "CP:3", "需正式审核调用模型核实原件事实"))
    with pymupdf.open(stream=render(warnings=[scan, read]), filetype="pdf") as document:
        assert "总评：有条件通过·含文件提示2项" in pages_of(document)[0]


def test_failed_precheck_lists_all_three_file_gates_with_their_evidence_and_fix():
    blocks = [
        finding("B-01", "B01", "文件无法解析", filename="加密.xlsx", evidence="文件加密", problem="文件无法读取", action="解除密码后重新上传"),
        finding("B-02", "B02", "多版本并存且无唯一有效件", evidence="同名文件内容不同", problem="同一零件提交了两份同名文件", action="只保留一份有效文件"),
        finding("B-03", "B03", "对象身份不可归属", filename="对象不明.xlsx", evidence="零件与项目均不明确", problem="无法确定归属", action="核对零件和项目"),
    ]
    with pymupdf.open(stream=render(conclusion="fail", blocks=blocks), filetype="pdf") as document:
        cover, summary, blocked, problems, _ = chapters_of(document)
    assert "总评：不通过" in cover and "总评：不通过能否进入正式审核：否" in summary
    assert "文件级阻断3项" in summary
    for block in blocks:
        assert f"{block['number']}｜{block['code']}{block['title']}" in blocked
        for label, key in (("文件", "filename"), ("证据", "evidence"), ("问题", "problem"), ("整改方法", "action")):
            assert f"{label}：{block[key]}" in blocked
        assert block["number"] not in problems


@pytest.mark.parametrize("reason", ["比对资料不单独送审", "未勾选送审文件", "未匹配到审核规则"])
def test_no_targets_are_stated_on_the_cover_and_in_the_summary(reason):
    with pymupdf.open(stream=render(conclusion="not_run", files=[], no_target_reason=reason), filetype="pdf") as document:
        cover, summary, *_ = chapters_of(document)
    assert all("本批无送审文件。" + reason in chapter for chapter in (cover, summary))
    assert "结论：未执行能否进入正式审核：否" in summary and "请返回上传，选择要审核的文件" in summary
    assert "总评" not in cover + summary


@pytest.mark.parametrize("failed", [False, True])
def test_recognition_failure_prompts_retry_and_pending_recognition_waits(failed):
    retry = "有文件识别失败，请核对后重新识别"
    status = {"filename": TARGET["filename"], "code": "未执行", "scope": "recognition" if failed else "file", "note": retry + "。" if failed else "识别尚未完成。"}
    with pymupdf.open(stream=render(conclusion="not_run", statuses=[status], files=[{**TARGET, "level": "pending"}]), filetype="pdf") as document:
        cover, summary, *_ = chapters_of(document)
    assert "总评" not in cover + summary and "结论：未执行" in summary
    if failed:
        assert retry in summary and "能否进入正式审核：否" in summary
    else:
        assert "能否进入正式审核：待识别完成" in summary


def test_image_files_are_named_in_the_summary_and_admission_stays_open():
    images = [{"filename": "扫描件.pdf"}, {"filename": "样品.jpg"}]
    with pymupdf.open(stream=render(image_files=images), filetype="pdf") as document:
        _, summary, *_ = chapters_of(document)
    assert "能否进入正式审核：是" in summary
    assert "本批有2份图像型原件：扫描件.pdf、样品.jpg。需要进一步取证。" in summary
    assert "文件级阻断0项快速预审问题0项" in summary


def test_missing_task_number_uses_the_generic_report_name():
    pdf = render_precheck_pdf({**SOURCE, "task_number": None, "precheck": RESULT})
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        assert document.metadata["title"] == "预检报告"
        assert "审核任务" not in "".join(pages_of(document))
