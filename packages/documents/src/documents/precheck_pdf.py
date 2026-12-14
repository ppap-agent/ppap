"""Render the current quick precheck or a legacy frozen precheck report."""

from html import escape

from documents.report_layout import Chapter, Table, chapter_title, dash, render_report, text

KIND = "PPAP 预检报告"
LEVEL = {"ok": "合规", "warn": "警告", "block": "阻断", "unmatched": "未匹配", "reference": "比对资料", "pending": "未执行"}
CONCLUSION = {"pass": "通过", "fail": "不通过", "not_run": "未执行"}
COVER_FIELDS = (("customer", "客户"), ("project", "项目"), ("model", "车型"), ("part_number", "零件号"), ("part", "零件名称"))
READER_FIELDS = ("供应商名称", "PPAP 版本", "SQE 工程师")
SCOPE_NOTE = "本预检只判定「本批能否被可靠审核」，不判定「文件是否合规」，不执行修复与复检。「通过」只表示「能审」，不表示「审过了没问题」。"
WARN_NOTE = "下列警告不拦截放行，但 100% 随本报告移交正式审核。正式审核不得因「预检已通过」而跳过下列任何一条指向的字段。警告是移交清单，不是免检证明。"
LIMITS = (
    "本预检不判定文件是否符合客户要求、IATF 16949 或 AIAG PPAP 标准。",
    "本预检无法区分「真缺项」与「本批次未提交」，缺项类结论只能表述为「本批次未识别到」。",
    "未声明提交范围时按部分提交推定，相关缺失类判定不构成缺件阻断。",
    "警告项不拦截放行，但已全部列入第五章并随本报告移交正式审核。",
    "正式审核不得因「预检已通过」而跳过警告项指向的字段。警告是移交清单，不是免检证明。",
    "本预检不执行修复、补全、格式转换与整改后复检。",
    "内容级按 PPAP-00-A 路由到的分则逐条列报：本期未实现或需要图像、跨文件比对的判定项标「未执行」并写明原因，不按满足计。",
)
# Outline §11.10 chapter six: every status category is listed, with 本批无 when nothing falls into it;
# a status code outside this list is still registered, under its own code.
STATUS_CATEGORIES = (
    ("范围外", "S01"),
    ("规则不适配", "S02"),
    ("移交", "S03"),
    ("对端未到", "S04"),
    ("受控模板缺结构", "S05"),
    ("未完成全量统计", "S06"),
    ("比对源错配", "S07"),
    ("未执行", "未执行"),
)
# What an empty category reads; S05 has no controlled template on register to apply to.
EMPTY = {"S05": "本批无（当前无在册受控模板）"}
UNREVIEWED_NOTE = (
    "S03、S04、S05、S06、S07 为该判而没判成的判定项，计入「未审条数」（S06 按未判条数计）；"
    "原件读不出（文件无法读取、无文字层、未识别出表格）而未执行的判定项不记 S06、不记级别，也计入「未审条数」；S01、S02 本就不该判，不计。"
)


def rating(result: dict) -> str | None:
    """PRD §2.11 四: 不通过 with any block; 有条件通过 with warnings only, always named with their count;
    通过 with neither. 未执行 is a conclusion without an overall rating (None)."""
    if result["conclusion"] == "not_run":
        return None
    if result["conclusion"] == "fail":
        return "不通过"
    count = len(result["warnings"])
    if not count:
        return "通过"
    if _legacy(result):
        return f"有条件通过 · 含警告 {count} 项"
    content_count = sum(item.get("scope") == "content" for item in result["warnings"])
    return f"有条件通过 · 发现预审问题 {content_count} 项" if content_count else f"有条件通过 · 含文件提示 {count} 项"


def _legacy(result: dict) -> bool:
    return str(result.get("outline_version") or "").startswith("PPAP-00")


def _rows(rows: list[tuple]) -> list[tuple[str, ...]]:
    return [tuple(text(cell) for cell in row) for row in rows]


def _card(item: dict) -> str:
    """Outline §11.6: a heading 「编号 ｜ 问题」 and the ten fields of §11.4; a field without data reads —."""
    fields = (
        ("位置", item["location"]),
        ("证据", item["evidence"]),
        ("判定依据", None),
        ("原因码", f"{item['code']} {item['title']}"),
        ("影响", None),
        ("整改建议", item["action"]),
        ("责任侧", item["responsibility"]),
        ("置信度", None),
        ("关联", None),
        ("出处", None),
    )
    return f"<h3>{text(item['number'])} ｜ {text(item['problem'])}</h3><div class='card'>" + "".join(f"<p><b>{label}：</b>{dash(value)}</p>" for label, value in fields) + "</div>"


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
    title = "PPAP 数据标准化预检报告" if _legacy(source["precheck"]) else "PPAP 快速预检报告"
    return (
        f"<h1>{title}</h1>"
        + (f"<p class='kind'>审核任务 {text(source['task_number'])}</p>" if source.get("task_number") else "<p class='kind'>　</p>")
        + f"<table>{table}</table>"
        + (f"<p>总评：<b>{text(overall)}</b></p>" if overall else "")
        + (f"<p>本批无送审文件。{text(no_target)}。</p>" if no_target else "")
        + "<p class='meta'>供应商名称、PPAP 版本与 SQE 工程师请下载后自行补充。</p>"
    )


def render_precheck_pdf(source: dict) -> bytes:
    """`source` holds the user-visible task_number (may be empty), generated_at, the recognized cover fields, the `precheck_task` result and the register's ``type_names``."""
    result = source["precheck"]
    if not _legacy(result):
        return _render_quick_precheck(source)
    blocks, warnings, statuses = result["blocks"], result["warnings"], result["statuses"]
    findings = blocks + warnings
    by_code: dict[str, list[str]] = {}
    for item in findings:
        by_code.setdefault(item["code"], []).append(item["number"])
    sides = sorted({item["responsibility"] for item in findings})
    overall = rating(result)
    verdict = f"总评：<b>{text(overall)}</b>" if overall else f"结论：{CONCLUSION[result['conclusion']]}"
    no_target = result.get("no_target_reason")
    failed = next((item["note"] for item in statuses if item.get("scope") == "recognition" and item["code"] == "未执行"), None)
    admission = "否" if no_target or failed or result["conclusion"] == "fail" else "是" if result["conclusion"] == "pass" else "待识别完成"
    guidance = ""
    if no_target:
        guidance = f"<b>本批无送审文件。</b>{text(no_target)}。"
        if not failed:
            guidance += "请返回上传，选择要审核的文件。"
    elif failed:
        guidance = text(failed)
    # 总纲 §5.2 注 ①②: image-type files are stated on the first screen and asked for as a batch-level W01,
    # outside the warning count, the file levels and the overall rating.
    images = [row["filename"] for row in result.get("image_files") or []]
    worst = blocks[0]["problem"] if blocks else warnings[0]["problem"] if warnings else "未发现阻断或警告。"
    summary = [
        *([f"<p><b>本批 {len(images)} 份为图像型，取值类结论需下游复核。</b></p>"] if images else []),
        *([f"<p>{guidance}</p>"] if guidance else []),
        f"<p>{verdict}　能否进入正式审核：{admission}</p>"
        f"<p>阻断 {len(blocks)} 项　警告 {len(warnings)} 项　未审 {result['unreviewed']} 条</p>"
        f"<p>原因码分布：{text('、'.join(f'{code}×{len(numbers)}' for code, numbers in sorted(by_code.items())) or '无')}</p>"
        f"<p>一句话判断：{text(worst)}</p><p>{SCOPE_NOTE}</p>",
        f"<p class='meta'>总纲版本：{text(result['outline_version'])}　生成时间：{text(source['generated_at'])}</p>",
    ]
    scope = [
        Table(
            "表 2-1 文件集",
            ("序号", "文件", "客户", "类型", "文件级结论"),
            _rows([(index, row["filename"], row["customer"] or "—", _type_name(source, row["document_type"]), LEVEL[row["level"]]) for index, row in enumerate(result["files"], 1)]),
            nowrap=(0, 4),
        ),
        "<p>范围判定：未声明提交范围，按部分提交推定。</p>",
    ]
    overview = [
        Table(
            "表 3-1 级别 × 责任侧",
            ("责任侧", "阻断", "警告", "合计"),
            _rows(
                [
                    (
                        side,
                        sum(1 for item in blocks if item["responsibility"] == side),
                        sum(1 for item in warnings if item["responsibility"] == side),
                        sum(1 for item in findings if item["responsibility"] == side),
                    )
                    for side in sides
                ]
            ),
        ),
        Table("表 3-2 原因码分布", ("原因码", "条数", "涉及问题号"), _rows([(code, len(numbers), "、".join(numbers)) for code, numbers in sorted(by_code.items())])),
    ]
    register_rows = []
    known = {code for _category, code in STATUS_CATEGORIES}
    others = tuple((code, code) for code in dict.fromkeys(row["code"] for row in statuses) if code not in known)
    for category, code in STATUS_CATEGORIES + others:
        rows = [row for row in statuses if row["code"] == code]
        register_rows += [(category, code, row["filename"], row["note"]) for row in rows] or [(category, code, "—", EMPTY.get(code, "本批无"))]
    remediation: list = [
        Table(f"7.{index} {side}", ("文件", "应改为", "关联问题号"), _rows([(item["filename"], item["action"], item["number"]) for item in findings if item["responsibility"] == side]))
        for index, side in enumerate(sides, 1)
    ]
    if images:
        remediation.append(Table(f"7.{len(sides) + 1} 整批", ("原因码", "文件", "应改为"), _rows([("W01", "、".join(images), "补可检索文本版")]), nowrap=(0,)))
    routes = "、".join(f"{row['filename']} → {row['entry_key']}" for row in result["files"] if row.get("entry_key"))
    chapters = [
        Chapter(chapter_title(1, "结论摘要"), summary),
        Chapter(chapter_title(2, "提交范围与文件集"), scope),
        Chapter(chapter_title(3, "问题总览"), overview),
        Chapter(chapter_title(4, "阻断项明细"), [_card(item) for item in blocks] or ["<p>无阻断项。</p>"]),
        Chapter(chapter_title(5, "警告项明细"), [f"<p>{WARN_NOTE}</p>", *([_card(item) for item in warnings] or ["<p>无警告项。</p>"])]),
        Chapter(
            chapter_title(6, "状态登记"), [f"<p>未审 {result['unreviewed']} 条。{UNREVIEWED_NOTE}</p>", Table("表 6-1 状态登记", ("类别", "状态", "条目", "说明"), _rows(register_rows), nowrap=(1,))]
        ),
        Chapter(chapter_title(7, "整改建议汇总"), remediation or ["<p>无需整改。</p>"]),
        Chapter(chapter_title(8, "结论作用域与局限性声明"), ["".join(f"<p>· {line}</p>" for line in LIMITS)]),
        Chapter(
            chapter_title(9, "附录 · 检查项全量结果"),
            [
                Table("表 9-1 文件级检查", ("文件", "可解析", "身份归属", "版本唯一", "规则覆盖", "识别字段"), _rows([_row_result(row, findings, statuses) for row in result["files"]])),
                *(block for row in result["files"] for block in _criteria(row)),
                "<p>结论为不通过时，材料侧问题须完成线下整改后重新提交，重新以无状态方式执行；本预检不包含整改后复检流程。</p>",
            ],
        ),
        Chapter(chapter_title(10, "附录 · 分则附加节"), [f"<p>路由结果：{text(routes or '无')}。</p>"]),
    ]
    return render_report(cover=_cover(source), chapters=chapters, name=f"{source['task_number']}-预检报告" if source.get("task_number") else "预检报告", kind=KIND, date=source["generated_at"][:10])


def _quick_card(item: dict) -> str:
    fields = (("文件", "filename"), ("位置", "location"), ("证据", "evidence"), ("问题", "problem"), ("整改方法", "action"))
    heading = f"{text(item['number'])} ｜ {text(item['code'])} {text(item['title'])}"
    return f"<h3>{heading}</h3><div class='card'>" + "".join(f"<p><b>{label}：</b>{dash(item.get(key))}</p>" for label, key in fields) + "</div>"


def _render_quick_precheck(source: dict) -> bytes:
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
            "<p>预检运行文件级受理门禁和客户条款快检。预检免费，不使用模型或消耗点数。「通过」表示可以进入正式审核。</p>",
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
        f"<p><b>待正式审核核实 {result['unreviewed']} 条。</b>签字、印章、扫描件、需要语义模型或多步核对的内容，由正式审核取证。预检结论不替代正式审核结论。</p>",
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


def _criteria(row: dict) -> list:
    """Every criterion of the routed rule entry, so what was not checked is visible, not counted as met."""
    if not row.get("entry_key"):
        return []
    criteria = row.get("criteria")
    if criteria is None:
        return [f"<p><b>{text(row['filename'])}</b>（{text(row['entry_key'])}）：原件未能读取，内容级未执行。</p>"]
    done = sum(1 for item in criteria if item["result"] != "未执行")
    rows = [(item["criterion_id"], item["criterion"], item["result"], item.get("code") or "", item.get("location") or "", item.get("reason") or item.get("evidence") or "") for item in criteria]
    caption = f"{row['filename']}（{row['entry_key']}，{len(criteria)} 项，已判定 {done} 项）"
    return [Table(caption, ("判定项", "内容", "结果", "原因码", "位置", "说明"), _rows(rows), nowrap=(0, 2, 3))]


def _row_result(row: dict, findings: list[dict], statuses: list[dict]) -> tuple:
    """One row per file; a check after a stopping failure is not executed (outline §6)."""
    file_level = [item for item in statuses if item.get("scope") != "content"]
    codes = {item["code"] for item in findings + file_level if item["file_version_id"] == row["file_version_id"]}
    if "未执行" in codes:
        return (row["filename"], *["未执行"] * 5)
    if "B01" in codes:
        return (row["filename"], "不满足（B01）", *["未执行"] * 4)
    if "B03" in codes:
        return (row["filename"], "满足", "不满足（B03）", *["未执行"] * 3)
    for code in ("S01", "S02"):
        if code in codes:
            return (row["filename"], "满足", "满足", "未执行", code, "未执行")
    return (row["filename"], "满足", "满足", "不满足（B02）" if "B02" in codes else "满足", "满足", "警告（W02）" if "W02" in codes else "满足")
