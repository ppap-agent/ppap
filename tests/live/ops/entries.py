"""Runner of the /ops live acceptance O1c (apps/web/README.md「运营后台验收」): on an enterprise page's 「入口」 the operator
sees who signed in through the Feishu app (and by which channels, when), the Feishu Project spaces it pays for and who
used them. Not part of CI; changes nothing (the Story's budget: the two enterprise pages opened once each).

    entries.py init --run DIR --commit TESTED   # DIR new; TESTED deployed; this folder committed; contract tests on TESTED
    entries.py serve --run DIR                  # in the background, until `verdict`: takes the pages, gives the next one
    (browser, the operator signed in, width 1280 or more) on any /ops page: what `entries.py snippet --page me` prints,
    with the browser tool's javascript call
    entries.py ref --run DIR                    # three times: before the first opening, between the two, after the second;
                                                # the first also chooses the foreign enterprise, by the reference only
    (browser) `snippet --page next`: opens the next enterprise's 「入口」 (the own enterprise first) at the address the
    listener gives; once it has loaded, `snippet --page entries` in that tab: waits until the page has read its data and
    hands it to the listener
    entries.py verdict --run DIR                # O1c's verdict and the evidence; deletes the references and the pages
    entries.py clean --run DIR

The reference is read in a running API container, in a read-only transaction, without the back office's code: the
enterprise keys, the operator and the salt arrive on stdin; only counts and salted digests (HMAC with a one-off key of
this run) leave it, and the foreign enterprise's key, which only the listener hands to the browser. Page answers go
from the browser to the local listener into DIR (0700, files 0600), never through the browser tool's answer. Printed
evidence is counts and booleans only. Each item is true (consistent), false (inconsistent) or null (unread). Run it
from the repository root with `uv run --no-sync python tests/live/ops/entries.py`.
"""

from __future__ import annotations

import argparse
import http.server
import json
import re
import secrets
import shutil
import sys
import urllib.parse
from collections import Counter
from pathlib import Path

import release as o12
import run as o1

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
PORT = 58118
SHOWN_MS = 30_000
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

# Snippets: the browser hands each answer to the local listener; the browser tool's answer carries only counts.
ME = """(async () => {
  const config = await (await fetch('/ops/runtime-config.json', {cache: 'no-store'})).json();
  const response = await fetch(String(config.api_url || '').replace(/\\/$/, '') + '/me', {credentials: 'include', cache: 'no-store'});
  const me = response.ok ? await response.json() : {};
  const body = JSON.stringify({tenant_key: me.identity?.tenant_key || null, user_id: me.user_id || null});
  const stored = await fetch('http://127.0.0.1:%d/take/me', {method: 'POST', body}).then(r => r.ok, () => false);
  return {signed_in: response.ok, stored};
})()"""
NEXT = """(async () => {
  const answer = await fetch('http://127.0.0.1:%d/next').then(r => r.ok ? r.json() : null, () => null);
  if (!answer) return {opened: false};
  setTimeout(() => location.assign(answer.path), 50);
  return {opened: true};
})()"""
# Waits until 「入口」 has read its data and shows its three parts; the time it took to show is the navigation's own clock
# at that moment, or, when it had already shown, the end of the last of its two reads. Only a page opened at this address
# (not reached in the page) is timed.
ENTRIES = """(async () => {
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
  const page = {path: location.pathname, search: location.search, width: innerWidth, ready, fresh, shown_ms,
    sections: parts().map(part => part?.innerText || null), text: document.querySelector('main')?.innerText || '',
    feishu: table('飞书应用登录过的人'), spaces: table('飞书项目空间'), members: table('飞书项目里用过的人')};
  const stored = await fetch('http://127.0.0.1:%d/take/entries', {method: 'POST', body: JSON.stringify(page)}).then(r => r.ok, () => false);
  return {ready, fresh, shown_s: shown_ms === null ? null : Math.round(shown_ms / 100) / 10, rows: [page.feishu, page.spaces, page.members].map(t => t ? t.rows.length : null), stored};
})()"""


def _path(key: str) -> str:
    return f"/ops/{urllib.parse.quote(key, safe='')}?tab=entries"


def _count(run: Path, prefix: str) -> int:
    return len(list(run.glob(f"{prefix}-*.json")))


class _Take(o12._Take):
    """The listener: the operator's sign-in once, each enterprise page once, and the next address in turn (only after
    the reference before it was read)."""

    def _json(self, value) -> None:
        body = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", o12.SITE)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        queue = o12._read(self.run / "queue.json")
        served = _count(self.run, "page")
        if self.path != "/next" or self.headers.get("Origin") != o12.SITE or not queue or queue["served"] != served or _count(self.run, "ref") != served + 1 or served >= len(queue["paths"]):
            self._headers(409)
            return
        o12._write(self.run / "queue.json", {**queue, "served": served + 1})
        self._json({"path": queue["paths"][served]})

    def do_POST(self) -> None:  # noqa: N802
        name = self.path.removeprefix("/take/")
        queue = o12._read(self.run / "queue.json") or {"paths": [], "served": 0}
        if self.headers.get("Origin") != o12.SITE or name not in ("me", "entries"):
            self._headers(403)
            return
        index = queue["served"] - 1
        path = self.run / ("me.json" if name == "me" else f"page-{index}.json")
        # Each answer is taken once, and a page only right after its address was given.
        if path.exists() or (name == "entries" and (index < 0 or _count(self.run, "page") != index)):
            self._headers(409)
            return
        try:
            page = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        except ValueError:
            self._headers(400)
            return
        if name == "entries" and urllib.parse.unquote(f"{page.get('path')}{page.get('search')}") != urllib.parse.unquote(queue["paths"][index]):
            self._headers(409)
            return
        o12._write(path, {"received": o12._now().isoformat(), **({"tenant_key": page.get("tenant_key"), "user_id": page.get("user_id")} if name == "me" else {"page": page})})
        self._headers(204)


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


def serve(run: Path) -> None:
    if not o12._read(run / "run.json"):
        sys.exit("init first")
    _Take.run = run
    with http.server.ThreadingHTTPServer(("127.0.0.1", PORT), _Take) as server:
        server.timeout = 1
        while run.exists() and not (run / "verdict.json").exists():
            server.handle_request()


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
        o12._write(run / "queue.json", {"paths": [_path(me["tenant_key"]), *([_path(picked)] if picked else [])], "foreign": picked, "served": 0})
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


def verdict(run: Path) -> None:
    config = o12._read(run / "run.json")
    key = o12._key(run)
    refs = [o12._read(run / f"ref-{index}.json") for index in range(3)]
    pages = [(o12._read(run / f"page-{index}.json") or {}).get("page") for index in range(2)]
    queue = o12._read(run / "queue.json") or {"paths": []}
    items: dict = {
        "contract_tests_pass": config["contract_tests_pass"] is True,
        "started_on_tested_release": all(config["deployed"][name] for name in ("version_matches", "manifest_build_matches", "pods_match")),
        # The reference knows which Feishu app is PPAP's; without it the Feishu app people are unread.
        "app_known": True if refs[0] and refs[0]["app_known"] else None,
        # A foreign enterprise paying for a registered space, chosen by the reference
        # (none on the live site: not provable, so unread rather than inconsistent).
        "foreign_chosen": True if len(queue["paths"]) == 2 else None,
    }
    evidence: dict = {"commit": config["commit"]}
    totals = Counter()
    for index, role in enumerate(("own", "foreign")):
        before, after = ((refs[index] or {}).get("tenants") or {}).get(role), ((refs[index + 1] or {}).get("tenants") or {}).get(role)
        found, counts = _compare(key, pages[index], before, after)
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


def snippet(page: str) -> str:
    return {"me": ME, "next": NEXT, "entries": ENTRIES}[page] % PORT


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "serve", "ref", "verdict", "clean"):
        command = sub.add_parser(name)
        command.add_argument("--run", type=Path, required=True)
        if name == "init":
            command.add_argument("--commit", required=True)
    sub.add_parser("snippet").add_argument("--page", required=True, choices=("me", "next", "entries"))
    args = parser.parse_args()
    if args.command == "init":
        init(args.run, args.commit)
    elif args.command == "serve":
        serve(args.run)
    elif args.command == "ref":
        ref(args.run)
    elif args.command == "verdict":
        verdict(args.run)
    elif args.command == "snippet":
        print(snippet(args.page))
    else:
        shutil.rmtree(args.run)
        print("cleaned")


if __name__ == "__main__":
    main()
