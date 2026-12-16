"""Render the four-chapter PPAP quick precheck report."""

from html import escape

from documents.report_layout import Chapter, Table, chapter_title, dash, render_report, text

KIND = "PPAP 预检报告"
LEVEL = {"ok": "可送审", "warn": "有预审提示", "block": "文件级阻断", "unmatched": "未匹配", "reference": "比对资料", "pending": "未执行"}
CONCLUSION = {"pass": "通过", "fail": "不通过", "not_run": "未执行"}
COVER_FIELDS = (("customer", "客户"), ("project", "项目"), ("model", "车型"), ("part_number", "零件号"), ("part", "零件名称"))
READER_FIELDS = ("供应商名称", "PPAP 版本", "SQE 工程师")


def rating(result: dict) -> str | None:
    """Separate admission from clause outcomes, including explicitly deferred work."""
    if result["conclusion"] == "not_run":
        return None
    if result["conclusion"] == "fail":
        return "不通过"
    count = len(result["warnings"])
    if not count:
        return "可以进入正式审核" if result["unreviewed"] else "通过"
    content_count = sum(item.get("scope") == "content" for item in result["warnings"])
    detail = f"发现预审问题 {content_count} 项" if content_count else f"含文件提示 {count} 项"
    return f"{detail}，可以进入正式审核" if result["unreviewed"] else f"有条件通过 · {detail}"


def _rows(rows: list[tuple]) -> list[tuple[str, ...]]:
    return [tuple(text(cell) for cell in row) for row in rows]


def _type_name(source: dict, document_type: str | None) -> str:
    """A recognized type by its standard name: a dictionary code through the register's one table (``type_names``), a type name as recognized."""
    return (source["type_names"].get(document_type) or document_type) if document_type else "—"


def _cover(source: dict) -> str:
    overall = rating(source["precheck"])
    no_target = source["precheck"].get("no_target_reason")
    recognition = source.get("recognition") or {}
    rows = [(label, dash(recognition.get(key))) for key, label in COVER_FIELDS]
    rows += [("检查日期", text(source["generated_at"][:10]))]
    rows += [(label, "") for label in READER_FIELDS]
    table = "".join(f"<tr><th>{escape(label)}</th><td>{value}</td></tr>" for label, value in rows)
    return (
        "<h1>PPAP 快速预检报告</h1>"
        + (f"<p class='kind'>审核任务 {text(source['task_number'])}</p>" if source.get("task_number") else "<p class='kind'>　</p>")
        + f"<table>{table}</table>"
        + (f"<p>总评：<b>{text(overall)}</b></p>" if overall else "")
        + (f"<p>本批无送审文件。{text(no_target)}。</p>" if no_target else "")
        + "<p class='meta'>供应商名称、PPAP 版本与 SQE 工程师请下载后自行补充。</p>"
    )


def _quick_card(item: dict) -> str:
    fields = (("文件", "filename"), ("位置", "location"), ("证据", "evidence"), ("问题", "problem"), ("整改方法", "action"))
    heading = f"{text(item['number'])} ｜ {text(item['code'])} {text(item['title'])}"
    return f"<h3>{heading}</h3><div class='card'>" + "".join(f"<p><b>{label}：</b>{dash(item.get(key))}</p>" for label, key in fields) + "</div>"


def render_precheck_pdf(source: dict) -> bytes:
    """Render the precheck result with its task number, generation time, and recognized cover fields."""
    result = source["precheck"]
    blocks, statuses = result["blocks"], result["statuses"]
    content = [item for item in result["warnings"] if item.get("scope") == "content"]
    notices = [item for item in result["warnings"] if item.get("scope") == "file"]
    no_target = result.get("no_target_reason")
    failed = next((item["note"] for item in statuses if item.get("scope") == "recognition" and item["code"] == "未执行"), None)
    admission = "否" if no_target or failed or result["conclusion"] == "fail" else "是" if result["conclusion"] == "pass" else "待识别完成"
    overall = rating(result)
    verdict = f"总评：<b>{text(overall)}</b>　" if overall else f"结论：{CONCLUSION[result['conclusion']]}　"
    summary: list[str | Table] = [f"<p>{verdict}<b>能否进入正式审核：{admission}</b></p>"]
    if no_target:
        summary.append(f"<p><b>本批无送审文件。</b>{text(no_target)}。{'请返回上传，选择要审核的文件。' if not failed else ''}</p>")
    elif failed:
        summary.append(f"<p>{text(failed)}</p>")
    if images := result.get("image_files"):
        summary.append(f"<p>本批有 {len(images)} 份图像型原件：{text('、'.join(row['filename'] for row in images))}。需要进一步取证。</p>")
    summary.extend(
        [
            f"<p>文件级阻断 {len(blocks)} 项　快速预审问题 {len(content)} 项　待正式审核核实 {result['unreviewed']} 条</p>",
            "<p>预检检查文件能否送审，并核对部分轻量条款。预检免费，不调用模型。可送审仅表示满足受理条件。</p>",
            Table(
                "表 1-1 文件集",
                ("序号", "文件", "客户", "类型", "状态"),
                _rows([(index, row["filename"], row["customer"] or "—", _type_name(source, row["document_type"]), LEVEL[row["level"]]) for index, row in enumerate(result["files"], 1)]),
                nowrap=(0, 4),
            ),
        ]
    )
    problems = [
        "<p>以下是从正式客户条款取得的确定性问题。问题提示不拦截开始审核。正式审核将完整执行适用条款并出具报告。</p>",
        *([_quick_card(item) for item in content] or ["<p>零模型快速预审未发现确定性问题。</p>"]),
        *(f"<p>{text(item['filename'])}：{text(item['note'])}</p>" for item in statuses if item["code"] == "S07"),
    ]
    remaining: list[str | Table] = [
        f"<p><b>待正式审核核实 {result['unreviewed']} 条。</b>未纳入预检的条款、签字、印章、扫描页和复杂比对均留到正式审核核实。预检结论不替代正式审核结论。</p>",
        *(_quick_card(item) for item in notices),
    ]
    for row in result["files"]:
        if criteria := row.get("criteria"):
            remaining.append(
                Table(
                    row["filename"],
                    ("条款", "检查项", "快速预审结果", "位置", "说明"),
                    _rows([(item["criterion_id"], item["criterion"], item["result"], item["location"], item["reason"]) for item in criteria]),
                    nowrap=(0, 2),
                )
            )
    remaining.extend(f"<p>{text(item['filename'])}：{text(item['note'])}</p>" for item in statuses if item["code"] in {"S01", "S02"})
    chapters = [
        Chapter(chapter_title(1, "结论摘要与文件集"), summary),
        Chapter(chapter_title(2, "文件级受理阻断"), [_quick_card(item) for item in blocks] or ["<p>无文件级受理阻断。</p>"]),
        Chapter(chapter_title(3, "快速预审发现的问题"), problems),
        Chapter(chapter_title(4, "待正式审核核实范围与说明"), remaining),
    ]
    name = f"{source['task_number']}-预检报告" if source.get("task_number") else "预检报告"
    return render_report(cover=_cover(source), chapters=chapters, name=name, kind=KIND, date=source["generated_at"][:10])
