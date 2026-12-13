"""Verdicts of one /ops live acceptance run (apps/web/README.md「运营后台验收」O1, O1b) from the files `run.py` and
the page scripts left in the run folder. Prints the evidence to record: counts and yes/no only, never names or keys.

A number the reference has as 0 may show as 0 or not at all; any other number must show and match. A figure shown
both in the overview row and on the enterprise page is checked in both, each against the references around it.
"""

from __future__ import annotations

import json
from pathlib import Path

STATES = ("charged", "pending", "processing", "unknown", "trial")
LIMIT_MS = 30000
OURS, OUTSIDE, UNCLEAR = "我们这边", "外部环境", "说不清"


def _load(run: Path, name: str):
    path = run / f"{name}.json"
    return json.loads(path.read_text()) if path.exists() else None


class Story:
    def __init__(self, name: str):
        self.name, self.failures, self.checked = name, [], 0

    def check(self, item: str, ok: bool, why: str = OURS) -> bool:
        self.checked += 1
        if not ok:
            self.failures.append((item, why))
        return ok

    def verdict(self) -> dict:
        causes = {why for _, why in self.failures}
        cause = None if not self.failures else OURS if OURS in causes else UNCLEAR if UNCLEAR in causes else OUTSIDE
        return {"结论": "证明了" if not self.failures else "没证明", "原因": cause, "未通过": sorted({item for item, _ in self.failures}), "判定项数": self.checked}


def _shown(reference: int, page) -> bool:
    return page == reference if reference else page in (0, None)


def _amount(reference: dict, page: dict | None) -> bool:
    page = page or {}
    return _shown(reference["points"], page.get("points")) and _shown(reference["count"], page.get("count"))


def _free(reference: dict | None, page) -> bool:
    if reference is None:
        return page == "未取得"
    if not reference["total"]:
        return page == "无免费额度"
    return page == {"used": reference["used"], "total": reference["total"]}


def _channels(reference: dict, page) -> bool:
    if isinstance(page, dict):
        return _shown(reference["meego"], page["meego"]) and _shown(reference["other"], page["other"])
    return not reference["meego"] and not reference["other"]


def _people(reference: dict, page: list) -> bool:
    """One row per initiator with the reference's files, points and points in each settlement state."""
    if len(page) != len(reference) or {person["name"] for person in page} != set(reference):
        return False
    for person in page:
        expected = reference[person["name"]]
        if person["count"] != expected["count"] or not _shown(expected["points"], person["points"]):
            return False
        if not all(_shown(expected["states"][state]["points"], person["states"].get(state)) for state in STATES):
            return False
    return True


def _inside(before: dict | None, start: float | None, end: float | None, after: dict | None) -> bool:
    """The page's opening started after the reference before it ended, and settled before the one after it began."""
    if not before or not after or before.get("ended") is None or after.get("started") is None or start is None or end is None:
        return False
    return before["ended"] * 1000 < start and end < after["started"] * 1000


def compare(run: Path) -> dict:
    pre, post, name = _load(run, "pre"), _load(run, "post"), _load(run, "name")
    refs = {mode: _load(run, mode) for mode in "ABCDEF"}
    overview, own, usage, foreign, state = (_load(run, key) for key in ("overview", "own", "usage", "foreign", "page-state"))
    own_mac = (run / "own").read_text().strip() if (run / "own").exists() else None
    o1, o1b = Story("O1"), Story("O1b")
    evidence: dict = {"被验提交": (_load(run, "run") or {}).get("commit")}
    reached = []

    ready = bool(pre) and all(pre.get(key) for key in ("version_matches", "manifest_build_matches", "pods_match", "product_code_same_as_tested", "contract_tests_pass", "headroom_ok"))
    evidence["前置"] = (
        {key: pre.get(key) for key in ("version_matches", "manifest_build_matches", "pods_match", "product_code_same_as_tested", "contract_tests_pass", "headroom_ok", "pods_checked")} if pre else None
    )
    for story in (o1, o1b):
        story.check("前置检查", ready, UNCLEAR)
    if ready:
        reached.append("前置")
    ok = {mode: bool(refs[mode] and refs[mode]["output"].get("ok")) for mode in refs}
    evidence["对照"] = {mode: ("成功" if ok[mode] else (refs[mode] or {}).get("output", {}).get("error", "没有运行")) for mode in refs}
    A, B, C, D, E, F = (refs[mode]["output"] if ok[mode] else None for mode in "ABCDEF")

    # Enterprises whose figures moved while the pages were open are left out and counted.
    excluded: set[str] = set()
    if A and B:
        for key in set(A["enterprises"]) | set(B["enterprises"]):
            if A["enterprises"].get(key) != B["enterprises"].get(key):
                excluded.add(key)
    evidence["前后不同而排除的企业数"] = len(excluded)
    for story in (o1, o1b):
        story.check("对照 A、B", bool(A and B), UNCLEAR)

    late = []
    # ---- O1 / O1b on the overview and the enterprises opened in stage 1 ----
    if A and B and overview and overview.get("terminal"):
        reached.append("总览")
        o1.check("总览视口与地址", all(overview["checks"].values()), UNCLEAR)
        o1.check("总览在 A、B 之间打开", _inside(refs["A"], overview["opened"], overview["terminalAt"], refs["B"]), UNCLEAR)
        took = overview["terminalAt"] - overview["opened"]
        late.append(took)
        o1.check("总览 30 秒内显示完", took <= LIMIT_MS or False, UNCLEAR if overview.get("observedLate") else OURS)
        rows = {row["enterprise"]: row for row in overview["rows"]}
        both, either = set(A["enterprises"]) & set(B["enterprises"]), set(A["enterprises"]) | set(B["enterprises"])
        o1.check("企业集合", both <= set(rows) and set(rows) <= either and len(overview["rows"]) == len(rows) == overview.get("labelTotal"))
        evidence["企业条数"] = {"页面": len(rows), "对照": len(both), "全部企业标签": overview.get("labelTotal")}
        o1.check("名称位置不显示标识", overview["keyShown"] == 0)
        named = [row for row in overview["rows"] if not row["unnamed"]]
        evidence["取得名称的企业数"] = len(named)
        o1.check("不全是未取得名称", len(named) >= 1)
        o1.check("取得名称的企业不全同名", len(named) < 2 or len({row["name"] for row in named}) >= 2)
        o1b.check("总览标明旧版付费列", overview.get("columnLegacy") is True)
        legacy_shown = not overview.get("legacyUnreadable")
        o1b.check("旧版可读", legacy_shown, OUTSIDE)
        o1b.check("至少一家有旧版付费", any(entry["legacy"]["count"] for entry in A["enterprises"].values()))
        mismatched = 0
        for key, row in rows.items():
            if key in excluded or key not in A["enterprises"]:
                continue
            reference = A["enterprises"][key]
            same = all(_amount(reference["states"][state], row["states"][state]) for state in ("charged", "pending", "processing", "unknown"))
            same = same and _free(reference["free"], row["free"]) and _shown(reference["unattributed"], row["unattributed"]) and _channels(reference["channels"], row["channels"])
            mismatched += not same
            if legacy_shown and row["legacy"] != "unreadable":
                o1b.check(
                    "总览旧版付费", _amount(reference["legacy"], row["legacy"]) if reference["legacy"]["points_known"] else _shown(reference["legacy"]["count"], (row["legacy"] or {}).get("count"))
                )
        o1.check("总览各企业的数", mismatched == 0)
        evidence["总览数不一致的企业数"] = mismatched
        details = overview.get("details", [])
        evidence["阶段 1 打开的明细数"] = len(details)
        for item in details:
            check_detail(item, A, refs["A"], refs["B"], excluded, o1, o1b, late, legacy_rows=(A, B))
    else:
        for story in (o1, o1b):
            story.check("总览显示完", False, UNCLEAR)

    # ---- the operator's own enterprise (C … D) ----
    if C and D and own and own.get("detail", {}).get("terminal"):
        reached.append("本企业")
        page = own["detail"]
        o1.check("本企业前后不变", C["figures"] == D["figures"] and C["people"] == D["people"], UNCLEAR)
        o1.check("本企业在 C、D 之间打开", _inside(refs["C"], page["requested"], page["terminalAt"], refs["D"]), UNCLEAR)
        check_figures(page, C["figures"], o1, o1b, "本企业")
        if A and B and own_mac not in excluded and own_mac in A["enterprises"]:
            check_detail(page, A, refs["A"], refs["B"], excluded, o1, o1b, late, legacy_rows=(A, B))
        else:
            late.append(page["terminalAt"] - page["requested"])
        o1.check("本企业按用户", _people(C["people"], page["people"]))
        own_row = next((row for row in (overview or {}).get("rows", []) if row["enterprise"] == own_mac), None)
        o1.check("本企业名称与飞书客户端一致", bool(name) and (own_row or page)["name"] == name["name"])
        usage_ok = bool(usage) and usage.get("edition") and usage.get("current") and usage.get("terminal")
        o1.check("本企业 /usage 是新版且显示完", bool(usage_ok), UNCLEAR)
        if usage_ok:
            o1.check("/usage 在 C、D 之间打开", _inside(refs["C"], usage["opened"], usage["terminalAt"], refs["D"]), UNCLEAR)
            o1.check("/usage 30 秒内显示完", usage["terminalAt"] - usage["opened"] <= LIMIT_MS)
            o1.check("本企业免费额度与 /usage 一致", usage["free"] == page["free"] and _free(C["figures"]["free"], usage["free"]))
        evidence["本企业"] = {"名称一致": not any(item == "本企业名称与飞书客户端一致" for item, _ in o1.failures), "发起人数": len(page["people"])}
    else:
        o1.check("本企业明细", False, UNCLEAR)

    # ---- the other enterprise (E … F) ----
    pick = (A or {}).get("pick") or {}
    if not pick.get("foreign"):
        evidence["外企业"] = "没有可选的企业，这一项不验"
    elif E and F and foreign and (foreign.get("detail") or {}).get("terminal"):
        reached.append("外企业")
        page = foreign["detail"]
        o1.check("外企业前后不变且所选发起人仍唯一", E["figures"] == F["figures"] and E["people"] == F["people"] and E["pick_holds"] and F["pick_holds"], UNCLEAR)
        o1.check("外企业在 E、F 之间打开", _inside(refs["E"], page["requested"], page["terminalAt"], refs["F"]), UNCLEAR)
        check_figures(page, E["figures"], o1, o1b, "外企业")
        if A and B and pick["foreign"]["enterprise"] not in excluded:
            check_detail(page, A, refs["A"], refs["B"], excluded, o1, o1b, late, legacy_rows=(A, B))
        else:
            late.append(page["terminalAt"] - page["requested"])
        o1.check("外企业按用户", _people(E["people"], page["people"]))
        chosen, files = E["people"].get(pick["foreign"]["initiator"]), page.get("files") or {}
        o1.check("所选发起人恰好一行且已选中", files.get("rowsForName") == 1 and files.get("chosen") is True)
        if chosen and files.get("chosen"):
            o1.check("所选发起人有名字、只对应一位用户", not chosen["unnamed"] and chosen["users"] == 1)
            o1.check("逐份文件每行显示时间、文件名、点数、入口、结算状态", files["complete"] == files["count"])
            o1.check("逐份文件份数、点数", files["count"] == chosen["count"] and files["points"] == chosen["points"])
            o1.check("逐份文件各状态份数", files["states"] == {state: chosen["states"][state]["count"] for state in STATES})
            o1.check("逐份文件各入口份数", files["channels"] == chosen["channels"])
        evidence["外企业"] = {"发起人数": len(page["people"]), "所选发起人份数一致": bool(chosen) and files.get("count") == chosen["count"]}
    else:
        o1.check("外企业明细", False, UNCLEAR)

    # ---- the run as a whole ----
    pages = [*(overview or {}).get("details", []), (own or {}).get("detail") or {}, (foreign or {}).get("detail") or {}]
    if pick.get("legacy"):
        o1b.check("旧版展开企业前后不变", pick["legacy"] not in excluded, UNCLEAR)
        o1b.check("旧版逐条已读", any(page.get("enterprise") == pick["legacy"] and "legacyRows" in page for page in pages), UNCLEAR)
    if B:
        holds = B.get("pick_holds") or {}
        o1.check("B 时外企业仍符合", holds.get("foreign", False), UNCLEAR)
        o1b.check("B 时旧版展开企业仍有付费", holds.get("legacy", False), UNCLEAR)
    if state:
        writes = sum(count for method, count in state.get("methods", {}).items() if method != "GET")
        evidence["非读请求数"] = writes
        evidence["总览接口请求次数"] = state.get("overviewReads")
        for story in (o1, o1b):
            story.check("只发出读请求", writes == 0)
        o1.check("总览只打开一次", state.get("overviewReads") == 1)
    else:
        for story in (o1, o1b):
            story.check("页面请求计数", False, UNCLEAR)
    deployed = bool(post) and post.get("version_matches") and post.get("pods_match")
    for story in (o1, o1b):
        story.check("结束时版本与镜像未变", bool(deployed), UNCLEAR)
    if deployed:
        reached.append("结束核对")
    evidence["最长打开耗时（秒）"] = round(max(late) / 1000, 1) if late else None
    evidence["O1"], evidence["O1b"] = o1.verdict(), o1b.verdict()
    evidence["最后证明到的阶段"] = reached[-1] if reached else None
    print(json.dumps(evidence, ensure_ascii=False, indent=1))
    (run / "evidence.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=1))
    return evidence


def check_figures(page: dict, reference: dict, o1: Story, o1b: Story, who: str) -> None:
    """One enterprise page against the reference taken around its own opening."""
    o1.check(f"{who}明细各状态", all(_amount(reference["states"][state], (page["states"] or {}).get(state)) for state in STATES))
    o1.check(f"{who}免费额度", _free(reference["free"], page["free"]))
    o1.check(f"{who}算不到具体文件的费用", _shown(reference["unattributed"], page["unattributed"]))
    o1.check(f"{who}入口", _channels(reference["channels"], page["channels"]))
    o1.check(f"{who}名称位置不显示标识", not page["keyShown"])
    if page.get("legacy"):
        o1b.check(f"{who}旧版试用", _shown(reference["trial_baseline"], page["legacy"]["trial"]))


def check_detail(page: dict, A: dict, before: dict, after: dict, excluded: set, o1: Story, o1b: Story, late: list, *, legacy_rows) -> None:
    """An enterprise page opened between A and B, against A."""
    if not page.get("terminal"):
        o1.check("明细显示完", False, UNCLEAR)
        return
    o1.check("明细在 A、B 之间打开", _inside(before, page["requested"], page["terminalAt"], after), UNCLEAR)
    took = page["terminalAt"] - page["requested"]
    late.append(took)
    o1.check("明细 30 秒内显示完", took <= LIMIT_MS)
    key = page["enterprise"]
    if key in excluded or key not in A["enterprises"]:
        return
    reference = A["enterprises"][key]
    o1.check("明细各状态", all(_amount(reference["states"][state], (page["states"] or {}).get(state)) for state in STATES))
    o1.check("明细免费额度", _free(reference["free"], page["free"]))
    o1.check("明细算不到具体文件的费用", _shown(reference["unattributed"], page["unattributed"]))
    o1.check("明细入口", _channels(reference["channels"], page["channels"]))
    o1.check("明细名称位置不显示标识", not page["keyShown"])
    if page.get("legacyUnreadable"):
        o1b.check("明细旧版可读", False, OUTSIDE)
        return
    legacy = page.get("legacy") or {}
    o1b.check("明细标明旧版", legacy.get("heading") is True)
    paid = reference["legacy"]
    o1b.check("明细旧版付费", _amount(paid, legacy.get("paid")) if paid["points_known"] else _shown(paid["count"], (legacy.get("paid") or {}).get("count")))
    o1b.check("明细旧版试用", _shown(reference["trial_baseline"], legacy.get("trial")))
    if legacy.get("trial"):
        o1b.check("旧版试用标明已计入、不超过总额", legacy.get("counted") is True and legacy.get("capped") is True)
    if "legacyRows" in page:
        rows = page["legacyRows"]
        a_rows, b_rows = legacy_rows[0].get("legacy_rows"), legacy_rows[1].get("legacy_rows")
        o1b.check("旧版逐条已展开、只有时间和点数", rows.get("expanded") is True and rows.get("heads") == ["操作时间", "点数"])
        o1b.check("旧版逐条前后不变", a_rows is not None and sorted(map(tuple, a_rows), key=str) == sorted(map(tuple, b_rows or []), key=str), UNCLEAR)
        o1b.check("旧版逐条时间与点数", a_rows is not None and sorted(map(tuple, rows.get("rows", [])), key=str) == sorted(map(tuple, a_rows), key=str))
