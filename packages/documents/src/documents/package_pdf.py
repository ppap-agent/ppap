"""The package report PDF of one round, and the plain wording the Feishu report document shares with it.

It renders the frozen ``package_input`` only (INV-11, INV-14): one package conclusion, what is missing in four kinds
each counted apart, every file's figures as a report's chapter one counts them (a file whose figures are not its own
report's says so), the problem table (A, B, 未定级, C, with a finding's
items and its checks apart) and the problem details. A type of the customer's type set that no input has
is listed as not submitted, never as complete and never counted as missing; no wording says nothing is missing. A
round that did not run to its end says, as its opinion, to submit again, and lists no items. ``file_version_id`` keys
are never rendered.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import datetime
from itertools import groupby
from zoneinfo import ZoneInfo

from documents.audit_pdf import deep_review_notice
from documents.report_layout import Chapter, Table, breakable, chapter_title, render_report, text

KIND = "PPAP 整包审核报告"
MACHINE_FIRST = "机器初审，以人工确认和签发为准，不代表客户批准"
# The opinion's words for the package (NG: a supplier item; UNKNOWN: only items a person decides; PASS: none).
CONCLUSION = {"NG": "不符合", "UNKNOWN": "待审核", "PASS": "符合", "INCOMPLETE": "审核未完成"}
ABSENT = "未提交，是否必交以本次提交等级为准，不计入缺件数"
NOT_DECIDED = "系统不逐项判断上一轮问题是否已解决"
CHAPTERS = ("整包结论与缺失", "逐文件结果", "问题简表", "问题明细")
COVER_FIELDS = (("customer", "客户"), ("project", "项目"), ("model", "车型"), ("part_number", "零件号"), ("part", "零件名称"))
FILE_HEAD = ("序号", "文件 / 类型 / 单份报告", "结论", "总评", "不符合", "待审核")
PROBLEM_HEAD = ("级别", "文件", "条款", "问题", "整改项", "待核对", "谁处理")
# A file whose clauses original facts confirmed after the audit settled: its figures are not its own report's.
FACTS = "已按确认的原件事实计数"
# A file whose report, frozen when its round ended, counts otherwise than the round's results do today.
DIFFERS = "与单份报告的数字不同：单份报告按当时的口径生成"
CHECK_HEAD = ("编号", "文件", "位置", "核对内容")


def audit_date(source: dict) -> str:
    value = source.get("audited_at") or source["generated_at"]
    return datetime.fromisoformat(value).astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")


def level_word(level: str | None) -> str:
    return level or "未定级"


def numbers_text(numbers: Iterable[str]) -> str:
    """Item numbers as one line, three or more in a row of one round and kind as a span: 「1-10～1-60、1-S2」."""
    runs: list[list[tuple[str, int, str]]] = []
    for number in numbers:
        found = re.fullmatch(r"(.*?)(\d+)", number)
        entry = (found.group(1), int(found.group(2)), number) if found else (number, -1, number)
        if runs and found and runs[-1][-1][0] == entry[0] and runs[-1][-1][1] == entry[1] - 1:
            runs[-1].append(entry)
        else:
            runs.append([entry])
    return "、".join(part for run in runs for part in ([f"{run[0][2]}～{run[-1][2]}"] if len(run) >= 3 else [entry[2] for entry in run]))


def _stacked(value: str, width: int = 12) -> str:
    """A cell of item numbers (or of who acts) for an unwrapped column, as lines of about ``width`` characters broken
    only between numbers: MuPDF would split 「1-S52」 at its hyphen, or squeeze the column's header, where it wraps."""
    lines: list[str] = []
    for part in re.split(r"(?<=[、；])", value):
        if lines and len(lines[-1]) + len(part) <= width:
            lines[-1] += part
        else:
            lines.append(part)
    return "<br/>".join(text(line) for line in lines)


def identity_text(field: dict) -> str:
    """One identity field of the cover: its value when every audited file reads that one; otherwise every value with
    how many files read it, and how many read none (strict identity: no value is picked for the package)."""
    values, unread = field["values"], field["unread"]
    if not values:
        return "未识别"
    if len(values) == 1 and not unread:
        return values[0]["value"]
    named = "、".join(f"{entry['value']}（{entry['files']} 份）" for entry in values)
    return ("各文件不同：" if len(values) > 1 else "") + named + (f"；{unread} 份未识别" if unread else "")


def report_subject(package: dict) -> str:
    return "本节点" if package.get("scope", {}).get("node_name") else "整包"


def conclusion_line(package: dict) -> str:
    """The package conclusion in one sentence; a round that did not run to its end gives none and is submitted again."""
    subject = report_subject(package)
    counts = package["counts"]
    items, missing, checks = counts["fixes"] + counts["missing"], counts["missing"], counts["checks"]
    match package["conclusion"]:
        case "INCOMPLETE":
            if package.get("execution") == "completed":
                return f"审核取证未完成，本轮不给{subject}结论。已证实的问题见问题简表，未完成的检查见待核对项。"
            return f"审核未完成，本轮不给{subject}结论，请重新提交。{len(package['missing']['no_result'])} 份送审文件没有取得结果，见「已送审但无法判断的文件」。"
        case "NG":
            return f"{subject}结论：不符合。需供应商整改 {items} 项" + (f"（含补交文件 {missing} 份）" if missing else "") + (f"，另有 {checks} 项待核对。" if checks else "。")
        case "UNKNOWN":
            return f"{subject}结论：待审核。没有不符合的条款，{checks} 项待核对。"
        case _:
            return f"{subject}结论：符合。没有不符合的条款，也没有待核对项。"


def scope_line(package: dict) -> str:
    scope = package["scope"]
    return f"客户规则：{package['rule_group']}；送审 {scope['targets']} 份，比对资料 {scope['references']} 份；审核日期 {audit_date(package)}。"


def previous_line(package: dict) -> str | None:
    """What a re-audit says of the round before it: the counts its own package report gave, never which of its items
    are solved; a round that did not run to its end has no counts."""
    previous = package.get("previous")
    if not previous:
        return None
    counts = package["counts"]
    before = "上一轮审核未完成" if previous["conclusion"] == "INCOMPLETE" else f"上一轮整改项 {previous['fixes'] + previous['missing']} 项、待核对 {previous['checks']} 项"
    now = "本轮审核未完成" if package["conclusion"] == "INCOMPLETE" else f"本轮整改项 {counts['fixes'] + counts['missing']} 项、待核对 {counts['checks']} 项"
    compared = previous["conclusion"] != "INCOMPLETE" and package["conclusion"] != "INCOMPLETE"
    return (
        f"本轮是对任务 {previous['task_number']} 第 {previous['round_number']} 轮的重审：{before}，{now}。"
        + (f"{NOT_DECIDED}，" if compared else "")
        + f"请对照上一轮{report_subject(package)}报告（{previous['filename']}）。"
    )


def pending_note(package: dict) -> str | None:
    """The 待审核 count beside the 待核对 one, with what each counts."""
    pending = package["missing"]["pending"]
    if not pending:
        return None
    return (
        f"另有待审核项 {pending} 项：各文件里没有结论的条款（逐文件结果「待审核」列之和），有单份报告的见该报告第六章。"
        "它与待核对项口径不同：待核对项是审核员要核对的事（问题简表的待核对项），还含不符合条款上的核对，几份文件的同一件事只计一次。"
    )


def _transfer_status(row: dict) -> str:
    # Older package inputs have only a name and a reason. Neither proves receipt.
    return {"selection": "未传输", "transfer": "传输失败", "uploaded": "已上传"}.get(row.get("stage", ""), "接收未确认")


def missing_parts(package: dict) -> list[tuple[str, list[str], str, str | None]]:
    """The four kinds of what is missing, each as its title (with its own count), one line per entry, what it says
    without entries (never that nothing is missing) and a note below it."""
    missing = package["missing"]
    documents = [f"{row['number']}）{row['problem']} → {row['fix']}" for row in missing["documents"]]
    not_submitted = [f"{row['name']}（{_transfer_status(row)}）：{row['reason']}" for row in missing["not_submitted"]]
    stages = Counter(_transfer_status(row) for row in missing["not_submitted"])
    breakdown = "、".join(f"{status} {count} 份" for status, count in stages.items())
    title = f"未送审的文件：{len(not_submitted)} 份" + (f"（{breakdown}）" if breakdown else "")
    no_result = [f"{row['name']}：{row['reason']}" for row in missing["no_result"]]
    # Without a problem table (a round that did not run to its end) nothing points to one.
    unproven = "审核未完成，检查程序没有给出缺件结果。" if package["conclusion"] == "INCOMPLETE" else "检查程序没有单独给出缺少的文件；条款里写到的缺件见问题简表。"
    parts = [
        (f"检查程序证实的缺件：{len(documents)} 份", documents, unproven, None),
        (title, not_submitted, "本轮没有未送审的文件。", None),
        (f"已送审但无法判断的文件：{len(no_result)} 份", no_result, "每份送审文件都取得了结果。", pending_note(package)),
    ]
    if absent := missing.get("absent_types"):
        names = [row["name"] or row["code"] for row in absent["types"]]
        if names:
            parts.append((f"客户类型集合（{absent['version']}）里本包没有的类型：{len(names)} 类，{ABSENT}", names, "", None))
        else:
            parts.append((f"客户类型集合（{absent['version']}）", [], "本轮被审文件和比对资料对应了客户类型集合中的各个类型；是否必交以本次提交等级为准。", None))
    return parts


def report_cell(entry: dict) -> str:
    report = entry["report"]
    return report["filename"] if report["filename"] else f"无正式报告：{report['reason']}" if entry["role"] == "target" else report["reason"]


def file_cells(entry: dict) -> tuple[str, ...]:
    """One file's figures as its report's chapter one counts them; a reference file is not audited, and a file of a
    round that did not run to its end has no figures."""
    if entry["role"] != "target":
        return (entry["name"], entry["type"] or "—", "比对资料", "—", "—", "—", report_cell(entry))
    figures = tuple("—" if entry[key] is None else str(entry[key]) for key in ("ng", "pending"))
    return (entry["name"], entry["type"] or "—", entry["conclusion"] or "—", entry["rating"] or "—", *figures, report_cell(entry))


def marks(entry: dict) -> list[str]:
    """Qualifications of this file's result, shared by PDF and Feishu."""
    notes = [mark for mark, said in ((FACTS, entry["facts"]), (DIFFERS, entry["differs"])) if said]
    if notice := deep_review_notice(entry.get("deep_review")):
        notes.append(notice)
    return notes


def files_note(package: dict) -> str:
    """What the figures of every file count, below them: the same as its own report's only where its row says nothing
    else."""
    files = package["files"]
    apart = [
        *([f"标「{FACTS}」的，审核后确认的原件事实定了它的部分条款，单份报告不含这些事实"] if any(entry["facts"] for entry in files) else []),
        *(["标「与单份报告的数字不同」的，本表按本轮的结果计数，单份报告是本轮结束时按当时的口径生成的"] if any(entry["differs"] for entry in files) else []),
    ]
    if package["backfilled"]:
        # Written after the round ended: its file reports may word their figures under earlier rules.
        same = "本报告在这一轮结束后补生成，各文件按本轮的结果计数；单份报告是本轮结束时按当时的口径写的，结论和总评的写法可能与本表不同"
    else:
        same = ("没有标注的文件，" if apart else "") + "结论、总评和各项计数与该文件单份报告的第一章一致"
    return "；".join([same, *apart]) + "；「不符合」与问题简表的发现同一口径。没有正式报告的文件按本轮已取得的结果计数，「—」表示没有结果。「待审核」项不计为 PASS。比对资料不单独审核。"


def handler(fixes: Sequence[str], checks: Sequence[str]) -> str:
    """Who acts on a finding: the supplier fixes its items; the reviewer checks its checks."""
    if fixes and checks:
        return "供应商；审核员核对"
    return "供应商" if fixes else "审核员" if checks else "—"


def finding_cells(package: dict) -> list[tuple[str, ...]]:
    """One row per finding (A, B, 未定级, C) with its items and its checks apart."""
    return [
        (
            level_word(row["level"]),
            row["file"],
            f"{row['clause']} · {row['title']}" if row["clause"] else row["title"],
            row["problem"],
            numbers_text(row["fixes"]) or "—",
            numbers_text(row["checks"]) or "—",
            handler(row["fixes"], row["checks"]),
        )
        for row in package["findings"]
    ]


def problem_cells(package: dict) -> list[tuple[str, ...]]:
    return finding_cells(package)


def problems_note(package: dict) -> str:
    """Below the problem table: its order and what each column is for; on a Feishu Project round, that its numbers are
    the opinion's."""
    order = "按 A、B、未定级、C 排序。"
    columns = "「整改项」由供应商整改；「待核对」列是同一条款上审核员要核对的事，见表 3-2；连续的编号写成「1-10～1-60」。"
    return order + columns + ("整改项和待核对编号沿用飞书项目审核意见的编号。" if package["meego"] else "")


def check_cells(package: dict) -> list[tuple[str, ...]]:
    return [(row["number"], row["file"] or "—", row["location"] or "—", row["check"]) for row in package["checks"]]


def counts_line(package: dict) -> str:
    if package["conclusion"] == "INCOMPLETE" and package.get("execution") != "completed":
        return "本轮审核未完成，没有问题简表和待核对项；请按第一章重新提交。"
    counts = package["counts"]
    missing = f"（含补交文件 {counts['missing']} 份）" if counts["missing"] else ""
    return (
        f"发现 {counts['findings']} 条（一份文件里一条不符合的条款；没有对应条款的不符合结果按文件计一条），整改项 {counts['fixes'] + counts['missing']} 项{missing}，"
        f"待核对 {counts['checks']} 项。一个整改项可能对应多条发现，它在每条发现里都写出编号，但只计一次。"
    )


def _cover(package: dict, title: str) -> str:
    identity = package["recognition"]
    rows = [("任务号", text(package["task_number"])), ("审核轮次", f"第 {package['round_number']} 轮"), ("客户规则", text(package["rule_group"])), ("审核日期", text(audit_date(package)))]
    if node := package["scope"].get("node_name"):
        rows.append(("送审节点", breakable(node)))
        rows.append(("审核范围", text("仅覆盖本节点本轮所列原件，不含其他节点的审核或审批。")))
    rows += [(label, breakable(identity_text(identity[key]))) for key, label in COVER_FIELDS]
    rows += [(report_subject(package) + "结论", text(f"审核未完成，不给{report_subject(package)}结论" if package["conclusion"] == "INCOMPLETE" else CONCLUSION[package["conclusion"]]))]
    table = "".join(f"<tr><th>{text(label)}</th><td>{value}</td></tr>" for label, value in rows)
    return f"<h1>{title}</h1><p class='kind'>{breakable(package['filename'].removesuffix('.pdf'))}</p><table>{table}</table><p class='meta'>{text(MACHINE_FIRST)}。</p>"


def _conclusion_and_missing(package: dict) -> list:
    blocks: list = [f"<p><b>{text(conclusion_line(package))}</b></p><p>{text(scope_line(package) + MACHINE_FIRST)}。</p>"]
    if line := previous_line(package):
        blocks.append(f"<p>{text(line)}</p>")
    missing = package["missing"]
    tables: list[tuple[tuple[str, ...], Sequence[tuple[str, ...]], tuple[int, ...]]] = [
        (("编号", "缺少的文件", "怎么改"), [(text(row["number"]), text(row["problem"]), text(row["fix"])) for row in missing["documents"]], (0,)),
        (("序号", "文件", "传输状态", "原因"), [(str(i), breakable(row["name"]), _transfer_status(row), breakable(row["reason"])) for i, row in enumerate(missing["not_submitted"], 1)], (0, 2)),
        (("序号", "文件", "原因"), [(str(i), breakable(row["name"]), text(row["reason"])) for i, row in enumerate(missing["no_result"], 1)], (0,)),
    ]
    if absent := missing.get("absent_types"):
        tables.append((("序号", "类型"), [(str(index), text(row["name"] or row["code"])) for index, row in enumerate(absent["types"], 1)], (0,)))
    for (title, _lines, empty, note), (head, rows, nowrap) in zip(missing_parts(package), tables, strict=True):
        blocks.append(Table(title, head, rows, empty=empty, nowrap=nowrap))
        if note:
            blocks.append(f"<p class='meta'>{text(note)}</p>")
    return blocks


def _files(package: dict) -> list:
    rows = []
    for index, entry in enumerate(package["files"], 1):
        name, kind, conclusion, rating, ng, pending, report = file_cells(entry)
        # One cell for the file, its type and its report's name (what each file is matched by once the links no longer
        # open): MuPDF gives a column only what the others leave, and would fold a type name a character a line.
        lines = [breakable(name), *([text(f"类型：{kind}")] if kind != "—" else []), breakable(f"单份报告：{report}" if entry["report"]["filename"] else report)]
        lines += [text(mark) for mark in marks(entry)]
        rows.append((str(index), "<br/>".join(lines), *(text(cell) for cell in (conclusion, rating, ng, pending))))
    return [Table("表 2-1 逐文件结果", FILE_HEAD, rows, empty="本轮没有送审文件。", nowrap=(0, 2, 3, 4, 5)), f"<p class='meta'>{text(files_note(package))}</p>"]


def _check_tables(package: dict) -> list[Table]:
    caption = "表 3-2 待核对项"
    checks = check_cells(package)
    # On long runs put the file in the caption, repeated on every continuation page.
    runs = [(name, list(rows)) for name, rows in groupby(checks, key=lambda row: row[1])]
    if len(checks) > len(runs) * 2:
        return [
            Table(
                f"{caption} · {name}",
                ("编号", "位置", "核对内容"),
                [(text(number), breakable(place), text(check)) for number, _, place, check in rows],
                nowrap=(0,),
            )
            for name, rows in runs
        ]
    rows = [(text(number), breakable(name), breakable(place), text(check)) for number, name, place, check in checks]
    return [Table(caption, CHECK_HEAD, rows, empty="本轮没有待核对项。", nowrap=(0,))]


def _problems(package: dict) -> list:
    if package["conclusion"] == "INCOMPLETE" and package.get("execution") != "completed":
        return [f"<p>{text(counts_line(package))}</p>"]
    rows = [
        (text(level), breakable(name), text(clause), text(problem), _stacked(fixes), _stacked(asked), _stacked(who, width=0))
        for level, name, clause, problem, fixes, asked, who in problem_cells(package)
    ]
    return [
        f"<p>{text(counts_line(package))}</p>",
        Table("表 3-1 问题简表", PROBLEM_HEAD, rows, empty="本轮没有不符合的条款。", nowrap=(0, 4, 5, 6)),
        f"<p class='meta'>{text(problems_note(package))}</p>",
        *_check_tables(package),
        "<p class='meta'>待核对项由审核员核实证据或由业务负责人澄清条款，不是补件指令。</p>",
    ]


def _clause_tables(detail: dict, clause: dict, said: dict[str, str]) -> list[Table]:
    heading = f"{clause['clause']} · {clause['title']}" if clause["clause"] else clause["title"]
    caption = f"{detail['file']} · {heading}　{level_word(clause['level'])}"
    # Each clause's text once: a later block of the same clause points to where it is written.
    lead = ""
    if clause["text"]:
        lead = f"<p>条款：{text(clause['text'])}</p>" if clause["text"] not in said else f"<p>条款：全文见本章「{breakable(said[clause['text']])}」。</p>"
        said.setdefault(clause["text"], f"{detail['file']} · {heading}")
    empty = "本条没有供应商整改项。"
    cells: list[tuple[str, ...]]
    # A shared instruction belongs only to this file and clause. Keep the original
    # item numbers even when two non-adjacent items have the same instruction.
    groups: dict[str, list[dict]] = {}
    for row in clause["rows"]:
        groups.setdefault(clause["fix"] or row["fix"], []).append(row)
    if groups and len(groups) * 2 <= len(clause["rows"]) and all(fix and len(fix) <= 160 for fix in groups):
        tables = []
        for fix, rows in groups.items():
            cells = [(text(row["number"]), text(row["problem"]), breakable(row["location"] or "—")) for row in rows]
            tables.append(Table(f"{caption}　怎么改：{fix}", ("编号", "问题", "位置"), cells, nowrap=(0,), lead=lead))
            lead = ""
        return tables
    if clause["fix"]:
        lead += f"<p>怎么改：{text(clause['fix'])}</p>"
        cells = [(text(row["number"]), text(row["problem"]), breakable(row["location"] or "—")) for row in clause["rows"]]
        return [Table(caption, ("编号", "问题", "位置"), cells, empty=empty, nowrap=(0,), lead=lead)]
    cells = [(text(row["number"]), text(row["problem"]), text(row["fix"]), breakable(row["location"] or "—")) for row in clause["rows"]]
    return [Table(caption, ("编号", "问题", "怎么改", "位置"), cells, empty=empty, nowrap=(0,), lead=lead)]


def _details(package: dict) -> list:
    if package["conclusion"] == "INCOMPLETE" and package.get("execution") != "completed":
        return ["<p>本轮审核未完成，没有问题明细。</p>"]
    blocks: list = []
    said: dict[str, str] = {}
    for table in package.get("comparisons", ()):
        rows = [tuple(breakable(cell) for cell in row) for row in table["rows"]]
        blocks.append(Table(table["title"], ("条款与判定", "原件位置", "本轮摘录与说明"), rows, empty="未取得定位摘录。"))
        blocks.append(f"<p class='meta'>{text(table['note'])}</p>")
    for detail in package["details"]:
        blocks.append(f"<h3>{breakable(detail['file'])}" + (f"（{text(detail['type'])}）" if detail.get("type") else "") + "</h3>")
        for clause in detail["clauses"]:
            blocks.extend(_clause_tables(detail, clause, said))
            notes = [f"另需审核员核对：{'、'.join(clause['checks'])}（见表 3-2）。"] if clause["checks"] else []
            notes.append(f"复验依据：{clause['recheck']}。")
            blocks.append(f"<p class='meta'>{'<br/>'.join(text(note) for note in notes)}</p>")
    if not package["details"]:
        blocks.append("<p>本轮没有需要整改的条款。</p>")
    return blocks


def render_package_report_pdf(source: dict) -> bytes:
    """``source`` is the frozen ``package_input`` with ``generated_at``. No model call, no original read."""
    builders = (_conclusion_and_missing, _files, _problems, _details)
    titles = ("本节点结论与缺失", *CHAPTERS[1:]) if source["scope"].get("node_name") else CHAPTERS
    kind = "PPAP 节点审核报告" if source["scope"].get("node_name") else KIND
    chapters = [Chapter(chapter_title(number, name), build(source)) for number, (name, build) in enumerate(zip(titles, builders, strict=True), 1)]
    return render_report(cover=_cover(source, kind), chapters=chapters, name=source["filename"].removesuffix(".pdf"), kind=kind, date=audit_date(source))
