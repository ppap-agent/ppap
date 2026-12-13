"""Runner of the /ops configuration live acceptance O3 (apps/web/README.md「运营后台验收」); not part of CI.

Run once, right after the release that brings the configuration store is deployed and imported revision 1, before
anyone changes configuration in the back office and before the deployment manifest is trimmed. The owner approves
the run. Nothing is written to the cluster; containers are only read with short `exec` runs of the code below.

    (before deploying) kubectl -n ppap-test get secret ppap-current -o jsonpath='{.metadata.resourceVersion}'
    config.py snapshot --run DIR --commit TESTED --before BASE --secret-version V
                     # DIR new; TESTED: the deployed commit; BASE: the last commit deployed before it; V: read above.
                     # Checks TESTED is what every pod runs and the deployment is the release's, runs the Story's
                     # contract tests on it, then reads each container once. Commit this file first.
    (browser) the operator is signed in; open https://ppap.icoastline.com/ops/config, run what `config.py snippet`
              prints with the browser tool's javascript call; its answer is long, so the tool keeps it in a file
    config.py take --run DIR FILE
    config.py compare --run DIR                  # verdicts and the evidence to record: counts and booleans only
    config.py clean --run DIR                    # once the verdicts are recorded

The snapshot holds non-secret values and fingerprints in DIR (0700, files 0600) until `clean`; nothing printed holds a
value, a name of a person or a key.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
NAMESPACE = "ppap-test"
SERVICES = {"ppap-current-api": ("api",), "ppap-current-worker": ("worker", "deep")}
# The contract tests O3's proof plan leaves its preconditions to, run on the tested commit.
TEST_FILES = ("apps/api/tests/test_ops_config.py",)
CONTRACT_TESTS = (
    "apps/api/tests/test_ops_config.py::test_every_config_route_is_for_an_operators_own_web_sign_in",
    "apps/api/tests/test_ops_config.py::test_the_first_revision_is_the_deployment_by_container_names_and_shows_no_secret",
    "apps/api/tests/test_ops_config.py::test_a_change_needs_a_recent_sign_in_the_current_revision_and_a_confirmed_secret",
    "apps/api/tests/test_ops_config.py::test_a_failed_model_check_saves_nothing",
    "apps/api/tests/test_ops_config.py::test_a_running_process_loads_the_new_revision_in_place_without_falling_back",
    "apps/api/tests/test_ops_config.py::test_the_worker_role_never_reads_secrets_only_the_api_reads",
    "apps/api/tests/test_ops_config.py::test_every_injected_name_is_classified",
    "apps/api/tests/test_ops_usage.py::test_only_a_platform_operators_own_web_sign_in_reads_the_overview",
)
# The containers' own environment, read by a process of its own (not the service's loaded configuration): non-secret
# values, and secrets as fingerprints. A container short of memory is not read.
SNAPSHOT = r"""
import hashlib, json, os, sys
names = json.loads(sys.stdin.read())
def headroom():
    for cur, lim in (("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.max"), ("/sys/fs/cgroup/memory/memory.usage_in_bytes", "/sys/fs/cgroup/memory/memory.limit_in_bytes")):
        try:
            limit = open(lim).read().strip()
            return (1 << 30) if limit == "max" else int(limit) - int(open(cur).read())
        except OSError:
            pass
    return 1 << 30
if headroom() < 64 << 20:
    print(json.dumps({"ok": False, "error": "too_little_memory"})); sys.exit()
env = os.environ
print(json.dumps({"ok": True,
    "values": {n: env[n] for n in names["values"] if n in env},
    "fingerprints": {n: hashlib.sha256(env[n].encode()).hexdigest()[:12] for n in names["secrets"] if env.get(n)}}))
"""
# Whether any secret value, or a piece of 8 characters of one, appears in the text on stdin; a piece that also appears
# in a non-secret value of this container or in an operator's identity (both operator lists) is not counted. Only
# counts leave the container.
LEAK = r"""
import json, os, sys
data = json.loads(sys.stdin.read())
def headroom():
    for cur, lim in (("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.max"), ("/sys/fs/cgroup/memory/memory.usage_in_bytes", "/sys/fs/cgroup/memory/memory.limit_in_bytes")):
        try:
            limit = open(lim).read().strip()
            return (1 << 30) if limit == "max" else int(limit) - int(open(cur).read())
        except OSError:
            pass
    return 1 << 30
if headroom() < 64 << 20:
    print(json.dumps({"ok": False, "error": "too_little_memory"})); sys.exit()
env = os.environ
secrets = [env[n] for n in data["secrets"] if env.get(n)]
plain = [env[n] for n in data["values"] if env.get(n)] + [env.get("PPAP_PLATFORM_OPERATORS", "")] + data["allowed"]
text = data["text"]
def pieces(value):
    size = 8
    return {value} | {value[i:i + size] for i in range(0, max(0, len(value) - size + 1))}
hits = 0
for value in secrets:
    if any(piece in text and not any(piece in other for other in plain) for piece in pieces(value)):
        hits += 1
print(json.dumps({"ok": True, "secrets_checked": len(secrets), "hits": hits}))
"""


def _kubectl(*args: str, stdin: str | None = None, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["kubectl", "-n", NAMESPACE, *args], input=stdin, capture_output=True, text=True, timeout=timeout)


def _write(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1))
    path.chmod(0o600)


def _read(path: Path):
    return json.loads(path.read_text()) if path.exists() else None


def _expand(pattern: str) -> list[str]:
    match = re.search(r"\{([^}]*)\}", pattern)
    if not match:
        return [pattern]
    return [name for option in match.group(1).split(",") for name in _expand(pattern[: match.start()] + option + pattern[match.end() :])]


def _git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True).stdout


def _readme_classes(commit: str) -> dict[str, list[str]]:
    """The configuration name list as the tested commit's deploy/tke/README.md「配置与模型来源」states it."""
    text = _git("show", f"{commit}:deploy/tke/README.md")
    section = text[text.index("- **配置项名单**") : text.index("- **改动的限制**")]
    classes = {}
    for key, title in (("bootstrap", "**引导项**"), ("release", "**发布与运行环境信息**"), ("deprecated", "**废弃项**"), ("items", "**后台配置项**")):
        bullet = section[section.index(title) :].split("\n  - ", 1)[0]
        classes[key] = [name for pattern in re.findall(r"`([A-Z][A-Z0-9_{},*]+)`", bullet) for name in _expand(pattern)]
    return classes


def _matches(name: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


def _injected(deployments: list[dict], configmaps: dict[str, dict]) -> tuple[dict[str, set[str]], set[str]]:
    """Per container, the names its spec injects; and those taken from a Secret."""
    names: dict[str, set[str]] = {}
    from_secret: set[str] = set()
    for deployment in deployments:
        for container in deployment["spec"]["template"]["spec"]["containers"]:
            if container["name"] not in SERVICES.get(deployment["metadata"]["name"], ()):
                continue
            got = set()
            for entry in container.get("env", []):
                got.add(entry["name"])
                if "secretKeyRef" in (entry.get("valueFrom") or {}):
                    from_secret.add(entry["name"])
            for source in container.get("envFrom", []):
                if "configMapRef" in source:
                    got |= set(configmaps.get(source["configMapRef"]["name"], {}))
                if "secretRef" in source:
                    raise SystemExit("an envFrom secretRef cannot be listed without reading the Secret; stop")
            names[container["name"]] = got
    return names, from_secret


def _manifest(commit: str) -> tuple[list[dict], dict[str, dict]]:
    import yaml

    text = _git("show", f"{commit}:deploy/tke/current.yaml")
    docs = [doc for doc in yaml.safe_load_all(text) if doc]
    return [doc for doc in docs if doc["kind"] == "Deployment"], {doc["metadata"]["name"]: doc.get("data") or {} for doc in docs if doc["kind"] == "ConfigMap"}


def _live() -> tuple[list[dict], dict[str, dict], dict]:
    deployments = [json.loads(_kubectl("get", "deployment", name, "-o", "json").stdout) for name in SERVICES]
    configmaps = {}
    for deployment in deployments:
        for container in deployment["spec"]["template"]["spec"]["containers"]:
            for source in container.get("envFrom", []):
                if "configMapRef" in source and source["configMapRef"]["name"] not in configmaps:
                    found = json.loads(_kubectl("get", "configmap", source["configMapRef"]["name"], "-o", "json").stdout)
                    configmaps[found["metadata"]["name"]] = found.get("data") or {}
    # Versions only: the Secret's content is never read.
    versions = {
        "deployments": {d["metadata"]["name"]: d["metadata"]["generation"] for d in deployments},
        "configmaps": {name: json.loads(_kubectl("get", "configmap", name, "-o", "json").stdout)["metadata"]["resourceVersion"] for name in configmaps},
        "secret": _kubectl("get", "secret", "ppap-current", "-o", "jsonpath={.metadata.resourceVersion}").stdout.strip(),
    }
    return deployments, configmaps, versions


def _specs(deployments: list[dict]) -> dict[str, list]:
    """What each reading container's spec injects, as written: env entries and envFrom sources."""
    out = {}
    for deployment in deployments:
        for container in deployment["spec"]["template"]["spec"]["containers"]:
            if container["name"] in SERVICES.get(deployment["metadata"]["name"], ()):
                out[container["name"]] = [sorted(json.dumps(e, sort_keys=True) for e in container.get("env", [])), sorted(json.dumps(e, sort_keys=True) for e in container.get("envFrom", []))]
    return out


def _as_released(deployments: list[dict], configmaps: dict[str, dict]) -> bool:
    """Whether the live injection is the deployment record's: the latest current.yaml on main, written after the
    tested commit was deployed."""
    _git("fetch", "-q", "origin", "main")
    record, record_maps = _manifest("origin/main")
    return _specs(deployments) == _specs(record) and all(configmaps[name] == {k: str(v) for k, v in record_maps.get(name, {}).items()} for name in configmaps)


def _running() -> list[tuple[str, str]]:
    pods = json.loads(_kubectl("get", "pods", "-o", "json").stdout)["items"]
    out = []
    for pod in pods:
        app = (pod["metadata"].get("labels") or {}).get("k8s-app", "")
        if app not in SERVICES or pod["status"].get("phase") != "Running" or pod["metadata"].get("deletionTimestamp"):
            continue
        ready = {status["name"] for status in pod["status"].get("containerStatuses", []) if status.get("ready")}
        out += [(pod["metadata"]["name"], container) for container in SERVICES[app] if container in ready]
    return sorted(out)


def _identity(commit: str) -> dict:
    sys.path.insert(0, str(HERE))
    import run as o1  # the O1 runner's version and image check

    return o1._deployed(commit)


def _contracts(run: Path, commit: str) -> dict:
    sys.path.insert(0, str(HERE))
    import run as o1

    o1.TEST_FILES, o1.CONTRACT_TESTS = TEST_FILES + ("apps/api/tests/test_ops_usage.py",), CONTRACT_TESTS
    return o1._contract_tests(run, commit, commit)


def _script() -> str:
    """The committed revision of this file; an uncommitted change is refused."""
    if subprocess.run(["git", "-C", str(ROOT), "diff", "--quiet", "HEAD", "--", "tests/live/ops/config.py"]).returncode != 0:
        sys.exit("commit tests/live/ops/config.py first: the run uses it as committed")
    return _git("rev-parse", "HEAD:tests/live/ops/config.py").strip()


def snapshot(run: Path, commit: str, before: str, secret_version: str) -> None:
    script = _script()
    run.mkdir(mode=0o700, parents=True, exist_ok=False)
    identity = _identity(commit)
    if not (identity["version_matches"] and identity["manifest_build_matches"] and identity["pods_match"]):
        _write(run / "snapshot.json", {"identity": identity})
        sys.exit(json.dumps({"identity": identity, "start": False}))
    contracts = _contracts(run, commit)
    if not contracts["contract_tests_pass"]:
        _write(run / "snapshot.json", {"identity": identity, "contracts": contracts})
        sys.exit(json.dumps({"contract_tests_pass": False, "start": False}))
    classes = _readme_classes(commit)
    deployments, configmaps, versions = _live()
    as_released = _as_released(deployments, configmaps) and versions["secret"] == secret_version
    live_names, from_secret = _injected(deployments, configmaps)
    old_names, _ = _injected(*_manifest(before))
    every = set().union(*live_names.values())
    managed = sorted(n for n in every if not _matches(n, classes["bootstrap"] + classes["release"] + classes["deprecated"]))
    secrets = sorted(n for n in managed if n in from_secret)
    values = sorted(n for n in managed if n not in from_secret)
    # Every non-secret name a container's spec injects: a secret piece that also appears in one is not plaintext.
    plain = {container: sorted(n for n in names if n not in from_secret) for container, names in live_names.items()}
    reads, failed = {}, 0
    for pod, container in _running():
        answer = None
        for _attempt in range(3):  # a read that fails for a moment is taken again, at most twice
            done = _kubectl("exec", "-i", pod, "-c", container, "--", "python", "-c", SNAPSHOT, stdin=json.dumps({"values": values, "secrets": secrets}), timeout=60)
            try:
                answer = json.loads(done.stdout)
                break
            except ValueError:
                time.sleep(3)
        if not answer or not answer.get("ok"):
            failed += 1
            continue
        reads[f"{pod}/{container}"] = answer
    result = {
        "at": time.time(),
        "script": script,
        "commit": commit,
        "as_released": as_released,
        "plain": plain,
        "identity": identity,
        "contract_tests_pass": contracts["contract_tests_pass"],
        "versions": versions,
        "names_kept": all(old_names.get(c, set()) <= live_names.get(c, set()) for c in old_names),
        "managed": managed,
        "secrets": secrets,
        "from_secret": sorted(from_secret),
        "injected": {container: sorted(names) for container, names in live_names.items()},
        "readme_items": classes["items"],
        "readme_bootstrap": classes["bootstrap"],
        "reads": reads,
        "failed_reads": failed,
    }
    _write(run / "snapshot.json", result)
    print(json.dumps({"containers_read": len(reads), "failed_reads": failed, "as_released": as_released, "names_kept": result["names_kept"], "managed": len(managed), "secrets": len(secrets)}))


SNIPPET = r"""
(async () => {
  for (let i = 0; i < 60 && !/当前修订/.test(document.body.innerText); i++) await new Promise(r => setTimeout(r, 500));
  // When the page's own read of the configuration finished, counted from opening the page.
  const own = performance.getEntriesByType('resource').filter(entry => /\/ops\/config(\?|$)/.test(entry.name)).sort((a, b) => a.startTime - b.startTime)[0];
  const config = await (await fetch('/ops/runtime-config.json', {cache: 'no-store'})).json();
  const api = String(config.api_url || '').replace(/\/$/, '');
  const response = await fetch(api + '/ops/config', {credentials: 'include', cache: 'no-store'});
  const body = await response.text();
  return JSON.stringify({status: response.status, body, page: document.body.innerText, shown_ms: own ? Math.round(own.responseEnd) : null, url: location.pathname, captured_at: Date.now() / 1000});
})()
"""


def take(run: Path, answer: Path) -> None:
    """Keep the page result from the file the browser tool saved its long answer in (or the answer itself); the file
    is removed."""
    raw = answer.read_text()
    try:
        content = json.loads(raw)
        text = content[0]["text"] if isinstance(content, list) else raw
        # The tool returns the snippet's string as JSON and may append a line naming the page's origin.
        value, _ = json.JSONDecoder().raw_decode(text.strip())
        data = json.loads(value) if isinstance(value, str) else value
    except (ValueError, KeyError, IndexError, TypeError):
        sys.exit("the answer is not the snippet's JSON")
    data["at"] = time.time()
    _write(run / "page.json", data)
    answer.unlink()
    print(json.dumps({"status": data.get("status"), "shown_ms": data.get("shown_ms")}))


def _parsed(kind: str, value: str | None):
    """A value as the configuration means it: JSON, a switch or a number; text as it is."""
    if value is None:
        return None
    try:
        if kind == "json":
            return json.loads(value)
        if kind == "bool":
            return value.strip().lower() in ("1", "true", "yes", "on")
        if kind == "int":
            return int(value)
    except ValueError:
        pass
    return value


def _shown(page: str, item: dict) -> bool:
    """Whether the page text shows the item's state as the configuration page draws it."""
    if item.get("secret"):
        return not item.get("set") or f"指纹 {item.get('fingerprint')}" in page
    if not item.get("set") or item.get("kind") == "bool" or item.get("value") == "":
        return True
    return " ".join(str(item["value"]).split()) in " ".join(page.split())


def compare(run: Path) -> None:
    snap, page = _read(run / "snapshot.json"), _read(run / "page.json")
    if not snap or not page:
        sys.exit("snapshot and page first")
    body = json.loads(page["body"]) if page.get("status") == 200 else {}
    items = {item["name"]: item for item in body.get("items", [])}
    reads = snap["reads"]
    verdict: dict = {"page_status": page.get("status"), "shown_ms": page.get("shown_ms"), "within_30s": (page.get("shown_ms") or 1e9) <= 30000}
    _, _, versions = _live()
    verdict["deployment_unchanged"] = versions == snap["versions"] and snap.get("as_released") is True
    verdict["scripts_unchanged"] = _git("rev-parse", "HEAD:tests/live/ops/config.py").strip() == snap.get("script")
    identity = _identity(snap["commit"])
    verdict["tested_commit_still_deployed"] = identity["version_matches"] and identity["manifest_build_matches"] and identity["pods_match"]
    verdict["contract_tests_pass"] = snap.get("contract_tests_pass") is True
    verdict["names_kept"] = snap["names_kept"]
    verdict["all_containers_read"] = snap["failed_reads"] == 0 and bool(reads)
    revision = body.get("revision") or {}
    verdict["revision_is_imported_1"] = revision.get("id") == 1 and revision.get("imported") is True and revision.get("author") == "导入"
    verdict["page_names_revision"] = bool(re.search(r"当前修订 1 · 导入 · \d{4}-\d{2}-\d{2} \d{2}:\d{2}", page.get("page", "")))
    expected = set(snap["managed"]) | set(snap["readme_items"])
    verdict["items_expected"], verdict["items_listed"] = len(expected), len(items)
    verdict["items_missing"], verdict["items_extra"] = len(expected - set(items)), len(set(items) - expected)
    differs = disagree = 0
    for name in snap["managed"]:
        item = items.get(name)
        if item is None:
            continue
        # The containers whose own spec injects the name hold it; revision 1 was imported from the API's.
        holders = [read for where, read in reads.items() if name in snap["injected"].get(where.rsplit("/", 1)[1], [])]
        if name in snap["secrets"]:
            seen = {read["fingerprints"].get(name) for read in holders}
            want = next(iter(seen)) if len(seen) == 1 else None
            disagree += len(seen) > 1
            differs += item.get("set") != (want is not None) or item.get("fingerprint") != want or item.get("value") is not None
        else:
            seen = {json.dumps(_parsed(item["kind"], read["values"].get(name)), sort_keys=True) for read in holders}
            want = json.loads(next(iter(seen))) if len(seen) == 1 else None
            disagree += len(seen) > 1
            differs += _parsed(item["kind"], item.get("value")) != want or item.get("set") != (want is not None)
    verdict["values_and_fingerprints_differ"], verdict["containers_disagree"] = differs, disagree
    # Names the back office adds and the deployment never injected have no value in the imported revision.
    verdict["added_names_unset"] = all(not items[name].get("set") for name in expected - set(snap["managed"]) if name in items)
    created = revision.get("created_at")
    verdict["revision_older_than_5_minutes"] = bool(created) and page.get("captured_at", 0) - datetime.fromisoformat(created).timestamp() >= 300
    verdict["items_not_shown_on_page"] = sum(not _shown(page.get("page", ""), item) for item in items.values())
    allowed = {"name", "label", "group", "kind", "secret", "execution", "set", "value", "fingerprint"}
    verdict["secret_items_only_state_and_fingerprint"] = all(set(item) <= allowed and item.get("value") is None for item in items.values() if item.get("secret"))
    bootstrap = body.get("bootstrap", [])
    verdict["bootstrap_listed"], verdict["bootstrap_expected"] = len(bootstrap), len(set(snap["readme_bootstrap"]))
    verdict["bootstrap_match"] = {row.get("name") for row in bootstrap} == set(snap["readme_bootstrap"]) and all(set(row) == {"name", "location"} for row in bootstrap)
    running = set(_running())
    counted = {(row["pod"], row["container"]): row for row in body.get("instances", []) if row.get("reporting")}
    verdict["instances_running"], verdict["instances_counted"] = len(running), len(counted)
    verdict["every_running_container_counted"] = running <= set(counted)
    verdict["all_on_current_revision"] = all(row.get("revision") == revision.get("id") and not row.get("failure") for key, row in counted.items() if key in running)
    # Diagnostic only: a container that stopped within the last minutes still shows as reporting.
    verdict["counted_not_running"] = len(set(counted) - running)
    # Plaintext: page text and response together, checked inside the API container and one worker container.
    text = page.get("page", "") + "\n" + page.get("body", "")
    identities = [row.get("value") or "" for row in body.get("items", []) if row.get("name") == "PPAP_OPS_OPERATORS"]
    hits, checked = 0, 0
    for target in ("api", "worker"):
        pod = next((p for p, c in sorted(running) if c == target), None)
        if pod is None:
            continue
        names = {"secrets": snap["from_secret"], "values": snap["plain"].get(target, []), "allowed": identities, "text": text}
        done = _kubectl("exec", "-i", pod, "-c", target, "--", "python", "-c", LEAK, stdin=json.dumps(names), timeout=60)
        try:
            answer = json.loads(done.stdout)
        except ValueError:
            answer = {}
        checked += answer.get("ok", False)
        hits += answer.get("hits", 0)
    verdict["plaintext_checked_in"], verdict["plaintext_hits"] = checked, hits
    proven = (
        verdict["tested_commit_still_deployed"]
        and verdict["contract_tests_pass"]
        and verdict["scripts_unchanged"]
        and not verdict["items_not_shown_on_page"]
        and verdict["page_status"] == 200
        and verdict["within_30s"]
        and verdict["deployment_unchanged"]
        and verdict["names_kept"]
        and verdict["all_containers_read"]
        and verdict["revision_is_imported_1"]
        and verdict["page_names_revision"]
        and not verdict["items_missing"]
        and not verdict["items_extra"]
        and not differs
        and not disagree
        and verdict["added_names_unset"]
        and verdict["revision_older_than_5_minutes"]
        and verdict["secret_items_only_state_and_fingerprint"]
        and verdict["bootstrap_match"]
        and verdict["every_running_container_counted"]
        and verdict["all_on_current_revision"]
        and checked == 2
        and hits == 0
    )
    verdict["O3"] = "证明了" if proven else "没证明"
    _write(run / "verdict.json", verdict)
    print(json.dumps(verdict, ensure_ascii=False, sort_keys=True, indent=1))


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("snapshot")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("--commit", required=True)
    one.add_argument("--before", required=True)
    one.add_argument("--secret-version", required=True)
    sub.add_parser("snippet")
    one = sub.add_parser("take")
    one.add_argument("--run", type=Path, required=True)
    one.add_argument("answer", type=Path)
    for name in ("compare", "clean"):
        sub.add_parser(name).add_argument("--run", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "snapshot":
        snapshot(args.run, args.commit, args.before, args.secret_version)
    elif args.command == "snippet":
        print(SNIPPET.strip())
    elif args.command == "take":
        take(args.run, args.answer)
    elif args.command == "compare":
        compare(args.run)
    else:
        shutil.rmtree(args.run)
        print("cleaned")


if __name__ == "__main__":
    main()
