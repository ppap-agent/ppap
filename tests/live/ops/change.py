"""Runner of the /ops live acceptance O4 (apps/web/README.md「运营后台验收」): change one configuration, see it take
effect, revert it. Not part of CI. A live write: the owner approves each run.

The operator's own sign-in stays in the browser; the writes are the operator's clicks on the configuration page. This
runner only reads: the cluster (`get`, read-only `exec`), the live database (read-only transactions) and what the
browser snippets it prints hand back.

    change.py init --run DIR --commit TESTED      # DIR new; checks TESTED is deployed and the contract tests pass
    change.py idle --run DIR                      # before every write: open audits (read-only query)
    change.py instances --run DIR --name N        # start, step2, step3: pods, restarts, service processes
    change.py snippet --step config|overview|usage
                     # config: in the /ops/config tab; overview: in an /ops tab (start, step2, step3 only: three reads);
                     # usage: in a tab that opened /usage (at most 10 reads in a 5-minute window)
    change.py take --run DIR --name N FILE        # keep a snippet's answer as N: <stage>-config|overview|usage
    change.py written --run DIR --stage step1|step2|step3    # right after the save, the refused save or the revert
    change.py check --run DIR --stage start|step1|step2|pre3|step3|end
    change.py leak --run DIR --name N             # plaintext in N's change log, checked in the API and a worker
    change.py clean --run DIR

Snapshots stay in DIR (0700, files 0600) until `clean`; printed evidence is revision numbers, counts, points, times
and booleans only.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))
import config as o3  # noqa: E402  the O3 runner: identity, cluster reads, plaintext check
import run as o1  # noqa: E402  the O1 runner: contract tests on the tested commit

NAME = "FEISHU_TRIAL_QUOTA_OVERRIDES"
# A round still queued or running this long after it was created is stuck, not in progress (no round runs this long).
STALE_HOURS = 6
WINDOW = 300
TEST_FILES = ("apps/api/tests/test_ops_config.py",)
CONTRACT_TESTS = (
    "apps/api/tests/test_ops_config.py::test_every_config_route_is_for_an_operators_own_web_sign_in",
    "apps/api/tests/test_ops_config.py::test_the_first_revision_is_the_deployment_by_container_names_and_shows_no_secret",
    "apps/api/tests/test_ops_config.py::test_a_change_needs_a_recent_sign_in_the_current_revision_and_a_confirmed_secret",
    "apps/api/tests/test_ops_config.py::test_revert_restores_an_earlier_revision_as_a_new_one",
    "apps/api/tests/test_ops_config.py::test_a_running_process_loads_the_new_revision_in_place_without_falling_back",
    "apps/api/tests/test_ops_config.py::test_the_worker_role_never_reads_secrets_only_the_api_reads",
)
# The service process of a container: its oldest python process (a restart inside the container changes it).
PROCESS = r"""
import json, os
best = None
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


def _write(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1))
    path.chmod(0o600)


def _read(run: Path, name: str):
    path = run / f"{name}.json"
    return json.loads(path.read_text()) if path.exists() else None


def init(run: Path, commit: str) -> None:
    script = o3._git("rev-parse", "HEAD:tests/live/ops/change.py").strip()
    if subprocess.run(["git", "-C", str(ROOT), "diff", "--quiet", "HEAD", "--", "tests/live/ops"]).returncode != 0:
        sys.exit("commit tests/live/ops first: the run uses it as committed")
    run.mkdir(mode=0o700, parents=True, exist_ok=False)
    identity = o3._identity(commit)
    o1.TEST_FILES, o1.CONTRACT_TESTS = TEST_FILES, CONTRACT_TESTS
    contracts = o1._contract_tests(run, commit, commit)
    _write(run / "run.json", {"commit": commit, "script": script, "identity": identity, "contract_tests_pass": contracts["contract_tests_pass"]})
    ok = identity["version_matches"] and identity["manifest_build_matches"] and identity["pods_match"] and contracts["contract_tests_pass"]
    print(json.dumps({**{k: identity[k] for k in ("version_matches", "manifest_build_matches", "pods_match")}, "contract_tests_pass": contracts["contract_tests_pass"]}))
    print("may start" if ok else "do not start")


def idle(run: Path) -> None:
    sql = f"PGOPTIONS='-c default_transaction_read_only=on' psql -U ${{POSTGRES_USER:-postgres}} -d ppap -Atc \"{IDLE}\""
    done = o3._kubectl("exec", "deploy/ppap-current-postgres", "--", "sh", "-c", sql, timeout=60)
    try:
        active, stale, jobs = (int(part) for part in done.stdout.strip().split("|"))
    except ValueError:
        sys.exit("the open-audit query gave no answer; do not write")
    record = {"at": time.time(), "active": active, "stale": stale, "jobs": jobs}
    log = _read(run, "idle") or []
    _write(run / "idle.json", [*log, record])
    print(json.dumps(record | {"may_write": active == 0 and jobs == 0}))


def instances(run: Path, name: str) -> None:
    pods = json.loads(o3._kubectl("get", "pods", "-o", "json").stdout)["items"]
    found, failed = {}, 0
    for pod in pods:
        app = (pod["metadata"].get("labels") or {}).get("k8s-app", "")
        if app not in o3.SERVICES or pod["status"].get("phase") != "Running" or pod["metadata"].get("deletionTimestamp"):
            continue
        restarts = {status["name"]: status.get("restartCount", 0) for status in pod["status"].get("containerStatuses", [])}
        for container in o3.SERVICES[app]:
            done = o3._kubectl("exec", pod["metadata"]["name"], "-c", container, "--", "python", "-c", PROCESS, timeout=60)
            try:
                process = json.loads(done.stdout)
            except ValueError:
                process = {"ok": False}
            failed += not process.get("ok")
            found[f"{pod['metadata']['name']}/{container}"] = {"started": pod["status"].get("startTime"), "restarts": restarts.get(container), "pid": process.get("pid"), "start": process.get("start")}
    _write(run / f"{name}-instances.json", {"at": time.time(), "instances": found, "failed": failed})
    print(json.dumps({"instances": len(found), "failed": failed}))


SNIPPETS = {
    # In an /ops tab: the configuration, its change log, the overview and who is signed in, read as the page reads them.
    "config": r"""
(async () => {
  const config = await (await fetch('/ops/runtime-config.json', {cache: 'no-store'})).json();
  const api = String(config.api_url || '').replace(/\/$/, '');
  const read = async path => { const r = await fetch(api + path, {credentials: 'include', cache: 'no-store'}); return {status: r.status, body: await r.text()}; };
  const [me, current, revisions] = await Promise.all(['/me', '/ops/config', '/ops/config/revisions'].map(read));
  const page = location.pathname === '/ops/config' ? document.body.innerText : '';
  return JSON.stringify({me, current, revisions, page, asked_to_sign_in: page.includes('请重新登录后再保存'), captured_at: Date.now() / 1000});
})()
""",
    # In an /ops tab: the overview's free points of every enterprise.
    "overview": r"""
(async () => {
  const config = await (await fetch('/ops/runtime-config.json', {cache: 'no-store'})).json();
  const r = await fetch(String(config.api_url || '').replace(/\/$/, '') + '/ops/usage', {credentials: 'include', cache: 'no-store'});
  return JSON.stringify({status: r.status, body: await r.text(), captured_at: Date.now() / 1000});
})()
""",
    # In a tab that opened /usage: the free points as the enterprise's own page states them, 「U / T」.
    "usage": r"""
(async () => {
  const end = Date.now() + 31000;
  for (;;) {
    const summary = document.querySelector('section[aria-label="自然月用量汇总"]');
    const busy = [...document.querySelectorAll('[role=status]')].some(n => /正在读取企业用量|尚未确认当前状态/.test(n.textContent || ''));
    if ((summary && !busy) || Date.now() > end) {
      const value = (summary?.querySelector('[role=group][aria-label="免费额度"] p + p')?.textContent || '').trim();
      const match = /^([\d,]+|—) \/ ([\d,]+|—)/.exec(value);
      const side = s => s === '—' ? null : Number(s.replace(/,/g, ''));
      return JSON.stringify({total: match ? side(match[2]) : null, used: match ? side(match[1]) : null, url: location.pathname, captured_at: Date.now() / 1000});
    }
    await new Promise(r => setTimeout(r, 200));
  }
})()
""",
}


def take(run: Path, name: str, answer: Path) -> None:
    raw = answer.read_text()
    try:
        content = json.loads(raw)
        text = content[0]["text"] if isinstance(content, list) else raw
        value, _ = json.JSONDecoder().raw_decode(text.strip())
        data = json.loads(value) if isinstance(value, str) else value
    except (ValueError, KeyError, IndexError, TypeError):
        sys.exit("the answer is not the snippet's JSON")
    _write(run / f"{name}.json", data)
    answer.unlink()
    print("kept")


def _config(run: Path, name: str) -> dict:
    """The parts of a config snapshot the checks use."""
    data = _read(run, f"{name}-config")
    if not data:
        sys.exit(f"take {name}-config first")
    body = json.loads(data["current"]["body"]) if data["current"]["status"] == 200 else {}
    me = json.loads(data["me"]["body"]) if data["me"]["status"] == 200 else {}
    revisions = json.loads(data["revisions"]["body"]).get("revisions", []) if data["revisions"]["status"] == 200 else []
    items = {item["name"]: (item.get("value"), item.get("set"), item.get("fingerprint")) for item in body.get("items", [])}
    return {
        "at": data["captured_at"],
        "revision": (body.get("revision") or {}).get("id"),
        "items": items,
        "instances": {(row["pod"], row["container"]): row for row in body.get("instances", []) if row.get("reporting")},
        "revisions": revisions,
        "me": me,
        "page": data.get("page", ""),
        "may_change_until": body.get("may_change_until"),
        "statuses": [data[key]["status"] for key in ("me", "current", "revisions")],
    }


def _quotas(run: Path, stage: str) -> dict | None:
    """Every enterprise's free points total in the overview read at this stage."""
    data = _read(run, f"{stage}-overview")
    if not data or data.get("status") != 200:
        return None
    return {row["tenant_key"]: (row.get("free") or {}).get("total") for row in json.loads(data["body"]).get("tenants", [])}


def _own(items: dict, tenant: str) -> int | None:
    value = items.get(NAME, (None,))[0]
    try:
        return json.loads(value).get(tenant) if value else None
    except ValueError:
        return None


def _others(items: dict, tenant: str) -> dict:
    value = items.get(NAME, (None,))[0]
    try:
        return {key: amount for key, amount in json.loads(value).items() if key != tenant} if value else {}
    except ValueError:
        return {}


def _same_instances(run: Path, name: str) -> bool:
    before, after = _read(run, "start-instances"), _read(run, f"{name}-instances")
    return bool(before and after) and not before["failed"] and not after["failed"] and before["instances"] == after["instances"]


def _all_loaded(run: Path, stage: str, config: dict, revision: int | None) -> bool:
    """Every container the stage's instance read found running reports the revision as loaded, without a failure."""
    read = _read(run, f"{stage}-instances") or {}
    running = {tuple(key.split("/", 1)) for key in read.get("instances", {})}
    return bool(running) and running <= set(config["instances"]) and all(config["instances"][key].get("revision") == revision and not config["instances"][key].get("failure") for key in running)


def _idle_before(run: Path, stage: str) -> bool:
    """The last open-audit read before the write found none, at most 10 minutes before it."""
    at = (_read(run, f"{stage}-written") or {}).get("at")
    reads = [row for row in (_read(run, "idle") or []) if at and row["at"] <= at]
    return bool(reads) and reads[-1]["active"] == 0 and reads[-1]["jobs"] == 0 and at - reads[-1]["at"] <= 600


def _shown(config: dict) -> bool:
    """The configuration page shows the item's current value as stored."""
    value = config["items"].get(NAME, (None,))[0]
    return value is not None and " ".join(value.split()) in " ".join(config["page"].split())


def _entry(config: dict, revision: int | None) -> dict | None:
    return next((row for row in config["revisions"] if row["id"] == revision), None)


def check(run: Path, stage: str) -> None:
    start = _config(run, "start")
    tenant = (start["me"].get("identity") or {}).get("tenant_key")
    usage = _read(run, "start-usage") or {}
    T = usage.get("total")
    quotas0 = _quotas(run, "start") or {}
    verdict: dict = {"stage": stage, "statuses_ok": all(status == 200 for status in start["statuses"])}
    if stage == "start":
        until = start["may_change_until"]
        verdict |= {
            "revision": start["revision"],
            "sign_in_over_30_minutes": until is None or datetime.fromisoformat(until).timestamp() < start["at"],
            "own_entry_equals_usage_total": T is not None and _own(start["items"], tenant) == T,
            "usage_total": T,
            "overview_has_own": quotas0.get(tenant) == T,
            "all_loaded_current": _all_loaded(run, "start", start, start["revision"]),
            "instances_read": bool(_read(run, "start-instances")) and not _read(run, "start-instances")["failed"],
            "idle_now": bool(_read(run, "idle")) and _read(run, "idle")[-1]["active"] == 0 and _read(run, "idle")[-1]["jobs"] == 0,
        }
    elif stage == "step1":
        now, page = _config(run, "step1"), _read(run, "step1-usage") or {}
        shown = _read(run, "step1-config") or {}
        verdict |= {
            "idle_before_write": _idle_before(run, "step1"),
            "asked_to_sign_in": shown.get("asked_to_sign_in") is True,
            "revision_unchanged": now["revision"] == start["revision"],
            "usage_total_unchanged": page.get("total") == T,
        }
    elif stage == "pre3":
        now, step2 = _config(run, "pre3"), _config(run, "step2")
        verdict |= {"still_step2_revision": now["revision"] == step2["revision"]}
    elif stage in ("step2", "step3"):
        now, page = _config(run, stage), _read(run, f"{stage}-usage") or {}
        want = T + 1 if stage == "step2" else T
        before = T if stage == "step2" else (T + 1 if T is not None else None)
        entry = _entry(now, now["revision"]) or {}
        changes = entry.get("changes", [])
        change = changes[0] if len(changes) == 1 else {}

        def own(value):
            try:
                return json.loads(value).get(tenant) if value else None
            except ValueError:
                return None

        quotas = _quotas(run, stage) or {}
        others_same = bool(quotas) and all(quotas.get(key) == amount for key, amount in quotas0.items() if key != tenant)
        rest = {name: value for name, value in now["items"].items() if name != NAME} == {name: value for name, value in start["items"].items() if name != NAME}
        written = _read(run, f"{stage}-written") or {}
        verdict |= {
            "revision": now["revision"],
            "new_revision": now["revision"] is not None and now["revision"] > (start["revision"] or 0),
            "author_is_me": entry.get("author") == start["me"].get("display_name") and not entry.get("imported"),
            "only_this_item": len(changes) == 1 and change.get("name") == NAME,
            "before_after": own(change.get("before")) == before and own(change.get("after")) == want,
            "reverted_to_start": (entry.get("reverted_to") is None) if stage == "step2" else entry.get("reverted_to") == start["revision"],
            "idle_before_write": _idle_before(run, stage),
            "config_page_value": _own(now["items"], tenant) == want and _others(now["items"], tenant) == _others(start["items"], tenant) and _shown(now),
            "usage_total": page.get("total") == want,
            "overview_own": quotas.get(tenant) == want,
            "other_enterprises_unchanged": others_same,
            "rest_of_config_unchanged": rest,
            "all_loaded_new": _all_loaded(run, stage, now, now["revision"]),
            "instances_unchanged": _same_instances(run, stage),
            "within_5_minutes": bool(written) and max(now["at"], page.get("captured_at", 0)) - written.get("at", 0) <= WINDOW,
            "seconds_to_effect": round(max(now["at"], page.get("captured_at", 0)) - written.get("at", 0)) if written else None,
        }
        if stage == "step3":
            verdict["whole_config_as_at_start"] = now["items"] == start["items"] and quotas == quotas0
    elif stage == "end":
        now = _config(run, "end")
        page = _read(run, "end-usage") or {}
        verdict |= {
            "whole_config_as_at_start": now["items"] == start["items"],
            "quotas_as_at_start": _quotas(run, "step3") == quotas0,
            "usage_total": page.get("total") == T,
            "all_loaded_current": _all_loaded(run, "step3", now, now["revision"]),
            "tested_commit_still_deployed": all(o3._identity(json.loads((run / "run.json").read_text())["commit"])[key] for key in ("version_matches", "manifest_build_matches", "pods_match")),
            "revisions_since_start": [row["id"] for row in now["revisions"] if row["id"] > (start["revision"] or 0)].__len__(),
            "all_since_start_mine": all(row.get("author") == start["me"].get("display_name") for row in now["revisions"] if row["id"] > (start["revision"] or 0)),
        }
    if stage == "end":
        # O4 is proven only when every stage's check held and neither change log showed plaintext.
        stages = [verdict] + [_read(run, f"check-{name}") for name in ("start", "step1", "step2", "pre3", "step3")]
        leaks = [_read(run, f"leak-{name}") for name in ("step2", "step3")]
        held = all(row and all(value is not False and value is not None for value in row.values()) for row in stages)
        verdict["O4"] = "证明了" if held and all(row and row["checked"] == 2 and row["hits"] == 0 for row in leaks) else "没证明"
    _write(run / f"check-{stage}.json", verdict)
    print(json.dumps(verdict, ensure_ascii=False, sort_keys=True))


def written(run: Path, stage: str) -> None:
    """Note when the operator's refused save (step1), save (step2) or revert (step3) went through."""
    _write(run / f"{stage}-written.json", {"at": time.time()})
    print("noted")


def leak(run: Path, name: str) -> None:
    data = _read(run, f"{name}-config")
    if not data:
        sys.exit(f"take {name}-config first")
    text = data["revisions"]["body"] + "\n" + data["current"]["body"]
    deployments, configmaps, _ = o3._live()
    names, from_secret = o3._injected(deployments, configmaps)
    # The check reads secret values from the containers' injected environment: every secret set in the configuration
    # must be injected there, or the check would pass without looking for it (as once the deployment stops injecting them).
    current = json.loads(data["current"]["body"]) if data["current"]["status"] == 200 else {}
    unseen = {item["name"] for item in current.get("items", []) if item.get("secret") and item.get("set")} - from_secret
    if not current or unseen:
        _write(run / f"leak-{name}.json", {"checked": 0, "hits": 0, "unseen_secrets": len(unseen)})
        print(json.dumps({"plaintext_checked_in": 0, "unseen_secrets": len(unseen)}))
        return
    hits = checked = 0
    for target in ("api", "worker"):
        pod = next((p for p, c in sorted(o3._running()) if c == target), None)
        if pod is None:
            continue
        payload = {"secrets": sorted(from_secret), "values": sorted(n for n in names.get(target, set()) if n not in from_secret), "allowed": [], "text": text}
        done = o3._kubectl("exec", "-i", pod, "-c", target, "--", "python", "-c", o3.LEAK, stdin=json.dumps(payload), timeout=60)
        try:
            answer = json.loads(done.stdout)
        except ValueError:
            answer = {}
        checked += bool(answer.get("ok"))
        hits += answer.get("hits", 0)
    _write(run / f"leak-{name}.json", {"checked": checked, "hits": hits})
    print(json.dumps({"plaintext_checked_in": checked, "plaintext_hits": hits}))


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("init")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("--commit", required=True)
    sub.add_parser("idle").add_argument("--run", type=Path, required=True)
    one = sub.add_parser("instances")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("--name", required=True)
    sub.add_parser("snippet").add_argument("--step", choices=sorted(SNIPPETS), required=True)
    one = sub.add_parser("take")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("--name", required=True)
    one.add_argument("answer", type=Path)
    one = sub.add_parser("written")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("--stage", choices=("step1", "step2", "step3"), required=True)
    one = sub.add_parser("check")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("--stage", choices=("start", "step1", "step2", "pre3", "step3", "end"), required=True)
    one = sub.add_parser("leak")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("--name", required=True)
    sub.add_parser("clean").add_argument("--run", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "init":
        init(args.run, args.commit)
    elif args.command == "idle":
        idle(args.run)
    elif args.command == "instances":
        instances(args.run, args.name)
    elif args.command == "snippet":
        print(SNIPPETS[args.step].strip())
    elif args.command == "take":
        take(args.run, args.name, args.answer)
    elif args.command == "written":
        written(args.run, args.stage)
    elif args.command == "check":
        check(args.run, args.stage)
    elif args.command == "leak":
        leak(args.run, args.name)
    else:
        shutil.rmtree(args.run)
        print("cleaned")


if __name__ == "__main__":
    main()
