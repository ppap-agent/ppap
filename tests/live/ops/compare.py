"""Verdicts of one /ops live acceptance run (apps/web/README.md「运营后台验收」O1, O1b) from the files `run.py` and
the page scripts left in the run folder. Prints the evidence to record: counts and yes/no only, never names or keys.

A number the reference has as 0 may show as 0 or not at all; any other number must show and match. A figure shown
both in the overview row and on the enterprise page is checked in both, each against the references around it.
Both Stories share the openings, so each opening's time, end state and brackets count for both.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

STATES = ("charged", "pending", "processing", "unknown", "trial")
ROW_STATES = ("charged", "pending", "processing", "unknown")
LIMIT_MS = 30000
OURS, OUTSIDE, UNCLEAR = "我们这边", "外部环境", "说不清"
ROOT = Path(__file__).resolve().parents[3]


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


def both(stories, item: str, ok: bool, why: str = OURS) -> bool:
    for story in stories:
        story.check(item, ok, why)
    return ok


def _shown(reference: int, page) -> bool:
    return page == reference if reference else page in (0, None)


def _amount(reference: dict, page: dict | None) -> bool:
    page = page or {}
    return _shown(reference["points"], page.get("points")) and _shown(reference["count"], page.get("count"))


def _free(reference: dict | None, page) -> bool:
    """/ops: 「U / T」, 「无免费额度」 when the total is 0, 「未取得」 when unknown."""
    if reference is None:
        return page == "未取得"
    if not reference["total"]:
        return page == "无免费额度"
    return page == {"used": reference["used"], "total": reference["total"]}


def _free_usage(reference: dict | None, page) -> bool:
    """/usage: 「U / T」 with a dash for what it does not know."""
    if reference is None:
        return page is None or page.get("used") is None
    if not reference["total"]:
        return page in ({"used": 0, "total": 0}, {"used": None, "total": 0})
    return page == {"used": reference["used"], "total": reference["total"]}


def _channels(reference: dict, page) -> bool:
    if isinstance(page, dict):
        return _shown(reference["meego"], page["meego"]) and _shown(reference["other"], page["other"])
    return not reference["meego"] and not reference["other"]


def _legacy_paid(reference: dict, page) -> bool:
    if reference["points_known"]:
        return _amount(reference, page)
    return _shown(reference["count"], (page or {}).get("count"))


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


def _inside(before: dict | None, start, end, after: dict | None) -> bool:
    """The opening started after the reference before it ended, and settled before the one after it began."""
    if not before or not after or before.get("ended") is None or after.get("started") is None or start is None or end is None:
        return False
    return before["ended"] * 1000 < start and end < after["started"] * 1000


def _current(entry: dict) -> dict:
    return {key: value for key, value in entry.items() if key != "legacy"}


def _old(entry: dict) -> tuple:
    return (entry.get("legacy"), entry.get("trial_baseline"))


def compare(run: Path) -> dict:
    config = _load(run, "run") or {}
    pre, post, name = _load(run, "pre"), _load(run, "post"), _load(run, "name")
    refs = {mode: _load(run, mode) for mode in "ABCDEF"}
    overview, own, usage, foreign, state = (_load(run, key) for key in ("overview", "own", "usage", "foreign", "page-state"))
    own_mac = (run / "own").read_text().strip() if (run / "own").exists() else None
    o1, o1b = Story("O1"), Story("O1b")
    stories = (o1, o1b)
    evidence: dict = {"被验提交": config.get("commit"), "脚本提交": config.get("scripts")}
    reached = []

    # ---- before the run ----
    keys = ("version_matches", "manifest_build_matches", "pods_match", "scripts_unchanged", "api_pod_running")
    evidence["前置"] = {key: (pre or {}).get(key) for key in (*keys, "contract_tests_pass", "contract_tests_on_tested_code", "pods_checked")}
    ready = bool(pre) and all(pre.get(key) for key in keys)
    both(stories, "前置：版本、镜像、脚本、API Pod 在运行", ready, UNCLEAR)
    both(stories, "前提合同测试", bool(pre) and bool(pre.get("contract_tests_pass")), OURS)
    if ready and pre.get("contract_tests_pass"):
        reached.append("前置")
    # The runner and this judgement are the scripts' commit as they were when the run began.
    scripts = config.get("scripts")
    unchanged = bool(scripts) and subprocess.run(["git", "-C", str(ROOT), "diff", "--quiet", scripts, "--", "tests/live/ops"], check=False).returncode == 0
    evidence["判定时脚本未改"] = unchanged
    both(stories, "判定时脚本未改", unchanged, UNCLEAR)
    given = _load(run, "snippets") or {}
    evidence["页面步骤各给出一次"] = sorted(given)

    # ---- references ----
    ok = {mode: bool(refs[mode] and refs[mode]["output"].get("ok")) for mode in refs}
    evidence["对照"] = {mode: ("成功" if ok[mode] else ((refs[mode] or {}).get("output") or {}).get("error", "没有运行")) for mode in refs}
    A, B, C, D, E, F = (refs[mode]["output"] if ok[mode] else None for mode in "ABCDEF")
    both(stories, "对照 A、B", bool(A and B), UNCLEAR)
    pick = (A or {}).get("pick") or {}
    excluded: set[str] = set()  # O1: current figures moved between A and B
    excluded_old: set[str] = set()  # O1b: legacy figures or the legacy trial baseline moved
    if A and B:
        for key in set(A["enterprises"]) | set(B["enterprises"]):
            before, after = A["enterprises"].get(key), B["enterprises"].get(key)
            if not before or not after or _current(before) != _current(after):
                excluded.add(key)
            if not before or not after or _old(before) != _old(after):
                excluded_old.add(key)
    evidence["前后不同而排除的企业数"] = {"O1": len(excluded), "O1b": len(excluded_old)}
    evidence["旧版记录缺企业标识、缺操作时间的条数"] = [A.get("unassigned_legacy"), A.get("legacy_without_time")] if A else None

    # ---- one page load: every stage result and the request counts come from the reload of stage 1 ----
    origin = (overview or {}).get("opened")
    loads = [item.get("origin") for item in (overview, own, foreign, state) if item is not None]
    both(stories, "页面结果出自同一次打开", origin is not None and state is not None and all(value == origin for value in loads), UNCLEAR)

    openings: list[dict] = []  # every opening, for time and brackets

    def opening(page: dict | None, start_key: str, brackets: list[tuple[dict | None, dict | None]], what: str) -> bool:
        """An opening's end state, time and brackets; all shared by both Stories."""
        if not page or not page.get("terminal"):
            both(stories, f"{what}显示完", False, UNCLEAR)
            return False
        start, end = page.get(start_key), page.get("terminalAt")
        openings.append({"ms": end - start, "hidden": bool(page.get("hidden"))})
        both(stories, f"{what} 30 秒内显示完", end - start <= LIMIT_MS, UNCLEAR)
        for before, after in brackets:
            both(stories, f"{what}在前后两次对照之间打开", _inside(before, start, end, after), UNCLEAR)
        return True

    def figures(page: dict, reference: dict, what: str) -> bool:
        """O1 figures of an enterprise page against one reference; the free points count for O1b too."""
        same = o1.check(f"{what}各结算状态", all(_amount(reference["states"][s], (page.get("states") or {}).get(s)) for s in STATES))
        free = both(stories, f"{what}免费额度", _free(reference["free"], page.get("free")))
        same &= free
        same &= o1.check(f"{what}算不到具体文件的费用", _shown(reference["unattributed"], page.get("unattributed")))
        same &= o1.check(f"{what}入口", _channels(reference["channels"], page.get("channels")))
        same &= o1.check(f"{what}名称位置不显示标识", not page.get("keyShown"))
        return same

    def legacy(page: dict, reference: dict, what: str) -> bool:
        """O1b on an enterprise page against A."""
        if page.get("legacyUnreadable"):
            o1b.check(f"{what}旧版可读", False, OUTSIDE)
            return False
        part = page.get("legacy") or {}
        same = o1b.check(f"{what}标明旧版", part.get("heading") is True)
        same &= o1b.check(f"{what}旧版付费", _legacy_paid(reference["legacy"], part.get("paid")))
        same &= o1b.check(f"{what}旧版试用", _shown(reference["trial_baseline"], part.get("trial")))
        if part.get("trial"):
            same &= o1b.check(f"{what}旧版试用标明已计入、不超过总额", part.get("counted") is True and part.get("capped") is True)
        return same

    def against_a(page: dict, what: str) -> tuple[bool | None, bool | None]:
        """An enterprise page opened between A and B, against A: (O1 same, O1b same), None when left out."""
        key = page.get("enterprise")
        if not A or key not in A["enterprises"]:
            return None, None
        reference = A["enterprises"][key]
        if page.get("absent") or page.get("newMissing"):
            # The page says the new version has no record of it (only settings, no usage): the reference must agree.
            current = o1.check(f"{what}没有新版用量记录", not reference["current"] and not page.get("keyShown")) if key not in excluded else None
            if key in excluded_old:
                return current, None
            if page.get("newMissing"):
                return current, o1b.check(f"{what}旧版可读", False, OUTSIDE)
            return current, o1b.check(f"{what}没有旧版付费记录", reference["legacy"]["count"] == 0)
        current = figures(page, reference, what) if key not in excluded else None
        old = legacy(page, reference, what) if key not in excluded_old else None
        return current, old

    expanded = []
    same_current, same_old = [], []

    # ---- stage 1: the overview and every other enterprise, between A and B ----
    if A and B and overview and opening(overview, "opened", [(refs["A"], refs["B"])], "总览"):
        reached.append("总览")
        both(stories, "总览视口与地址", all(overview["checks"].values()), UNCLEAR)
        both(stories, "总览注入及时", not overview.get("observedLate"), UNCLEAR)
        rows = {row["enterprise"]: row for row in overview["rows"]}
        common, either = set(A["enterprises"]) & set(B["enterprises"]), set(A["enterprises"]) | set(B["enterprises"])
        missing = common - set(rows)
        legacy_only = all(not A["enterprises"][k]["current"] and not A["enterprises"][k]["trial_baseline"] for k in missing)
        set_ok = not missing and set(rows) <= either and len(overview["rows"]) == len(rows) == overview.get("labelTotal")
        o1.check("企业集合", set_ok, OUTSIDE if missing and legacy_only and overview.get("legacyUnreadable") else OURS)
        evidence["企业条数"] = {"页面": len(rows), "对照": len(common), "全部企业标签": overview.get("labelTotal")}
        with_old = [k for k in common if A["enterprises"][k]["legacy"]["count"] and k not in excluded_old]
        evidence["有旧版记录的企业数"] = len(with_old)
        o1b.check("有旧版记录的企业都在", all(k in rows for k in with_old), OUTSIDE if overview.get("legacyUnreadable") else OURS)
        o1.check("名称位置不显示标识", overview["keyShown"] == 0)
        named = [row for row in overview["rows"] if not row["unnamed"]]
        evidence["取得名称的企业数"] = len(named)
        o1.check("不全是未取得名称", len(named) >= 1)
        o1.check("取得名称的企业不全同名", len(named) < 2 or len({row["name"] for row in named}) >= 2)
        o1b.check("总览标明旧版付费列", overview.get("columnLegacy") is True)
        o1b.check("总览旧版可读", not overview.get("legacyUnreadable"), OUTSIDE)
        for key, row in rows.items():
            reference = A["enterprises"].get(key)
            if reference is None:
                continue
            if key not in excluded:
                same = all(_amount(reference["states"][s], row["states"][s]) for s in ROW_STATES)
                same = same and _shown(reference["unattributed"], row["unattributed"]) and _channels(reference["channels"], row["channels"])
                free = _free(reference["free"], row["free"])
                o1.check("总览各企业的数", same and free)
                o1b.check("总览免费额度", free)
                same_current.append(same and free)
            if key not in excluded_old and row["legacy"] != "unreadable":
                same_current_old = o1b.check("总览旧版付费", _legacy_paid(reference["legacy"], row["legacy"]))
                same_old.append(same_current_old)
        for page in overview.get("details", []):
            if opening(page, "requested", [(refs["A"], refs["B"])], "明细"):
                current, old = against_a(page, "明细")
                same_current += [current] if current is not None else []
                same_old += [old] if old is not None else []
                if "legacyRows" in page:
                    expanded.append(page)
        evidence["阶段 1 打开的明细数"] = len(overview.get("details", []))

    # ---- stage 2: the operator's own enterprise, between C and D (and A and B) ----
    detail = (own or {}).get("detail")
    if C and D and detail and opening(detail, "requested", [(refs["C"], refs["D"]), (refs["A"], refs["B"])], "本企业明细"):
        reached.append("本企业")
        o1.check("本企业前后不变", C["figures"] == D["figures"] and C["people"] == D["people"], UNCLEAR)
        o1.check("打开的是本企业", detail.get("enterprise") == own_mac == (state or {}).get("ownMac") == C.get("enterprise"), UNCLEAR)
        figures(detail, C["figures"], "本企业明细")
        current, old = against_a(detail, "本企业明细")
        same_current += [current] if current is not None else []
        same_old += [old] if old is not None else []
        if "legacyRows" in detail:
            expanded.append(detail)
        o1.check("本企业按用户", _people(C["people"], detail.get("people") or []))
        row = next((row for row in (overview or {}).get("rows", []) if row["enterprise"] == own_mac), None)
        # The operator says whether the name shown is their enterprise; without an answer nothing was judged.
        name_same = bool(name) and name.get("confirmed") is True and not (row or detail).get("unnamed")
        o1.check("本企业名称经运营人员确认", name_same, OURS if name else UNCLEAR)
        usage_ok = bool(usage) and usage.get("edition") and usage.get("current") and usage.get("terminal")
        o1.check("本企业 /usage 是新版且显示完", bool(usage_ok), UNCLEAR)
        free_same = False
        if usage_ok:
            o1.check("/usage 在 C、D 之间打开", _inside(refs["C"], usage["opened"], usage["terminalAt"], refs["D"]), UNCLEAR)
            free_same = _free_usage(C["figures"]["free"], usage["free"]) and _free(C["figures"]["free"], detail.get("free"))
            o1.check("本企业免费额度与 /usage 一致", free_same)
            o1.check("/usage 自注入起只发出读请求", not any(count for method, count in usage.get("methods", {}).items() if method != "GET"))
            evidence["/usage 显示耗时（秒，仅诊断）"] = round((usage["terminalAt"] - usage["opened"]) / 1000, 1)
            evidence["/usage 页曾在后台的次数"] = usage.get("hidden")
        evidence["本企业"] = {
            "名称经运营人员确认": name_same,
            "免费额度与 /usage 一致": free_same,
            "按用户一致": _people(C["people"], detail.get("people") or []),
            "发起人数": len(detail.get("people") or []),
        }
    else:
        o1.check("本企业明细", False, UNCLEAR)

    # ---- stage 3: the other enterprise, between E and F (and A and B) ----
    if not pick.get("foreign"):
        evidence["外企业"] = {"说明": "没有可选的外企业，这一项不验", "候选企业数": (A or {}).get("foreign_candidates")}
    else:
        detail = (foreign or {}).get("detail")
        if E and F and detail and opening(detail, "requested", [(refs["E"], refs["F"]), (refs["A"], refs["B"])], "外企业明细"):
            reached.append("外企业")
            chosen_holds = E["figures"] == F["figures"] and E["people"] == F["people"] and E["pick_holds"] and F["pick_holds"]
            o1.check("外企业前后不变且所选发起人仍唯一", chosen_holds, UNCLEAR)
            o1.check("打开的是选定的外企业", detail.get("enterprise") == pick["foreign"]["enterprise"] == E.get("enterprise"), UNCLEAR)
            figures(detail, E["figures"], "外企业明细")
            current, old = against_a(detail, "外企业明细")
            same_current += [current] if current is not None else []
            same_old += [old] if old is not None else []
            if "legacyRows" in detail:
                expanded.append(detail)
            o1.check("外企业按用户", _people(E["people"], detail.get("people") or []))
            chosen, files = E["people"].get(pick["foreign"]["initiator"]), detail.get("files") or {}
            o1.check("所选发起人恰好一行且已选中", files.get("rowsForName") == 1 and files.get("chosen") is True)
            files_same = False
            if chosen and files.get("chosen"):
                o1.check("所选发起人有名字、只对应一位用户", not chosen["unnamed"] and chosen["users"] == 1)
                o1.check("逐份文件每行显示时间、文件名、点数、入口、结算状态", files["complete"] == files["count"])
                files_same = files["count"] == chosen["count"] and files["points"] == chosen["points"]
                files_same &= files["states"] == {s: chosen["states"][s]["count"] for s in STATES} and files["channels"] == chosen["channels"]
                o1.check("逐份文件份数、点数、各状态份数、各入口份数", files_same)
            evidence["外企业"] = {"候选企业数": A.get("foreign_candidates"), "发起人数": len(detail.get("people") or []), "所展开的用户一致": files_same}
        else:
            o1.check("外企业明细", False, UNCLEAR)

    # ---- O1b: the legacy records of one enterprise, expanded once ----
    if not pick.get("legacy"):
        o1b.check("旧版有可展开的付费记录", False, OUTSIDE)
        evidence["旧版逐条"] = "旧版没有可展开的付费记录"
    else:
        page = next((page for page in expanded if page.get("enterprise") == pick["legacy"]), None)
        o1b.check("旧版逐条已展开读取", page is not None, UNCLEAR)
        a_rows, b_rows = (A or {}).get("legacy_rows"), (B or {}).get("legacy_rows")
        o1b.check("所展开企业的旧版前后不变", a_rows is not None and pick["legacy"] not in excluded_old and sorted(map(tuple, a_rows), key=str) == sorted(map(tuple, b_rows or []), key=str), UNCLEAR)
        rows_same = False
        if page is not None and a_rows is not None:
            listed = page["legacyRows"]
            o1b.check("旧版逐条只有操作时间和点数", listed.get("expanded") is True and listed.get("heads") == ["操作时间", "点数"])
            rows_same = sorted(map(tuple, listed.get("rows", [])), key=str) == sorted(map(tuple, a_rows), key=str)
            o1b.check("旧版逐条时间与点数", rows_same)
        evidence["旧版逐条"] = {"条数": len(a_rows or []), "逐条一致": rows_same}

    # ---- the run as a whole ----
    if B:
        holds = B.get("pick_holds") or {}
        o1.check("B 时外企业仍符合", holds.get("foreign", False), UNCLEAR)
        o1b.check("B 时旧版展开企业仍有付费", holds.get("legacy", False), UNCLEAR)
    if state:
        writes = sum(count for method, count in state.get("methods", {}).items() if method != "GET")
        reads = state.get("detailReads") or {}
        evidence["非读请求数"] = writes
        evidence["总览接口请求次数"] = state.get("overviewReads")
        evidence["明细各请求一次"] = f"{reads.get('once')}/{reads.get('opened')}"
        evidence["运营后台页曾在后台的次数"] = state.get("hidden")
        both(stories, "只发出读请求", writes == 0)
        both(stories, "总览只请求一次", state.get("overviewReads") == 1)
        both(stories, "每家明细只请求一次", reads.get("opened") and reads.get("once") == reads.get("opened"))
    else:
        both(stories, "页面请求计数", False, UNCLEAR)
    deployed = bool(post) and post.get("version_matches") and post.get("pods_match")
    both(stories, "结束时版本与镜像未变", bool(deployed), UNCLEAR)
    if deployed:
        reached.append("结束核对")

    evidence["逐家新版各项一致"] = f"{sum(same_current)}/{len(same_current)}"
    evidence["逐家旧版三个数一致"] = f"{sum(same_old)}/{len(same_old)}"
    if A:
        compared = [A["enterprises"][k] for k in A["enterprises"] if k not in excluded]
        left_out = [A["enterprises"][k] for k in A["enterprises"] if k in excluded]
        nonzero = sorted(s for s in STATES if any(e["states"][s]["points"] for e in compared))
        evidence["对照不为 0 的结算状态"] = nonzero
        evidence["因排除而缺对照的结算状态"] = sorted(s for s in STATES if s not in nonzero and any(e["states"][s]["points"] for e in left_out))
        evidence["合同测试负责的结算状态（对照里都为 0）"] = sorted(s for s in STATES if not any(e["states"][s]["points"] for e in A["enterprises"].values()))
    evidence["最长打开耗时（秒）"] = round(max(item["ms"] for item in openings) / 1000, 1) if openings else None
    evidence["在后台时打开的次数"] = sum(item["hidden"] for item in openings)
    evidence["O1"], evidence["O1b"] = o1.verdict(), o1b.verdict()
    evidence["最后证明到的阶段"] = reached[-1] if reached else None
    print(json.dumps(evidence, ensure_ascii=False, indent=1))
    (run / "evidence.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=1))
    return evidence
