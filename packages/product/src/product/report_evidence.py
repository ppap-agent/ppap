"""UAES comparisons in chapter four. Quote the round, never infer a measurement or match studies by name."""

from __future__ import annotations

import json
from collections import defaultdict

from documents.diagnostic_actions import reviewer_actions
from documents.location import file_places
from documents.report_readings import RowKey, gauge_rows, position, visible_readings

# Reading order: the directory before the study and the gauge requirements before the statistics.
_SCENES = {
    "E01": (
        "实测值与原判",
        ("IR:1", "IR:2"),
        "按原件行核对要求、各次读数与原判。未列出的原判、单位或超差量请查原件，报告不补算差值。",
    ),
    "T08": (
        "能力汇总与研究页",
        ("PCE:3", "PCE:1", "PCE:2"),
        "对照汇总行与研究页的样本数、Cpk、Ppk 和反应计划。未列出的分组、读数范围、公差及复算依据请查原件。请先核实两处数值是否对应同一特性。",
    ),
    "T07": (
        "量具覆盖与分析结果",
        ("MSA:6", "MSA:1", "MSA:2", "MSA:3", "MSA:4", "MSA:5"),
        "按特性核对要求的量具、计划和研究记录。未列出的实际量具及统计依据请查原件。仅凭同名量具不能确认覆盖。需另行查证的证据见「待核对项」。",
    ),
}


def _measurement_table(check: dict, fid: str, name: str) -> dict | None:
    """Quote completed comparisons independently of the sign-off verdict and supplier actions."""
    origin = check.get("confirmation") or ((check.get("finding") or {}).get("locator") or {}).get("semantic") or {}
    proof = origin.get("clause_proof") or {}
    if not isinstance(proof, dict):
        return None

    def key(source: dict) -> tuple[str, str, str]:
        return source.get("file_version_id", ""), json.dumps(source.get("locator"), sort_keys=True), source.get("excerpt") or ""

    visible = {key(s) for s in check["evidence"] if s.get("file_version_id") == fid and s.get("locator")}
    label = "MCMP:1 " + ("待审核" if check["outcome"] == "UNABLE" else check["outcome"])
    rows = []
    for outcome in proof.get("outcomes") or ():
        if not isinstance(outcome, dict) or outcome.get("kind") != "met":
            continue
        point = outcome.get("point_id")
        if not isinstance(point, str) or not (point == "measurement-pairs" or point.startswith("measurement-difference:")):
            continue
        witnesses = outcome.get("witnesses")
        if not witnesses or not all(isinstance(s, dict) and key(s) in visible for s in witnesses):
            continue
        place = "测量对标汇总" if point == "measurement-pairs" else file_places(s["locator"] for s in witnesses)
        if place and outcome.get("summary"):
            rows.append([label, place, outcome["summary"]])
    if not rows:
        return None
    return {"title": f"{name} · 测量对标", "rows": rows, "note": "判定针对整条要求。双方测量差异不等于尺寸超公差，查因提示不单独计入不符合项。"}


def comparison(code: str | None, audit: dict, names: dict[str, str]) -> dict | None:
    """One table per affected file, shared by PDF and Feishu. The full action list stays intact."""
    if code == "E02":
        fid = audit["file_version_id"]
        for check in audit["checks"]:
            if fid in names and check["rule_item"]["id"] == "MCMP:1" and check.get("outcome") in {"PASS", "NG", "UNABLE"}:
                return _measurement_table(check, fid, names[fid])
        return None
    if not code or code not in _SCENES:
        return None
    title, clauses, note = _SCENES[code]
    checks = {str(c["rule_item"]["id"]): c for c in audit["checks"] if c.get("outcome") in {"PASS", "NG", "UNABLE"}}
    # Every assessed group belongs in the report, including passing files and groups beyond the row preview.
    gauge = gauge_rows(checks["MSA:5"], audit["file_version_id"]) if code == "T07" and "MSA:5" in checks else []
    if gauge:
        del checks["MSA:5"]
    if not gauge and not any(cid in checks and checks[cid]["outcome"] != "PASS" for cid in clauses):
        return None

    # Cite a problem once at its first cited row. An inspection's verdict may be on that row in another clause.
    problems: dict[RowKey, list[str]] = defaultdict(list)
    cited = set()
    gaps = []
    omitted = False
    evidence = {cid: visible_readings(checks[cid]) for cid in clauses if cid in checks}
    for cid, readings in evidence.items():
        actions = checks[cid].get("diagnostic_actions", ())
        for action in actions:
            sources = action.get("sources", ())
            sites = [site[0] for source in sources if (site := position(source)) and (site, source.get("excerpt") or "") in readings]
            cited.update(sites)
            if sites and len(sites) == len(sources) and action.get("problem") and action["problem"] not in problems[sites[0]]:
                problems[sites[0]].append(action["problem"])
        for action in reviewer_actions(actions):
            if not action["sources"] and action.get("problem"):
                problem = action["problem"]
                if len(problem) > 500:
                    omitted = True
                    problem = "核对说明较长，请查表 3-2。"
                gaps.append([f"{cid} 待核对", "见待核对项", problem])

    # The same sheet may hold several features or studies. Never combine unrelated rows or infer a match.
    groups: dict[RowKey, dict] = {}
    for cid, readings in evidence.items():
        check = checks[cid]
        outcome = "待审核" if check["outcome"] == "UNABLE" else check["outcome"]
        for ((row, column), raw), (cell, label) in readings.items():
            if row[0] not in names or code == "E01" and (row[0] != audit["file_version_id"] or row not in cited):
                continue
            group = groups.setdefault(row, {})
            value = " ".join(raw.split())
            entry = group.setdefault((column, value), {"cell": cell, "labels": set(), "clauses": {}})
            entry["clauses"][cid] = outcome
            if label:
                entry["labels"].add(label)

    rows = []
    surfaces = {key: i for i, key in enumerate(dict.fromkeys(row[:2] for row in groups))}
    order = sorted(groups, key=lambda row: (surfaces[row[:2]], row[2]))
    if len(order) > 30:
        order.sort(key=lambda row: (row not in problems, row not in cited))
        omitted = True
    for row in order[:30]:
        fid, surface, number = row
        place = f"第 {surface} 页" if isinstance(surface, int) else f"工作表「{surface}」"
        location = f"{place} 第 {number} 行"
        if fid != audit["file_version_id"]:
            location = f"{names[fid]} · {location}"
        if len(location) > 500:
            omitted = True
            continue
        results = {}
        excerpt = ""
        for (_, value), entry in sorted(groups[row].items()):
            label = next(iter(entry["labels"])) if len(entry["labels"]) == 1 else ""
            shown = f"{label} {entry['cell']}  {value or '无摘录'}".strip()
            # Keep each number whole. A long cell must not suppress a later reading or the original verdict.
            if len(shown) > 400:
                shown = f"{entry['cell']}  内容较长，请查原件"
                omitted = True
            addition = ("  /  " if excerpt else "") + shown
            if len(excerpt) + len(addition) > 400:
                omitted = True
                continue
            excerpt += addition
            results.update(entry["clauses"])
        for problem in problems.get(row, ()):
            if len(excerpt) + 1 + len(problem) <= 500:
                excerpt += f"。{problem}"
            else:
                omitted = True
        rows.append(["、".join(f"{cid} {results[cid]}" for cid in clauses if cid in results), location, excerpt])
    if rows or gauge:
        note = "判定按条款给出，同一条款可能引用多行。" + note
    if omitted or len(gaps) > 30:
        note += "这里只列部分摘录，其余请按条款查看单份报告的证据或原件。"
    if not rows and not gauge:
        note = "本轮没有可展示的定位摘录。" + note
    return {"title": f"{names[audit['file_version_id']]} · {title}", "rows": gauge + rows + gaps[:30], "note": note}
