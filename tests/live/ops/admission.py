"""Runner of the /ops live acceptance O11 (apps/web/README.md「运营后台验收」): an operator closes the demo enterprise's
admission in its page 「设置」 and opens it again; on the operators' own enterprise closing is not offered. Not part of
CI. A live write the owner approves per run.

The two writes are the operator's clicks; what the Feishu Project plugin shows the owner opens and reports in words,
recorded here as `seen` (nobody operates the Feishu client for the run). This runner only reads, like `spaces.py`
(O10), whose helpers it uses.

    admission.py init --run DIR --commit TESTED --owner-says-unused   # the demo enterprise's Feishu key on stdin
    admission.py seen --run DIR --step 0 --result works    # the owner opened the plugin in the demo space: it works
    (browser, signed in, 1280 wide or more) pages are opened from inside the page, nobody types an address with an
            enterprise key: `admission.py snippet --run DIR --page go-settings` opens the demo enterprise's 「设置」
            (go-own-settings the operators' own, go-tenant-changes the demo's 「修改记录」, go-changes /ops/changes,
            go-list the enterprise list); there `admission.py snippet --page settings`, take as given-demo-settings
    admission.py ref --run DIR --name given; admission.py check --run DIR --stage given
    step 1: the operators' own enterprise's 「设置」: snippet settings, take as step1-own-settings (nothing is clicked)
    admission.py ref --run DIR --name step1; admission.py check --run DIR --stage step1
    step 2: close the demo enterprise's admission there; 2 to 5 minutes after saving (one look): snippets
            settings (the demo's 「设置」), list (`snippet --run DIR --page list` on the enterprise list: it searches
            the list itself, by the demo's name or without one by what the list shows to tell it apart), changes (the
            demo's 「修改记录」 and /ops/changes unfiltered), taken as step2-demo-settings, step2-list,
            step2-tenant-changes, step2-changes; then admission.py ref --run DIR --name step2 (still within the 5
            minutes); admission.py check --run DIR --stage step2
    step 3: only once `ref step2` found every instance on the new revision, and within 30 minutes of step 2's saving,
            the owner opens the plugin in the demo space:
            admission.py seen --run DIR --step 3 --result unadmitted|works   (not seen in time: --result unseen; go on)
    step 4: open the demo enterprise's admission; the same pages as in step 2, taken as step4-…;
            admission.py ref --run DIR --name step4; admission.py check --run DIR --stage step4
    step 5: only once `ref step4` found every instance on the new revision, the owner opens the plugin again:
            admission.py seen --run DIR --step 5 --result works|unadmitted|unseen
    admission.py verdict --run DIR                 # O11's verdict; one plaintext check
    admission.py close --run DIR                   # 出错收尾 after step 2 instead: says whether to open it again
    admission.py clean --run DIR

A configuration revision by anyone but the operator since the start makes the run 没证明: what it touches (the
configuration comparisons, the instances, the window, the pages) is null, never false; a check that finds one says so,
and the run goes on to 出错收尾 (`close`), which changes only the demo enterprise's admission and, read back, checks
just that. The 2-to-5-minute look is judged on the database's clock (each page from when its snippet read it to when
it was taken); an owner's report counts only after the reference that found every instance loaded, and before the
operator's next saving (step 0's before step 2's, step 3's before step 4's). The tested commit
no longer deployed at the end is null. The pages keep no search word or filter (公共约定「证据」): the list keeps which
enterprises its search by name finds, as digests.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import release as o12
import spaces as o10

TEST_FILES = ("apps/api/tests/test_ops_config.py", "apps/api/tests/test_ops_tenants.py", "apps/api/tests/test_identity.py")
# The Story's 前提, each by the tests that prove it.
CONTRACT_TESTS = (
    # Operators only, on their own recent web sign-in, against the current revision.
    "apps/api/tests/test_ops_config.py::test_every_config_route_is_for_an_operators_own_web_sign_in",
    "apps/api/tests/test_ops_config.py::test_a_change_needs_a_recent_sign_in_the_current_revision_and_a_confirmed_secret",
    "apps/api/tests/test_ops_config.py::test_revert_restores_an_earlier_revision_as_a_new_one",
    # Every process loads the new revision in place.
    "apps/api/tests/test_ops_config.py::test_a_running_process_loads_the_new_revision_in_place_without_falling_back",
    # Admission is never emptied nor closed to an operators' enterprise; closing ends the enterprise's sessions.
    "apps/api/tests/test_ops_tenants.py::test_admission_is_never_emptied_nor_closed_to_an_operators_enterprise",
    "apps/api/tests/test_ops_tenants.py::test_closing_an_enterprise_ends_its_sessions_and_its_refused_sign_ins_wait_for_an_operator",
    "apps/api/tests/test_ops_tenants.py::test_the_timeline_of_one_enterprise_shows_only_what_changed_for_it",
    # The plugin admits only registered spaces of admitted enterprises; without a list nobody is admitted.
    "apps/api/tests/test_meego.py::test_only_registered_spaces_admit_and_a_moved_registration_rebuilds_the_member_in_the_new_enterprise",
    "apps/api/tests/test_identity.py::HttpAuthTests::test_production_without_an_admission_list_admits_nobody",
)
SETTLE = 120  # instances load a new revision within about a minute: the one look comes 2 to 5 minutes after saving
WINDOW = 300
SEEN_WITHIN = 30 * 60
ALLOWLIST = "PPAP_CURRENT_TENANT_ALLOWLIST"
OPERATORS_ENTERPRISE = "运营人员所在的企业，不能关闭"

# O11's reference: the current revision (its author as a digest), the revisions since the given moment with their
# authors, the admission list as digests, the rest of the whole configuration item by item (sealed items by their
# opened value), the operators' enterprises, the demo enterprise's unfinished things as the back office counts them
# (work as O8 counts it), each instance's loaded revision, and the writes since the given moment. Plain queries, not
# the product's code.
REFERENCE = (
    o12.COMMON
    + o10._WRITES
    + r"""
since = data.get("since")
demo = data["demo"]
WORK = '''WITH active AS (SELECT id FROM product.audit_rounds WHERE execution IN ('queued', 'running') AND tenant_id = %(t)s),
work AS (SELECT id FROM active UNION ALL
  SELECT j.id FROM engine.jobs j WHERE j.tenant_id = %(t)s AND j.status IN ('queued', 'leased') AND j.payload ? 'model_identity'
    AND (j.audit_round_id IS NULL OR j.audit_round_id NOT IN (SELECT id FROM active)))
SELECT (SELECT count(*) FROM work),
  (SELECT count(*) FROM product.meego_submissions WHERE tenant_id = %(t)s AND state = 'waiting'),
  (SELECT count(*) FROM engine.jobs WHERE tenant_id = %(t)s AND kind = 'meego_writeback' AND status IN ('queued', 'leased')),
  (SELECT count(*) FROM engine.jobs WHERE tenant_id = %(t)s AND kind = 'feishu_notification' AND status IN ('queued', 'leased'))'''
def sealed(items):
    return {n: d(opened(n, v)) for n, v in items.items()}
with conn.transaction():
    now = conn.execute("SELECT now()").fetchone()[0]
    rev = latest()
    author = conn.execute("SELECT author_tenant_key, author_subject, created_at FROM product.config_revisions WHERE id = %s", (rev["id"],)).fetchone()
    revisions = [] if since is None else [{"id": r[0], "author": d([r[1], r[2]]) if r[1] else None}
                 for r in conn.execute("SELECT id, author_tenant_key, author_subject FROM product.config_revisions WHERE created_at > %s ORDER BY id", (since,))]
    found = {}
    for tid, key in conn.execute("SELECT id::text, external_key FROM product.tenants WHERE provider = 'feishu' AND external_key IS NOT NULL"):
        if d(key) == demo:
            found[tid] = key
    counts = [conn.execute(WORK, {"t": tid}).fetchone() for tid in found]
    loaded = loads()
    written = writes(since)
values = {n: d(v) for n, v in rev["values"].items() if n != "PPAP_CURRENT_TENANT_ALLOWLIST"}
fallback = [part.split(":", 1)[0].strip() for part in listed(env.get("PPAP_PLATFORM_OPERATORS"))]
managed = [part.split(":", 1)[0].strip() for part in listed(rev["values"].get("PPAP_OPS_OPERATORS"))]
print(json.dumps({"ok": True, "now": now.isoformat(), "revision": rev["id"], "author": d([author[0], author[1]]) if author[0] else None, "revisions": revisions,
                  "revision_at": author[2].isoformat(), "admitted": sorted(d(k) for k in listed(rev["values"].get("PPAP_CURRENT_TENANT_ALLOWLIST"))),
                  "config": {"values": values, "shared": sealed(rev["shared"]), "api": sealed(rev["api"])},
                  "operators": sorted({d(k) for k in fallback + managed if k}), "fallback_operators": len(fallback),
                  "demo_tenants": len(found), "unfinished": [sum(c[i] for c in counts) for i in range(4)],
                  "loads": loaded, "writes": written}))
"""
)

PAGES = [
    "given-demo-settings",
    "step1-own-settings",
    *(f"{step}-{kind}" for step in ("step2", "step4") for kind in ("demo-settings", "list", "tenant-changes", "changes")),
]


def _ref(run: Path, name: str) -> dict | None:
    found = o12._read(run / f"ref-{name}.json")
    return found if found and found.get("ok") else None


def _seen(run: Path, step: int) -> dict | None:
    return (o12._read(run / "seen.json") or {}).get(str(step))


def _api(found: dict | None) -> dict | None:
    return json.loads(found["api"]["body"]) if found and found.get("api", {}).get("status") == 200 else None


def _settings(found: dict | None, demo: str, admitted: bool) -> bool:
    """The demo enterprise's 「设置」 showing its admission as the reference has it, with the button to change it."""
    body = _api(found)
    if not body or not o10.placed(found, demo, "?tab=settings") or found["tenant_key_shown"]:  # type: ignore[index]
        return False
    badge, button = ("已开通", "关闭准入") if admitted else ("未开通", "开通准入")
    return body["admitted"] is admitted and badge in found["admission"] and found["button"] == {"text": button, "disabled": False}  # type: ignore[index]


def _demo_row(found: dict | None, demo: str) -> dict | None:
    """The enterprise list searched by the demo enterprise's name (without one, by what the list shows to tell it apart)
    finds it: its one row."""
    if not found or found.get("width", 0) < 1280 or found["where"] != "/ops" or demo not in found.get("searched_for", []):
        return None
    rows = [row for row in found["rows"] if row["tenant"] == demo]
    return rows[0] if len(rows) == 1 else None


def _listed(found: dict | None, demo: str, admitted: bool) -> bool:
    """The demo enterprise's row: its name (only the name part compared; without one 「未取得名称」 and beside it something
    that tells it apart, only checked to be there, never the whole key) and its admission in the 「设置」 column."""
    row = _demo_row(found, demo)
    if not row or row["key_shown"]:
        return False
    named = row["name"] == row["read_name"] if row["read_name"] else row["name"] == "未取得名称" and bool(row["hint"].strip())
    return named and ("已开通" if admitted else "未开通") in row["settings"]


def _by_others(ref: dict | None, me: dict | None) -> int | None:
    """Revisions since the start by anyone but the operator (出错收尾: 没证明); None unread."""
    return sum(r["author"] != me["author"] for r in ref["revisions"]) if ref and me else None


def _offset(ref: dict) -> tuple[float, float] | None:
    """The database's clock less this machine's, as a range: the reference read the database's time between two
    moments of this machine's."""
    if "host_done" not in ref:
        return None
    now = o10.at(ref["now"]).timestamp()
    return now - ref["host_done"], now - ref["host_at"]


def _within(ref: dict, names: list[str], run: Path, written: dict | None) -> tuple[bool | None, int | None]:
    """The one look, 2 to 5 minutes after the saving, all on the database's clock: the reference, and each of the step's
    pages from when its snippet read it to when it was taken. A look outside that window, or one whose time is not
    known, is no look (没证明), not a difference."""
    offset = _offset(ref)
    if not written:
        return False, None
    saved = o10.at(written["at"]).timestamp()
    now = o10.at(ref["now"]).timestamp()
    spans = [(now, now)]
    for found in (o10.page(run, name) for name in names):
        if not found or not offset or not found.get("captured_at") or found["captured_at"] > found["taken"] + 1:
            return None, None
        spans.append((found["captured_at"] + offset[0], found["taken"] + offset[1]))
    inside = all(first - saved >= SETTLE and last - saved <= WINDOW for first, last in spans)
    return (True if inside else None), round(max(last for _, last in spans) - saved)


def _given(run: Path, config: dict, me: dict | None) -> dict:
    ref = _ref(run, "given")
    seen = _seen(run, 0)
    items = {
        "tested_deployed": bool(config["deployed"]),
        "contract_tests": bool(config["contract_tests_pass"]),
        "owner_says_unused": bool(config.get("owner_says_unused")),
        # The owner's look at the start counts only before the operator's closing (step 2).
        "plugin_works_at_start": None if seen is None or not _before_saving(run, me, seen, "step2", "step1") else seen["result"] == "works",
    }
    if not ref or not me:
        return {**items, "reference_read": None}
    found = o10.page(run, "given-demo-settings")
    return items | {
        "demo_page_admitted": o10.on_pages(lambda: _settings(found, config["demo"], True), found),
        "one_demo_enterprise": ref["demo_tenants"] == 1,
        "own_admitted": me["tenant"] in ref["admitted"],
        "demo_admitted": config["demo"] in ref["admitted"],
        "demo_not_own": config["demo"] != me["tenant"],
        "no_operator_in_demo": config["demo"] not in ref["operators"],
        "demo_nothing_unfinished": ref["unfinished"] == [0, 0, 0, 0],
    }


def _step1(run: Path, me: dict | None) -> dict:
    given, ref = _ref(run, "given"), _ref(run, "step1")
    found = o10.page(run, "step1-own-settings")
    if not given or not ref or not me:
        return {"step1_read": None}
    body = _api(found)
    others = _by_others(ref, me)
    # The operator wrote nothing; the revision stayed, unless someone else made one (没证明).
    wrote = any(w["route"].startswith("/ops/config") and w["user"] == me["user"] for w in ref["writes"]) or any(r["author"] == me["author"] for r in ref["revisions"])
    items = {
        "step1_page_is_own": o10.on_pages(lambda: o10.placed(found, me["tenant"], "?tab=settings") and body and body["operators_enterprise"] is True, found),  # type: ignore[index]
        "step1_closing_refused": o10.on_pages(
            lambda: "已开通" in found["admission"] and found["button"] == {"text": "关闭准入", "disabled": True} and OPERATORS_ENTERPRISE in found["admission"],  # type: ignore[index]
            found,
        ),
        "step1_no_revision_by_others": None if others else True,
    }
    # A write of the operator's own fails step 1 whoever else wrote; otherwise someone else's revision is 没证明.
    return o10.unproven_when(items, bool(others)) | {"step1_revision_unchanged": False if wrote else None if others else ref["revision"] == given["revision"]}


def _change(run: Path, config: dict, me: dict | None, step: str, before_name: str, admitted: bool) -> dict:
    """Step 2 (closing) or step 4 (opening): one revision by the operator with only the demo enterprise's admission
    changed, loaded everywhere, shown on the pages, within 5 minutes."""
    given, before, ref = _ref(run, "given"), _ref(run, before_name), _ref(run, step)
    if not given or not before or not ref or not me:
        return {f"{step}_read": None}
    names = [f"{step}-{kind}" for kind in ("demo-settings", "list", "tenant-changes", "changes")]
    settings, listing, tenant_log, log = (o10.page(run, name) for name in names)
    written = _saved(ref, before, me)
    within, seconds = _within(ref, names, run, written)
    instances = ref.get("instances") or {"instances": None, "instances_matched": None, "instances_current": None}
    # 出错收尾: a revision by someone else since the start leaves the whole-configuration comparisons unjudged (没证明).
    others = _by_others(ref, me)
    mine = [r for r in ref["revisions"] if r["id"] > before["revision"] and r["author"] == me["author"]]
    expected = sorted(set(before["admitted"]) - {config["demo"]}) if not admitted else sorted(set(before["admitted"]) | {config["demo"]})
    label = "开通准入" if admitted else "关闭准入"
    # The change log names the demo enterprise by its name, or without one as the list tells it apart.
    body, row = _api(settings), _demo_row(listing, config["demo"])
    named = [body["name"]] if body and body["name"] else ["未取得名称", row and row["hint"].strip() or None] if body else [None]
    items = {
        f"{step}_one_write": o10.writes_between(before, ref, me["user"], [("PUT", "/ops/config")]),
        f"{step}_one_revision_by_operator": len(mine) == 1 and (bool(others) or ref["revision"] == mine[0]["id"] == before["revision"] + 1),
        f"{step}_no_revision_by_others": None if others else True,
        f"{step}_demo_changed": (config["demo"] in before["admitted"]) is not admitted,
        f"{step}_admission_list": None if others else ref["admitted"] == expected,
        f"{step}_rest_unchanged": None if others else ref["config"] == before["config"],
        f"{step}_instances_loaded": instances["instances_current"],
        f"{step}_within_5_minutes": within,
        f"{step}_settings_page": o10.on_pages(lambda: _settings(settings, config["demo"], admitted), settings),
        f"{step}_list_page": o10.on_pages(lambda: _listed(listing, config["demo"], admitted), listing),
        f"{step}_changes_pages_placed": o10.on_pages(lambda: o10.placed(tenant_log, config["demo"], "?tab=changes") and o10.placed(log, None, None), tenant_log, log),
        # The demo enterprise named as its 「设置」 shows it (without a name, as the list tells it apart): not read, unread.
        f"{step}_logged": None
        if None in named
        else o10.on_pages(lambda: len(mine) == 1 and all(o10.logged(found, f"config-{mine[0]['id']}", label, *named, me["name"]) for found in (tenant_log, log)), tenant_log, log),
    }
    if admitted:
        items[f"{step}_whole_config_as_at_start"] = None if others else ref["config"] == given["config"] and sorted(ref["admitted"]) == sorted(given["admitted"])
    print(json.dumps({"seconds_to_effect": seconds, "instances": instances["instances"], "instances_matched": instances["instances_matched"]}), file=sys.stderr)
    # 出错收尾: with someone else's revision, what differs (the instances, the window, the pages) is 没证明.
    return o10.unproven_when(items, bool(others))


def _saved(ref: dict, before: dict, me: dict) -> dict | None:
    """The operator's saving of the step: their first successful configuration write after the reference before it."""
    return next(
        (w for w in ref["writes"] if w["user"] == me["user"] and (w["method"], w["route"], w["status"]) == ("PUT", "/ops/config", 200) and o10.at(w["at"]) > o10.at(before["now"])),
        None,
    )


def _before_saving(run: Path, me: dict | None, seen: dict, step: str, before: str) -> bool:
    """The owner's report came before the operator's saving of `step` (on the database's clock, by that step's
    reference), or that step has not been read yet."""
    ref, prior = _ref(run, step), _ref(run, before)
    if not ref or not prior or not me:
        return True
    written, offset = _saved(ref, prior, me), _offset(ref)
    if not written:
        return True
    return bool(offset) and seen["at"] + offset[1] < o10.at(written["at"]).timestamp()  # type: ignore[index]


def _plugin(run: Path, me: dict | None, step: int, expected: str, after: str, before: str) -> dict:
    """What the owner reported seeing in the plugin: only a look after the reference `after` found every instance on
    the new revision counts; step 3's also within 30 minutes of the operator's own saving (on the database's clock),
    and before the operator's opening (step 4)."""
    seen = _seen(run, step)
    ref, prior = _ref(run, after), _ref(run, before)
    if seen is None or seen["result"] == "unseen" or not ref or not prior or not me:
        return {f"step{step}_plugin": None}
    if step == 3 and not _before_saving(run, me, seen, "step4", "step2"):
        return {f"step{step}_plugin": None}
    if (ref.get("instances") or {}).get("instances_current") is not True or seen["at"] < ref.get("host_done", float("inf")):
        return {f"step{step}_plugin": None}
    if step == 3:
        written, offset = _saved(ref, prior, me), _offset(ref)
        if not written or not offset:
            return {f"step{step}_plugin": None}
        saved = o10.at(written["at"]).timestamp()
        if not (seen["at"] + offset[0] >= saved and seen["at"] + offset[1] - saved <= SEEN_WITHIN):
            return {f"step{step}_plugin": None}
    return {f"step{step}_plugin": seen["result"] == expected}


def _show(stage: str, items: dict, others: int | None) -> None:
    if not others:
        o10.show(stage, items)
        return
    print(json.dumps({"stage": stage, **items}, sort_keys=True))
    print("NOT_PROVEN (没证明): a revision by someone else since the start; follow the Story's 出错收尾 (`close`), changing only the demo enterprise's admission")


def check(run: Path, stage: str) -> None:
    config = o10.start(run)
    me = o10.operator(run, tuple(PAGES))
    if stage == "given":
        items = _given(run, config, me)
    elif stage == "step1":
        items = _step1(run, me)
    elif stage == "step2":
        items = _change(run, config, me, "step2", "step1", False)
    else:
        items = _change(run, config, me, "step4", "step2", True)
    _show(stage, items, None if stage == "given" else _by_others(_ref(run, stage), me))


def verdict(run: Path) -> None:
    config = o10.start(run)
    if (run / "verdict.json").exists():
        sys.exit("the verdict is given once")
    me = o10.operator(run, tuple(PAGES))
    items = _given(run, config, me) | {"operator_same_on_every_page": True if me else None}
    items |= _step1(run, me) | _change(run, config, me, "step2", "step1", False) | _plugin(run, me, 3, "unadmitted", "step2", "step1")
    items |= _change(run, config, me, "step4", "step2", True) | _plugin(run, me, 5, "works", "step4", "step2")
    last = _ref(run, "step4") or {}
    items["reauth_within_budget"] = bool(me) and bool(last) and o10.reauth_count(last, me["user"]) <= o10.REAUTH_ALLOWED  # type: ignore[index]
    items["no_plaintext"] = o10.plaintext(run, PAGES)
    items["tested_still_deployed"] = o10.still_deployed(config)
    latest = next((found for found in (_ref(run, name) for name in ("step4", "step2", "step1")) if found), None)
    evidence = {
        "tested": config["commit"],
        "writes": len([w for w in last.get("writes", []) if me and w["user"] == me["user"]]),
        "revisions": (last.get("revision") or 0) - ((_ref(run, "given") or {}).get("revision") or 0),
        "revisions_by_others": _by_others(latest, me),
        "page_reads": sum((o10.page(run, name) or {}).get("read_count", 0) for name in PAGES),
    }
    o10.finish(run, items, evidence, PAGES)
    if evidence["revisions_by_others"]:
        print("没证明: a revision by someone else since the start; close as usual with `close` (only the demo enterprise's admission)")


def seen(run: Path, step: int, result: str) -> None:
    """The owner's report of the plugin in the demo space, once per step."""
    o10.start(run)
    record = o12._read(run / "seen.json") or {}
    if str(step) in record:
        sys.exit(f"step {step} is recorded once")
    record[str(step)] = {"result": result, "at": time.time()}
    o12._write(run / "seen.json", record)
    print("recorded")


def close(run: Path) -> None:
    """出错收尾: read the current revision; the demo enterprise admitted, nothing to do; not, open it once in its 「设置」
    (only that item, never a revert of anyone's revision), then `close` once more to read it back."""
    config = o10.start(run, closing=True)
    name = "close-2" if (run / "ref-close-1.json").exists() else "close-1"
    found = o10.reference(run, name, REFERENCE, "given" if (run / "ref-given.json").exists() else None, {"demo": config["demo"]}, closing=True)
    if not found.get("ok"):
        sys.exit("nothing read: report to the owner")
    admitted = config["demo"] in found["admitted"]
    me = o10.operator(run, tuple(PAGES))
    others = _by_others(found, me)
    out = {"demo_admitted": admitted, "revision_since_start": found["revision"] - ((_ref(run, "given") or found)["revision"]), "revisions_by_others": others}
    first = _ref(run, "close-1")
    if name == "close-2" and first:
        out |= _reopened(first, found, config["demo"], me)
    print(json.dumps(out))
    if admitted:
        print("the demo enterprise is admitted: write nothing more; the run is closed")
    elif name == "close-1":
        print("not admitted: open it once in its 「设置」 (开通准入; nothing else, no revert), then run `close` once more to read it back")
    else:
        print("still not admitted after opening: stop and report to the owner")


def _reopened(first: dict, second: dict, demo: str, me: dict | None) -> dict:
    """出错收尾 read back: between the two reads one write, the operator's one revision, and the configuration as the
    first read found it but for the demo enterprise now admitted; someone else's revision meanwhile leaves the
    comparison 没证明."""
    if not me:
        return {"close_one_write": None, "close_only_demo": None}
    mine = [r for r in second["revisions"] if r["id"] > first["revision"] and r["author"] == me["author"]]
    theirs = sum(r["id"] > first["revision"] and r["author"] != me["author"] for r in second["revisions"])
    only = second["admitted"] == sorted(set(first["admitted"]) | {demo}) and second["config"] == first["config"]
    items = {"close_one_write": o10.writes_between(first, second, me["user"], [("PUT", "/ops/config")]) and len(mine) == 1, "close_only_demo": None if theirs else only}
    return o10.unproven_when(items, theirs > 0)


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("init")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("--commit", required=True)
    one.add_argument("--owner-says-unused", action="store_true", help="the owner said the demo enterprise is not in use during the run")
    one = sub.add_parser("snippet")
    one.add_argument("--page", choices=("settings", "list", "changes", "go-settings", "go-own-settings", "go-list", "go-tenant-changes", "go-changes"), required=True)
    one.add_argument("--run", type=Path, help="the run (needed to open the demo enterprise's pages and to search the list for it)")
    one = sub.add_parser("take")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("--name", choices=PAGES, required=True)
    one.add_argument("answer", type=Path)
    one = sub.add_parser("ref")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("--name", choices=("given", "step1", "step2", "step4"), required=True)
    one = sub.add_parser("check")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("--stage", choices=("given", "step1", "step2", "step4"), required=True)
    one = sub.add_parser("seen")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("--step", type=int, choices=(0, 3, 5), required=True)
    one.add_argument("--result", choices=("works", "unadmitted", "unseen"), required=True)
    for name in ("verdict", "close", "clean"):
        sub.add_parser(name).add_argument("--run", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "init":
        o10.begin(args.run, args.commit, TEST_FILES, CONTRACT_TESTS, owner_says_unused=args.owner_says_unused)
    elif args.command == "snippet":
        if args.page in ("list", "go-settings", "go-tenant-changes") and not o10._nav(args.run):
            sys.exit("--run DIR of a run `init` began: the demo enterprise is found by the run's digest")
        print(o10.snippet(args.page, args.run))
    elif args.command == "take":
        o10.page_take(args.run, args.name, args.answer)
    elif args.command == "ref":
        config = o10.start(args.run)
        found = o10.reference(args.run, args.name, REFERENCE, None if args.name == "given" else "given", {"demo": config["demo"]}, instances=args.name in ("step2", "step4"))
        print(json.dumps({"read": bool(found.get("ok")), "revision": found.get("revision"), "writes": len(found.get("writes", [])), **(found.get("instances") or {})}))
    elif args.command == "check":
        check(args.run, args.stage)
    elif args.command == "seen":
        seen(args.run, args.step, args.result)
    elif args.command == "verdict":
        verdict(args.run)
    elif args.command == "close":
        close(args.run)
    else:
        o10.clean(args.run)


if __name__ == "__main__":
    main()
