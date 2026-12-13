"""Runner of the /ops live acceptance (apps/web/README.md「运营后台验收」O1, O1b); not part of CI.

Run only after the tested commit is deployed and the owner has approved this one run. One run, in order:

    run.py init --run DIR --commit SHA        # run folder (0700) and a one-off HMAC key
    run.py pre --run DIR                      # version, every pod's image, contract tests, one API pod and its headroom
                                              # (the contract tests need the schema database of tests/README.md「Schema」)
    run.py name --run DIR < name              # the enterprise name the operator sees in Feishu, kept as its HMAC
    (page) inject capture.js into the signed-in /ops tab, no reload; run.py own --run DIR <__opsLive.ownMac>
    run.py ref --run DIR --mode A
    (page) reload /ops and inject capture.js in one batch, start 'overview'; take 'overview'
    run.py ref --run DIR --mode C; (page) 'own', take 'own'; /usage tab with usage-own.js, take 'usage'; ref D
    run.py ref --run DIR --mode E; (page) 'foreign', take 'foreign' and 'page-state'; ref F
    run.py ref --run DIR --mode B
    run.py post --run DIR
    run.py compare --run DIR                  # verdicts and the evidence to record, without names or keys
    run.py clean --run DIR                    # once the verdicts are recorded

No step is repeated: a failed step stops what depends on it. Everything stays in DIR; nothing prints names or keys.
A page cannot send to this machine, so each page result comes back as the text `__opsLive.dump(name)` returns: write
it to DIR/<name>.json exactly, then `run.py take --run DIR <name> <sha256>`. A wrong copy is caught there and copied
again from the page; the page is not read again.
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
VERSION_URL = "https://ppap.icoastline.com/ppap/version"
MODES = ("A", "B", "C", "D", "E", "F")
HEADROOM = 256 * 2**20
SPARE = 128 * 2**20
# The contract tests the Stories leave their preconditions to (apps/web/README.md「运营后台验收」).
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
# Product code the contract tests exercise; HEAD may add only tests or deploy pins beyond the tested commit.
PRODUCT_PATHS = ("apps/api/src", "apps/web/src", "packages", "migrations", "deploy/tke/edition-proxy.conf", "pyproject.toml", "uv.lock")
PODS = {"ppap-current-api-": {"api": "current-app"}, "ppap-current-worker-": {"worker": "current-app", "deep": "current-deep"}, "ppap-current-web-": {"web": "current-web"}}


def _write(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1))
    path.chmod(0o600)


def _read(path: Path):
    return json.loads(path.read_text()) if path.exists() else None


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
    manifest = (ROOT / "deploy/tke/current.yaml").read_text()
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
    run.mkdir(mode=0o700, parents=True, exist_ok=False)
    (run / "key").write_text(secrets.token_hex(32))
    (run / "key").chmod(0o600)
    _write(run / "run.json", {"commit": commit})
    print("ready")


def pre(run: Path) -> None:
    commit = _read(run / "run.json")["commit"]
    result = _deployed(commit)
    head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    same = subprocess.run(["git", "-C", str(ROOT), "diff", "--quiet", commit, "HEAD", "--", *PRODUCT_PATHS]).returncode == 0
    clean = subprocess.run(["git", "-C", str(ROOT), "diff", "--quiet", "HEAD", "--", *PRODUCT_PATHS, "apps/api/tests", "tests/schema"]).returncode == 0
    result["product_code_same_as_tested"] = same and clean
    result["tests_at"] = head
    tests = subprocess.run(["uv", "run", "--no-sync", "pytest", "-q", "-p", "no:cacheprovider", "-rA", *CONTRACT_TESTS], cwd=ROOT, capture_output=True, text=True, timeout=1800)
    passed = {line.split()[1] for line in tests.stdout.splitlines() if line.startswith("PASSED ")}
    result["contract_tests"] = {node: node in passed for node in CONTRACT_TESTS}
    result["contract_tests_pass"] = all(result["contract_tests"].values()) and "SKIPPED" not in tests.stdout
    pods = json.loads(_kubectl("get", "pods", "-o", "json").stdout)["items"]
    api = sorted(p["metadata"]["name"] for p in pods if p["metadata"]["name"].startswith("ppap-current-api-") and p["status"].get("phase") == "Running")
    result["pod"] = api[0] if api else None
    result["headroom_ok"] = bool(api) and _headroom(api[0]) >= HEADROOM
    result["at"] = time.time()
    _write(run / "pre.json", result)
    ready = (
        result["version_matches"] and result["manifest_build_matches"] and result["pods_match"] and result["product_code_same_as_tested"] and result["contract_tests_pass"] and result["headroom_ok"]
    )
    print(json.dumps({key: value for key, value in result.items() if key not in ("contract_tests", "pod")}, sort_keys=True))
    print("may start" if ready else "do not start")


def ref(run: Path, mode: str) -> None:
    if (run / f"{mode}.json").exists():
        sys.exit(f"{mode} already ran; a run never repeats a step")
    prior = _read(run / "pre.json")
    own = (run / "own").read_text().strip() if (run / "own").exists() else None
    if not prior or not own:
        sys.exit("pre and own first")
    pod = prior["pod"]
    headroom = _headroom(pod)
    if headroom < HEADROOM:
        _write(run / f"{mode}.json", {"started": None, "ended": None, "output": {"ok": False, "stage": "headroom", "error": "too_little_memory"}})
        sys.exit("too little memory headroom; this step is not proven")
    pick = (_read(run / "A.json") or {}).get("output", {}).get("pick")
    config = {"key": (run / "key").read_text().strip(), "mode": mode, "own": own, "pick": pick, "legacy": mode in ("A", "B"), "memory_bytes": headroom - SPARE}
    script = f"CONFIG = {config!r}\n" + (HERE / "reference.py").read_text()
    started = time.time()
    try:
        done = _kubectl("exec", "-i", pod, "-c", "api", "--", "python", "-I", "-B", "-", stdin=script, timeout=900)
        output = json.loads(done.stdout) if done.returncode == 0 and done.stdout.strip().startswith("{") else {"ok": False, "stage": "exec", "error": f"exit_{done.returncode}"}
    except subprocess.TimeoutExpired:
        output = {"ok": False, "stage": "exec", "error": "timeout"}
    ended = time.time()
    _write(run / f"{mode}.json", {"started": started, "ended": ended, "pod": pod, "output": output})
    print(json.dumps({"mode": mode, "ok": output.get("ok"), "stage": output.get("stage"), "error": output.get("error"), "seconds": round(ended - started, 1)}))


def post(run: Path) -> None:
    commit = _read(run / "run.json")["commit"]
    result = _deployed(commit)
    result["at"] = time.time()
    _write(run / "post.json", result)
    print(json.dumps(result, sort_keys=True))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("init", "pre", "own", "name", "ref", "take", "post", "compare", "clean"))
    parser.add_argument("value", nargs="?")
    parser.add_argument("digest", nargs="?")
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
    elif args.command == "take":
        if args.value not in ("overview", "own", "usage", "foreign", "page-state"):
            sys.exit("take names one page result")
        path = run / f"{args.value}.json"
        if hashlib.sha256(path.read_bytes()).hexdigest() != args.digest:
            path.rename(run / f"{args.value}.wrong")
            sys.exit("the copy differs from the page; copy it again")
        path.chmod(0o600)
        print("kept")
    elif args.command == "ref":
        ref(run, args.mode or sys.exit("--mode"))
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
