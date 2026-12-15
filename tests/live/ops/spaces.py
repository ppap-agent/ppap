"""Runner of the /ops live acceptance O10 (apps/web/README.md「运营后台验收」): an operator disables one of the demo
enterprise's Feishu Project spaces on its page 「入口」 and registers it again there. Not part of CI. A live write the
owner approves per run; no points are spent.

The operator's sign-in stays in the browser; the two writes are the operator's clicks. This runner only reads: the
cluster (`get`, read-only `exec`), the live database in read-only transactions inside an API container, and what the
browser snippets hand back. The helpers below are shared with `admission.py` (O11).

    spaces.py init --run DIR --commit TESTED --owner-says-unused   # DIR new; the demo enterprise's Feishu key on stdin
                       # (never an argument); TESTED deployed; the contract tests pass on it; scripts committed
    (browser, signed in, 1280 wide or more) run `spaces.py snippet --run DIR --page go-entries`: it opens the demo
            enterprise's page 「入口」 from inside the page (go-tenant-changes its 「修改记录」, go-changes /ops/changes;
            nobody types an address with an enterprise key); there run `spaces.py snippet --page entries`
    spaces.py take --run DIR --name given-entries FILE
    spaces.py ref --run DIR --name given          # the reference before the first write
    spaces.py check --run DIR --stage given        # picks the space (by the reference only) and says whether to start
    step 1: disable that space in the page; then snippets entries (on 「入口」), changes (on the page's 「修改记录」 and on
            /ops/changes, each opened by its go- snippet), and, with 「登记空间」 open, dialog; take each as step1-entries,
            step1-tenant-changes, step1-changes, step1-dialog
    spaces.py ref --run DIR --name step1; spaces.py check --run DIR --stage step1
    step 2: register the space in that dialog, types left 「不限」; snippets entries and changes as above, taken as
            step2-entries, step2-tenant-changes, step2-changes
    spaces.py ref --run DIR --name step2; spaces.py verdict --run DIR    # O10's verdict; one plaintext check
    spaces.py close --run DIR                      # 出错收尾 instead, after a failed or unclear step: says what to do
    spaces.py clean --run DIR

Every reference and every page is taken once (a page that had not settled on the back office's own read, or taken with
another snippet, elsewhere than its page and tab, or narrower than 1280, is not kept: run the snippet again, a read
only); a page not taken leaves what is judged on it null. Should the scripts change after `init`, only `close` and
`clean` go on (saying so; the run is 没证明). Snippet answers are long, so the browser tool keeps them in a file;
`take` keeps the page with enterprise keys replaced by digests (HMAC with this run's key), of its address only the tab
(never a search word or a filter), and deletes the file. The verdict deletes the pages. Printed evidence is counts and
booleans only; each item is true, false (inconsistent: the Story's 出错收尾) or null (没证明: report to the owner).

Changes to other spaces made by anyone but the operator (another operator, or Feishu Project on an uninstall) are left
out of 「其他空间的登记没变」 and counted in the evidence; the operator's own change to another space fails it. A change
to the chosen space by anyone else, Feishu Project not read when 「登记空间」 lists the spaces, and the tested commit no
longer deployed at the end make what they touch null (counted), never false. The registration's time is judged on the
database clock each reference reads.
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
from datetime import datetime
from pathlib import Path

import config as o3
import release as o12
import run as o1

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
SCRIPTS = ("tests/live/ops/spaces.py", "tests/live/ops/admission.py", "tests/live/ops/release.py", "tests/live/ops/config.py", "tests/live/ops/run.py")
TEST_FILES = ("apps/api/tests/test_ops_config.py", "apps/api/tests/test_ops_tenants.py", "apps/api/tests/test_meego.py")
# The Story's 前提, each by the tests that prove it (gaps: see the owning Issue).
CONTRACT_TESTS = (
    # Operators only, on their own web sign-in; writes are signing moments.
    "apps/api/tests/test_ops_config.py::test_every_config_route_is_for_an_operators_own_web_sign_in",
    # Registering checks the enterprise, the installation, an administrator in office and the types; the payer is the
    # enterprise; disabling; one record each.
    "apps/api/tests/test_ops_tenants.py::test_an_operator_registers_a_space_found_through_whoever_opened_the_plugin_and_disables_it",
    "apps/api/tests/test_ops_tenants.py::test_a_carried_over_space_ends_when_uninstalled_and_a_late_removal_spares_its_new_registration",
    "apps/api/tests/test_ops_tenants.py::test_the_timeline_of_one_enterprise_shows_only_what_changed_for_it",
    # The plugin serves registered spaces only, from their registration on.
    "apps/api/tests/test_meego.py::test_only_registered_spaces_admit_and_a_moved_registration_rebuilds_the_member_in_the_new_enterprise",
)
SPACES_ROUTES = ("/ops/meego-spaces", "/ops/meego-spaces/disable")
REAUTH = (401, "reauthentication_required")
REAUTH_ALLOWED = 2
STARTS_WITHIN = 5  # seconds between a registration's time and its change record
RESERVED = {"config", "changes", "people", "running"}
SPACE_STATES = {"active": "生效", "disabled": "已停用", "uninstalled": "插件已卸载"}
PAGE_NAMES = re.compile(r"(given|step1|step2)-(entries|tenant-changes|changes|dialog)")

# ---- container programs ---------------------------------------------------------------------------------------------

# Writes on the back office's signing routes since the given moment, by whom (digest), with what they asked for: the
# names of the parameters, the enterprise and the space as digests, and how many types.
_WRITES = r"""
def asked(params):
    params = params if isinstance(params, dict) else {}
    types = params.get("work_item_type_keys")
    return {"keys": sorted(params), "tenant": d(params["tenant_key"]) if "tenant_key" in params else None,
            "space": d([params["plugin_id"], params["project_key"]]) if "plugin_id" in params and "project_key" in params else None,
            "types": len(types) if isinstance(types, list) else None}
def writes(since):
    if since is None:
        return []
    rows = conn.execute(
        "SELECT method, route, status_code, error, user_id::text, at, finished_at, params FROM product.actions"
        " WHERE at > %s AND route LIKE '/ops%%' AND method <> 'GET' ORDER BY at", (since,)).fetchall()
    return [{"method": r[0], "route": r[1], "status": r[2], "error": r[3], "user": d(r[4]), "at": r[5].isoformat(),
             "finished_at": r[6] and r[6].isoformat(), "asked": asked(r[7])} for r in rows]
"""

# O10's reference: the database's clock, every space's registration (digests), what keeps it from being disabled, its
# verified administrators; space changes with who made them (an uninstall has nobody) and writes since the given moment;
# the admission list. Plain queries, not the product's code.
REFERENCE = (
    o12.COMMON
    + _WRITES
    + r"""
since = data.get("since")
UNFINISHED = '''SELECT
  (SELECT count(*) FROM product.meego_submissions s WHERE s.plugin_id = %(p)s AND split_part(s.object_ref, '/', 1) = %(k)s
     AND (s.state = 'waiting' OR (s.state = 'accepted' AND EXISTS (SELECT 1 FROM product.audit_rounds r WHERE r.id = s.round_id AND r.execution IN ('queued', 'running'))))),
  (SELECT count(*) FROM engine.jobs j JOIN product.meego_submissions s ON s.round_id::text = j.payload->>'round_id' AND s.state = 'accepted'
     WHERE j.kind = 'meego_writeback' AND j.status IN ('queued', 'leased') AND s.plugin_id = %(p)s AND split_part(j.payload->>'object_ref', '/', 1) = %(k)s),
  (SELECT count(*) FROM product.meego_approvals WHERE plugin_id = %(p)s AND project_key = %(k)s AND withdrawn_at IS NULL),
  (SELECT count(*) FROM product.meego_submissions WHERE plugin_id = %(p)s AND split_part(object_ref, '/', 1) = %(k)s),
  (SELECT count(*) FROM product.meego_space_admins WHERE plugin_id = %(p)s AND meego_tenant_key = %(t)s AND project_key = %(k)s)'''
def iso(value):
    return value and value.isoformat()
with conn.transaction():
    now = conn.execute("SELECT clock_timestamp()").fetchone()[0]
    rev = latest()
    spaces = []
    rows = conn.execute("SELECT plugin_id, project_key, meego_tenant_key, ppap_tenant_key, work_item_type_keys, enabled_at, disabled_at, disabled_by,"
                        " project_name, meego_tenant_name FROM product.meego_spaces").fetchall()
    for plugin, project, mt, payer, types, enabled, disabled, by, pname, tname in rows:
        waiting, writebacks, approvals, submissions, admins = conn.execute(UNFINISHED, {"p": plugin, "k": project, "t": mt}).fetchone()
        spaces.append({"space": d([plugin, project]), "payer": d(payer), "types": len(types or []),
                       "state": "active" if disabled is None else ("uninstalled" if by == "uninstalled" else "disabled"),
                       "enabled_at": iso(enabled), "named": [pname is not None, tname is not None],
                       "row": d([plugin, project, mt, payer, sorted(types or []), iso(enabled), iso(disabled), by]),
                       "unfinished": waiting + writebacks, "approvals": approvals, "submissions": submissions, "admins": admins})
    changes = [] if since is None else [
        {"id": r[0], "space": d([r[1], r[2]]), "payer": d(r[3]), "action": r[4], "types": None if r[5] is None else len(r[5]),
         "author": d([r[6], r[7]]) if r[6] else None, "at": r[8].isoformat()}
        for r in conn.execute("SELECT id, plugin_id, project_key, ppap_tenant_key, action, work_item_type_keys, author_tenant_key, author_subject, created_at"
                              " FROM product.meego_space_changes WHERE created_at > %s ORDER BY id", (since,))]
    found = writes(since)
admitted = sorted(d(k) for k in listed(rev["values"].get("PPAP_CURRENT_TENANT_ALLOWLIST")))
print(json.dumps({"ok": True, "now": now.isoformat(), "revision": rev["id"], "admitted": admitted, "spaces": spaces, "changes": changes, "writes": found}))
"""
)

# ---- browser snippets -----------------------------------------------------------------------------------------------

# Each waits until the page has read its data, then reads what the back office reads (the API the page itself uses)
# and what the page shows; only once the page has settled does it make the page's other reads (GET only, for the
# plaintext check; kept by name, without their addresses) and count them. Its answer is padded so the browser tool
# keeps it in a file.
_SNIPPET = r"""(await (async () => {
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
  const busy = () => document.querySelector('main [role=status][aria-label^="正在"], [role=dialog] [role=status][aria-label^="正在"]')
  for (let turn = 0; turn < 60 && busy(); turn++) await sleep(500)
  const runtime = await fetch('/ops/runtime-config.json', {cache: 'no-store'}).then(r => r.json(), () => ({}))
  const api = String(runtime.api_url || '').replace(/\/$/, '')
  const read = async path => {const r = await fetch(api + path, {credentials: 'include', cache: 'no-store'}).catch(() => null); return {status: r ? r.status : 0, body: r ? await r.text() : ''}}
  const flat = node => (node?.innerText || '').replace(/\s+/g, ' ').trim()
  const parts = location.pathname.split('/')
  const tenant = parts[1] === 'ops' && parts[2] && !%(reserved)s.includes(parts[2]) ? decodeURIComponent(parts[2]) : null
  const page = {kind: %(kind)s, path: location.pathname, search: location.search, width: innerWidth, me: await read('/me'), text: document.querySelector('main')?.innerText || ''}
  const own = tenant ? '/ops/tenants/' + encodeURIComponent(tenant) : null
  const hex = async text => [...new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text)))].map(b => b.toString(16).padStart(2, '0')).join('')
  const nav = %(nav)s
%(body)s
  page.ready = !busy()
  page.captured_at = Date.now() / 1000
  page.reads = page.settled && page.ready ? await Promise.all((page.more || []).map(async ([name, path]) => ({name, ...(await read(path))}))) : []
  page.read_count = page.reads.length
  delete page.more
  return JSON.stringify(page)
})()) + ' '.repeat(120000)"""
PAGE_BODIES = {
    # 「入口」: the spaces table row by row and the entries the page reads, in the same order.
    "entries": r"""  page.api = tenant ? await read('/ops/tenants/' + encodeURIComponent(tenant) + '/entries') : null
  const spaces = page.api && page.api.status === 200 ? JSON.parse(page.api.body).spaces : null
  page.rows = [...document.querySelectorAll('main table[aria-label="飞书项目空间"] tbody tr')].map(flat)
  const names = {active: '生效', disabled: '已停用', uninstalled: '插件已卸载'}
  page.settled = !!spaces && page.rows.length === spaces.length && spaces.every((space, i) => page.rows[i].includes(names[space.state]))
  page.more = own ? [['tenant', own]] : []""",
    # 「登记空间」 open: each listed space (its radio's id names it), whether it may be chosen, any field to fill, and
    # whether the dialog shows a read problem (its read failed, or some Feishu Project enterprise could not be read).
    # Settled once it shows such a problem or lists exactly the spaces the snippet's own read of the candidates gives.
    "dialog": r"""  const dialog = document.querySelector('[role=dialog]')
  page.api = own ? await read(own + '/meego-candidates') : null
  page.text = dialog?.innerText || ''
  const off = radio => radio.disabled || radio.hasAttribute('data-disabled') || radio.getAttribute('aria-disabled') === 'true'
  page.radios = [...(dialog?.querySelectorAll('[role=radio][id^="space-"]') || [])].map(radio => ({id: radio.id.slice(6), disabled: off(radio), text: flat(radio.closest('label'))}))
  page.fields = dialog ? dialog.querySelectorAll('input:not([type=radio]):not([type=checkbox]):not([type=hidden]), textarea, select, [role=combobox], [contenteditable=true]').length : null
  page.problem_shown = !!dialog && dialog.querySelectorAll('[role=alert]').length > 0
  const read_ids = page.api && page.api.status === 200 ? JSON.parse(page.api.body).spaces.map(space => space.plugin_id + '/' + space.project_key) : null
  const same = !!read_ids && read_ids.length === page.radios.length && read_ids.every((id, i) => page.radios[i].id === id)
  page.settled = !!dialog && /登记飞书项目空间/.test(page.text) && !/正在向飞书项目读取/.test(page.text) && (page.problem_shown || same)
  page.more = own ? [['tenant', own], ['entries', own + '/entries']] : []""",
    # A change log (the page's 「修改记录」 or /ops/changes): the entries shown, newest first, and the entries read.
    "changes": r"""  page.api = await read(tenant ? '/ops/changes?tenant=' + encodeURIComponent(tenant) : '/ops/changes')
  const entries = page.api.status === 200 ? JSON.parse(page.api.body).entries : null
  const shown = [...document.querySelectorAll('main ol.divide-y > li')].map(flat)
  page.items = shown.slice(0, 20)
  page.ids = entries ? entries.slice(0, 20).map(entry => entry.id) : []
  page.settled = !!entries && shown.length === entries.length && flat(document.querySelector('main [aria-label="类别"]')).includes('全部类别')
  page.more = own ? [['tenant', own], ['config', '/ops/config']] : [['config', '/ops/config']]""",
    # 「设置」 (O11): the admission section, its button, and the enterprise's settings the page reads.
    "settings": r"""  page.api = tenant ? await read('/ops/tenants/' + encodeURIComponent(tenant)) : null
  const body = page.api && page.api.status === 200 ? JSON.parse(page.api.body) : null
  const section = document.querySelector('main section[aria-labelledby="ops-tenant-admission"]')
  const button = section ? [...section.querySelectorAll('button')].find(node => /准入/.test(node.innerText)) : null
  page.admission = flat(section)
  page.button = button ? {text: flat(button), disabled: button.disabled} : null
  page.settled = !!body && !!section && !!button && page.admission.includes(body.admitted ? '已开通' : '未开通')
  page.more = [['config', '/ops/config'], ['models', '/ops/tenant-models']]""",
    # The enterprise list (O11): the snippet itself searches it for the demo enterprise by its name (without one, by
    # what the list shows to tell it apart; 公共约定「名称」), then hands back each row's enterprise (its link), its name
    # (the link) and what stands beside it, and its 「设置」 cell. Settled once every row shows the admission the page's
    # own read gives.
    "list": r"""  page.api = await read('/ops/usage')
  const listed = page.api.status === 200 ? JSON.parse(page.api.body).tenants : []
  let demo = null
  for (const found of listed) if (nav && await hex(nav.salt + found.tenant_key) === nav.digest) demo = found
  const word = demo ? demo.name || demo.hint || '标识尾号 ' + demo.tenant_key.slice(-4) : null
  const input = document.querySelector('main input[type=search][aria-label="搜索企业名称"]')
  if (word && input && new URLSearchParams(location.search).get('q') !== word) {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, word)
    input.dispatchEvent(new Event('input', {bubbles: true}))
    input.form.requestSubmit()
    for (let turn = 0; turn < 20 && new URLSearchParams(location.search).get('q') !== word; turn++) await sleep(250)
    await sleep(500)
  }
  page.search = location.search
  page.text = document.querySelector('main')?.innerText || ''
  const lead = row => row.querySelector('td[data-lead] a[href^="/ops/"]')
  const beside = link => [...(link?.parentElement?.children || [])].filter(node => node !== link && node.tagName !== 'BUTTON').map(flat).join(' ')
  const rows = document.querySelectorAll('main table[aria-label="各企业用量"] tbody tr')
  page.rows = [...rows].map(row => ({href: lead(row)?.getAttribute('href') || null, name: flat(lead(row)), hint: beside(lead(row)), settings: flat(row.querySelector('td[data-label="设置"]'))}))
  const admitted = Object.fromEntries(listed.map(found => [found.tenant_key, found.settings.admitted]))
  const key = row => decodeURIComponent(((row.href || '').split('?')[0].split('/'))[2] || '')
  page.settled = page.api.status === 200 && page.rows.length > 0 && page.rows.every(row => key(row) in admitted && row.settings.includes(admitted[key(row)] ? '已开通' : '未开通'))""",
}


# Opens a page from inside the page, so nobody types an address with an enterprise key (公共约定「证据」): the demo
# enterprise is the one whose key matches the run's salted digest among the enterprises the back office lists (the key
# never appears in the snippet), the operators' own the one the page's sign-in belongs to.
GO = r"""(async () => {
  const runtime = await fetch('/ops/runtime-config.json', {cache: 'no-store'}).then(r => r.json(), () => ({}))
  const api = String(runtime.api_url || '').replace(/\/$/, '')
  const get = path => fetch(api + path, {credentials: 'include', cache: 'no-store'}).then(r => r.ok ? r.json() : null, () => null)
  const hex = async text => [...new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text)))].map(b => b.toString(16).padStart(2, '0')).join('')
  const nav = %(nav)s, target = %(target)s
  let key = null
  if (target === 'own-settings') key = (await get('/me'))?.identity?.tenant_key || null
  else if (nav && ['entries', 'tenant-changes', 'settings'].includes(target)) {
    const keys = new Set([...((await get('/ops/usage'))?.tenants || []).map(t => t.tenant_key), ...((await get('/ops/meego-spaces'))?.spaces || []).map(s => s.tenant_key)])
    for (const candidate of keys) if (await hex(nav.salt + candidate) === nav.digest) key = candidate
  }
  const tab = {entries: 'entries', 'tenant-changes': 'changes', settings: 'settings', 'own-settings': 'settings'}[target]
  const to = tab ? key && '/ops/' + encodeURIComponent(key) + '?tab=' + tab : {list: '/ops', changes: '/ops/changes'}[target]
  if (!to) return {opened: false}
  setTimeout(() => location.assign(to), 50)
  return {opened: true}
})()"""
GO_TARGETS = ("entries", "tenant-changes", "settings", "own-settings", "list", "changes")


def _nav(run: Path | None) -> dict | None:
    return (o12._read(run / "run.json") or {}).get("nav") if run else None


def snippet(kind: str, run: Path | None = None) -> str:
    """A page's snippet; the demo enterprise's (navigation, the list's search) need the run (its salted digest)."""
    nav = json.dumps(_nav(run))
    if kind.startswith("go-"):
        return GO % {"nav": nav, "target": json.dumps(kind.removeprefix("go-"))}
    return _SNIPPET % {"reserved": json.dumps(sorted(RESERVED)), "kind": json.dumps(kind), "body": PAGE_BODIES[kind], "nav": nav}


# ---- shared helpers (also used by admission.py) ---------------------------------------------------------------------


def _blobs() -> dict[str, str]:
    return {name: o12._git("hash-object", name).stdout.strip() for name in SCRIPTS}


def begin(run: Path, commit: str, test_files: tuple[str, ...], contract_tests: tuple[str, ...], **extra) -> None:
    """A new run: the scripts committed, TESTED deployed, the contract tests on it, the demo enterprise read on stdin
    and kept as a digest only."""
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        sys.exit("give the full 40-character commit")
    if o12._git("status", "--porcelain", "--", "tests/live/ops", *test_files).stdout.strip():
        sys.exit("commit tests/live/ops and the contract tests first: the run uses them as committed")
    print("the demo enterprise's Feishu enterprise key, then Enter:", file=sys.stderr)
    demo = sys.stdin.readline().strip()
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", demo):
        sys.exit("not an enterprise key")
    scripts = o12._git("rev-parse", "HEAD").stdout.strip()
    run.mkdir(mode=0o700, parents=True, exist_ok=False)
    key = secrets.token_hex(32)
    (run / "key").write_text(key)
    (run / "key").chmod(0o600)
    o1.TEST_FILES, o1.CONTRACT_TESTS = test_files, contract_tests
    tests = o1._contract_tests(run, commit, scripts)
    identity = o3._identity(commit)
    deployed = identity["version_matches"] and identity["manifest_build_matches"] and identity["pods_match"]
    salt = secrets.token_hex(16)
    nav = {"salt": salt, "digest": hashlib.sha256((salt + demo).encode()).hexdigest()}
    o12._write(
        run / "run.json",
        {"commit": commit, "scripts": scripts, "blobs": _blobs(), "demo": o12._digest(key, demo), "nav": nav, "deployed": deployed, "contract_tests_pass": tests["contract_tests_pass"], **extra},
    )
    print(json.dumps({"tested_deployed": deployed, "contract_tests_pass": tests["contract_tests_pass"], "contract_tests_on_tested_code": tests["contract_tests_on_tested_code"]}))
    print("may continue" if deployed and tests["contract_tests_pass"] else "do not start")


def start(run: Path, closing: bool = False) -> dict:
    """The run's record; every step after `init` runs only with the scripts as `init` found them, but 出错收尾 and
    cleaning up, which go on and only say so (the run is 没证明 then: no verdict is given)."""
    config = o12._read(run / "run.json")
    if not config:
        sys.exit("no run: `init` first")
    if config["blobs"] != _blobs():
        if not closing:
            sys.exit("the scripts changed since `init`: this run cannot go on (出错收尾 with `close` still works)")
        print("the scripts changed since `init`: the run is 没证明; closing it", file=sys.stderr)
    return config


def reference(run: Path, name: str, program: str, since_from: str | None, extra: dict | None = None, instances: bool = False, closing: bool = False) -> dict:
    """One read-only run in an API container, taken once; unread when it gives no answer (it is not taken again).
    With `instances`, the running configuration readers are counted against the loads it read, at the same time. In
    出错收尾 (`closing`) it reads with changed scripts too (the caller already said so)."""
    if not closing:
        start(run)
    elif not (run / "run.json").exists():
        sys.exit("no run: `init` first")
    path = run / f"ref-{name}.json"
    if path.exists():
        sys.exit(f"the reference {name} is taken once")
    since = None
    if since_from:
        base = o12._read(run / f"ref-{since_from}.json")
        if not base or not base.get("ok"):
            sys.exit(f"the reference {since_from} first")
        since = base["now"]
    began = time.time()
    found = o12._exec(program, {"key": o12._key(run), "since": since, **(extra or {})})
    ended = time.time()
    if instances and found.get("ok"):
        found["instances"] = o12._instances(found)
    # The database's clock was read between these two moments of this machine's.
    found = {**found, "host_at": began, "host_done": ended}
    o12._write(path, found)
    return found


def unnamed_hint(key: str, hint: str | None) -> str:
    """What tells apart an enterprise without a name, as the back office shows it (公共约定「名称」)."""
    return hint or f"标识尾号 {key[-4:]}"


def _searched_for(key: str, api: dict | None, query: str) -> list[str]:
    """The enterprises a list search by name finds: the query in its name, or, without a name, in what tells it apart
    (never by its key); as digests."""
    if not query or not api or api.get("status") != 200:
        return []
    wanted = query.casefold()
    found = json.loads(api["body"]).get("tenants") or []
    return sorted(o12._digest(key, t["tenant_key"]) for t in found if wanted in (t.get("name") or unnamed_hint(t["tenant_key"], t.get("hint"))).casefold())


def _meant(name: str) -> tuple[str, str, str]:
    """The snippet a page is taken with, where (the demo enterprise's page, the operators' own, or a back-office page)
    and on which tab."""
    for end, meant in (
        ("-entries", ("entries", "demo", "?tab=entries")),
        ("-dialog", ("dialog", "demo", "?tab=entries")),
        ("-tenant-changes", ("changes", "demo", "?tab=changes")),
        ("-changes", ("changes", "/ops/changes", "")),
        ("-demo-settings", ("settings", "demo", "?tab=settings")),
        ("-own-settings", ("settings", "own", "?tab=settings")),
        ("-list", ("list", "/ops", "")),
    ):
        if name.endswith(end):
            return meant
    sys.exit(f"no page is taken as {name}")


def page_take(run: Path, name: str, answer: Path) -> None:
    """Keep a snippet's page once: enterprise keys in the address and links become digests, of the query only the tab
    stays (a search word or a filter is never kept, 公共约定「证据」); the answer file goes."""
    try:
        raw = answer.read_text()
    finally:
        answer.unlink(missing_ok=True)
    config = start(run)
    try:
        content = json.loads(raw)
        text = content[0]["text"] if isinstance(content, list) else raw
        value, _ = json.JSONDecoder().raw_decode(text.strip())
        data = json.loads(value) if isinstance(value, str) else value
    except (ValueError, KeyError, IndexError, TypeError):
        sys.exit("the answer is not the snippet's JSON")
    path = run / f"page-{name}.json"
    if path.exists():
        sys.exit(f"the page {name} is taken once")
    if not data.get("settled") or not data.get("ready"):
        sys.exit("the page had not settled on the back office's own read: reload it and run the snippet again (a read only)")
    kind, place, tab = _meant(name)
    if data.get("kind") != kind:
        sys.exit(f"the page {name} is taken with `snippet --page {kind}`: run it again")
    if data.get("width", 0) < 1280:
        sys.exit("the window is narrower than 1280: widen it and run the snippet again (a read only)")
    key = o12._key(run)
    parts = data.pop("path").split("/")
    tenant = urllib.parse.unquote(parts[2]) if len(parts) > 2 and parts[1] == "ops" and parts[2] and parts[2] not in RESERVED else None
    data["where"] = "tenant" if tenant else "/".join(parts).rstrip("/") or "/"
    data["tenant"] = o12._digest(key, tenant) if tenant else None
    params = urllib.parse.parse_qs((data.pop("search") or "").removeprefix("?"))
    data["search"] = f"?tab={params['tab'][0]}" if params.get("tab") else ""
    data["filtered"] = "tenant" in params
    if data["kind"] == "list":
        data["searched_for"] = _searched_for(key, data.get("api"), (params.get("q") or [""])[0].strip())
    shown = [data.get("text", ""), *data.get("items", []), *(row if isinstance(row, str) else " ".join(str(row.get(k, "")) for k in ("name", "hint", "settings")) for row in data.get("rows", []))]
    data["tenant_key_shown"] = bool(tenant) and any(tenant in text for text in shown)
    me = json.loads(data["me"]["body"]) if data["me"]["status"] == 200 else {}
    identity = me.get("identity") or {}
    data["me"] = (
        {
            "user": o12._digest(key, str(me.get("user_id"))),
            "author": o12._digest(key, [identity.get("tenant_key"), identity.get("subject")]),
            "tenant": o12._digest(key, identity.get("tenant_key")),
            "name": me.get("display_name"),
        }
        if me
        else None
    )
    if data["kind"] == "entries" and data.get("api", {}).get("status") == 200:
        spaces = json.loads(data["api"]["body"])["spaces"]
        data["spaces"] = [
            {"space": o12._digest(key, [s["plugin_id"], s["project_key"]]), "state": s["state"], "project_name": s["project_name"], "meego_tenant_name": s["meego_tenant_name"]} for s in spaces
        ]
        identifiers = {s["project_key"] for s in spaces} | {s["meego_tenant_key"] for s in spaces}
        data["identifiers_shown"] = any(value in data["text"] for value in identifiers)
    if data["kind"] == "dialog":
        for radio in data["radios"]:
            plugin, _, project = radio.pop("id").partition("/")
            radio["space"] = o12._digest(key, [plugin, project])
        # The snippet's own read of the candidates (Feishu Project behind it): whether it answered, how many Feishu
        # Project enterprises could not be read, and which spaces it listed.
        answer = data.get("api")
        body = json.loads(answer["body"]) if answer and answer["status"] == 200 else None
        # Whether the snippet's read finds each listed space registrable (an administrator found, no earlier approval).
        found = {o12._digest(key, [c["plugin_id"], c["project_key"]]): c for c in (body or {}).get("spaces", [])}
        for radio in data["radios"]:
            read = found.get(radio["space"])
            radio["read_registrable"] = None if read is None else bool(read.get("admin_found")) and not read.get("prior_approvals")
        data["candidates"] = {
            "status": answer and answer["status"],
            "unreadable": body.get("unreadable_tenants") if body else None,
            "spaces": sorted(o12._digest(key, [c["plugin_id"], c["project_key"]]) for c in body.get("spaces", [])) if body else [],
        }
    if data["kind"] == "list":
        listed = {t["tenant_key"]: t for t in (json.loads(data["api"]["body"]).get("tenants") or [])} if data["api"]["status"] == 200 else {}
        for row in data["rows"]:
            href = urllib.parse.urlsplit(row.pop("href") or "").path.split("/")
            found = urllib.parse.unquote(href[2]) if len(href) > 2 and href[1] == "ops" and href[2] else None
            row["tenant"] = o12._digest(key, found) if found else None
            # The name as the back office's read gives it, and whether the row shows the enterprise's whole key.
            row["read_name"] = (listed.get(found or "") or {}).get("name")
            row["key_shown"] = bool(found) and found in " ".join((row["name"], row["hint"], row["settings"]))
    where = data["tenant"] if data["where"] == "tenant" else data["where"]
    meant = {"demo": config["demo"], "own": (data["me"] or {}).get("tenant")}.get(place, place)
    if not meant or where != meant or data["search"] != tab:
        sys.exit(f"the page {name} is not where it is taken: open it with its go- snippet and run the snippet again (a read only)")
    data["taken"] = time.time()
    o12._write(path, data)
    print("kept")


def page(run: Path, name: str) -> dict | None:
    return o12._read(run / f"page-{name}.json")


def placed(found: dict | None, tenant: str | None, search: str | None) -> bool:
    """A page where it should be: the enterprise's page and tab, or the change log page (any filter), 1280 wide or more."""
    if not found or found.get("width", 0) < 1280:
        return False
    if tenant is None:
        return found["where"] == "/ops/changes"
    return found["where"] == "tenant" and found["tenant"] == tenant and found["search"] == search


def operator(run: Path, names: tuple[str, ...]) -> dict | None:
    """The signed-in operator, the same on every page taken."""
    seen = [found["me"] for found in (page(run, name) for name in names) if found]
    return seen[0] if seen and all(me == seen[0] for me in seen) and seen[0] else None


def writes_between(before: dict, after: dict, user: str, expected: list[tuple[str, str]], asked: dict | None = None) -> bool:
    """The operator's writes between two references: each expected one succeeded once (with `asked`, asking for exactly
    that: its parameters' names, enterprise, space and number of types), the others only too-old sign-ins. Others'
    writes are judged by what they changed (O10: other spaces left out; O11: 没证明)."""
    mine = [w for w in after["writes"] if at(before["now"]) < at(w["at"]) <= at(after["now"]) and w["user"] == user]
    done = [w for w in mine if w["status"] == 200]
    exact = all(w.get("asked") == (asked or {})[(w["method"], w["route"])] for w in done if (w["method"], w["route"]) in (asked or {}))
    return sorted((w["method"], w["route"]) for w in done) == sorted(expected) and exact and all((w["status"], w["error"]) == REAUTH for w in mine if w["status"] != 200)


def at(value: str) -> datetime:
    return datetime.fromisoformat(value)


def reauth_count(last: dict, user: str) -> int:
    return sum(1 for w in last["writes"] if w["user"] == user and (w["status"], w["error"]) == REAUTH)


def logged(found: dict | None, entry_id: str, *parts: str | None) -> bool:
    """A change shown on a change log: its entry (by the id the page's read gives) with every part, in business words."""
    if not found or entry_id not in found["ids"] or found["tenant_key_shown"]:
        return False
    text = found["items"][found["ids"].index(entry_id)]
    return all(parts) and all(part in text for part in parts) and not re.search(r'[{\[]\s*"', text)  # type: ignore[operator]


def plaintext(run: Path, names: list[str]) -> bool | None:
    """The run's one check in an API container (公共约定「明文」): no secret, nor a piece of one, in the pages' text and
    every answer they read. Only with every page there: a check over part of them is no check."""
    texts = []
    for name in names:
        found = page(run, name)
        if not found:
            return None
        texts += [
            found.get("text", ""),
            *found.get("items", []),
            *(row if isinstance(row, str) else "\n".join(str(row.get(k, "")) for k in ("name", "hint", "settings")) for row in found.get("rows", [])),
        ]
        texts += [answer["body"] for answer in [found.get("api"), *found.get("reads", [])] if answer]
    return o12._no_plaintext(o12._key(run), "\n".join(texts))[0]


def still_deployed(config: dict) -> bool | None:
    """公共约定「版本」: the tested commit still deployed at the end; changed is 没证明."""
    identity = o3._identity(config["commit"])
    return True if identity["version_matches"] and identity["manifest_build_matches"] and identity["pods_match"] else None


def on_pages(judge, *pages: dict | None) -> bool | None:
    """An item judged on pages: null when one of them was not taken (unread), never a difference."""
    return None if any(found is None for found in pages) else bool(judge())


def unproven_when(items: dict, condition: bool) -> dict:
    """Someone else's activity, or a failure outside PPAP, on what a step reads: what then differs is 没证明, not an
    inconsistency."""
    return {name: None if condition and value is False else value for name, value in items.items()}


def finish(run: Path, items: dict, evidence: dict, names: list[str]) -> None:
    """The verdict: written once; the pages deleted."""
    outcome = o12._verdict_of(items)
    o12._write(run / "verdict.json", {**evidence, "items": items, "outcome": outcome, "at": time.time()})
    for name in names:
        (run / f"page-{name}.json").unlink(missing_ok=True)
    print(json.dumps({**evidence, "items": items}, sort_keys=True, ensure_ascii=False))
    print(
        {
            "PROVEN": "PROVEN",
            "INCONSISTENT": "NOT_PROVEN, inconsistent: follow the Story's 出错收尾 (`close`)",
            "UNREAD": "NOT_PROVEN, unread only: report to the owner; 出错收尾 (`close`) if a step's result is unclear",
        }[outcome]
    )


def show(stage: str, items: dict) -> None:
    print(json.dumps({"stage": stage, **items}, sort_keys=True))
    inconsistent = any(value is False for value in items.values())
    if all(value is True for value in items.values()):
        print("go on")
    elif stage == "given":
        print("do not start: nothing was written; " + ("the Given does not hold" if inconsistent else "report to the owner what was not read"))
    else:
        print("NOT_PROVEN: " + ("follow the Story's 出错收尾 (`close`)" if inconsistent else "report to the owner"))


# ---- O10 ------------------------------------------------------------------------------------------------------------


def _ok(found: dict | None) -> bool:
    return bool(found and found.get("ok"))


def _by_space(found: dict) -> dict:
    return {space["space"]: space for space in found["spaces"]}


def _changes_of(since: dict, ref: dict, space: str) -> list[dict]:
    """This space's change records after `since` up to `ref`."""
    return [c for c in ref["changes"] if c["space"] == space and at(since["now"]) < at(c["at"])]


def _others(given: dict, ref: dict, chosen: str, me: dict) -> tuple[bool, int]:
    """Every other space's registration as at the start, but for spaces someone else changed meanwhile (another
    operator, or Feishu Project on an uninstall, which has nobody): those are left out and counted. A change the
    operator made to another space fails it."""
    later = [c for c in ref["changes"] if c["space"] != chosen]
    by_others = [c for c in later if c["author"] != me["author"]]
    left_out = {c["space"] for c in by_others}

    def rows(found: dict) -> dict:
        return {k: v["row"] for k, v in _by_space(found).items() if k != chosen and k not in left_out}

    return len(by_others) == len(later) and rows(ref) == rows(given), len(by_others)


def _row(found: dict | None, space: str) -> tuple[str, dict] | None:
    """The page's row of the space and the API's entry for it."""
    if not found or "spaces" not in found:
        return None
    index = next((i for i, row in enumerate(found["spaces"]) if row["space"] == space), None)
    return None if index is None else (found["rows"][index], found["spaces"][index])


def _given(run: Path, config: dict) -> tuple[dict, str | None]:
    """Given: the demo enterprise admitted, a space as the Story asks chosen by the reference alone, the owner's word."""
    ref = o12._read(run / "ref-given.json")
    items = {"tested_deployed": bool(config["deployed"]), "contract_tests": bool(config["contract_tests_pass"]), "owner_says_unused": bool(config.get("owner_says_unused"))}
    if not _ok(ref):
        return {**items, "reference_read": None}, None
    fits = sorted(
        s["space"]
        for s in ref["spaces"]
        if s["payer"] == config["demo"] and s["state"] == "active" and s["types"] == 0 and not s["submissions"] and not s["approvals"] and not s["unfinished"] and s["admins"] > 0
    )
    items |= {"demo_admitted": config["demo"] in ref["admitted"], "space_available": bool(fits)}
    return items, (fits[0] if fits else None)


def _theirs(changes: list[dict], me: dict) -> int:
    """This space's changes someone other than the operator made (another operator, or Feishu Project on an uninstall)."""
    return sum(c["author"] != me["author"] for c in changes)


def _feishu_unread(dialog: dict | None, chosen: str) -> bool:
    """「登记空间」 could not read Feishu Project in full: the dialog itself shows a read problem (its read failed, or
    「暂时读不到」 an enterprise), or the snippet's read failed or left an enterprise unread without the space: whether
    it may be registered is then 没证明."""
    found = (dialog or {}).get("candidates") or {}
    return bool(dialog) and (
        dialog.get("problem_shown") is True  # type: ignore[union-attr]
        or found.get("status") != 200
        or (bool(found.get("unreadable")) and chosen not in found.get("spaces", []))
    )


def _radio_state(dialog: dict | None, chosen: str) -> str | None:
    """How 「登记空间」 shows the space, as a category (never its name); None when the dialog was not taken."""
    if dialog is None:
        return None
    radio = next((r for r in dialog.get("radios", []) if r["space"] == chosen), None)
    if radio is None:
        return "not_listed"
    if not radio["disabled"] and "可以登记" in radio["text"]:
        return "registrable"
    if "空间管理员" in radio["text"]:
        return "no_administrator"
    return "earlier_approval" if "批准" in radio["text"] else "not_registrable"


def _step1(run: Path, config: dict, chosen: str, me: dict | None) -> dict:
    given, ref = o12._read(run / "ref-given.json"), o12._read(run / "ref-step1.json")
    if not _ok(given) or not _ok(ref) or not me:
        return {"step1_read": None}
    entries, dialog = page(run, "step1-entries"), page(run, "step1-dialog")
    tenant_log, log = page(run, "step1-tenant-changes"), page(run, "step1-changes")
    space = _by_space(ref).get(chosen)
    changes = _changes_of(given, ref, chosen)
    one = changes[0] if len(changes) == 1 else {}
    disabling = {("POST", "/ops/meego-spaces/disable"): {"keys": ["plugin_id", "project_key"], "tenant": None, "space": chosen, "types": None}}
    row = _row(entries, chosen)
    entry = f"space-{one.get('id')}"
    named = next((e for e in (json.loads(log["api"]["body"])["entries"] if log else []) if e["id"] == entry), {})
    name = named.get("project_name") or "未取得名称"
    radio = next((r for r in (dialog or {}).get("radios", []) if r["space"] == chosen), None)
    listed = bool(radio) and not radio["disabled"] and "可以登记" in radio["text"]  # type: ignore[index]
    items = {
        "step1_pages_placed": on_pages(
            lambda: placed(entries, config["demo"], "?tab=entries")
            and placed(dialog, config["demo"], "?tab=entries")
            and placed(tenant_log, config["demo"], "?tab=changes")
            and placed(log, None, None),
            entries,
            dialog,
            tenant_log,
            log,
        ),
        "step1_one_write": writes_between(given, ref, me["user"], [("POST", "/ops/meego-spaces/disable")], disabling),
        "step1_reference_disabled": bool(space) and space["state"] == "disabled",
        "step1_others_unchanged": _others(given, ref, chosen, me)[0],
        # This space's change records: exactly one more, the operator's disabling.
        "step1_one_record": bool(one) and (one["action"], one["author"]) == ("disabled", me["author"]),
        "step1_page_disabled": on_pages(
            lambda: row and row[1]["state"] == "disabled" and SPACE_STATES["disabled"] in row[0] and not entries["identifiers_shown"] and not entries["tenant_key_shown"],  # type: ignore[index]
            entries,
        ),
        "step1_logged": on_pages(lambda: all(logged(found, entry, "停用空间", name, me["name"]) for found in (tenant_log, log)), tenant_log, log),
        # Not shown as registrable while Feishu Project was not read in full, or while the snippet's own read finds it
        # registrable (a person's Feishu read failed behind 「还没找到在职的空间管理员」): 没证明.
        "step1_dialog_lists_space": None if not listed and (_feishu_unread(dialog, chosen) or (radio or {}).get("read_registrable") is True) else on_pages(lambda: listed, dialog),
        "step1_dialog_asks_nothing": on_pages(lambda: dialog["fields"] == 0, dialog),  # type: ignore[index]
    }
    return unproven_when(items, _theirs(changes, me) > 0)


def _names_shown(text: str, entry: dict) -> bool:
    """A space's row shows its name and its Feishu Project enterprise's, as the entries read gives them, or without one
    「未取得名称」 and 「飞书项目企业未取得名称」 (公共约定「名称」)."""
    tenant = entry["meego_tenant_name"] or "飞书项目企业未取得名称"
    return tenant in text and (entry["project_name"] or "未取得名称") in text.replace(tenant, "", 1)


def _step2(run: Path, config: dict, chosen: str, me: dict | None) -> dict:
    given, before, ref = (o12._read(run / f"ref-{name}.json") for name in ("given", "step1", "step2"))
    if not _ok(given) or not _ok(before) or not _ok(ref) or not me:
        return {"step2_read": None}
    entries, tenant_log, log = page(run, "step2-entries"), page(run, "step2-tenant-changes"), page(run, "step2-changes")
    space = _by_space(ref).get(chosen)
    changes = _changes_of(before, ref, chosen)
    one = changes[0] if len(changes) == 1 else {}
    # The registration asks for the enterprise, the plugin, the space and no type: nothing to fill in by hand.
    registering = {("POST", "/ops/meego-spaces"): {"keys": ["plugin_id", "project_key", "tenant_key", "work_item_type_keys"], "tenant": config["demo"], "space": chosen, "types": 0}}
    # The registration's time: between the database clocks the references before and after it read, and within 5
    # seconds of its change record.
    starts = space and space["enabled_at"] and at(space["enabled_at"])
    timed = bool(starts and one) and at(before["now"]) <= starts <= at(ref["now"]) and abs((starts - at(one["at"])).total_seconds()) < STARTS_WITHIN  # type: ignore[operator]

    row = _row(entries, chosen)
    entry = f"space-{one.get('id')}"
    named = next((e for e in (json.loads(log["api"]["body"])["entries"] if log else []) if e["id"] == entry), {})
    name = named.get("project_name") or "未取得名称"
    items = {
        "step2_pages_placed": on_pages(
            lambda: placed(entries, config["demo"], "?tab=entries") and placed(tenant_log, config["demo"], "?tab=changes") and placed(log, None, None), entries, tenant_log, log
        ),
        "step2_one_write": writes_between(before, ref, me["user"], [("POST", "/ops/meego-spaces")], registering),
        "step2_reference_active": bool(space) and (space["state"], space["payer"], space["types"]) == ("active", config["demo"], 0),
        "step2_starts_at_registration": timed,
        "step2_others_unchanged": _others(given, ref, chosen, me)[0],
        # This space's change records: exactly one more, the operator's registration, any type.
        "step2_one_record": bool(one) and (one["action"], one["author"], one["types"]) == ("registered", me["author"], 0),
        "step2_page_active": on_pages(
            lambda: row
            and row[1]["state"] == "active"
            and SPACE_STATES["active"] in row[0]
            and "不限" in row[0]
            and _names_shown(*row)
            and not entries["identifiers_shown"]  # type: ignore[index]
            and not entries["tenant_key_shown"],  # type: ignore[index]
            entries,
        ),
        "step2_logged": on_pages(lambda: all(logged(found, entry, "登记空间", name, "不限", me["name"]) for found in (tenant_log, log)), tenant_log, log),
        "reauth_within_budget": reauth_count(ref, me["user"]) <= REAUTH_ALLOWED,
    }
    return unproven_when(items, _theirs(changes, me) > 0)


PAGES = [
    f"{stage}-{kind}"
    for stage, kinds in (("given", ("entries",)), ("step1", ("entries", "tenant-changes", "changes", "dialog")), ("step2", ("entries", "tenant-changes", "changes")))
    for kind in kinds
]


def check(run: Path, stage: str) -> None:
    config = start(run)
    items, fits = _given(run, config)
    if stage == "given":
        if fits and not (run / "chosen.json").exists():
            o12._write(run / "chosen.json", {"space": fits})
        show("given", items)
        return
    chosen = (o12._read(run / "chosen.json") or {}).get("space")
    if not chosen:
        sys.exit("no space chosen: `check --stage given` first")
    me = operator(run, tuple(PAGES))
    show(stage, _step1(run, config, chosen, me) if stage == "step1" else _step2(run, config, chosen, me))


def verdict(run: Path) -> None:
    config = start(run)
    if (run / "verdict.json").exists():
        sys.exit("the verdict is given once")
    chosen = (o12._read(run / "chosen.json") or {}).get("space")
    me = operator(run, tuple(PAGES))
    items, _ = _given(run, config)
    items["operator_same_on_every_page"] = True if me else None
    if chosen:
        items |= _step1(run, config, chosen, me) | _step2(run, config, chosen, me)
    else:
        items["space_available"] = False
    items["no_plaintext"] = plaintext(run, PAGES)
    items["tested_still_deployed"] = still_deployed(config)
    last = o12._read(run / "ref-step2.json") or {}
    given = o12._read(run / "ref-given.json") or {}
    read = bool(chosen and me and _ok(last) and _ok(given))
    evidence = {
        "tested": config["commit"],
        "writes": len([w for w in last.get("writes", []) if me and w["user"] == me["user"]]),
        "space_changes": len(last.get("changes", [])),
        "other_space_changes_by_others_left_out": _others(given, last, chosen, me)[1] if read else None,  # type: ignore[arg-type]
        "this_space_changes_by_others": _theirs(_changes_of(given, last, chosen), me) if read else None,  # type: ignore[arg-type]
        "feishu_project_unread": _feishu_unread(page(run, "step1-dialog"), chosen) if chosen and page(run, "step1-dialog") else None,  # type: ignore[arg-type]
        "dialog_space_state": _radio_state(page(run, "step1-dialog"), chosen) if chosen else None,  # type: ignore[arg-type]
        "page_reads": sum((page(run, name) or {}).get("read_count", 0) for name in PAGES),
    }
    finish(run, items, evidence, PAGES)


def close(run: Path) -> None:
    """出错收尾: read the space once; active, nothing to do; disabled, register it again as it was (not counted), then
    `close` once more to read it back."""
    config = start(run, closing=True)
    chosen = (o12._read(run / "chosen.json") or {}).get("space")
    if not chosen:
        sys.exit("no space was chosen: nothing was written")
    name = "close-2" if (run / "ref-close-1.json").exists() else "close-1"
    found = reference(run, name, REFERENCE, "given", closing=True)
    if not found.get("ok"):
        sys.exit("nothing read: report to the owner")
    space = _by_space(found).get(chosen)
    state = space and space["state"]
    print(json.dumps({"state": state, "payer_is_demo": bool(space) and space["payer"] == config["demo"], "types": space and space["types"]}))
    if state == "active":
        print("the space is active: write nothing more; the run is closed")
    elif state == "disabled" and name == "close-1":
        print("disabled: register it again once in the page as it was (types 「不限」; not counted as proof), then run `close` once more to read it back")
    else:
        print("not active and not to be registered again here: stop and report to the owner")


def clean(run: Path) -> None:
    if not ((run / "verdict.json").exists() or (run / "ref-close-1.json").exists() or not (run / "ref-given.json").exists()):
        sys.exit("give the verdict or close the run first")
    shutil.rmtree(run)
    print("cleaned")


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("init")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("--commit", required=True)
    one.add_argument("--owner-says-unused", action="store_true", help="the owner said the demo space is not in use during the run")
    one = sub.add_parser("snippet")
    one.add_argument("--page", choices=("entries", "dialog", "changes", "go-entries", "go-tenant-changes", "go-changes"), required=True)
    one.add_argument("--run", type=Path, help="the run (needed to open the demo enterprise's pages)")
    one = sub.add_parser("take")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("--name", required=True)
    one.add_argument("answer", type=Path)
    one = sub.add_parser("ref")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("--name", choices=("given", "step1", "step2"), required=True)
    one = sub.add_parser("check")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("--stage", choices=("given", "step1", "step2"), required=True)
    for name in ("verdict", "close", "clean"):
        sub.add_parser(name).add_argument("--run", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "init":
        begin(args.run, args.commit, TEST_FILES, CONTRACT_TESTS, owner_says_unused=args.owner_says_unused)
    elif args.command == "snippet":
        if args.page in ("go-entries", "go-tenant-changes") and not _nav(args.run):
            sys.exit("--run DIR of a run `init` began: the demo enterprise's page is found by the run's digest")
        print(snippet(args.page, args.run))
    elif args.command == "take":
        if not PAGE_NAMES.fullmatch(args.name) or args.name not in PAGES:
            sys.exit(f"name one of: {', '.join(PAGES)}")
        page_take(args.run, args.name, args.answer)
    elif args.command == "ref":
        found = reference(args.run, args.name, REFERENCE, None if args.name == "given" else "given")
        print(json.dumps({"read": bool(found.get("ok")), "spaces": len(found.get("spaces", [])), "space_changes": len(found.get("changes", [])), "writes": len(found.get("writes", []))}))
    elif args.command == "check":
        check(args.run, args.stage)
    else:
        {"verdict": verdict, "close": close, "clean": clean}[args.command](args.run)


if __name__ == "__main__":
    main()
