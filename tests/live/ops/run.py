"""Runner of the /ops live acceptance (apps/web/README.md「运营后台验收」O1, O1b); not part of CI.

Run only after the tested commit is deployed and the owner has approved this one run. The page scripts are loaded from
this repository on GitHub at the commit that holds them (it must be pushed) and checked against their SHA-256.
One run, in order (DIR is a new folder; JS means: run what `snippet` prints with the browser tool's javascript call):

    run.py init --run DIR --commit TESTED     # run folder (0700), one-off HMAC key, the scripts' commit and digests
    run.py pre --run DIR                      # version and every pod's image; contract tests on TESTED; API pod headroom
    run.py name --run DIR < name              # the enterprise name the operator sees in Feishu, kept as its HMAC
    (tab A) open https://ppap.icoastline.com/ops/runtime-config.json; JS first -> run.py own --run DIR <the answer>
    run.py ref --run DIR --mode A
    (tab A) front it; one batch: navigate to https://ppap.icoastline.com/ops, then JS overview; while the answer is
            'paused', call `await window.__opsLive.run('overview')` again
    run.py ref --run DIR --mode C; (tab A) JS own; (tab B, new, in the background) open /usage, JS usage; run.py ref D
    run.py ref --run DIR --mode E; (tab A) front it, JS foreign; run.py ref --run DIR --mode F
    run.py ref --run DIR --mode B
    (tab A) `await window.__opsLive.dump(NAME)` for overview, own, foreign and page-state; (tab B)
            `await window.__opsLiveUsageDump()`: each answer is long, so the browser tool keeps it in a file;
            run.py take --run DIR NAME <that file> (NAME usage for tab B)
    run.py post --run DIR
    run.py compare --run DIR                  # verdicts and the evidence to record, without names or keys
    run.py clean --run DIR                    # once the verdicts are recorded

No step is repeated: a failed step stops what depends on it and the run records it. Nothing prints names or keys.
The contract tests need the schema database of tests/README.md「Schema」.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
NAMESPACE = "ppap-test"
SITE = "https://ppap.icoastline.com"
VERSION_URL = f"{SITE}/ppap/version"
RAW = "https://raw.githubusercontent.com/ppap-agent/ppap/{commit}/tests/live/ops/{name}"
MODES = ("A", "B", "C", "D", "E", "F")
PAGE_RESULTS = ("overview", "own", "foreign", "page-state", "usage")
HEADROOM = 256 * 2**20
SPARE = 128 * 2**20
# The contract tests the Stories leave their preconditions to (apps/web/README.md「运营后台验收」), run on the tested
# commit's code with these files as the scripts' commit has them.
TEST_FILES = ("apps/api/tests/test_ops_usage.py", "tests/schema/test_audit_bindings.py")
CONTRACT_TESTS = (
    "apps/api/tests/test_ops_usage.py::test_only_a_platform_operators_own_web_sign_in_reads_the_overview",
    "apps/api/tests/test_ops_usage.py::test_delegated_and_card_calls_are_refused_even_for_an_operator",
    "apps/api/tests/test_ops_usage.py::test_only_the_usage_overview_crosses_enterprises",
    "apps/api/tests/test_ops_usage.py::test_every_enterprise_is_listed_with_legacy_and_its_feishu_name",
    "apps/api/tests/test_ops_usage.py::test_an_unreadable_legacy_is_said_and_current_figures_still_show",
    "apps/api/tests/test_ops_usage.py::test_one_enterprise_lists_its_legacy_records_in_beijing_time",
    "tests/schema/test_audit_bindings.py::UsageAcceptanceTests::test_operator_overview_states_each_enterprise_as_its_own_usage_page",
    "tests/schema/test_audit_bindings.py::UsageAcceptanceTests::test_operator_states_follow_each_settlement_as_the_usage_page_does",
    "tests/schema/test_audit_bindings.py::UsageAcceptanceTests::test_an_operator_of_another_enterprise_sees_initiators_named_as_their_own_enterprise_names_them",
)
PODS = {"ppap-current-api-": {"api": "current-app"}, "ppap-current-worker-": {"worker": "current-app", "deep": "current-deep"}, "ppap-current-web-": {"web": "current-web"}}


def _write(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1))
    path.chmod(0o600)


def _read(path: Path):
    return json.loads(path.read_text()) if path.exists() else None


def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, check=check)


def _kubectl(*args: str, stdin: str | None = None, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["kubectl", "-n", NAMESPACE, *args], input=stdin, capture_output=True, text=True, timeout=timeout)


def _bytes(quantity: str) -> int:
    units = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "K": 10**3, "M": 10**6, "G": 10**9}
    match = re.fullmatch(r"(\d+)([KMG]i?)?", quantity.strip())
    if not match:
        raise ValueError("quantity")
    return int(match.group(1)) * units.get(match.group(2) or "", 1)


def _deployed(commit: str) -> dict:
    """Whether the public version and every pod of the three deployments run the tested commit's build."""
    with urllib.request.urlopen(VERSION_URL, timeout=15) as response:
        version = json.load(response).get("git_sha")
    # The deployment record is the latest one on main, written after the tested commit was deployed.
    _git("fetch", "-q", "origin", "main")
    manifest = _git("show", "origin/main:deploy/tke/current.yaml").stdout.decode()
    build = re.search(r"PPAP_BUILD_SHA:\s*\"?([0-9a-f]{40})", manifest)
    images = {name: sorted(set(re.findall(rf"\S*/{name}@sha256:[0-9a-f]{{64}}", manifest))) for name in ("current-app", "current-deep", "current-web")}
    pods = json.loads(_kubectl("get", "pods", "-o", "json").stdout)["items"]
    checked, mismatched = 0, 0
    for pod in pods:
        name = pod["metadata"]["name"]
        expected = next((containers for prefix, containers in PODS.items() if name.startswith(prefix)), None)
        if expected is None:
            continue
        for container in pod["spec"]["containers"]:
            if container["name"] in expected:
                checked += 1
                mismatched += images[expected[container["name"]]] != [container["image"]]
    return {
        "version_matches": version == commit,
        "manifest_build_matches": bool(build) and build.group(1) == commit,
        "pods_checked": checked,
        "pods_match": checked > 0 and mismatched == 0 and all(len(value) == 1 for value in images.values()),
    }


def _headroom(pod: str) -> int:
    """The api container's memory limit less what it uses now."""
    top = _kubectl("top", "pod", pod, "--containers", "--no-headers")
    used = next(_bytes(line.split()[3]) for line in top.stdout.splitlines() if line.split()[1] == "api")
    spec = json.loads(_kubectl("get", "pod", pod, "-o", "json").stdout)
    limit = next(_bytes(c["resources"]["limits"]["memory"]) for c in spec["spec"]["containers"] if c["name"] == "api")
    return limit - used


def init(run: Path, commit: str) -> None:
    scripts = _git("rev-parse", "HEAD").stdout.decode().strip()
    _git("fetch", "-q", "origin", "main")
    if _git("merge-base", "--is-ancestor", scripts, "origin/main", check=False).returncode != 0:
        sys.exit("push the scripts' commit first: the page loads them from GitHub")
    if _git("diff", "--quiet", "HEAD", "--", "tests/live/ops", check=False).returncode != 0:
        sys.exit("commit tests/live/ops first: the run uses the scripts as committed")
    digests = {name: hashlib.sha256(_git("show", f"{scripts}:tests/live/ops/{name}").stdout).hexdigest() for name in ("capture.js", "usage-own.js")}
    run.mkdir(mode=0o700, parents=True, exist_ok=False)
    (run / "key").write_text(secrets.token_hex(32))
    (run / "key").chmod(0o600)
    _write(run / "run.json", {"commit": commit, "scripts": scripts, "digests": digests})
    print("ready")


def _contract_tests(run: Path, commit: str, scripts: str) -> dict:
    """The contract tests on the tested commit's code, with the test files as the scripts' commit has them."""
    tree = run / "tested"
    _git("worktree", "add", "--detach", "-q", str(tree), commit)
    try:
        for name in TEST_FILES:
            (tree / name).write_bytes(_git("show", f"{scripts}:{name}").stdout)
        sources = [tree / "apps/api/src", tree / "apps/worker/src", *sorted((tree / "packages").glob("*/src"))]
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(str(path) for path in sources)}
        python = str(ROOT / ".venv/bin/python")
        where = subprocess.run([python, "-c", "import api, product; print(api.__file__); print(product.__file__)"], cwd=tree, env=env, capture_output=True, text=True)
        tests = subprocess.run([python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rA", *CONTRACT_TESTS], cwd=tree, env=env, capture_output=True, text=True, timeout=1800)
    finally:
        _git("worktree", "remove", "--force", str(tree), check=False)
    passed = {line.split()[1] for line in tests.stdout.splitlines() if line.startswith("PASSED ")}
    on_tested = bool(where.stdout) and all(line.startswith(str(tree)) for line in where.stdout.splitlines())
    each = {node: node in passed for node in CONTRACT_TESTS}
    return {"contract_tests": each, "contract_tests_on_tested_code": on_tested, "contract_tests_pass": on_tested and tests.returncode == 0 and all(each.values()) and "SKIPPED" not in tests.stdout}


def pre(run: Path) -> None:
    config = _read(run / "run.json")
    result = _deployed(config["commit"])
    result["scripts_unchanged"] = _git("diff", "--quiet", config["scripts"], "--", "tests/live/ops", check=False).returncode == 0
    result |= _contract_tests(run, config["commit"], config["scripts"])
    pods = json.loads(_kubectl("get", "pods", "-o", "json").stdout)["items"]
    api = sorted(p["metadata"]["name"] for p in pods if p["metadata"]["name"].startswith("ppap-current-api-") and p["status"].get("phase") == "Running")
    result["pod"] = api[0] if api else None
    result["headroom_ok"] = bool(api) and _headroom(api[0]) >= HEADROOM
    result["at"] = time.time()
    _write(run / "pre.json", result)
    keys = ("version_matches", "manifest_build_matches", "pods_match", "scripts_unchanged", "contract_tests_pass", "headroom_ok")
    print(json.dumps({key: result[key] for key in (*keys, "pods_checked", "contract_tests_on_tested_code")}, sort_keys=True))
    print("may start" if all(result[key] for key in keys) else "do not start")


def _pick(run: Path) -> dict:
    return ((_read(run / "A.json") or {}).get("output") or {}).get("pick") or {}


def ref(run: Path, mode: str) -> None:
    path = run / f"{mode}.json"
    if path.exists():
        sys.exit(f"{mode} already started once; a run never repeats a step")
    prior = _read(run / "pre.json")
    own = (run / "own").read_text().strip() if (run / "own").exists() else None
    if not prior or not own:
        sys.exit("pre and own first")
    pick = _pick(run) if mode != "A" else None
    if mode in ("E", "F") and not (pick or {}).get("foreign"):
        sys.exit("no other enterprise was chosen; E and F do not run")
    pod = prior["pod"]
    headroom = _headroom(pod)
    if headroom < HEADROOM:
        _write(path, {"started": None, "ended": None, "output": {"ok": False, "stage": "headroom", "error": "too_little_memory"}})
        sys.exit("too little memory headroom; this step is not proven")
    config = {"key": (run / "key").read_text().strip(), "mode": mode, "own": own, "pick": pick, "legacy": mode in ("A", "B"), "memory_bytes": headroom - SPARE}
    script = f"CONFIG = {config!r}\n" + _git("show", f"{_read(run / 'run.json')['scripts']}:tests/live/ops/reference.py").stdout.decode()
    started = time.time()
    # Written before the exec: whatever happens next, this step has been spent.
    _write(path, {"started": started, "ended": None, "pod": pod, "output": {"ok": False, "stage": "runner", "error": "incomplete"}})
    try:
        done = _kubectl("exec", "-i", pod, "-c", "api", "--", "python", "-I", "-B", "-", stdin=script, timeout=900)
        output = json.loads(done.stdout) if done.returncode == 0 and done.stdout.strip().startswith("{") else {"ok": False, "stage": "exec", "error": f"exit_{done.returncode}"}
    except subprocess.TimeoutExpired:
        output = {"ok": False, "stage": "exec", "error": "timeout"}
    except Exception as exc:  # noqa: BLE001 - recorded, never retried
        output = {"ok": False, "stage": "runner", "error": type(exc).__name__}
    ended = time.time()
    _write(path, {"started": started, "ended": ended, "pod": pod, "output": output})
    print(json.dumps({"mode": mode, "ok": output.get("ok"), "stage": output.get("stage"), "error": output.get("error"), "seconds": round(ended - started, 1)}))


def snippet(run: Path, step: str) -> str:
    """The JavaScript for one browser step, given once: a second request is refused, so no stage can be run again in a
    new page load. It holds the run's key and the plan, never a name."""
    if step not in ("first", "overview", "own", "foreign", "usage"):
        sys.exit("unknown step")
    given = run / "snippets.json"
    steps = _read(given) or {}
    if step in steps:
        sys.exit(f"the {step} step was given once already; a run never repeats a step")
    _write(given, {**steps, step: time.time()})
    config = _read(run / "run.json")
    key = (run / "key").read_text().strip()
    pick = _pick(run)
    load = "const sha = async t => [...new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(t)))].map(v => v.toString(16).padStart(2, '0')).join('');"
    if step == "first":
        url = RAW.format(commit=config["scripts"], name="capture.js")
        return (
            f"{load} const code = await (await fetch('{url}', {{cache: 'no-store'}})).text();"
            f" if (await sha(code) !== '{config['digests']['capture.js']}') throw new Error('capture.js differs');"
            " sessionStorage.setItem('ops-live-capture', code);"
            " const runtime = await (await fetch('/ops/runtime-config.json')).json();"
            " const me = await (await fetch(String(runtime.api_url).replace(/\\/$/, '') + '/me', {credentials: 'include'})).json();"
            f" const k = await crypto.subtle.importKey('raw', new Uint8Array('{key}'.match(/../g).map(p => parseInt(p, 16))), {{name: 'HMAC', hash: 'SHA-256'}}, false, ['sign']);"
            " const tenant = me?.identity?.tenant_key; if (!tenant) throw new Error('not signed in');"
            " [...new Uint8Array(await crypto.subtle.sign('HMAC', k, new TextEncoder().encode(tenant)))].slice(0, 8).map(v => v.toString(16).padStart(2, '0')).join('')"
        )
    if step == "overview":
        plan = {"foreign": (pick.get("foreign") or {}).get("enterprise"), "legacy": pick.get("legacy")}
        return (
            f"{load} const code = sessionStorage.getItem('ops-live-capture'); sessionStorage.removeItem('ops-live-capture');"
            f" if (!code || await sha(code) !== '{config['digests']['capture.js']}') throw new Error('capture.js differs');"
            f" window.__opsLiveKey = '{key}'; (0, eval)(code);"
            f" await window.__opsLive.run('overview', {json.dumps(plan)})"
        )
    if step == "own":
        return f"await window.__opsLive.run('own', {json.dumps({'legacy': pick.get('legacy')})})"
    if step == "foreign":
        foreign = pick.get("foreign")
        if not foreign:
            sys.exit("no other enterprise was chosen; this step does not run")
        return f"await window.__opsLive.run('foreign', {json.dumps({'foreign': foreign['enterprise'], 'initiator': foreign['initiator'], 'legacy': pick.get('legacy')})})"
    if step == "usage":
        url = RAW.format(commit=config["scripts"], name="usage-own.js")
        return (
            f"{load} const code = await (await fetch('{url}', {{cache: 'no-store'}})).text();"
            f" if (await sha(code) !== '{config['digests']['usage-own.js']}') throw new Error('usage-own.js differs');"
            " (0, eval)(code); await window.__opsLiveUsage.done"
        )
    sys.exit("unknown step")


def take(run: Path, name: str, answer: Path) -> None:
    """Keep one page result from the file the browser tool saved its long answer in; that file is removed."""
    if name not in PAGE_RESULTS:
        sys.exit("take names one page result")
    content = json.loads(answer.read_text())
    value = json.loads(json.loads(content[0]["text"]))
    if hashlib.sha256(value["text"].encode()).hexdigest() != value["sha256"]:
        sys.exit("the saved answer does not match its digest")
    (run / f"{name}.json").write_text(value["text"])
    (run / f"{name}.json").chmod(0o600)
    answer.unlink()
    print("kept")


def post(run: Path) -> None:
    commit = _read(run / "run.json")["commit"]
    result = _deployed(commit)
    result["at"] = time.time()
    _write(run / "post.json", result)
    print(json.dumps(result, sort_keys=True))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("init", "pre", "own", "name", "ref", "snippet", "take", "post", "compare", "clean"))
    parser.add_argument("value", nargs="?")
    parser.add_argument("answer", nargs="?", type=Path)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--commit")
    parser.add_argument("--mode", choices=MODES)
    args = parser.parse_args()
    run = args.run.resolve()
    if args.command == "init":
        init(run, args.commit or sys.exit("--commit"))
    elif args.command == "pre":
        pre(run)
    elif args.command == "own":
        if not re.fullmatch(r"[0-9a-f]{16}", args.value or ""):
            sys.exit("own takes the page's HMAC of the operator's enterprise")
        (run / "own").write_text(args.value)
    elif args.command == "name":
        name = sys.stdin.read().strip()
        _write(run / "name.json", {"name": hmac.new(bytes.fromhex((run / "key").read_text().strip()), name.encode(), hashlib.sha256).hexdigest()[:16]})
        print("kept")
    elif args.command == "ref":
        ref(run, args.mode or sys.exit("--mode"))
    elif args.command == "snippet":
        print(snippet(run, args.value or sys.exit("snippet takes a step")))
    elif args.command == "take":
        take(run, args.value or sys.exit("take NAME FILE"), args.answer or sys.exit("take NAME FILE"))
    elif args.command == "post":
        post(run)
    elif args.command == "compare":
        from compare import compare  # noqa: PLC0415 - beside this file

        compare(run)
    elif args.command == "clean":
        shutil.rmtree(run)
        print("removed")


if __name__ == "__main__":
    sys.path.insert(0, str(HERE))
    os.umask(0o077)
    main()
