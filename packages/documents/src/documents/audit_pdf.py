"""Render an already accepted, frozen per-file machine result as a PDF: a cover and ten chapters."""

from collections.abc import Iterator
from datetime import datetime
from html import escape
from itertools import groupby
from zoneinfo import ZoneInfo

from documents.diagnostic_actions import GENERIC_FIX, PLACEHOLDERS, diagnostic_is_complete, report_checks, reviewer_actions
from documents.evidence_index import EvidenceIndex, evidence_index
from documents.location import file_places, location_label
from documents.report_layout import Chapter, Table, breakable, chapter_title, dash, render_report, text
from documents.report_readings import gauge_rows

# PRD §2.11 八: PASS / NG are written as they are; a clause without a verdict is 待审核 (never PASS).
STATUS = {"PASS": "PASS", "NG": "NG", "UNABLE": "待审核", "uncovered": "待审核", "ERR": "技术错误", "NA": "不适用"}
PENDING = frozenset({"UNABLE", "uncovered"})
CONCLUSION = {"PASS": "PASS", "NG": "NG", "UNKNOWN": "待审核"}
KIND = "PPAP 审核报告"
# Cover: recognized fields first (frozen recognition of the accepted task), the check date, then fields the reader completes.
COVER_FIELDS = (("customer", "客户"), ("project", "项目"), ("model", "车型"), ("part_number", "零件号"), ("part", "零件名称"))
READER_FIELDS = ("供应商名称", "PPAP 版本", "SQE 工程师")
LEVELS = ("A", "B", "C")
# PRD §2.11 五: level -> remediation priority, suggested deadline and what fixing it protects.
PRIORITY = {"A": "P1", "B": "P2", "C": "P3", None: "未定级"}
PRIORITY_TITLE = {"A": "P1 立即整改（A 类）", "B": "P2 限期整改（B 类）", "C": "P3 建议整改（C 类）", None: "未定级的不符合项"}
DEADLINE = {"A": "3 个工作日", "B": "7 个工作日", "C": "15 个工作日", None: "—"}
BENEFIT = {
    "A": "消除影响产品安全、法规符合性或客户特殊要求的缺陷，避免 PPAP 被拒收和量产后的安全与召回风险。",
    "B": "消除影响产品质量与过程稳定性的缺陷，降低量产中的不良与过程波动风险。",
    "C": "使文件格式与标识符合客户要求，避免提交被退回和重复审核。",
    None: "消除本审核项的不符合，使本文件该项满足客户要求。",
}
# The four result values of chapter one, never a risk grade.
STAT_COLORS = (("PASS", "#2ea121"), ("NG", "#d83931"), ("待审核", "#de7802"), ("不适用", "#8f959e"))
# What the supplier changes in an original: the actions an NG clause's block lists.
SUPPLIER_ACTIONS = frozenset({"supply", "complete_field", "verify"})


def _text(value) -> str:
    return escape(str(value if value is not None else ""))


def _located_evidence(source: dict, check: dict) -> Iterator[str]:
    for evidence in check["evidence"]:
        if evidence.get("locator"):
            yield f"{source['originals'][evidence['file_version_id']]} · {location_label(evidence['locator'])}"


def _first_location(source: dict, check: dict) -> str:
    return next(_located_evidence(source, check), source["filename"])


def _places(source: dict, rows) -> str:
    """Where rows (evidence or an action's sources) are, each original once with its places once: 「控制计划.xlsx ·
    工作表「CP」C3、D12；流程图.pdf · 第 2～4 页」. A row without a place says why."""
    located: dict[str, list[dict]] = {}
    gaps = []
    for row in rows:
        if row.get("locator"):
            located.setdefault(row["file_version_id"], []).append(row["locator"])
        else:
            gaps.append(f"{source['originals'][row['file_version_id']]} · {row.get('location_gap') or '未提供具体位置。'}")
    places = [f"{source['originals'][version]} · {file_places(locators, label=location_label)}" for version, locators in located.items()]
    return "；".join(dict.fromkeys([*places, *gaps])) or "未提供具体位置"


def _code(check: dict) -> str:
    """The clause's result: its frozen outcome, which is the machine status unless original facts confirmed by the
    time the content was frozen settled it (a per-file report is frozen with none); content frozen before outcomes were
    kept has the machine status, a technical error when its check failed, or 未覆盖 when the checker gave none."""
    if check.get("outcome"):
        return check["outcome"]
    if check.get("finding"):
        return check["finding"]["status"]
    return "ERR" if check.get("execution") == "failed" else "uncovered"


def _semantic(check: dict) -> dict:
    semantic = ((check.get("finding") or {}).get("locator") or {}).get("semantic")
    return semantic if isinstance(semantic, dict) else {}


def _level(check: dict) -> str | None:
    """Final level of an NG; None when neither the rule nor the checker gave one."""
    level = _semantic(check).get("severity")
    return level if _code(check) == "NG" and level in LEVELS else None


def _failed(audit: dict) -> list[tuple[int, dict]]:
    return [(number, check) for number, check in enumerate(audit["checks"], 1) if _code(check) == "NG"]


def _ng_levels(audit: dict) -> list[str | None]:
    """The level of each NG of the file: each NG clause, then one unleveled NG when results that name no clause say NG
    (counted once for the file, as the package report counts its findings)."""
    unmapped = any(finding.get("status") == "NG" for finding in audit.get("unmapped_findings") or ())
    return [_level(check) for _number, check in _failed(audit)] + ([None] if unmapped else [])


def _conclusion(audit: dict) -> str:
    """The file conclusion as its results stand: NG with any NG; otherwise the one its outcomes give (the machine
    conclusion where none was kept)."""
    return "NG" if _ng_levels(audit) else audit.get("confirmed_conclusion") or audit["conclusion"]


def _pending(audit: dict) -> int:
    return sum(_code(check) in PENDING for check in audit["checks"])


def _results(audit: dict) -> dict[str, int]:
    codes = [_code(check) for check in audit["checks"]]
    return {"PASS": codes.count("PASS"), "NG": codes.count("NG"), "待审核": sum(code in PENDING for code in codes), "不适用": codes.count("NA")}


def _rating(source: dict) -> str:
    """PRD §2.11 四 with the owner's ruling: an A / B or an unleveled NG fails; otherwise any C
    passes with conditions; no problem passes. 待审核 clauses are named beside it, never counted as PASS."""
    audit = source["audit"]
    levels, conclusion = _ng_levels(audit), _conclusion(audit)
    if not levels and conclusion not in {"PASS", "NG"}:
        return CONCLUSION.get(conclusion, conclusion)
    if any(level != "C" for level in levels):
        return "不通过"
    return "有条件通过" if levels else "通过"


def file_summary(source: dict) -> dict:
    """Chapter one's figures of one audited file, as the report words them, all from the clauses' outcomes: its file
    conclusion and rating, its NGs (NG clauses, and one for results that name no clause), its 待审核 clauses (no
    verdict or not covered; a technical error is neither). The package report counts every file with this."""
    audit = source["audit"]
    conclusion = _conclusion(audit)
    return {
        "conclusion": CONCLUSION.get(conclusion, conclusion),
        "rating": _rating(source),
        "ng": len(_ng_levels(audit)),
        "pending": _pending(audit),
    }


def _pending_note(source: dict) -> str:
    count = _pending(source["audit"])
    return f"另 {count} 项待审核" if count and _conclusion(source["audit"]) in {"PASS", "NG"} else ""


def _grading_note(check: dict) -> str | None:
    level = _level(check)
    if level is None:
        return None
    override = _semantic(check).get("severity_override")
    if isinstance(override, dict) and override.get("level") == level:
        prefix = f"规则默认 {override['default']} → " if override.get("default") else ""
        return f"{prefix}判定 {level} ｜ 理由：{override.get('reason')}"
    return f"严重程度 {level}（规则默认）"


def _status(check: dict) -> str:
    code = _code(check)
    label = text(STATUS.get(code, code))
    return f"<span class='strong'>{label}</span>" if code != "PASS" else label


def _item(check: dict) -> str:
    rule = check["rule_item"]
    return f"{text(rule['id'])} · {text(rule['category'])}"


def _explanation(check: dict, number: int) -> str:
    """Keep the original finding even when the action list explains only part of it."""
    finding = check.get("finding") or {}
    lines = [finding.get("suggestions") or finding.get("classification")]
    if not finding and not check.get("scope_notice"):
        lines.append("本条要求没有取得自动审核结果，待人工审核。")
    if actions := check.get("diagnostic_actions"):
        if _code(check) == "NG":
            chapter = "五" if _level(check) == "C" else "四"
            lines.append(f"问题明细见第{chapter}章第 {number} 项。")
            lines.extend(dict.fromkeys(row["instruction"] for row in actions if row["kind"] in PLACEHOLDERS))
            if not diagnostic_is_complete(check):
                lines.append("明细只说明已定位的要点，不能代替本条的完整检查说明。")
        elif _code(check) != "PASS":
            lines.append("证据缺口见表 6-2。")
    lines.append(_grading_note(check))
    # The scope is said once: the checked range below already says it when part of it is unknown.
    if (scope := check.get("scope")) and "检查范围说明" not in (check.get("scope_notice") or ""):
        lines.append(f"检查范围：已查 {scope['checked']}/{scope['total']}，未知 {scope['unknown']}。")
    lines.append(check.get("scope_notice"))
    return "<br/>".join(breakable(line) for line in lines if line) or "—"


def _ng_block(source: dict, number: int, check: dict) -> list:
    """One NG clause: its number, clause, result and level above the supplier's actions, each a row with the
    action's own problem and fix and where it is; a fix every row shares is said once above them. Without a verified
    action the checker's words stand as the one row. What the reviewer checks besides is a line below."""
    rule = check["rule_item"]
    caption = f"{number}　{rule['id']} · {rule['category']}　NG　{_level(check) or '未定级'}"
    actions = [row for row in check.get("diagnostic_actions", ()) if row["action_kind"] in SUPPLIER_ACTIONS]
    finding = check.get("finding") or {}
    rows = [(row["problem"], row["fix"], _places(source, row["sources"])) for row in actions]
    if not rows:
        rows = [(finding.get("suggestions") or finding.get("classification") or "不符合条款要求", GENERIC_FIX, _places(source, check["evidence"]))]
    fixes = {fix for _problem, fix, _place in rows}
    if len(rows) > 1 and len(fixes) == 1:
        table = Table(caption, ("问题", "位置"), [(text(problem), breakable(place)) for problem, _fix, place in rows], lead=f"<p>怎么改：{text(fixes.pop())}</p>")
    else:
        table = Table(caption, ("问题", "怎么改", "位置"), [(text(problem), text(fix), breakable(place)) for problem, fix, place in rows])
    notes: list[str | None] = []
    # The same checks the opinion lists for the clause: a stand-in for a missing diagnostic asks for nothing more.
    if reviewer := [row["instruction"].rstrip("。；; ") for row in reviewer_actions(check.get("diagnostic_actions", ()))]:
        notes.append("另需审核员核对：" + "；".join(dict.fromkeys(reviewer)) + "。")
    if actions and not diagnostic_is_complete(check):
        notes.append("上列整改只说明已定位的要点，不能代替本条的完整检查说明。")
    notes.append(_grading_note(check))
    return [table, *([f"<p class='meta'>{'<br/>'.join(text(note) for note in notes if note)}</p>"] if any(notes) else [])]


def _cover(source: dict, checked_on: str) -> str:
    # The frozen recognition as the file wrote it; its customer is the file's, never the chosen rule set.
    recognition = source.get("recognition") or {}
    rows = [(label, dash(recognition.get(key))) for key, label in COVER_FIELDS]
    rows += [("检查日期", text(checked_on))]
    rows += [(label, "") for label in READER_FIELDS]
    table = "".join(f"<tr><th>{escape(label)}</th><td>{value}</td></tr>" for label, value in rows)
    return "".join(
        [
            "<h1>PPAP 审核报告</h1>",
            f"<p class='kind'>{breakable(source['filename'])}</p>",
            f"<table>{table}</table>",
            "<p class='meta'>供应商名称、PPAP 版本与 SQE 工程师请下载后自行补充。</p>",
        ]
    )


def deep_review_notice(review: dict | None) -> str:
    if review and review.get("unfinished"):
        return "深度补查未完成（" + "、".join(review["unfinished"]) + "），未核实部分保留标准审核结果"
    return "深度复核未完成，已保留标准审核结果" if review and review.get("state") == "degraded" else ""


def _summary(source: dict) -> list:
    audit = source["audit"]
    results = _results(audit)
    levels = _ng_levels(audit)
    note = _pending_note(source)
    figures = file_summary(source)
    rating, conclusion = figures["rating"], figures["conclusion"]
    unleveled = levels.count(None)
    stats = "　".join(f"{level} 类 {levels.count(level)} 项" for level in LEVELS) + (f"　未定级 {unleveled} 项" if unleveled else "")
    if not levels:
        judgement = "本文件未发现问题项" + (f"；另 {results['待审核']} 项待审核，见第六章。" if note else "。")
    else:
        judgement = f"本文件发现 {len(levels)} 个问题，总评「{rating}」" + (f"；另 {results['待审核']} 项待审核，见第六章。" if note else "。")
    blocks = [
        f"<p>总评：<b>{_text(rating)}</b>{'　' + _text(note) if note else ''}　文件结论：<b>{_text(conclusion)}</b></p>"
        f"<p>问题统计：{stats}；问题总数 {len(levels)} 项。</p>"
        f"<p>结果计数（共 {len(audit['checks'])} 项审核项）：" + "，".join(f"{label} {results[label]} 项" for label, _color in STAT_COLORS) + "。</p>",
        "<table><tr>" + "".join(f"<td style='text-align:center'>{label}<br/><b style='color:{color}; font-size:16pt'>{results[label]}</b></td>" for label, color in STAT_COLORS) + "</tr></table>",
        f"<p>{_text(judgement)}</p>",
        "<p class='meta'>「待审核」项不计入 A / B / C 与问题总数，也不计为 PASS。</p>",
    ]
    if notice := deep_review_notice(audit.get("deep_review")):
        blocks.insert(1, f"<p><b>{text(notice)}。</b></p>")
    scopes = [check["scope"] for check in audit["checks"] if check.get("scope")]
    if scopes:
        blocks.append(f"<p>检查范围：已查 {sum(scope['checked'] for scope in scopes)}/{sum(scope['total'] for scope in scopes)}，未知 {sum(scope['unknown'] for scope in scopes)}。</p>")
    if any(check.get("finding") for check in audit["checks"]):
        blocks.append("<p class='meta'>部分判定的证据未经验证，请核对原件中的证据和检查范围。</p>")
    return blocks


def _scope(source: dict) -> list:
    audit = source["audit"]
    files = [
        (breakable(name), "本报告被审文件" if version == audit["file_version_id"] else {"reference": "仅比对", "target": "被审文件"}.get(source.get("roles", {}).get(version), "同轮文件"))
        for version, name in source["originals"].items()
    ]
    return [
        f"<p>被审文件：{breakable(source['filename'])}</p><p>审核规则：{text(audit['rule']['title'])}</p>",
        Table("表 2-1 受检文件集", ("序号", "文件", "角色"), [(str(number), name, role) for number, (name, role) in enumerate(files, 1)], nowrap=(0, 2)),
        *(
            [
                Table(
                    "本轮排除文件（不审核、不计点）",
                    ("序号", "文件", "排除原因"),
                    [(str(index), breakable(item["name"]), text(item["reason"])) for index, item in enumerate(source["excluded_files"], 1)],
                    nowrap=(0,),
                )
            ]
            if source.get("excluded_files")
            else []
        ),
    ]


def _overview(source: dict, evidence: EvidenceIndex) -> list:
    audit = source["audit"]
    results = _results(audit)
    blocks: list = [
        Table(
            "表 3-1 检查结果分布",
            ("审核项", "PASS", "NG", "待审核", "不适用"),
            [(str(len(audit["checks"])), *(str(results[label]) for label, _color in STAT_COLORS))],
        )
    ]
    levels = _ng_levels(audit)
    if levels:
        blocks.append(Table("表 3-2 问题严重程度", ("A 类", "B 类", "C 类", "未定级"), [tuple(str(levels.count(level)) for level in (*LEVELS, None))]))
        if None in levels:
            blocks.append("<p class='meta'>未定级的不符合项按「不通过」计入总评。</p>")
    supplies = _report_supplies(source)
    blocks.append(f"<p>需补交或换交的关联文件：{len(supplies)} 份。</p>" if supplies else "<p>本次没有需补交或换交的关联文件。</p>")
    comparisons = [
        (breakable(label), breakable(place), "<br/>".join(breakable(field) for field in detail.split("　")))
        for check in audit["checks"]
        for label, place, detail in gauge_rows(check, audit["file_version_id"])
    ]
    if comparisons:
        blocks.append(Table("测量能力指数核对", ("条款结果", "原件位置", "实测值、适用门槛与原判"), comparisons, nowrap=(0,)))
    if evidence.cross_checks:
        rows = [(_item(check), _status(check), evidence.cross_checks[i]) for i, check in enumerate(audit["checks"], 1) if i in evidence.cross_checks]
        blocks.append(Table("跨文件核对依据", ("审核项", "结果", "关键位置与证据范围"), rows, nowrap=(1,)))
    return blocks


def _problems(source: dict, levels: set) -> list:
    """One block per NG clause of these levels in clause order."""
    blocks: list = [block for number, check in _failed(source["audit"]) if _level(check) in levels for block in _ng_block(source, number, check)]
    named = "A · B 类" if "A" in levels else "C 类"
    if not blocks:
        return [f"<p>本次无{named}问题。</p>"]
    if None in levels and any(_level(check) is None for _number, check in _failed(source["audit"])):
        blocks.append("<p class='meta'>级别为「未定级」的不符合项尚未定级，列入本章，按「不通过」计入总评。</p>")
    return blocks


def _report_supplies(source: dict) -> dict[tuple[str, ...], str]:
    return {tuple(row["obligation_key"]): row["instruction"] for _number, check in _failed(source["audit"]) for row, _location in _ng_actions(source, check) if row["action_kind"] == "supply"}


def _gap_rows(source: dict, number: int, check: dict) -> Iterator[tuple[str, ...]]:
    # A repeated check with the same remedy can list its locations together. Never break
    # a comparison into separate, unpaired places or attach an unlocated gap to another.
    groups: dict[tuple, list[dict]] = {}
    for action in check.get("diagnostic_actions", ()):
        places = action["sources"]
        shared = len(places) == 1 and places[0].get("locator") and action["action_kind"] == "reread"
        key = (action["kind"], action["action_kind"], action["problem"], action["fix"], None if shared else action["point_id"])
        groups.setdefault(key, []).extend(places)
    for (_, _, problem, fix, _), places in groups.items():
        columns: dict[tuple[str, int, int], set[int]] = {}
        other = []
        for item in places:
            loc = item.get("locator") or {}
            if loc.get("kind") == "pdf_cell":
                columns.setdefault((item["file_version_id"], loc["page"], loc["row"]), set()).add(loc["column"])
            else:
                other.append(item)
        positions = [_places(source, other)] if other or not columns else []
        # Combine rows only when the same columns were unread in each. A bounding rectangle
        # would silently add gaps in the intervening, successfully read cells.
        same_columns: dict[tuple[str, int, tuple[int, ...]], list[int]] = {}
        for (version, page, row), values in columns.items():
            same_columns.setdefault((version, page, tuple(sorted(values))), []).append(row)
        for (version, page, cols), rows in same_columns.items():
            positions.append(f"{source['originals'][version]} · 第 {page} 页第 {'、'.join(map(str, sorted(rows)))} 行第 {'、'.join(map(str, cols))} 列")
        yield str(number), _item(check), text(problem), text(fix), breakable("；".join(positions))


def _register(source: dict) -> list:
    """Every clause without a verdict, and apart, row by row, the evidence gaps that keep each open."""
    audit = source["audit"]
    open_checks = [(number, check) for number, check in enumerate(audit["checks"], 1) if _code(check) not in {"PASS", "NG"}]
    rows = [(str(number), _item(check), _status(check), _explanation(check, number), breakable(_places(source, check["evidence"]))) for number, check in open_checks]
    gaps = [row for number, check in open_checks for row in _gap_rows(source, number, check)]
    blocks: list = [
        Table("表 6-1 待审核与不适用项", ("序号", "审核项", "状态", "说明", "位置"), rows, empty="本次没有待审核或不适用的审核项。", nowrap=(0, 2)),
        "<p class='meta'>「待审核」项未计为 PASS，不计入 A / B / C 与问题总数，须对照原件人工审核。</p>",
    ]
    if gaps:
        blocks.append(Table("表 6-2 待审核项的证据缺口", ("序号", "审核项", "问题", "怎么改", "位置"), gaps, nowrap=(0,)))
        blocks.append("<p class='meta'>表 6-2 只列出已定位的缺口，不能代替各条的完整检查说明。</p>")
    supplies = _report_supplies(source)
    lines = [f"<p>{text(action)}</p>" for action in supplies.values()] or ["<p>本次没有已核实的补交或换交要求。</p>"]
    blocks.append("<h3>需补交文件清单</h3>" + "".join(lines))
    return blocks


def _ng_actions(source: dict, check: dict) -> list[tuple[dict, str]]:
    """Render only verified actions; never infer an edit from an old finding or from prose."""
    actions: list[tuple[dict, str]] = []
    for row in check.get("diagnostic_actions", ()):
        if row["action_kind"] not in {"complete_field", "verify", "supply"}:
            continue
        locations = [f"{source['originals'][e['file_version_id']]} · {location_label(e['locator'])}" for e in row["sources"]]
        position = "；".join(dict.fromkeys(locations))
        if row["action_kind"] == "verify":
            position = f"需核对的原件：{position}"
        actions.append((row, position or "本次提交的文件集"))
    return actions


def _remediation_items(source: dict) -> list[dict]:
    """Every problem as a remediation point, ordered by priority and then by the clause order of the file.

    One obligation is one point with all its bases."""
    items: list[dict] = []
    by_action: dict[tuple[str, ...], dict] = {}

    def add(level, location: str, action: str, basis: str, self_check: str, identity: tuple[str, ...], places: tuple[str, ...]) -> None:
        if (found := by_action.get(identity)) is None:
            found = by_action[identity] = {"level": level, "location": location, "action": action, "self_check": [], "related": {}}
            items.append(found)
        elif (*LEVELS, None).index(level) < (*LEVELS, None).index(found["level"]):
            found["level"] = level  # The shared point takes the most urgent level among its problems.
        found["self_check"].append(self_check)
        related = found["related"].setdefault(basis, [])
        related.extend(place for place in places if place != found["location"] and place not in related)

    for number, check in _failed(source["audit"]):
        rule = check["rule_item"]
        label = f"第 {number} 项 · 审核项 {rule['id']}（{rule['category']}）"
        semantic = ((check.get("finding") or {}).get("locator") or {}).get("semantic") or {}
        legacy_places = None if semantic.get("diagnostic_schema_version") == "2" else tuple(_located_evidence(source, check))
        for row, location in _ng_actions(source, check):
            self_check = {"complete_field": "已对照原件补齐并复核该项", "supply": label + "已满足", "verify": "已核对原件和条文要求，结论以复验为准"}[row["action_kind"]]
            add(_level(check), location, row["instruction"], label, self_check, tuple(row["obligation_key"]), (location,) if legacy_places is None else legacy_places)
    order = (*LEVELS, None)
    return sorted(items, key=lambda item: order.index(item["level"]))


def _remediation(source: dict) -> list:
    """PRD §2.11 六: 速览 first, then P1 → P2 → P3 with the five elements, then the self-check list.
    Uses the frozen audit results."""
    items = _remediation_items(source)
    if not items:
        if _failed(source["audit"]):
            return ["<p>仍有不符合项；现有证据未确定可具体指派的整改，请对照问题明细复核。</p>"]
        return ["<p>本次未发现问题项，无需整改。</p>"]
    marks = "①②③④⑤⑥⑦⑧⑨⑩"
    # Points at one location within one priority merge into one, numbered ①②③.
    merged: dict[tuple[str | None, str], list[dict]] = {}
    for item in items:
        merged.setdefault((item["level"], item["location"]), []).append(item)
    groups = [(level, location, entries) for (level, location), entries in merged.items()]

    def mark(i: int) -> str:
        return marks[i] if i < len(marks) else f"（{i + 1}）"

    overview = []
    for number, (level, location, entries) in enumerate(groups, 1):
        if len(entries) > 4 or sum(len(entry["action"]) for entry in entries) > 200:
            brief = f"共 {len(entries)} 项，见下方整改要点 {number}。"
        else:
            brief = "<br/>".join((mark(i) if len(entries) > 1 else "") + breakable(entry["action"]) for i, entry in enumerate(entries))
        overview.append((str(number), PRIORITY[level], brief, breakable(location), DEADLINE[level]))
    parts: list = [Table("表 7-1 整改要点速览", ("序号", "优先级", "整改要点", "位置", "建议截止日"), overview, nowrap=(0, 1, 4))]
    index = 0
    for level in (*LEVELS, None):
        selected = [group for group in groups if group[0] == level]
        if level is None and not selected:
            continue
        if not selected:
            parts.append(f"<h2>{PRIORITY_TITLE[level]}</h2><p>本次无 {PRIORITY[level]} 项。</p>")
            continue
        parts.append(f"<h2>{PRIORITY_TITLE[level]}</h2>")
        for _level, location, entries in selected:
            index += 1
            lines = [f"<h3>整改要点 {index}</h3>"]
            # Share a basis only for consecutive actions citing the same clauses and related places.
            for related, run in groupby(enumerate(entries), key=lambda pair: pair[1]["related"]):
                for basis, places in related.items():
                    lines.append(f"<p class='meta'>依据：{text(basis)}</p>")
                    lines.extend(f"<p class='meta'>相关证据位置：{breakable(place)}</p>" for place in places)
                for i, entry in run:
                    prefix = mark(i) if len(entries) > 1 else "整改要点："
                    lines.append(f"<p>{prefix}{breakable(entry['action'])}</p>")
            lines.append(f"<p>位置：{breakable(location)}</p>")
            lines.append(f"<p>建议截止日：{DEADLINE[level]}</p>")
            lines.append(f"<p>整改益处：{BENEFIT[level]}</p>")
            parts.append("".join(lines))
    checks = [
        f"<p>□ {number}. {breakable(location)}：" + "；".join(dict.fromkeys(text(check) for entry in entries for check in entry["self_check"])) + "</p>"
        for number, (_level, location, entries) in enumerate(groups, 1)
    ]
    parts.append("<h2>修订后自查要点</h2>" + "".join(checks))
    return parts


def _limits(source: dict) -> list:
    lines = [
        # The first sentence of this chapter (#357); the running header stays as the PRD has it (#333).
        "机器初审结果，以人工确认和签发为准。",
        "本报告记录所选文件版本和冻结要求的机器审核结果，不表示正式量产批准。",
        "「待审核」与「不适用」项均未计为 PASS，不计入 A / B / C 与问题总数；其原因与位置见第六章，须对照原件核对。",
        "C 类问题含本文件在预检中的警告项；预检不判定内容是否合规。",
        "严重程度显示「未定级」或「—」的，表示本次没有该项判定数据，不表示没有问题。",
        "供应商名称、PPAP 版本与 SQE 工程师由报告使用方下载后补充，本报告不判定其内容。",
    ]
    return ["".join(f"<p>· {line}</p>" for line in lines), f"<p class='meta'>生成时间：{_text(_shanghai(source['generated_at']).strftime('%Y-%m-%d %H:%M'))}</p>"]


def _appendix(source: dict, evidence: EvidenceIndex) -> list:
    rows = [
        (str(number), _item(check), _status(check), dash(_level(check)), text(check["rule_item"]["rule_to_check"]), _explanation(check, number), evidence.summaries[number - 1])
        for number, check in enumerate(source["audit"]["checks"], 1)
    ]
    return [
        "<p>下表列出本规则的全部审核项及其结果，含 PASS、不适用、待审核与 NG 项。</p>",
        Table("表 9-1 检查项全量结果", ("序号", "审核项", "结果", "严重程度", "判定依据", "说明", "来源证据"), rows, nowrap=(0, 2, 3)),
        *evidence.tables,
    ]


def _shanghai(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(ZoneInfo("Asia/Shanghai"))


def render_audit_pdf(source: dict) -> bytes:
    """No model calls, current document reads, human reviews or display edits."""
    audit = source["audit"]
    source = {**source, "audit": {**audit, "checks": report_checks(audit, source["originals"].keys())}}
    evidence = evidence_index(source)
    checked_on = _shanghai(source.get("audited_at") or source["generated_at"]).strftime("%Y-%m-%d")
    chapters = [
        Chapter(chapter_title(1, "结论摘要"), _summary(source)),
        Chapter(chapter_title(2, "提交范围与文件集"), _scope(source)),
        Chapter(chapter_title(3, "问题总览"), _overview(source, evidence)),
        Chapter(chapter_title(4, "A · B 类问题明细"), _problems(source, {"A", "B", None})),
        Chapter(chapter_title(5, "C 类问题明细"), _problems(source, {"C"})),
        Chapter(chapter_title(6, "状态登记"), _register(source)),
        Chapter(chapter_title(7, "整改建议汇总"), _remediation(source)),
        Chapter(chapter_title(8, "结论作用域与局限性声明"), _limits(source)),
        Chapter(chapter_title(9, "附录 · 检查项全量结果"), _appendix(source, evidence)),
        Chapter(chapter_title(10, "附录 · 分则附加节"), ["<p>本章无附加节。</p>"]),
    ]
    return render_report(cover=_cover(source, checked_on), chapters=chapters, name=source["filename"] + "-审核报告", kind=KIND, date=checked_on)
