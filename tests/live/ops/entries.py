"""Runner of the /ops live acceptance O1c (apps/web/README.md「运营后台验收」): on an enterprise page's 「入口」 the operator
sees who signed in through the Feishu app (and by which channels, when), the Feishu Project spaces it pays for and who
used them. Not part of CI; changes nothing (the Story's budget: the two enterprise pages opened once each).

    entries.py init --run DIR --commit TESTED   # DIR new; TESTED deployed; this folder committed; contract tests on TESTED
    (browser, the operator signed in, width 1280 or more) on any /ops page but an enterprise's 「入口」 (`next` could
    then open the address already open, counted as a reload): what `entries.py snippet --page me` prints, with the
    browser tool's javascript call; the tool keeps its answer in a file FILE
    entries.py take --run DIR --name me FILE    # the page's sign-in: the own enterprise and the operator
    entries.py ref --run DIR                    # three times: before the first opening, between the two, after the second;
                                                # the first also chooses the foreign enterprise, by the reference only
    (browser) `entries.py snippet --run DIR --page next`, once per enterprise (the own enterprise first): in the page it
    finds the enterprise by this run's salted digest among those the back office lists and opens its 「入口」 (counting
    the openings in the tab); once it has loaded, `snippet --run DIR --page entries` in that tab waits until the page
    has read its data
    entries.py take --run DIR --name entries FILE   # only a page opened after that `next` was given
    entries.py verdict --run DIR                # O1c's verdict and the evidence; deletes the references and the pages
    entries.py clean --run DIR

The reference is read in a running API container, in a read-only transaction, without the back office's code: the
enterprise keys, the operator and the salt arrive on stdin; only counts and salted digests (HMAC with a one-off key of
this run) leave it, and the foreign enterprise's key, which stays in DIR: no enterprise key is in a snippet or an
argument. A page comes back as the browser tool's answer, padded so the tool keeps it in a file; `take` moves it into
DIR (0700, files 0600) and deletes that file. When a run stops early, delete by hand any answer file not taken. An
enterprise page opened other than once by `next` in its tab, or not by that opening (a plain navigation at most 5
seconds after `next` assigned it), leaves that enterprise's items null. Printed evidence is counts and booleans only.
Each item is true (consistent), false (inconsistent) or null (unread). Run it from the repository root with
`uv run --no-sync python tests/live/ops/entries.py`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import shutil
import sys
import time
import urllib.parse
from collections import Counter
from pathlib import Path

import config as o3
import release as o12
import run as o1

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
SHOWN_MS = 30_000
# `next` assigns an address and the page opens there within this many seconds, or the opening is not its own.
OPENED_WITHIN = 5
TEST_FILES = ("apps/api/tests/test_ops_config.py", "apps/api/tests/test_ops_tenants.py", "apps/api/tests/test_meego.py")
# The Story's 前提, each by the tests that prove it.
CONTRACT_TESTS = (
    # The routes check the operator before reading anything.
    "apps/api/tests/test_ops_config.py::test_every_config_route_is_for_an_operators_own_web_sign_in",
    # Feishu app people from the PPAP Feishu app's sign-in identities, by channel.
    "apps/api/tests/test_ops_tenants.py::test_entries_show_who_signs_in_by_channel",
    # The spaces the plugin serves are the registrations the back office lists.
    "apps/api/tests/test_meego.py::test_only_registered_spaces_admit_and_a_moved_registration_rebuilds_the_member_in_the_new_enterprise",
)
CHANNELS = {"网页": "web", "云文档插件": "docs", "MCP": "mcp"}
UNNAMED = "未取得名称"
NO_NAME = "姓名未记录"

# Per enterprise, by the Story's 对照: its sign-in identities under the PPAP Feishu app with the name kept (first
# sign-in: the earlier of the identity's creation and its first sign-in kept), each channel's latest sign-in (web and Docs add-on: their sessions' creation; MCP:
# the later of a grant's creation and its latest renewal), merged by the name shown; the spaces it pays for in the
# registration table, with state, types and the names kept; its Feishu Project memberships. Digests only; with `pick`,
# the foreign enterprise: one that pays for a registered space, chosen by what it would cover.
REFERENCE = (
    o12.COMMON
    + r"""
from datetime import timedelta, timezone
BEIJING = timezone(timedelta(hours=8))
APP = env.get("FEISHU_APP_ID", "")
def minute(at):
    return at.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M") if at else None
def people(t):
    rows = conn.execute(
        '''SELECT i.id::text, i.subject, i.display_name, i.created_at,
                  (SELECT max(s.created_at) FROM product.sessions s WHERE s.user_id = i.user_id AND s.tenant_id = t.id AND s.channel = 'web'),
                  (SELECT max(s.created_at) FROM product.sessions s WHERE s.user_id = i.user_id AND s.tenant_id = t.id AND s.channel = 'docs'),
                  (SELECT max(GREATEST(g.created_at, (SELECT max(k.used_at) FROM product.mcp_tokens k WHERE k.grant_id = g.id AND k.kind = 'refresh')))
                     FROM product.mcp_grants g WHERE g.user_id = i.user_id AND g.tenant_id = t.id),
                  LEAST((SELECT min(s.created_at) FROM product.sessions s WHERE s.user_id = i.user_id AND s.tenant_id = t.id AND s.channel IN ('web', 'docs')),
                        (SELECT min(g.created_at) FROM product.mcp_grants g WHERE g.user_id = i.user_id AND g.tenant_id = t.id))
           FROM product.identities i LEFT JOIN product.tenants t ON t.provider = 'feishu' AND t.external_key = i.tenant_key
           WHERE i.provider = 'feishu' AND i.app_id = %s AND i.tenant_key = %s''', (APP, t)).fetchall()
    each, groups, subjects = {}, {}, []
    for ident, subject, name, created, web, docs, mcp, earliest in rows:
        shown = name or "姓名未记录"
        # An identity made after its first sign-in (kept from before it): that sign-in is the first.
        created = min(created, earliest) if earliest else created
        used = sorted(c for c, at in (("web", web), ("docs", docs), ("mcp", mcp)) if at)
        last = max([at for at in (web, docs, mcp) if at], default=created)
        each[d(["identity", ident])] = {"group": d(shown), "full": d([shown, minute(created), minute(last), used])}
        g = groups.setdefault(shown, [created, last, set()])
        g[0], g[1], g[2] = min(g[0], created), max(g[1], last), g[2] | set(used)
        subjects.append(subject)
    merged = [{"group": d(n), "row": d([n, minute(f), minute(l), sorted(c)])} for n, (f, l, c) in groups.items()]
    return each, merged, subjects
def spaces(t):
    rows = conn.execute(
        '''SELECT plugin_id, project_key, meego_tenant_key, work_item_type_keys, work_item_type_names, project_name, meego_tenant_name, disabled_at, disabled_by
           FROM product.meego_spaces WHERE ppap_tenant_key = %s''', (t,)).fetchall()
    each, keys, active = {}, [], 0
    for plugin, project, meego, types, names, name, meego_name, disabled_at, disabled_by in rows:
        shown_types = sorted((names or {}).get(k) or "类型名称未记录" for k in types) if types else "不限"
        state = "生效" if disabled_at is None else "插件已卸载" if disabled_by == "uninstalled" else "已停用"
        active += disabled_at is None
        each[d(["space", plugin, project])] = {"shown": d([plugin, shown_types, state]), "name": d(name or None), "meego": d(meego_name or None)}
        keys += [project, meego]
    return each, keys, active
def members(t):
    rows = conn.execute(
        '''SELECT b.plugin_id, b.meego_tenant_key, b.user_key, b.meego_name FROM product.meego_bindings b JOIN product.tenants t ON t.id = b.tenant_id
           WHERE t.provider = 'feishu' AND t.external_key = %s AND b.revoked_at IS NULL''', (t,)).fetchall()
    each = {d(["member", p, m, u]): d(n or "姓名未记录") for p, m, u, n in rows}
    return each, [u for _, _, u, _ in rows] + [m for _, m, _, _ in rows]
def tenant(t):
    each, merged, subjects = people(t)
    room, space_keys, active = spaces(t)
    who, member_keys = members(t)
    ids = {d(x) for x in [t, *subjects, *space_keys, *member_keys] if x}
    return {"people": each, "groups": merged, "spaces": room, "active_spaces": active, "members": who, "identifiers": sorted(ids)}
with conn.transaction():
    at = conn.execute("SELECT extract(epoch FROM clock_timestamp())").fetchone()[0]
    out = {"ok": True, "db_at": float(at), "app_known": bool(APP), "tenants": {}}
    if data.get("pick"):
        found = []
        for (key,) in conn.execute("SELECT DISTINCT ppap_tenant_key FROM product.meego_spaces WHERE ppap_tenant_key <> %s", (data["own"],)).fetchall():
            seen = tenant(key)
            found.append(((bool(seen["members"]), bool(seen["groups"]), seen["active_spaces"] > 0, len(seen["spaces"])), d(key), key))
        found.sort(key=lambda row: (tuple(-int(v) for v in row[0]), row[1]))
        out["candidates"] = len(found)
        out["picked"] = found[0][2] if found else None
        data["foreign"] = out["picked"]
    for role in ("own", "foreign"):
        if data.get(role):
            out["tenants"][role] = tenant(data[role])
    if data.get("since") is not None:
        # The back office's writes made by this operator: configuration revisions, space registrations, enterprise models.
        who = conn.execute("SELECT tenant_key, subject FROM product.identities WHERE user_id = %s::uuid AND provider = 'feishu'", (data["operator"],)).fetchall()
        out["writes"] = sum(
            conn.execute(f"SELECT count(*) FROM product.{table} WHERE author_tenant_key = %s AND author_subject = %s AND created_at >= to_timestamp(%s)",
                         (tenant_key, subject, data["since"])).fetchone()[0]
            for table in ("config_revisions", "meego_space_changes", "tenant_model_changes") for tenant_key, subject in who)
print(json.dumps(out))
"""
)

# Snippets: each answer that carries a page is padded so the browser tool keeps it in a file, for `take`.
ME = """(async () => {
  const config = await (await fetch('/ops/runtime-config.json', {cache: 'no-store'})).json();
  const response = await fetch(String(config.api_url || '').replace(/\\/$/, '') + '/me', {credentials: 'include', cache: 'no-store'});
  const me = response.ok ? await response.json() : {};
  return JSON.stringify({kind: 'me', origin: location.origin, signed_in: response.ok, tenant_key: me.identity?.tenant_key || null, user_id: me.user_id || null}) + ' '.repeat(120000);
})()"""
# Opens the next enterprise's 「入口」 from inside the page: the enterprise is the one whose key matches the run's salted
# digest among the page's own sign-in and the enterprises the back office lists (the key never appears in the snippet or
# its answer).
NEXT = """(async () => {
  const runtime = await fetch('/ops/runtime-config.json', {cache: 'no-store'}).then(r => r.json(), () => ({}));
  const api = String(runtime.api_url || '').replace(/\\/$/, '');
  const get = path => fetch(api + path, {credentials: 'include', cache: 'no-store'}).then(r => r.ok ? r.json() : null, () => null);
  const hex = async text => [...new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text)))].map(b => b.toString(16).padStart(2, '0')).join('');
  const nav = __NAV__;
  const keys = new Set([(await get('/me'))?.identity?.tenant_key, ...((await get('/ops/usage'))?.tenants || []).map(t => t.tenant_key),
    ...((await get('/ops/meego-spaces'))?.spaces || []).map(s => s.tenant_key)].filter(Boolean));
  let key = null;
  for (const candidate of keys) if (await hex(nav.salt + candidate) === nav.digest) key = candidate;
  if (!key) return {opened: false};
  const counts = JSON.parse(sessionStorage.getItem('o1c-opened') || '{}');
  counts[nav.digest] = {count: (counts[nav.digest]?.count || 0) + 1, assigned_at: Date.now() / 1000};
  sessionStorage.setItem('o1c-opened', JSON.stringify(counts));
  setTimeout(() => location.assign('/ops/' + encodeURIComponent(key) + '?tab=entries'), 50);
  return {opened: true};
})()"""
# Waits until 「入口」 has read its data and shows its three parts; the time it took to show is the navigation's own clock
# at that moment, or, when it had already shown, the end of the last of its two reads. Only a page opened at this address
# (not reached in the page) is timed. It also hands back when the page was opened and how (both by the wall clock, as
# `next` and `take` read it), how many times `next` opened this enterprise in the tab and when it last did (by the run's
# salted digest), and when it was read.
ENTRIES = """(async () => {
  const salt = __SALT__;
  const hex = async text => [...new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text)))].map(b => b.toString(16).padStart(2, '0')).join('');
  const busy = () => document.querySelector('main [role=status][aria-label^="正在读取"]');
  const parts = () => ['ops-entry-feishu', 'ops-entry-meego', 'ops-entry-members'].map(id => document.querySelector(`main section[aria-labelledby="${id}"]`));
  const waiting = () => !!busy() || parts().some(part => !part);
  const watched = waiting();
  for (let turn = 0; turn < 140 && waiting(); turn++) await new Promise(resolve => setTimeout(resolve, 250));
  const settled = performance.now();
  const ready = !waiting();
  const navigation = performance.getEntriesByType('navigation')[0];
  const fresh = !!navigation && (() => {const url = new URL(navigation.name); return url.pathname + url.search === location.pathname + location.search})();
  const key = decodeURIComponent(location.pathname.split('/')[2] || '');
  const reads = performance.getEntriesByType('resource').filter(entry => ['fetch', 'xmlhttprequest'].includes(entry.initiatorType))
    .map(entry => ({path: decodeURIComponent(new URL(entry.name).pathname), end: entry.responseEnd}));
  const first = suffix => reads.find(read => read.path.endsWith(suffix))?.end;
  const ends = [first('/ops/tenants/' + key), first('/ops/tenants/' + key + '/entries')];
  const shown_ms = !fresh || !ready ? null : watched ? settled : ends.every(end => end !== undefined) ? Math.max(...ends) : null;
  const table = label => {
    const found = document.querySelector(`main table[aria-label="${label}"]`);
    return found && {headers: [...found.querySelectorAll('thead th')].map(th => th.innerText.trim()), rows: [...found.querySelectorAll('tbody tr')].map(row => [...row.children].map(cell => ({
      text: cell.innerText.trim(), badges: [...cell.querySelectorAll('[data-slot=badge]')].map(badge => badge.innerText.trim()),
      mono: [...cell.querySelectorAll('.font-mono')].map(node => node.innerText.trim())})))};
  };
  const page = {kind: 'entries', origin: location.origin, path: location.pathname, search: location.search, width: innerWidth, ready, fresh, shown_ms,
    sections: parts().map(part => part?.innerText || null), text: document.querySelector('main')?.innerText || '',
    feishu: table('飞书应用登录过的人'), spaces: table('飞书项目空间'), members: table('飞书项目里用过的人')};
  page.opened = (Date.now() - performance.now()) / 1000;
  page.navigation = navigation?.type || null;
  const assigned = JSON.parse(sessionStorage.getItem('o1c-opened') || '{}')[await hex(salt + key)] || {};
  page.opened_count = assigned.count || 0;
  page.assigned_at = assigned.assigned_at ?? null;
  page.captured_at = Date.now() / 1000;
  return JSON.stringify(page) + ' '.repeat(120000);
})()"""


def _path(key: str) -> str:
    return f"/ops/{urllib.parse.quote(key, safe='')}?tab=entries"


def _count(run: Path, prefix: str) -> int:
    return len(list(run.glob(f"{prefix}-*.json")))


def init(run: Path, commit: str) -> None:
    if o1._git("diff", "--quiet", "HEAD", "--", "tests/live/ops", check=False).returncode != 0:
        sys.exit("commit tests/live/ops first: the run uses it as committed")
    scripts = o1._git("rev-parse", "HEAD:tests/live/ops").stdout.decode().strip()
    run.mkdir(mode=0o700, parents=True, exist_ok=False)
    (run / "key").write_text(secrets.token_hex(32))
    (run / "key").chmod(0o600)
    deployed = o1._deployed(commit)
    o1.TEST_FILES, o1.CONTRACT_TESTS = TEST_FILES, CONTRACT_TESTS
    contracts = o1._contract_tests(run, commit, o1._git("rev-parse", "HEAD").stdout.decode().strip())
    o12._write(run / "run.json", {"commit": commit, "scripts": scripts, "deployed": deployed, "contract_tests_pass": contracts["contract_tests_pass"]})
    ok = all(deployed[key] for key in ("version_matches", "manifest_build_matches", "pods_match")) and contracts["contract_tests_pass"]
    print(json.dumps({**{key: deployed[key] for key in ("version_matches", "manifest_build_matches", "pods_match")}, "contract_tests_pass": contracts["contract_tests_pass"]}))
    print("may start" if ok else "do not start")


def next_snippet(run: Path) -> str:
    """The next enterprise's opening, given once per enterprise: only after the reference before it was read and the
    page before it was taken."""
    queue = o12._read(run / "queue.json")
    served = _count(run, "page")
    if not queue or queue["served"] != served or _count(run, "ref") != served + 1 or served >= len(queue["keys"]):
        sys.exit("not now: each enterprise is opened once, after the reference before it and the page before it")
    o12._write(run / "queue.json", {**queue, "served": served + 1, "given_at": time.time()})
    nav = {"salt": queue["salt"], "digest": hashlib.sha256((queue["salt"] + queue["keys"][served]).encode()).hexdigest()}
    return NEXT.replace("__NAV__", json.dumps(nav))


def take(run: Path, name: str, answer: Path) -> None:
    """Keep the operator's sign-in once, and each enterprise page once, right after its opening was given: only at the
    address given, opened after it was given and read by now (an answer read before is not this opening's)."""
    data = o3.answer_file(answer)
    if not o12._read(run / "run.json"):
        sys.exit("init first")
    if (run / "verdict.json").exists():
        sys.exit("the verdict is given: nothing more is taken")
    if data.pop("origin", None) != o12.SITE or data.pop("kind", None) != name:
        sys.exit(f"the answer is not of `snippet --page {name}` on {o12.SITE}: run it again")
    if name == "me":
        if (run / "me.json").exists():
            sys.exit("the sign-in is taken once")
        if not data.get("tenant_key") or not data.get("user_id"):
            sys.exit("the page is not signed in: sign in and run the snippet again")
        o12._write(run / "me.json", {"received": o12._now().isoformat(), "tenant_key": data["tenant_key"], "user_id": data["user_id"]})
        print(json.dumps({"signed_in": data.get("signed_in") is True}))
        return
    queue = o12._read(run / "queue.json") or {"keys": [], "served": 0}
    index = queue["served"] - 1
    path = run / f"page-{index}.json"
    if index < 0 or path.exists() or _count(run, "page") != index:
        sys.exit("not now: a page is taken once, right after `snippet --page next` opened it")
    if urllib.parse.unquote(f"{data.get('path')}{data.get('search')}") != urllib.parse.unquote(_path(queue["keys"][index])):
        sys.exit("the page is not the 「入口」 `snippet --page next` opened: run the snippet in the tab it opened")
    opened, at = data.get("opened"), data.get("captured_at")
    if not isinstance(opened, (int, float)) or not isinstance(at, (int, float)) or not queue["given_at"] <= opened <= at <= time.time():
        sys.exit("the page was not opened by the latest `next` (or is read later than now): not this opening's page")
    o12._write(path, {"received": o12._now().isoformat(), "page": data})
    shown_ms = data.get("shown_ms") if isinstance(data.get("shown_ms"), (int, float)) else None
    rows = [len(table["rows"]) if isinstance(table, dict) else None for table in (data.get("feishu"), data.get("spaces"), data.get("members"))]
    print(json.dumps({"ready": data.get("ready") is True, "fresh": data.get("fresh") is True, "shown_s": None if shown_ms is None else round(shown_ms / 1000, 1), "rows": rows}))


def ref(run: Path) -> None:
    me = o12._read(run / "me.json")
    if not me or not me.get("tenant_key") or not me.get("user_id"):
        sys.exit("run the `me` snippet first: the own enterprise and the operator come from the page's sign-in")
    index = _count(run, "ref")
    if index > 2 or _count(run, "page") != index:
        sys.exit("a reference is read before the first opening, between the two and after the second")
    queue = o12._read(run / "queue.json")
    first = o12._read(run / "ref-0.json")
    payload = {"key": o12._key(run), "own": me["tenant_key"], "operator": me["user_id"], "pick": index == 0}
    payload |= {"foreign": queue["foreign"], "since": first["db_at"]} if queue and first else {}
    found = o12._exec(REFERENCE, payload)
    if not found.get("ok"):
        sys.exit(f"the reference was not read ({found.get('error')}); run ref again")
    if index == 0:
        picked = found.pop("picked", None)
        o12._write(run / "queue.json", {"keys": [me["tenant_key"], *([picked] if picked else [])], "foreign": picked, "served": 0, "salt": secrets.token_hex(16)})
    o12._write(run / f"ref-{index}.json", found)
    print(json.dumps({"ref": index, "app_known": found["app_known"], "foreign_found": "foreign" in found["tenants"], "candidates": found.get("candidates")}))


def _rows(table: dict | None) -> list[dict]:
    return [dict(zip(table["headers"], row, strict=False)) for row in table["rows"]] if table else []


def _part(page: dict, index: int, table: str, empty: str) -> list[dict] | None:
    """A part's rows; none when it says it has none; null when it did not show."""
    section = page["sections"][index]
    if page.get(table):
        return _rows(page[table])
    return [] if section and empty in section else None


def _named(text: str) -> str | None:
    return None if UNNAMED in text else text


def _people(key: str, rows: list[dict]) -> Counter:
    """The page's Feishu app people merged by the name shown: earliest first sign-in, latest last, every channel."""
    groups: dict[str, list] = {}
    for row in rows:
        name = row["姓名"]["text"]
        first, last = (None if row[column]["text"] == "—" else row[column]["text"] for column in ("首次登录", "最近登录"))
        used = {CHANNELS.get(part.strip(), part.strip()) for part in row["用过的渠道"]["text"].split("、") if part.strip() not in ("", "—")}
        group = groups.setdefault(name, [first, last, set()])
        group[0] = min(filter(None, (group[0], first)), default=None)
        group[1] = max(filter(None, (group[1], last)), default=None)
        group[2] |= used
    return Counter(o12._digest(key, [name, first, last, sorted(used)]) for name, (first, last, used) in groups.items())


def _space(key: str, row: dict) -> tuple[str, str, str]:
    """A space as the page shows it: plugin, types and state; its name; its Feishu Project enterprise's name."""
    lines = row["空间"]["text"].split("\n")
    types_cell = row["工作项类型"]
    types = "不限" if types_cell["text"].startswith("不限") else sorted(types_cell["badges"])
    plugin = (row["插件 ID"]["mono"] or [row["插件 ID"]["text"]])[0]
    state = (row["状态"]["badges"] or [""])[0]
    return o12._digest(key, [plugin, types, state]), o12._digest(key, _named(lines[0])), o12._digest(key, _named(lines[1]) if len(lines) > 1 else None)


def _matched(pages: list[tuple], wanted: list[tuple]) -> bool:
    """A one-to-one pairing of every page row with a reference entry it agrees with (augmenting paths)."""
    if len(pages) != len(wanted):
        return False
    owner: dict[int, int] = {}

    def place(row: int, seen: set[int]) -> bool:
        for slot, (shown, names, meegos) in enumerate(wanted):
            if slot in seen or not (pages[row][0] == shown and pages[row][1] in names and pages[row][2] in meegos):
                continue
            seen.add(slot)
            if slot not in owner or place(owner[slot], seen):
                owner[slot] = row
                return True
        return False

    return all(place(row, set()) for row in range(len(pages)))


def _compare(key: str, page: dict | None, before: dict | None, after: dict | None) -> tuple[dict, dict]:
    """One enterprise's 「入口」 against the references read right before and after it was opened: items, and counts."""
    if not (page and page["ready"] and before and after):
        return dict.fromkeys(("shown_within_30s", "people_listed", "people_times_and_channels", "spaces", "members", "no_identifiers")), {}
    # Feishu app people: a person whose entry differs between the two reads is left out, with everyone of that name.
    b, a = before["people"], after["people"]
    changed = {ident for ident in b.keys() | a.keys() if b.get(ident) != a.get(ident)}
    out_names = {entry["group"] for ident in changed for entry in (b.get(ident), a.get(ident)) if entry}
    wanted = Counter(group["row"] for group in after["groups"] if group["group"] not in out_names)
    wanted_names = Counter(group["group"] for group in after["groups"] if group["group"] not in out_names)
    feishu = _part(page, 0, "feishu", "还没有人")
    rows = [row for row in feishu or [] if o12._digest(key, row["姓名"]["text"]) not in out_names]
    shown = _people(key, rows)
    shown_names = Counter(o12._digest(key, name) for name in {row["姓名"]["text"] for row in rows})
    # Spaces: one whose plugin, types or state differs is left out, and one page row that agrees with either read.
    sb, sa = before["spaces"], after["spaces"]
    moved = {ident for ident in sb.keys() | sa.keys() if (sb.get(ident) or {}).get("shown") != (sa.get(ident) or {}).get("shown")}
    spaces = _part(page, 1, "spaces", "还没有登记")
    page_spaces = [_space(key, row) for row in spaces or []]
    for ident in moved:
        versions = {entry["shown"] for entry in (sb.get(ident), sa.get(ident)) if entry}
        drop = next((i for i, row in enumerate(page_spaces) if row[0] in versions), None)
        if drop is not None:
            page_spaces.pop(drop)
    wanted_spaces = [(sa[ident]["shown"], {sa[ident]["name"], sb[ident]["name"]}, {sa[ident]["meego"], sb[ident]["meego"]}) for ident in sa.keys() - moved]
    # Feishu Project people: by the name shown; a membership that differs leaves out everyone of its name.
    mb, ma = before["members"], after["members"]
    gone = {group for ident in mb.keys() | ma.keys() if mb.get(ident) != ma.get(ident) for group in (mb.get(ident), ma.get(ident)) if group}
    members = _part(page, 2, "members", "还没有人")
    page_members = {o12._digest(key, row["姓名"]["text"]) for row in members or []} - gone
    tokens = {o12._digest(key, token) for token in set(re.findall(r"[A-Za-z0-9_.:\-]{6,}", page["text"]))}
    identifiers = set(before["identifiers"]) | set(after["identifiers"])
    shown_ms = page.get("shown_ms")
    items = {
        "shown_within_30s": None if shown_ms is None else shown_ms <= SHOWN_MS,
        "people_listed": None if feishu is None else shown_names == wanted_names,
        "people_times_and_channels": None if feishu is None else shown == wanted,
        "spaces": None if spaces is None else _matched(page_spaces, wanted_spaces),
        "members": None if members is None else page_members == set(ma.values()) - gone,
        "no_identifiers": not (tokens & identifiers),
    }
    counts = {
        "people": sum(wanted_names.values()),
        "spaces": len(wanted_spaces),
        "members": len(set(ma.values()) - gone),
        "excluded": len(changed) + len(moved) + sum(mb.get(ident) != ma.get(ident) for ident in mb.keys() | ma.keys()),
    }
    return items, counts


def _opened_once(page: dict) -> bool:
    """The page is `next`'s one opening of its enterprise in the tab: once, a plain navigation, at most 5 seconds after
    `next` assigned the address (both by the browser's wall clock)."""
    opened, assigned = page.get("opened"), page.get("assigned_at")
    timed = isinstance(opened, (int, float)) and isinstance(assigned, (int, float))
    return page.get("opened_count") == 1 and page.get("navigation") == "navigate" and timed and 0 <= opened - assigned <= OPENED_WITHIN


def verdict(run: Path) -> None:
    config = o12._read(run / "run.json")
    key = o12._key(run)
    refs = [o12._read(run / f"ref-{index}.json") for index in range(3)]
    pages = [(o12._read(run / f"page-{index}.json") or {}).get("page") for index in range(2)]
    queue = o12._read(run / "queue.json") or {"keys": []}
    items: dict = {
        "contract_tests_pass": config["contract_tests_pass"] is True,
        "started_on_tested_release": all(config["deployed"][name] for name in ("version_matches", "manifest_build_matches", "pods_match")),
        # The reference knows which Feishu app is PPAP's; without it the Feishu app people are unread.
        "app_known": True if refs[0] and refs[0]["app_known"] else None,
        # A foreign enterprise paying for a registered space, chosen by the reference
        # (none on the live site: not provable, so unread rather than inconsistent).
        "foreign_chosen": True if len(queue["keys"]) == 2 else None,
    }
    evidence: dict = {"commit": config["commit"]}
    totals = Counter()
    for index, role in enumerate(("own", "foreign")):
        before, after = ((refs[index] or {}).get("tenants") or {}).get(role), ((refs[index + 1] or {}).get("tenants") or {}).get(role)
        found, counts = _compare(key, pages[index], before, after)
        # Opened other than once by `next` in its tab, or not by that opening: its reads are not this opening's alone
        # (没证明).
        if pages[index] and not _opened_once(pages[index]):
            found = dict.fromkeys(found)
        if not items["app_known"]:
            found |= {"people_listed": None, "people_times_and_channels": None}
        items |= {f"{role}.{name}": value for name, value in found.items()}
        evidence[role] = counts
        totals.update({name: value for name, value in counts.items() if name != "excluded"})
    deployed = o1._deployed(config["commit"])
    items["same_release"] = all(deployed[name] for name in ("version_matches", "manifest_build_matches", "pods_match"))
    items["same_scripts"] = (
        o1._git("rev-parse", "HEAD:tests/live/ops").stdout.decode().strip() == config["scripts"] and o1._git("diff", "--quiet", "HEAD", "--", "tests/live/ops", check=False).returncode == 0
    )
    # 反面证据: no back-office write made by the operator from the first reference to the last.
    last = next((found for found in reversed(refs) if found and "writes" in found), None)
    items["reads_only"] = None if last is None else last["writes"] == 0
    evidence["not_verified"] = [name for name in ("people", "spaces", "members") if not totals[name]]
    result = {"items": items, "evidence": evidence, "verdict": o12._verdict_of(items)}
    o12._write(run / "verdict.json", result)
    for path in [*run.glob("ref-*.json"), *run.glob("page-*.json"), run / "me.json", run / "queue.json"]:
        path.unlink(missing_ok=True)
    print(json.dumps(result, ensure_ascii=False))


def snippet(page: str, run: Path | None) -> str:
    if page == "me":
        return ME
    queue = o12._read(run / "queue.json") if run else None
    if not queue:
        sys.exit("--run DIR of a run past its first reference: the enterprise is known by the run's salted digest")
    return next_snippet(run) if page == "next" else ENTRIES.replace("__SALT__", json.dumps(queue["salt"]))


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "take", "ref", "verdict", "clean"):
        command = sub.add_parser(name)
        command.add_argument("--run", type=Path, required=True)
        if name == "init":
            command.add_argument("--commit", required=True)
        if name == "take":
            command.add_argument("--name", required=True, choices=("me", "entries"))
            command.add_argument("answer", type=Path)
    shown = sub.add_parser("snippet")
    shown.add_argument("--page", required=True, choices=("me", "next", "entries"))
    shown.add_argument("--run", type=Path)
    args = parser.parse_args()
    if args.command == "init":
        init(args.run, args.commit)
    elif args.command == "take":
        take(args.run, args.name, args.answer)
    elif args.command == "ref":
        ref(args.run)
    elif args.command == "verdict":
        verdict(args.run)
    elif args.command == "snippet":
        print(snippet(args.page, args.run))
    else:
        shutil.rmtree(args.run)
        print("cleaned")


if __name__ == "__main__":
    main()
