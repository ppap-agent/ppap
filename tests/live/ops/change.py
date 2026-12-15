"""Runner of the /ops live acceptance O4 (apps/web/README.md「运营后台验收」): the operator changes the own enterprise's
free points to T+1, sees it take effect without a restart, and reverts it. Not part of CI. A live write: the owner
approves each run. Run it from the repository root with `uv run --no-sync python tests/live/ops/change.py`.

The writes are the operator's own clicks in the back office, signed in in the built-in browser. This runner only reads:
the cluster (`get`, read-only `exec`), the live database (read-only transactions) and the pages the snippets hand back.
A page comes back as the browser tool's answer, padded so the tool keeps it in a file; `take` moves it into DIR (0700,
files 0600), deletes that file and prints only counts, points, revision numbers and booleans; the verdict deletes the
pages. When a run stops early, delete by hand any answer file not taken.

    change.py init --run DIR --commit TESTED     # DIR new; TESTED deployed; tests/live/ops committed; contract tests
    change.py snippet --name STAGE-KIND          # one capture's JavaScript, run with the browser tool's javascript call;
                                                 # the tool keeps its answer in a file FILE
    change.py take --run DIR --name STAGE-KIND FILE   # right after: keeps the capture when its stage admits it
    change.py room --run DIR                     # once, before check start: the own points of the last 24 hours
    change.py idle --run DIR                     # right before every write (read-only query); a write counts on the
                                                 # last read at most 2 minutes before it; wait at most 60 min
    change.py instances --run DIR --stage S      # start, step2, step3, once each: pods, restarts, service processes
    change.py written --run DIR --stage S        # right after the click, once each: step1 (the refused save), step2
                                                 # (the save), step3 (the revert), close (the closing revert); refused:
                                                 # a later save or revert refused for signing in again (at most 2)
    change.py check --run DIR --stage S          # once each: start, step1, step2, pre3, step3, end, close
    change.py leak --run DIR                     # once, after the last step: plaintext in an API and a worker container
    change.py clean --run DIR

Where each KIND is taken: config in any back-office tab (step 1: the 「设置」 tab showing the refusal); usage in a tab that
opened /usage, reloaded once right before each capture; overview in a tab that opened /ops afresh; settings on
/ops/<own>?tab=settings; tenant-changes on /ops/<own>?tab=changes; changes on /ops/changes; dialog on /ops/changes with
the revert dialog open. Each capture named below is its snippet, then `take` with that name. One run, in order:

    start   start-config, start-usage, start-overview; instances start; room; check start (not held: do not run,
            没证明; it also holds the own free points left to at least the last 24 hours' own points and 500 more)
    step 1  idle; in 「设置」 change the free points to T+1 (a preview must name only this enterprise, else cancel:
            没证明) and save; written step1; step1-config, step1-usage; check step1 (saved after all: go to end)
    step 2  sign in again as told; idle; save; written step2; step2-config at once (its answer says whether the newest
            revision changed only this enterprise's free points; if not: check step2 at once, from that capture
            alone, then no step 3: leak if a change log page was taken, end); repeat step2-config and step2-usage
            until every instance is on the new revision and /usage shows T+1; then step2-overview (once),
            step2-settings, step2-tenant-changes, step2-changes, all within 5 minutes of the save; instances step2
            (it closes the step's pages); check step2
    pre 3   pre3-config; check pre3 (no longer step 2's revision: someone else wrote; do not revert: leak, end)
    step 3  idle; on /ops/changes click 「撤回到这一修订」 on the start revision; step3-dialog; click 「撤回」;
            written step3; the captures of step 2 as step3-*, now at T; instances step3; check step3
    leak    once a run, after the last step taken (also when closing early after step 2's save): every change log page
            and dialog of steps 2 and 3, with the answers they read; no step and none of their pages comes after it
    end     once the last step's pages are closed: end-config and end-usage until every instance is on the current
            revision and /usage shows T (at most 5 minutes); check end: O4's verdict, or the closing it prints (a
            revert to the start revision: idle first when only this entry differs; written close; close-config,
            close-usage; check close)
    clean

A stage's captures open with the write or check before it and close with its check (steps 2 and 3 also with their
instance read and 5 minutes after the write); `take` refuses a capture the page read outside that (by the moment the
snippet read it), one taken after its stage's check, the end or the plaintext check it would have missed, and one over
the /usage budget (10 reads in any 5 minutes); it keeps every other capture: the latest of each kind is judged, all go
into the plaintext check.
No write, instance or own-use read, check or plaintext check is recorded twice, so a run cannot be re-done to
piece a proof together. Each check item is true, false or null (unread). O4 is 证明了 only when every item of every
stage held, the plaintext check found none in what it read, and the only revisions after the start one R are step 2's
(R+1) and step 3's (R+2, reverted to R). The author is compared by display name: the change log names an author only by
it; whether a revision since the start is this run's own (the closing reverts only then) goes by the revision numbers
this run's checks recorded, never by a name.
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

import config as o3
import run as o1

ROOT = o3.ROOT
NAME = "FEISHU_TRIAL_QUOTA_OVERRIDES"
SITE = o3.SITE
# A round still queued or running this long after it was created is stuck, not in progress (no round runs this long).
STALE_HOURS = 6
WINDOW = 300
USAGE_READS = 10
# Saves or reverts refused for signing in again, the revision unchanged, besides step 1's (预算「另计，至多 2 次」).
REFUSED_EXTRA = 2
# The open-audit read a write relies on is at most this old (「每次写入前先确认」).
IDLE_FRESH = 120
# The own free points left must cover the own use over this many hours before the start (O9's estimate of what the
# acceptance window may use) and 500 more.
POSSIBLE_USE_HOURS, MARGIN = 24, 500
# The plaintext check: once, in an API and a worker container, each with the Secret items its Deployment references.
PLAINTEXT_IN = (("ppap-current-api", "api"), ("ppap-current-worker", "worker"))
UNNAMED = "未取得名称"
SCRIPTS = ("tests/live/ops/change.py", "tests/live/ops/config.py", "tests/live/ops/run.py")
TEST_FILES = ("apps/api/tests/test_ops_config.py",)
CONTRACT_TESTS = (
    "apps/api/tests/test_ops_config.py::test_every_config_route_is_for_an_operators_own_web_sign_in",
    "apps/api/tests/test_ops_config.py::test_the_first_revision_is_the_deployment_by_container_names_and_shows_no_secret",
    "apps/api/tests/test_ops_config.py::test_a_change_needs_a_recent_sign_in_the_current_revision_and_a_confirmed_secret",
    "apps/api/tests/test_ops_config.py::test_revert_restores_an_earlier_revision_as_a_new_one",
    "apps/api/tests/test_ops_config.py::test_a_running_process_loads_the_new_revision_in_place_without_falling_back",
    "apps/api/tests/test_ops_config.py::test_the_worker_role_never_reads_secrets_only_the_api_reads",
)
PAGES = ("config", "usage", "overview", "settings", "tenant-changes", "changes")
# What each stage takes; the revert dialog is taken in step 3 before 「撤回」 is clicked.
KINDS = {
    "start": ("config", "usage", "overview"),
    "step1": ("config", "usage"),
    "step2": PAGES,
    "pre3": ("config",),
    "step3": (*PAGES, "dialog"),
    "end": ("config", "usage"),
    "close": ("config", "usage"),
}
CAPTURE_NAME = re.compile(r"(?P<stage>start|step1|step2|pre3|step3|end|close)-(?P<kind>config|usage|overview|settings|tenant-changes|changes|dialog)")
# The write or check that opens a stage's captures and its check.
OPENED_BY = {"start": None, "step1": "step1-written", "step2": "step2-written", "pre3": "check-step2", "step3": "step3-written", "end": "check-start", "close": "close-written"}
# The check each write comes after.
WRITES = {"step1": "check-start", "step2": "check-step1", "step3": "check-pre3", "close": "check-end"}
INSTANCE_STAGES = ("start", "step2", "step3")
CLOSE = "written close, close-config, close-usage, check close"
# The service process of a container: its oldest python process (a restart inside the container changes it); read only
# when the container has memory to spare.
PROCESS = r"""
import json, os
def headroom():
    for cur, lim in (("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.max"), ("/sys/fs/cgroup/memory/memory.usage_in_bytes", "/sys/fs/cgroup/memory/memory.limit_in_bytes")):
        try:
            limit = open(lim).read().strip()
            return (1 << 30) if limit == "max" else int(limit) - int(open(cur).read())
        except OSError:
            pass
    return 1 << 30
best = None
if headroom() >= 64 << 20:
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            cmd = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
            start = int(open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[19])
        except OSError:
            continue
        if any(b"python" in part for part in cmd[:2]) and (best is None or start < best[1]):
            best = (int(pid), start)
print(json.dumps({"ok": best is not None, "pid": best and best[0], "start": best and best[1]}))
"""
IDLE = (
    "SELECT"
    " (SELECT count(*) FROM product.audit_rounds WHERE execution IN ('queued', 'running') AND created_at > now() - interval '%d hours'),"
    " (SELECT count(*) FROM product.audit_rounds WHERE execution IN ('queued', 'running') AND created_at <= now() - interval '%d hours'),"
    " (SELECT count(*) FROM engine.jobs WHERE status IN ('queued', 'leased') AND payload ? 'model_identity')"
) % (STALE_HOURS, STALE_HOURS)
# The own enterprise's points over the hours before the start, and whether exactly one enterprise has its key; the key
# arrives on stdin (psql variable), never on the command line.
ROOM = (
    "SELECT (SELECT count(*) FROM product.tenants WHERE provider = 'feishu' AND external_key = :'own'),"
    " (SELECT COALESCE(sum(u.consumed_points), 0) FROM product.usage_events u WHERE u.tenant_id IN"
    " (SELECT id FROM product.tenants WHERE provider = 'feishu' AND external_key = :'own')"
    " AND u.created_at > clock_timestamp() - interval '%d hours');"
) % POSSIBLE_USE_HOURS
READ_ONLY_PSQL = "PGOPTIONS='-c default_transaction_read_only=on' psql -U ${POSTGRES_USER:-postgres} -d ppap -At -v ON_ERROR_STOP=1"


def _write(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1))
    path.chmod(0o600)


def _read(run: Path, name: str):
    path = run / f"{name}.json"
    return json.loads(path.read_text()) if path.exists() else None


def _has(run: Path, name: str) -> bool:
    return (run / f"{name}.json").exists()


def _blobs() -> dict[str, str]:
    return {name: o3._git("hash-object", name).strip() for name in SCRIPTS}


def _start(run: Path) -> dict:
    """The run's record; every step after `init` runs only with the scripts as `init` found them."""
    config = _read(run, "run")
    if not config:
        sys.exit("no run: `init` first")
    if config.get("blobs") != _blobs():
        sys.exit("the scripts changed since `init`: this run cannot go on")
    return config


def init(run: Path, commit: str) -> None:
    if subprocess.run(["git", "-C", str(ROOT), "diff", "--quiet", "HEAD", "--", "tests/live/ops"]).returncode != 0:
        sys.exit("commit tests/live/ops first: the run uses it as committed")
    run.mkdir(mode=0o700, parents=True, exist_ok=False)
    identity = o3._identity(commit)
    o1.TEST_FILES, o1.CONTRACT_TESTS = TEST_FILES, CONTRACT_TESTS
    contracts = o1._contract_tests(run, commit, commit)
    _write(run / "run.json", {"commit": commit, "blobs": _blobs(), "identity": identity, "contract_tests_pass": contracts["contract_tests_pass"]})
    ok = identity["version_matches"] and identity["manifest_build_matches"] and identity["pods_match"] and contracts["contract_tests_pass"]
    print(json.dumps({**{k: identity[k] for k in ("version_matches", "manifest_build_matches", "pods_match")}, "contract_tests_pass": contracts["contract_tests_pass"]}))
    print("may start" if ok else "do not start")


def idle(run: Path) -> None:
    _start(run)
    done = o3._kubectl("exec", "-i", "deploy/ppap-current-postgres", "--", "sh", "-c", READ_ONLY_PSQL, stdin=IDLE + ";", timeout=60)
    try:
        active, stale, jobs = (int(part) for part in done.stdout.strip().split("|"))
    except ValueError:
        sys.exit("the open-audit query gave no answer; do not write")
    record = {"at": time.time(), "active": active, "stale": stale, "jobs": jobs}
    _write(run / "idle.json", [*(_read(run, "idle") or []), record])
    print(json.dumps(record | {"may_write": active == 0 and jobs == 0}))


def room(run: Path) -> None:
    """Once, before check start: the own enterprise's points over the 24 hours before (read-only query)."""
    _start(run)
    path = run / "room.json"
    if path.exists():
        sys.exit("the own use is read once")
    if _has(run, "check-start"):
        sys.exit("not now: it is read before check start")
    tenant = (_config(run, "start") or {}).get("tenant")
    if not tenant or not re.fullmatch(r"[A-Za-z0-9_.:-]+", tenant):
        sys.exit("take start-config first (it names the own enterprise)")
    # Recorded before the database is read: whatever happens next, this read is spent.
    _write(path, {"at": time.time(), "own": None, "points": None})
    done = o3._kubectl("exec", "-i", "deploy/ppap-current-postgres", "--", "sh", "-c", READ_ONLY_PSQL, stdin=f"\\set own '{tenant}'\n{ROOM}\n", timeout=60)
    try:
        own, points = (int(part) for part in done.stdout.strip().splitlines()[-1].split("|"))
    except (ValueError, IndexError):
        own, points = None, None
    _write(path, {"at": time.time(), "own": own, "points": points})
    print(json.dumps({"own_enterprises": own, "points_in_24_hours": points}))


def instances(run: Path, stage: str) -> None:
    """The configuration-reading containers, read once a stage (budget: three reads); steps 2 and 3 read them after
    their pages, and the read closes the step's pages."""
    _start(run)
    path = run / f"{stage}-instances.json"
    opener = OPENED_BY[stage]
    if path.exists():
        sys.exit("the instances are read once a stage")
    if opener and not _has(run, opener) or _has(run, f"check-{stage}") or _has(run, "check-end"):
        sys.exit(f"not now: the {stage} instances are read after {opener or 'init'} and before check {stage}")
    # Recorded before the cluster is read: whatever happens next, this read is spent.
    _write(path, {"at": time.time(), "instances": {}, "failed": None})
    pods = json.loads(o3._kubectl("get", "pods", "-o", "json").stdout)["items"]
    found, failed = {}, 0
    for pod in pods:
        app = (pod["metadata"].get("labels") or {}).get("k8s-app", "")
        if app not in o3.SERVICES or pod["status"].get("phase") != "Running" or pod["metadata"].get("deletionTimestamp"):
            continue
        restarts = {status["name"]: status.get("restartCount", 0) for status in pod["status"].get("containerStatuses", [])}
        for container in o3.SERVICES[app]:
            try:
                done = o3._kubectl("exec", pod["metadata"]["name"], "-c", container, "--", "python", "-c", PROCESS, timeout=60)
                process = json.loads(done.stdout)
            except (subprocess.TimeoutExpired, ValueError):
                process = {"ok": False}
            failed += not process.get("ok")
            found[f"{pod['metadata']['name']}/{container}"] = {"started": pod["status"].get("startTime"), "restarts": restarts.get(container), "pid": process.get("pid"), "start": process.get("start")}
    _write(path, {"at": time.time(), "instances": found, "failed": failed})
    print(json.dumps({"instances": len(found), "failed": failed}))


# ---- the pages: the snippets hand them back, `take` keeps them -----------------------------------------------------

# Waits until the page has read its data, takes what the kind needs and answers it, with the counts, points, revision
# numbers and booleans `take` prints, padded so the browser tool keeps it in a file.
CAPTURE = r"""(async () => {
  const name = __NAME__, kind = __KIND__;
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const flat = text => String(text || '').replace(/\s+/g, ' ').trim();
  const busy = () => document.querySelector('main [role=status][aria-label^="正在读取"]');
  const settle = async () => {
    for (let turn = 0; turn < 60 && (!document.querySelector('main') || busy()); turn++) await sleep(500);
    return Boolean(document.querySelector('main')) && !busy();
  };
  const api = async () => String((await fetch('/ops/runtime-config.json', {cache: 'no-store'}).then(r => r.json(), () => ({}))).api_url || '').replace(/\/$/, '');
  const read = async (base, path) => {
    const response = await fetch(base + path, {credentials: 'include', cache: 'no-store', signal: AbortSignal.timeout(10000)}).catch(() => null);
    return {path, status: response ? response.status : 0, body: response ? await response.text().catch(() => '') : ''};
  };
  const parse = answer => { try { return answer.status === 200 ? JSON.parse(answer.body) : null; } catch { return null; } };
  const page = {kind, path: location.pathname, search: location.search};
  let shown = {};
  __COLLECT__
  return JSON.stringify({name, origin: location.origin, captured_at: Date.now() / 1000, page, shown}) + ' '.repeat(120000);
})()"""
COLLECT = {
    # The configuration, its change log and who is signed in, as the page reads them; whether the refusal is shown.
    "config": r"""const base = await api();
  const [me, current, changes] = await Promise.all(['/me', '/ops/config', '/ops/changes'].map(path => read(base, path)));
  Object.assign(page, {me, current, changes, asked_to_sign_in: document.body.innerText.includes('请重新登录后再保存')});
  const body = parse(current) || {}, log = parse(changes) || {}, who = parse(me) || {};
  const revision = body.revision ? body.revision.id : null, tenant = (who.identity || {}).tenant_key;
  const reporting = (body.instances || []).filter(row => row.reporting);
  const newest = (log.entries || []).find(entry => entry.kind === 'config' && entry.revision === revision);
  const items = (newest && newest.items) || [];
  shown = {read: [me, current, changes].every(answer => answer.status === 200), revision, instances: reporting.length,
    on_revision: reporting.filter(row => row.revision === revision && !row.failure).length, asked_to_sign_in: page.asked_to_sign_in,
    revision_only_own_free_points: Boolean(tenant) && items.length === 1 && items[0].type === 'quota' && items[0].tenant_key === tenant};""",
    # /usage: the free points as the enterprise's own page states them, 「U / T」.
    "usage": r"""const end = Date.now() + 31000;
  let summary = null, waiting = true;
  for (;;) {
    summary = document.querySelector('section[aria-label="自然月用量汇总"]');
    waiting = [...document.querySelectorAll('[role=status]')].some(node => /正在读取企业用量|尚未确认当前状态/.test(node.textContent || ''));
    if ((summary && !waiting) || Date.now() > end) break;
    await sleep(200);
  }
  const value = flat(summary?.querySelector('[role=group][aria-label="免费额度"] p + p')?.textContent);
  const match = /^([\d,]+|—) \/ ([\d,]+|—)/.exec(value);
  const points = text => text && text !== '—' ? Number(text.replace(/,/g, '')) : null;
  Object.assign(page, {ready: Boolean(summary) && !waiting, value, used: match ? points(match[1]) : null, total: match ? points(match[2]) : null});
  shown = {ready: page.ready, used: page.used, total: page.total};""",
    # /ops: every enterprise's link and free points cell, page after page.
    "overview": r"""page.ready = await settle();
  const rows = [];
  const take = () => {
    const table = document.querySelector('main table[aria-label="各企业用量"]');
    if (!table) return;
    const heads = [...table.querySelectorAll('thead th')].map(head => flat(head.innerText));
    const lead = heads.indexOf('企业'), free = heads.findIndex(head => head.startsWith('免费额度'));
    for (const row of table.querySelectorAll('tbody tr')) {
      const cells = [...row.children];
      rows.push({href: cells[lead]?.querySelector('a[href]')?.getAttribute('href') || null, free: flat(cells[free]?.innerText)});
    }
  };
  take();
  for (let turn = 0; turn < 50; turn++) {
    const next = document.querySelector('main nav[aria-label="分页"] button[aria-label="下一页"]');
    if (!next || next.disabled) break;
    next.click();
    await sleep(800);
    take();
  }
  const count = /共 (\d+) 条/.exec(document.querySelector('main nav[aria-label="分页"]')?.innerText || '');
  Object.assign(page, {rows, count: count ? Number(count[1]) : null});
  shown = {ready: page.ready, rows: rows.length, count: page.count};""",
    # An enterprise page's 「设置」: its free points section.
    "settings": r"""page.ready = await settle();
  page.quota = flat(document.querySelector('main section[aria-labelledby="ops-tenant-quota"]')?.innerText);
  shown = {ready: page.ready, quota_shown: Boolean(page.quota)};""",
    # A change log: its text, each entry by its revision with its lines, and the answers it read.
    "log": r"""page.ready = await settle();
  const main = document.querySelector('main');
  page.text = main?.innerText || '';
  page.entries = [...(main?.querySelectorAll('ol > li') || [])].map(entry => {
    const head = /修订 (\d+)(?: · 撤回到修订 (\d+))?/.exec(flat(entry.querySelector(':scope > div > p')?.innerText));
    return head && {revision: Number(head[1]), reverted_to: head[2] ? Number(head[2]) : null,
      lines: [...entry.querySelectorAll(':scope > ul > li')].map(line => ({label: flat(line.firstElementChild?.innerText),
        names: [...line.querySelectorAll('a')].map(link => flat(link.innerText)),
        hints: [...line.querySelectorAll('a ~ span')].map(hint => flat(hint.innerText)).filter(Boolean), text: flat(line.innerText)}))};
  }).filter(Boolean);
  const base = await api(), own = decodeURIComponent(location.pathname.split('/')[2] || ''), only = new URLSearchParams(location.search).get('tenant');
  const paths = kind === 'tenant-changes' ? ['/ops/changes?tenant=' + encodeURIComponent(own), '/ops/config']
    : ['/ops/changes', ...(only ? ['/ops/changes?tenant=' + encodeURIComponent(only)] : []), '/ops/config'];
  page.answers = await Promise.all(paths.map(path => read(base, path)));
  shown = {ready: page.ready, entries: page.entries.length, read: page.answers.every(answer => answer.status === 200)};""",
    # The revert dialog before 「撤回」: open, done reading, and listing what the revert sets back without an error.
    "dialog": r"""const dialog = () => document.querySelector('[role=dialog][data-slot=dialog-content]');
  const loading = () => /正在读取要撤回的修改/.test(dialog()?.innerText || '');
  for (let turn = 0; turn < 60 && (!dialog() || loading()); turn++) await sleep(500);
  const node = dialog();
  page.open = Boolean(node);
  page.ready = page.open && !loading();
  page.listed = page.ready && Boolean(node.querySelector('ol > li')) && !node.querySelector('.text-destructive');
  page.text = node?.innerText || '';
  const base = await api();
  page.answers = await Promise.all(['/ops/changes', '/ops/config'].map(path => read(base, path)));
  shown = {open: page.open, ready: page.ready, listed: page.listed};""",
}


def snippet(name: str) -> str:
    found = CAPTURE_NAME.fullmatch(name)
    if not found or found["kind"] not in KINDS[found["stage"]]:
        sys.exit("name a capture: " + ", ".join(f"{stage}-{kind}" for stage, kinds in KINDS.items() for kind in kinds))
    kind = found["kind"]
    collect = COLLECT["log" if kind in ("tenant-changes", "changes") else kind]
    return CAPTURE.replace("__COLLECT__", collect).replace("__NAME__", json.dumps(name)).replace("__KIND__", json.dumps(kind))


def _captures(run: Path, stage: str, kind: str) -> list[tuple[float, dict]]:
    """Every capture of one kind in one stage, oldest first, as (captured, page): when the snippet read it."""
    found = [json.loads(path.read_text()) for path in run.glob(f"page-{stage}-{kind}-*.json")]
    return sorted(((row["captured"], row["page"]) for row in found), key=lambda pair: pair[0])


def _latest(run: Path, stage: str, kind: str) -> tuple[float, dict] | None:
    found = _captures(run, stage, kind)
    return found[-1] if found else None


def _usage_times(run: Path) -> list[float]:
    return [json.loads(path.read_text())["captured"] for path in run.glob("page-*-usage-*.json")]


def _by(run: Path, name: str, at: float) -> bool:
    """A record of this run made by the moment given (its own time)."""
    record = _read(run, name)
    return record is not None and record["at"] <= at


def _admit(run: Path, stage: str, kind: str, at: float) -> int:
    """204 when a capture read at `at` may be kept now; 409 outside its stage (by when it was read), after what judged
    its stage without it, or for a second enterprise list in it; 429 over the /usage budget."""
    if _has(run, "verdict") or stage != "close" and _has(run, "check-end"):
        return 409
    # The plaintext check has read every change log page and the dialog: none comes after it.
    if _has(run, "leak") and (kind == "dialog" or stage in ("step2", "step3")):
        return 409
    if kind == "dialog":
        return 204 if _by(run, "check-pre3", at) and not _by(run, "step3-written", at) and not _has(run, "check-step3") else 409
    opener = OPENED_BY[stage]
    if opener and not _by(run, opener, at) or _has(run, f"check-{stage}"):
        return 409
    if stage in ("step2", "step3") and _closed(run, stage, at):
        return 409
    # The end's pages come after the last step taken: once its pages are closed.
    last = _last_step(run, at)
    if stage == "end" and last and not _closed(run, last, at):
        return 409
    if kind == "overview" and _captures(run, stage, kind):
        return 409
    usage = [*_usage_times(run), at]
    if kind == "usage" and any(sum(start <= other < start + WINDOW for other in usage) > USAGE_READS for start in usage):
        return 429
    return 204


def _last_step(run: Path, at: float | None = None) -> str | None:
    at = time.time() if at is None else at
    return next((stage for stage in ("step3", "step2", "step1") if _by(run, f"{stage}-written", at)), None)


def _closed(run: Path, stage: str, at: float | None = None) -> bool:
    """A step's pages are closed by the moment given (now by default): by its check, or (steps 2 and 3) by its instance
    read or 5 minutes after its write."""
    at = time.time() if at is None else at
    if _by(run, f"check-{stage}", at):
        return True
    written = _read(run, f"{stage}-written")
    return stage in ("step2", "step3") and (_by(run, f"{stage}-instances", at) or written is not None and at > written["at"] + WINDOW)


def take(run: Path, name: str, answer: Path) -> None:
    """Keep one capture when its stage admits it, by the moment the snippet read the page; the answer file goes."""
    data = o3.answer_file(answer)
    _start(run)
    found = CAPTURE_NAME.fullmatch(name)
    if not found or found["kind"] not in KINDS[found["stage"]]:
        sys.exit("name a capture: " + ", ".join(f"{stage}-{kind}" for stage, kinds in KINDS.items() for kind in kinds))
    page, at = data.get("page"), data.get("captured_at")
    if data.get("name") != name or data.get("origin") != SITE or not isinstance(page, dict) or page.get("kind") != found["kind"]:
        sys.exit(f"the answer is not of `snippet --name {name}` on {SITE}: run it again")
    # The page's clock is this machine's (the built-in browser runs here): read after `init`, not later than now.
    if not isinstance(at, (int, float)) or not (run / "run.json").stat().st_mtime <= at <= time.time() + 5:
        sys.exit("the capture's time is not within this run: run the snippet again")
    kept = sorted(run.glob(f"page-{name}-*.json"))
    if any(json.loads(path.read_text())["captured"] == at for path in kept):
        sys.exit(f"this {name} capture is taken already")
    status = _admit(run, found["stage"], found["kind"], at)
    if status == 429:
        sys.exit("over the /usage budget (10 reads in any 5 minutes): not kept; wait before the next reload")
    if status != 204:
        sys.exit(f"not kept: {name} was read outside its stage, its stage was judged already, or it is a second list")
    _write(run / f"page-{name}-{len(kept) + 1}.json", {"captured": at, "page": page})
    shown = data.get("shown") if isinstance(data.get("shown"), dict) else {}
    # Counts, points, revision numbers and booleans only: no text of the page.
    print(json.dumps({"kept": name, **{key: value for key, value in shown.items() if value is None or isinstance(value, (bool, int, float))}}, sort_keys=True))


# ---- reading the captures ---------------------------------------------------------------------------------------


def _answer(data: dict, key: str):
    answer = data.get(key) or {}
    if answer.get("status") != 200:
        return None
    try:
        return json.loads(answer["body"])
    except ValueError:
        return None


def _config(run: Path, stage: str) -> dict | None:
    """The latest configuration capture of a stage: the parts the checks use."""
    got = _latest(run, stage, "config")
    if not got:
        return None
    at, data = got
    current, me, changes = (_answer(data, key) for key in ("current", "me", "changes"))
    return {
        "at": at,
        "read": None not in (current, me, changes),
        "revision": ((current or {}).get("revision") or {}).get("id"),
        "items": {item["name"]: [item.get("value"), item.get("set"), item.get("fingerprint")] for item in (current or {}).get("items", [])},
        "instances": {(row["pod"], row["container"]): row for row in (current or {}).get("instances", []) if row.get("reporting")},
        "revisions": {entry["revision"]: entry for entry in (changes or {}).get("entries", []) if entry.get("kind") == "config"},
        "tenants": (changes or {}).get("tenants", {}),
        "tenant": ((me or {}).get("identity") or {}).get("tenant_key"),
        "author": (me or {}).get("display_name"),
        "may_change_until": (current or {}).get("may_change_until"),
        "asked_to_sign_in": data.get("asked_to_sign_in") is True,
    }


def _usage(run: Path, stage: str) -> tuple[float | None, int | None]:
    got = _latest(run, stage, "usage")
    return (got[0], got[1].get("total") if got[1].get("ready") else None) if got else (None, None)


def _tenant(href: str | None) -> str | None:
    if not href:
        return None
    parts = urllib.parse.urlsplit(href).path.split("/")
    return urllib.parse.unquote(parts[2]) if len(parts) == 3 and parts[1] == "ops" and parts[2] else None


def _placed(got: tuple[float, dict] | None, tenant: str | None, where: str) -> dict | None:
    """A page taken where it is meant and once it had read its data."""
    if not got or not got[1].get("ready"):
        return None
    page = got[1]
    own = tenant is not None and _tenant(page.get("path")) == tenant
    meant = {
        "settings": own and page.get("search") == "?tab=settings",
        "tenant-changes": own and page.get("search") == "?tab=changes",
        "changes": page.get("path") == "/ops/changes",
        "overview": page.get("path") in ("/ops", "/ops/") and page.get("search") == "",
    }
    return page if meant[where] else None


def _total(text: str) -> int | None:
    match = re.match(r"([\d,]+) / ([\d,]+)", text or "")
    if match:
        return int(match.group(2).replace(",", ""))
    return 0 if (text or "").startswith("无免费额度") else None


def _quotas(run: Path, stage: str) -> dict | None:
    """Every listed enterprise's free points total as the enterprise list shows it; None unless the list was read whole."""
    page = _placed(_latest(run, stage, "overview"), None, "overview")
    if not page:
        return None
    out = {}
    for row in page.get("rows", []):
        key = _tenant(row.get("href"))
        if key is None:
            return None
        out[key] = _total(row.get("free"))
    return out if page.get("count") in (None, len(out)) and len(out) == len(page.get("rows", [])) else None


def _own(items: dict, tenant: str | None) -> int | None:
    value = items.get(NAME, [None])[0]
    try:
        return json.loads(value).get(tenant) if value else None
    except (ValueError, AttributeError):
        return None


def _others(items: dict, tenant: str | None) -> dict:
    value = items.get(NAME, [None])[0]
    try:
        return {key: amount for key, amount in json.loads(value).items() if key != tenant} if value else {}
    except (ValueError, AttributeError):
        return {}


def _rest(items: dict) -> dict:
    return {name: value for name, value in items.items() if name != NAME}


def _epoch(value: str | None) -> float | None:
    try:
        return datetime.fromisoformat(value).timestamp() if value else None
    except ValueError:
        return None


def _instance_read(run: Path) -> str:
    return next((stage for stage in reversed(INSTANCE_STAGES) if _has(run, f"{stage}-instances")), "start")


def _same_instances(run: Path, stage: str) -> bool | None:
    before, after = _read(run, "start-instances"), _read(run, f"{stage}-instances")
    if not before or not after or before.get("failed") != 0 or after.get("failed") != 0 or not before["instances"]:
        return None
    return before["instances"] == after["instances"]


def _all_loaded(run: Path, stage: str, config: dict, revision: int | None) -> bool | None:
    """Every container the stage's instance read found running reports the revision as loaded, without a failure."""
    read = _read(run, f"{stage}-instances") or {}
    running = {tuple(key.split("/", 1)) for key in read.get("instances", {})}
    if read.get("failed") != 0 or not running:
        return None
    return running <= set(config["instances"]) and all(config["instances"][key].get("revision") == revision and not config["instances"][key].get("failure") for key in running)


def _idle_before(run: Path, at: float | None) -> bool:
    """The last open-audit read before the write found none, at most 2 minutes before it."""
    reads = [row for row in (_read(run, "idle") or []) if at and row["at"] <= at]
    return bool(reads) and reads[-1]["active"] == 0 and reads[-1]["jobs"] == 0 and at - reads[-1]["at"] <= IDLE_FRESH


def _named(line: dict, tenant: str, name: str | None) -> bool:
    """The enterprise by its name; one without a name as 「未取得名称」 with something to tell it apart that is not its key."""
    if name:
        return name in line["names"]
    return UNNAMED in line["names"] and any(hint and tenant not in hint for hint in line["hints"])


def _logged(page: dict | None, revision: int, tenant: str, name: str | None, before: int | None, after: int | None, reverted_to: int | None) -> bool:
    """The change log's entry of this revision has the free points line of the enterprise, 「before → after 点」, and
    none of its lines shows stored JSON or the enterprise's key."""
    if not page or before is None or after is None:
        return False
    entry = next((row for row in page.get("entries", []) if row["revision"] == revision), None)
    if not entry or entry["reverted_to"] != reverted_to:
        return False
    want = f"{before:,} → {after:,} 点"
    line = any(row["label"] == "免费额度" and want in row["text"] and _named(row, tenant, name) for row in entry["lines"])
    return line and not any(tenant in row["text"] or re.search(r'[\[{]\s*"', row["text"]) for row in entry["lines"])


def _held(items: dict) -> bool:
    return bool(items) and all(value is True for value in items.values())


# ---- the checks ---------------------------------------------------------------------------------------------------


def _left(run: Path, stage: str) -> int | None:
    """The own free points left as /usage shows them: the total less the used."""
    got = _latest(run, stage, "usage")
    page = got[1] if got else {}
    return page["total"] - page["used"] if page.get("ready") and page.get("total") is not None and page.get("used") is not None else None


def _start_items(run: Path, start: dict) -> tuple[dict, dict]:
    T = _usage(run, "start")[1]
    quotas = _quotas(run, "start")
    until = _epoch(start["may_change_until"])
    use, left = _read(run, "room") or {}, _left(run, "start")
    items = {
        # 「本企业剩余免费额度不少于验收窗口里可能的用量再加 500 点」, the possible use as O9 estimates it.
        "free_points_room": None if left is None or use.get("own") != 1 or use.get("points") is None else left >= use["points"] + MARGIN,
        "read": start["read"],
        "sign_in_over_30_minutes": until is None or until < start["at"],
        "own_quota_set": _own(start["items"], start["tenant"]) is not None,
        "own_quota_is_usage_total": T is not None and _own(start["items"], start["tenant"]) == T,
        "list_read": quotas is not None,
        "list_has_own_total": None if quotas is None else quotas.get(start["tenant"]) == T,
        "all_loaded_current": _all_loaded(run, "start", start, start["revision"]),
    }
    return items, {"revision": start["revision"], "usage_total": T, "enterprises_listed": len(quotas or {}), "points_left": left, "points_in_24_hours": use.get("points")}


def _step_items(run: Path, stage: str, start: dict) -> tuple[dict, dict]:
    """Steps 2 and 3: the revision right after the one before, its entry, the effect everywhere within 5 minutes."""
    R, tenant, T = start["revision"], start["tenant"], _usage(run, "start")[1]
    now = _config(run, stage)
    want, before = (None, None) if T is None else ((T + 1, T) if stage == "step2" else (T, T + 1))
    expected = R + (1 if stage == "step2" else 2)
    entry = now["revisions"].get(expected) or {}
    changes = entry.get("items") or []
    change = changes[0] if len(changes) == 1 else {}
    since = min(_read(run, f"{stage}-written")["at"], _epoch(entry.get("created_at")) or float("inf"))
    usage_at, total = _usage(run, stage)
    quotas, quotas0 = _quotas(run, stage), _quotas(run, "start")
    settings = _placed(_latest(run, stage, "settings"), tenant, "settings")
    name = now["tenants"].get(tenant)
    reverted = None if stage == "step2" else R
    logs = {where: _placed(_latest(run, stage, where), tenant, where) for where in ("tenant-changes", "changes")}
    taken = [now["at"], usage_at, *((_latest(run, stage, kind) or (None,))[0] for kind in ("overview", "settings", "tenant-changes", "changes"))]
    items = {
        "read": now["read"],
        "revision_follows": now["revision"] == expected and bool(entry),
        "author_is_me": bool(entry) and entry.get("author") == start["author"] and not entry.get("imported"),
        "only_this_item": len(changes) == 1 and change.get("type") == "quota" and change.get("tenant_key") == tenant,
        "before_after": before is not None and change.get("before") == before and change.get("after") == want,
        "tenant_change_log": _logged(logs["tenant-changes"], expected, tenant, name, before, want, reverted),
        "change_log_page": _logged(logs["changes"], expected, tenant, name, before, want, reverted),
        "idle_before_write": _idle_before(run, since),
        "config_value": want is not None and _own(now["items"], tenant) == want and _others(now["items"], tenant) == _others(start["items"], tenant),
        "rest_of_config_unchanged": _rest(now["items"]) == _rest(start["items"]),
        "settings_page_total": bool(settings) and want is not None and f"单独额度 {want:,} 点" in settings.get("quota", ""),
        "usage_total": total is not None and total == want,
        "list_own_total": None if quotas is None else quotas.get(tenant) == want,
        "other_enterprises_unchanged": None if quotas is None or quotas0 is None else all(quotas.get(key) == amount for key, amount in quotas0.items() if key != tenant),
        "all_loaded_new": _all_loaded(run, stage, now, expected),
        "instances_unchanged": _same_instances(run, stage),
        "within_5_minutes": all(at is not None and at - since <= WINDOW for at in taken),
    }
    if stage == "step3":
        pre3 = _read(run, "check-pre3") or {}
        items["reverted_to_start"] = entry.get("reverted_to") == R
        items["revision_read_before_revert"] = _held(pre3.get("items") or {}) and (pre3.get("taken") or float("inf")) < since
        items["whole_config_as_at_start"] = now["items"] == start["items"] and quotas is not None and quotas0 is not None and all(quotas.get(key) == amount for key, amount in quotas0.items())
    evidence = {"revision": now["revision"], "usage_total": total, "seconds_to_effect": round(max(at for at in taken if at is not None) - since) if any(taken) else None}
    return items, evidence


def _close_items(run: Path, stage: str, start: dict) -> tuple[dict, dict, str]:
    """end and close: the whole configuration against the start; at the end also what the closing does."""
    R, T = start["revision"], _usage(run, "start")[1]
    now = _config(run, stage)
    since = [entry for number, entry in sorted(now["revisions"].items()) if number > R]
    ours = _ours(run, R)
    end = ((_read(run, "check-end") or {}).get("evidence") or {}).get("revision")
    if stage == "close" and end is not None and _has(run, "close-written") and now["revision"] == end + 1:
        ours.add(end + 1)
    # 「开始以后的修订全是本次产生的」: only the revision numbers this run recorded as its own count, never a name.
    mine = (now["revision"] == R or now["revision"] in ours) and all(entry["revision"] in ours and not entry.get("imported") for entry in since)
    as_at_start = now["items"] == start["items"]
    items = {
        "read": now["read"],
        "whole_config_as_at_start": as_at_start,
        "all_loaded_current": _all_loaded(run, _instance_read(run), now, now["revision"]),
        "usage_total": _usage(run, stage)[1] == T and T is not None,
        "since_start_all_mine": mine,
    }
    if stage == "end":
        items["only_steps_2_and_3_since_start"] = [entry["revision"] for entry in since] == [R + 1, R + 2] and now["revision"] == R + 2
        items["tested_commit_still_deployed"] = all(o3._identity(_read(run, "run")["commit"])[key] for key in ("version_matches", "manifest_build_matches", "pods_match"))
    else:
        items["reverted_to_start"] = bool(since) and since[-1]["revision"] == now["revision"] and since[-1].get("reverted_to") == R
    if as_at_start:
        action = "end" if items["all_loaded_current"] and items["usage_total"] else "stop and report to the owner: not every instance on the current revision or /usage not at T"
    elif stage == "close" or not mine:
        action = "stop and report to the owner" + (
            "" if stage == "close" else ": not every revision since the start is proven to be this run's (only the revision numbers this run's checks recorded count); do not write"
        )
    elif _rest(now["items"]) != _rest(start["items"]) or _others(now["items"], start["tenant"]) != _others(start["items"], start["tenant"]):
        action = f"revert to revision {R} now (one write), not waiting for audits; then {CLOSE}"
    else:
        action = f"when idle (at most 60 minutes) revert to revision {R} (one write); then {CLOSE}; still busy after 60 minutes: do not write, stop at T+1 and report to the owner"
    return items, {"revision": now["revision"], "revisions_since_start": len(since)}, action


def _ours(run: Path, R: int) -> set[int]:
    """The revisions this run made, as its checks recorded them: step 2's save is R+1 when the current revision read
    after it was R+1 (a save noted as gone through made a revision at least R+1), step 3's revert is R+2 likewise."""
    out = set()
    for stage, number in (("step2", R + 1), ("step3", R + 2)):
        recorded = ((_read(run, f"check-{stage}") or {}).get("evidence") or {}).get("revision")
        if _has(run, f"{stage}-written") and recorded == number and (stage == "step2" or R + 1 in out):
            out.add(number)
    return out


def _budget(run: Path) -> dict:
    usage = sorted(_usage_times(run))
    return {
        "writes": sum(_has(run, f"{stage}-written") for stage in ("step1", "step2", "step3", "close")),
        "refused_for_sign_in_after_step1": len(_read(run, "refused") or []),
        "list_reads": len(list(run.glob("page-*-overview-*.json"))),
        "instance_reads": sum(_has(run, f"{stage}-instances") for stage in INSTANCE_STAGES),
        "usage_reads": len(usage),
        "usage_reads_in_5_minutes": max((sum(at <= other < at + WINDOW for other in usage) for at in usage), default=0),
        "plaintext_checks_in_containers": len((_read(run, "leak") or {}).get("containers") or {}),
        "database_reads": len(_read(run, "idle") or []) + _has(run, "room"),
    }


def _waits(run: Path) -> dict:
    """For each write: whether the last open-audit read before it found open audits, and how long the reads waited."""
    reads, out, after = _read(run, "idle") or [], {}, 0.0
    for stage in ("step1", "step2", "step3", "close"):
        written = (_read(run, f"{stage}-written") or {}).get("at")
        if written is None:
            continue
        before = [row for row in reads if after < row["at"] <= written]
        out[stage] = {
            "open": (before[-1]["active"] + before[-1]["jobs"]) if before else None,
            "stale": before[-1]["stale"] if before else None,
            "waited": round(before[-1]["at"] - before[0]["at"]) if before else None,
        }
        after = written
    return out


def _verdict(run: Path, end: dict) -> dict:
    stages = {stage: _read(run, f"check-{stage}") for stage in ("start", "step1", "step2", "pre3", "step3")}
    leaks = (_read(run, "leak") or {}).get("no_plaintext")
    held = all(row and _held(row["items"]) for row in stages.values()) and _held(end["items"])
    proven = held and leaks is True
    return {
        "O4": "证明了" if proven else "没证明",
        "stages_held": {stage: bool(row) and _held(row["items"]) for stage, row in stages.items()} | {"end": _held(end["items"])},
        "no_plaintext": leaks,
        "revisions": {stage: (row or {}).get("evidence", {}).get("revision") for stage, row in stages.items()} | {"end": end["evidence"]["revision"]},
        "usage_totals": {stage: (row or {}).get("evidence", {}).get("usage_total") for stage, row in stages.items() if stage != "pre3"},
        "seconds_to_effect": {stage: (stages[stage] or {}).get("evidence", {}).get("seconds_to_effect") for stage in ("step2", "step3")},
        "budget": _budget(run),
        "writes_waited_for_audits": _waits(run),
        "tested": _read(run, "run")["commit"],
    }


def _finish(run: Path, verdict: dict) -> None:
    """The verdict is final: the page originals go."""
    _write(run / "verdict.json", verdict | {"at": time.time()})
    for path in run.glob("page-*.json"):
        path.unlink()


def _strayed(run: Path) -> bool:
    """Step 2's save, R+1, changed more than the own enterprise's free points (the Story: 没证明, no step 3, straight to
    the closing): step 2 is then checked from its configuration capture alone, at once."""
    start, now = _config(run, "start"), _config(run, "step2")
    entry = (now or {}).get("revisions", {}).get((start or {}).get("revision", -2) + 1)
    changes = (entry or {}).get("items") or []
    return bool(entry) and not (len(changes) == 1 and changes[0].get("type") == "quota" and changes[0].get("tenant_key") == start["tenant"])


NEEDS = {"start": ("config", "usage", "overview"), "step1": ("config", "usage"), "step2": PAGES, "pre3": ("config",), "step3": PAGES, "end": ("config", "usage"), "close": ("config", "usage")}


def check(run: Path, stage: str) -> None:
    _start(run)
    opener = OPENED_BY[stage]
    if _has(run, f"check-{stage}"):
        sys.exit(f"{stage} is checked once")
    if _has(run, "verdict") or stage != "close" and _has(run, "check-end"):
        sys.exit("the run has ended")
    if opener and not _has(run, opener):
        sys.exit(f"not now: {opener} first")
    strayed = stage == "step2" and _strayed(run)
    missing = [f"{stage}-{kind}" for kind in (("config",) if strayed else NEEDS[stage]) if not _captures(run, stage, kind)]
    missing += [f"instances --stage {stage}"] if stage in INSTANCE_STAGES and not strayed and not _has(run, f"{stage}-instances") else []
    missing += ["start-config"] if stage != "start" and not _config(run, "start") else []
    missing += ["room"] if stage == "start" and not _has(run, "room") else []
    if missing:
        sys.exit("take first: " + ", ".join(missing))
    start = _config(run, "start")
    action = None
    if stage == "start":
        items, evidence = _start_items(run, start)
    elif stage == "step1":
        now = _config(run, "step1")
        items = {
            "read": now["read"],
            "idle_before_write": _idle_before(run, _read(run, "step1-written")["at"]),
            "asked_to_sign_in": now["asked_to_sign_in"],
            "revision_unchanged": now["revision"] == start["revision"],
            "usage_total_unchanged": _usage(run, "step1")[1] == _usage(run, "start")[1],
        }
        evidence = {"revision": now["revision"], "usage_total": _usage(run, "step1")[1]}
    elif stage == "pre3":
        now = _config(run, "pre3")
        items = {"read": now["read"], "still_step_2_revision": now["revision"] == start["revision"] + 1}
        evidence = {"revision": now["revision"]}
    elif stage in ("step2", "step3"):
        items, evidence = _step_items(run, stage, start)
    else:
        items, evidence, action = _close_items(run, stage, start)
    record = {"stage": stage, "items": items, "evidence": evidence, "taken": _latest(run, stage, "config")[0] if stage != "start" else None, "at": time.time()}
    if action:
        record["action"] = action
    _write(run / f"check-{stage}.json", record)
    print(json.dumps({"stage": stage, "held": _held(items), "items": items, "evidence": evidence}, ensure_ascii=False, sort_keys=True))
    if stage == "end":
        verdict = _verdict(run, record)
        print(json.dumps(verdict, ensure_ascii=False, sort_keys=True))
        print(f"O4: {verdict['O4']}; closing: {action}")
        if action == "end" or action.startswith("stop"):
            _finish(run, verdict)
        else:
            _write(run / "end-verdict.json", verdict)
    elif stage == "close":
        verdict = (_read(run, "end-verdict") or {}) | {"closed": _held(items), "closing": record}
        print(f"O4: {verdict.get('O4')}; closing: {'closed' if _held(items) else 'stop and report to the owner'}")
        _finish(run, verdict)
    elif _held(items):
        print({"start": "may write", "step1": "go on to step 2", "step2": "go on to pre3", "pre3": "may revert", "step3": "go on to leak, then end"}[stage])
    elif stage == "step2" and items["only_this_item"]:
        print("没证明: step 3 still reverts it (pre3 first), then leak, then end")
    else:
        print(
            {
                "start": "do not run (没证明)",
                "step1": "没证明: no step 2; go to end",
                "step2": "没证明: no step 3; leak, then end",
                "pre3": "do not revert: someone else's revision in the window; leak, then end",
                "step3": "没证明: go on to leak, then end",
            }[stage]
        )


def written(run: Path, stage: str) -> None:
    """Note right after the click that the refused save (step1), the save (step2), the revert (step3) or the closing
    revert (close) went through; or that a later save or revert was refused for signing in again (refused)."""
    _start(run)
    if _has(run, "verdict"):
        sys.exit("the run has ended")
    if stage == "refused":
        log = _read(run, "refused") or []
        if not _has(run, "step1-written") or _has(run, "check-end"):
            sys.exit("not now: refused writes are noted between step 1 and the end")
        if len(log) >= REFUSED_EXTRA:
            sys.exit(f"over the budget: at most {REFUSED_EXTRA} writes refused for signing in again besides step 1; go to end")
        _write(run / "refused.json", [*log, time.time()])
        print(json.dumps({"refused_for_sign_in_after_step1": len(log) + 1}))
        return
    if _has(run, f"{stage}-written"):
        sys.exit(f"{stage} is noted once: a run is never re-done")
    if stage != "close" and (_has(run, "leak") or list(run.glob("page-end-*.json"))):
        sys.exit("the run is closing (the plaintext check or the end's pages are taken): no further step; go to end")
    if not _has(run, WRITES[stage]) or stage != "close" and _has(run, "check-end"):
        sys.exit(f"out of order: {stage} comes after {WRITES[stage]}; this run cannot prove O4, go to end")
    _write(run / f"{stage}-written.json", {"at": time.time()})
    print("noted")


def leak(run: Path) -> None:
    """The plaintext check (公共约定「明文」), once a run after its last step: every change log page and revert dialog
    the run took, with the answers they read, in an API and a worker container, each with the Secret items its own
    Deployment references. True none found, false found, null not read (a container gave no answer or checked no
    secret, the deployment's references unknown, or a step's pages or the dialog not fully shown)."""
    _start(run)
    path = run / "leak.json"
    if path.exists():
        sys.exit("the plaintext check runs once a run (budget: two container runs)")
    if _has(run, "verdict") or _has(run, "check-end"):
        sys.exit("the run has ended: the plaintext check comes before check end")
    if not _has(run, "step2-written"):
        sys.exit("nothing was saved: no change log to check")
    last = _last_step(run)
    if not _closed(run, last):
        sys.exit(f"close {last}'s pages first: instances --stage {last} (or check {last})")
    kinds = {"step2": ("tenant-changes", "changes"), "step3": ("tenant-changes", "changes", "dialog")}
    pages = [page for stage, of in kinds.items() for kind in of for _, page in _captures(run, stage, kind)]
    if not pages:
        sys.exit("no change log page was taken: nothing to check")
    tenant = (_config(run, "start") or {}).get("tenant")
    latest = {(stage, kind): _latest(run, stage, kind) for stage, of in kinds.items() for kind in of}
    placed = {key: got and (got[1] if key[1] == "dialog" else _placed(got, tenant, key[1])) for key, got in latest.items()}
    dialog = placed[("step3", "dialog")] or {}
    shown = (
        all(placed.values())
        and all(answer.get("status") == 200 for page in placed.values() for answer in page.get("answers", []))
        and all(dialog.get(key) is True for key in ("open", "ready", "listed"))
    )
    text = "\n".join(part for page in pages for part in (page.get("text", ""), *(answer.get("body", "") for answer in page.get("answers", []))))
    # Recorded before any container is entered: whatever happens next, this check is spent.
    _write(path, {"at": time.time(), "containers": {container: None for _, container in PLAINTEXT_IN}, "no_plaintext": None})
    key, found = secrets.token_hex(32), {}
    for deployment, container in PLAINTEXT_IN:
        names = o3._secret_names(deployment, container)
        answer = o3._exec(o3.PLAINTEXT, {"key": key, "role": container, "bootstrap": names, "text": text}, container=container) if names is not None else {"ok": False, "error": "deployment_unread"}
        ok = answer.get("ok") is True
        found[container] = {
            "read": ok,
            "error": None if ok else answer.get("error"),
            "secrets_checked": answer.get("secrets_checked", 0) if ok else 0,
            "hits": answer.get("hits", 0) if ok else 0,
            "derived_hits": answer.get("derived_hits", 0) if ok else 0,
            # Of the Secret items the container references, how many are set in it.
            "bootstrap_set": [answer.get("bootstrap", 0) if ok else 0, len(names or [])],
        }
    hit = any(row["hits"] or row["derived_hits"] for row in found.values())
    read = all(row["read"] and row["secrets_checked"] > 0 for row in found.values())
    record = {"at": time.time(), "containers": found, "pages": len(pages), "pages_shown": shown, "no_plaintext": False if hit else (True if read and shown else None)}
    _write(path, record)
    print(json.dumps({key: value for key, value in record.items() if key != "at"}, sort_keys=True))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("init")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("--commit", required=True)
    for name in ("idle", "room", "leak", "clean"):
        sub.add_parser(name).add_argument("--run", type=Path, required=True)
    sub.add_parser("snippet").add_argument("--name", required=True)
    one = sub.add_parser("take")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("--name", required=True)
    one.add_argument("answer", type=Path)
    for name, stages in (("instances", INSTANCE_STAGES), ("written", (*WRITES, "refused")), ("check", tuple(OPENED_BY))):
        one = sub.add_parser(name)
        one.add_argument("--run", type=Path, required=True)
        one.add_argument("--stage", choices=stages, required=True)
    args = parser.parse_args()
    if args.command == "init":
        if not re.fullmatch(r"[0-9a-f]{40}", args.commit):
            sys.exit("give the full 40-character commit")
        init(args.run, args.commit)
    elif args.command == "snippet":
        print(snippet(args.name))
    elif args.command == "clean":
        shutil.rmtree(args.run)
        print("cleaned")
    elif args.command == "take":
        take(args.run, args.name, args.answer)
    elif args.command in ("idle", "room", "leak"):
        {"idle": idle, "room": room, "leak": leak}[args.command](args.run)
    else:
        {"instances": instances, "written": written, "check": check}[args.command](args.run, args.stage)


if __name__ == "__main__":
    main()
