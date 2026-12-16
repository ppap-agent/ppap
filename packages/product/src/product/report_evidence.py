"""UAES comparisons in chapter four. Quote the round, never infer a measurement or match studies by name."""

from __future__ import annotations

import json
from collections import defaultdict

from documents.diagnostic_actions import reviewer_actions
from documents.location import cell_key, file_places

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


# Keep the original file version and sheet name (str) or PDF page (int) in the row key.
_Row = tuple[str, str | int, int]
_Site = tuple[_Row, int]


def _position(source: dict) -> _Site | None:
    loc = source.get("locator") or {}
    fid = source.get("file_version_id")
    if not isinstance(fid, str) or not fid or not isinstance(loc, dict):
        return None
    if loc.get("kind") == "xlsx_cell" and isinstance(loc.get("sheet"), str) and (key := cell_key(loc.get("cell"))):
        return (fid, loc["sheet"], key[0]), key[1]
    if loc.get("kind") == "pdf_cell" and all(type(loc.get(k)) is int and loc[k] > 0 for k in ("page", "row", "column")):
        return (fid, loc["page"], loc["row"]), loc["column"]
    return None


def _readings(check: dict) -> dict[tuple[_Site, str], tuple[str, str]]:
    """Use only visible evidence. Its public projection drops the distinction between cells and visual readings."""
    semantic = ((check.get("finding") or {}).get("locator") or {}).get("semantic") or {}
    origin = check.get("confirmation") or semantic
    # Older frozen sources have coordinates but may lack a kind. Never quote a visual observation as a cell value.
    original = set()
    for source in origin.get("sources") or ():
        if isinstance(source, dict) and source.get("kind") in (None, "structure") and (site := _position(source)):
            value = source.get("excerpt") or ""
            if isinstance(value, str):
                original.add((site, value))
    proof = origin.get("clause_proof") or {}
    labels: dict[_Site, set[str]] = defaultdict(set)
    if isinstance(proof, dict):
        for target in proof.get("target_checks") or ():
            if isinstance(target, dict) and isinstance(target.get("field"), str) and target.get("source_kind") != "visual" and (site := _position(target)):
                labels[site].add(target["field"])
    readings = {}
    for source in check["evidence"]:
        site = _position(source)
        value = source.get("excerpt") or ""
        if site and (site, value) in original:
            label = next(iter(labels[site])) if len(labels[site]) == 1 else ""
            readings[site, value] = source["locator"].get("cell") or f"第 {site[1]} 列", label
    return readings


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
    if not any(cid in checks and checks[cid]["outcome"] != "PASS" for cid in clauses):
        return None

    # Cite a problem once at its first cited row. An inspection's verdict may be on that row in another clause.
    problems: dict[_Row, list[str]] = defaultdict(list)
    cited = set()
    gaps = []
    omitted = False
    evidence = {cid: _readings(checks[cid]) for cid in clauses if cid in checks}
    for cid, readings in evidence.items():
        actions = checks[cid].get("diagnostic_actions", ())
        for action in actions:
            sources = action.get("sources", ())
            sites = [site[0] for source in sources if (site := _position(source)) and (site, source.get("excerpt") or "") in readings]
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
    groups: dict[_Row, dict] = {}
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
    if rows:
        note = "判定按条款给出，同一条款可能引用多行。" + note
    if omitted or len(gaps) > 30:
        note += "这里只列部分摘录，其余请按条款查看单份报告的证据或原件。"
    if not rows:
        note = "本轮没有可展示的定位摘录。" + note
    return {"title": f"{names[audit['file_version_id']]} · {title}", "rows": rows + gaps[:30], "note": note}
