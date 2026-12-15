"""Runner of the /ops live acceptance O3 (apps/web/README.md「运营后台验收」): the operator sees the configuration in
force, in business words, secrets only as set or not and a fingerprint. Not part of CI; it changes nothing; the owner
approves the run. Run it from the repository root with `uv run --no-sync python tests/live/ops/config.py`.

    config.py init --run DIR --commit TESTED   # DIR new; TESTED deployed everywhere; this folder committed; the
                                               # Story's contract tests on TESTED
    config.py reference --run DIR              # the first reference, before the first page opens
    (browser, the operator signed in, window 1440x900) open /ops/config and run what `config.py snippet --page models`
    prints with the browser tool's javascript call; the tool keeps its answer in a file FILE, and
    `config.py take --run DIR --name models FILE` keeps the page once. Then, on that same page, P=billing, P=feishu and
    P=deploy (each switches to its tab first); open /ops and P=list (it also lines up the enterprises whose 「设置」
    shows anything); open /ops/people and P=people; each taken with `take --name P` right after it ran. Then
    P=next, which opens the next lined-up enterprise's 「设置」 (its answer is short, nothing to take), and P=settings
    there, taken as `take --name settings`, until P=next answers {"left": -1}. A tab snippet that answers
    {"error": "already_open"} found its tab open, or switched to before in this opening, so it cannot time it: that tab
    is read again only by opening /ops/config afresh (the tabs then come from two openings: 没证明). Every snippet
    counts, in the tab, the openings of its address since the first reference; the list, 人员 or an enterprise's
    「设置」 opened other than once (again after a lost answer, reloaded, back and forward) leaves the 30 seconds
    unproven (没证明)
    config.py reference --run DIR              # the second reference, after the last page, with the cluster's pods
    config.py verdict --run DIR                # once: O3's verdict and the evidence to record; deletes the pages
    config.py clean --run DIR

Nothing leaves a container but counts, salted digests (HMAC with a one-off key of this run, passed on stdin) and
fingerprints. A page comes back as the browser tool's answer, padded so the tool keeps it in a file; `take` moves it
into DIR (0700, files 0600) and deletes that file, and `verdict` deletes the pages. Printed evidence is counts and
booleans only. When a run stops early, delete by hand any answer file not taken. Each verdict item is true (consistent),
false (inconsistent) or null (unread); O3 is proven only when every item is true.

The reference is read in a running API container (read-only transaction): the current revision (non-secret values as
digests, secrets as their stored fingerprints, not opened), the plugin credentials and the clause reviewers opened
independently (the encryption algorithm only, not the product's configuration loading), the fallback operators from
the container's environment, the admission list, own free points, enterprises' own models and every space
registration. People are compared through the API: the reference against `/ops/operators` by identity, the page
against `/ops/operators` by name, enterprise and source (enterprise names come from Feishu and are not proven here).
"""

from __future__ import annotations

import argparse
import hmac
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

import run as o1

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
NAMESPACE = "ppap-test"
SITE = "https://ppap.icoastline.com"
# The containers that read the configuration, by the Deployment's pod label (公共约定「读配置的实例」).
SERVICES = {"ppap-current-api": ("api",), "ppap-current-worker": ("worker", "deep")}
SCRIPTS = ("tests/live/ops/config.py", "tests/live/ops/run.py")
TEST_FILES = ("apps/api/tests/test_ops_config.py", "apps/api/tests/test_ops_tenants.py", "apps/api/tests/test_ops_usage.py")
# The Story's 前提, each by the tests that prove it.
CONTRACT_TESTS = (
    # 所有配置接口拒绝 O1 第一项点名的那些人和会话; 跨企业的接口限于 O1 前提所列.
    "apps/api/tests/test_ops_config.py::test_every_config_route_is_for_an_operators_own_web_sign_in",
    "apps/api/tests/test_ops_usage.py::test_only_a_platform_operators_own_web_sign_in_reads_the_overview",
    "apps/api/tests/test_ops_usage.py::test_delegated_and_card_calls_are_refused_even_for_an_operator",
    "apps/api/tests/test_ops_usage.py::test_only_the_usage_overview_crosses_enterprises",
    # 配置项名单的分类覆盖部署清单注入的每个名称.
    "apps/api/tests/test_ops_config.py::test_every_injected_name_is_classified",
    # 常驻进程只从当前修订读，缺项不回退，热加载后下一次读取得到新值，不打断执行中的审核.
    "apps/api/tests/test_ops_config.py::test_a_running_process_loads_the_new_revision_in_place_without_falling_back",
    # 展示密钥的路径没有明文、不含由值导出的内容; 校验失败的报错也没有.
    "apps/api/tests/test_ops_config.py::test_the_first_revision_is_the_deployment_by_container_names_and_shows_no_secret",
    "apps/api/tests/test_ops_config.py::test_a_model_check_reports_each_use_and_changes_nothing",
    "apps/api/tests/test_ops_config.py::test_a_model_check_reports_a_providers_refusal_by_its_status_only",
    "apps/api/tests/test_ops_config.py::test_the_worker_role_never_reads_secrets_only_the_api_reads",
    "apps/api/tests/test_ops_tenants.py::test_clause_reviewers_are_people_kept_in_the_back_office_and_plugins_show_by_their_id",
)
# Where each page is read, path and query exactly, and the API answers taken with it. The configuration page is opened
# once, on its first tab; the other three are switched to on that page.
PAGES = {
    "models": (("/ops/config", ""), ("/ops/tenant-models",)),
    "billing": (("/ops/config", "?tab=billing"), ()),
    "feishu": (("/ops/config", "?tab=feishu"), ("/ops/meego-spaces",)),
    "deploy": (("/ops/config", "?tab=deploy"), ("/ops/config",)),
    "list": (("/ops", ""), ("/ops/usage",)),
    "people": (("/ops/people", ""), ("/ops/operators",)),
}
TAB_NAMES = {"billing": "计费", "feishu": "飞书", "deploy": "部署"}
# Paths only a change calls: the page never reads them.
WRITE_ONLY = re.compile(r"/ops/config/(plugins|revert)|/ops/meego-spaces/disable|/ops/tenant-models/.+|/ops/config/model-check")
CONFIG_TABS = ("models", "billing", "feishu", "deploy")
SHOWN_MS = 30_000
SETTLED_SECONDS = 300
# Shown elsewhere than the configuration page: the admission list and own free points by enterprise, people on 人员.
ELSEWHERE = {"PPAP_CURRENT_TENANT_ALLOWLIST", "FEISHU_TRIAL_QUOTA_OVERRIDES", "PPAP_OPS_OPERATORS", "PPAP_CLAUSE_REVIEWERS"}
# Shown in the 「部署」 plugins table, one row per plugin, not as items.
PLUGIN_ITEMS = ("PPAP_MEEGO_PLUGIN_ID", "PPAP_MEEGO_PLUGIN_SECRET", "PPAP_MEEGO_PLUGINS", "PPAP_MEEGO_EVENT_TOKENS")
MODEL_COLUMNS = {"端点": "_BASE_URL", "模型": "_MODEL", "密钥": "_API_KEY", "推理强度": "_REASONING_EFFORT"}
USES = (("text", "文本"), ("vision", "识图"), ("coding", "深度模式"))
EFFORT_WORDS = {"none": "不推理", "minimal": "最少", "low": "低", "medium": "中", "high": "高", "xhigh": "最高"}
SPACE_STATES = {"生效": "active", "已停用": "disabled", "插件已卸载": "uninstalled"}
NOT_SIGNED_IN = "未登录过 PPAP 的人员"
UNNAMED = "未取得名称"
# The back office's own pages under /ops/: no enterprise is named by them.
RESERVED = {"config", "changes", "people", "running"}
# What an API answer may say about a secret: whether it is set and its fingerprint, besides the item's own description.
SECRET_FIELDS = {"name", "label", "group", "kind", "secret", "execution", "set", "value", "fingerprint", "default"}
PLUGIN_FIELDS = {"plugin_id", "default", "secret_fingerprint", "event_token_fingerprint"}
MODEL_FIELDS = {"tenant_key", "name", "base_url", "models", "efforts", "fingerprint", "revision", "updated_by", "updated_at"}

# Shared by the container programs: the run's digest, the memory check, a read-only connection with the container's
# own database role, and an independent opening of a sealed configuration item.
COMMON = r"""
import base64, hashlib, hmac, json, os, sys
data = json.loads(sys.stdin.read())
KEY = bytes.fromhex(data["key"])
def d(value):
    return hmac.new(KEY, json.dumps(value, ensure_ascii=False, sort_keys=True).encode(), "sha256").hexdigest()
def fp(value):
    return hashlib.sha256(value.encode()).hexdigest()[:12] if value else None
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
import psycopg
from cryptography.fernet import Fernet
env = os.environ
API = data.get("role", "api") == "api"
ROLE = "API" if API else "WORKER"
FERNET = Fernet(env["PPAP_MODEL_CREDENTIAL_ENCRYPTION_KEY"].strip().encode("ascii"))
def opened(name, sealed):
    if not sealed:
        return None
    body = json.loads(FERNET.decrypt(sealed["ciphertext"].encode("ascii")))
    if body.get("name") != name or fp(body.get("value", "")) != sealed.get("fingerprint"):
        raise ValueError("unreadable sealed item " + name)
    return body["value"]
conn = psycopg.connect(host=env["PPAP_PG_HOST"], port=int(env.get("PPAP_PG_PORT") or 5432), dbname=env["PPAP_PG_DATABASE"],
                       user=env[f"PPAP_PG_{ROLE}_USER"], password=env[f"PPAP_PG_{ROLE}_PASSWORD"], connect_timeout=10,
                       options="-c default_transaction_read_only=on")
def listed(value):
    return [part.strip() for part in (value or "").split(",") if part.strip()]
def identities(value):
    found = []
    for entry in listed(value):
        tenant, _, subject = entry.partition(":")
        found.append(f"{tenant.strip()}:{subject.strip()}")
    return list(dict.fromkeys(found))
"""

# The reference, in a running API container: the current revision, own models, every registration, people's names as
# signed in, what each instance reports, all as digests, fingerprints and counts. `stable` is what may not change during
# the run (the revision, own models, registrations); names filled in meanwhile do not count.
REFERENCE = (
    COMMON
    + r"""
with conn.transaction():
    now = conn.execute("SELECT now()").fetchone()[0]
    row = conn.execute("SELECT id, config_values, config_secrets, api_secrets, author_name, created_at FROM product.config_revisions ORDER BY id DESC LIMIT 1").fetchone()
    models = conn.execute(
        "SELECT t.external_key, c.base_url, c.text_model, c.vision_model, c.coding_model, c.text_effort, c.vision_effort, c.coding_effort, c.key_fingerprint, t.provider "
        "FROM product.tenant_model_credentials c JOIN product.tenants t ON t.id = c.tenant_id").fetchall()
    spaces = conn.execute("SELECT plugin_id, project_key, meego_tenant_key, ppap_tenant_key, work_item_type_keys, disabled_at, disabled_by FROM product.meego_spaces").fetchall()
    loads = [{"pod": r[0], "container": r[1], "revision": r[2], "failed": r[3] is not None} for r in conn.execute("SELECT pod, container, revision, failure FROM product.config_loads")]
    rid, values, sealed, author, created = row[0], row[1], {**row[2], **row[3]}, row[4], row[5]
    reviewers = identities(opened("PPAP_CLAUSE_REVIEWERS", sealed.get("PPAP_CLAUSE_REVIEWERS")))
    fallback = identities(env.get("PPAP_PLATFORM_OPERATORS"))
    operators = fallback + [i for i in identities(values.get("PPAP_OPS_OPERATORS")) if i not in fallback]
    people = list(dict.fromkeys(operators + reviewers))
    names = {}
    if people:
        pairs = [p.split(":", 1) for p in people]
        for r in conn.execute(
                "SELECT DISTINCT ON (tenant_key, subject) tenant_key, subject, display_name FROM product.identities "
                "WHERE provider = 'feishu' AND app_id = %s AND (tenant_key, subject) IN (SELECT * FROM unnest(%s::text[], %s::text[])) "
                "ORDER BY tenant_key, subject, created_at DESC",
                (env.get("FEISHU_APP_ID", ""), [p[0] for p in pairs], [p[1] for p in pairs])):
            names[f"{r[0]}:{r[1]}"] = r[2]
def name_of(identity):
    # Signed in without a name kept: 姓名未记录; never signed in: 未登录过 PPAP 的人员.
    return (names[identity] or "姓名未记录") if identity in names else "未登录过 PPAP 的人员"
default = (opened("PPAP_MEEGO_PLUGIN_ID", sealed.get("PPAP_MEEGO_PLUGIN_ID")) or "").strip()
default_secret = opened("PPAP_MEEGO_PLUGIN_SECRET", sealed.get("PPAP_MEEGO_PLUGIN_SECRET"))
others = json.loads(opened("PPAP_MEEGO_PLUGINS", sealed.get("PPAP_MEEGO_PLUGINS")) or "{}")
tokens = json.loads(opened("PPAP_MEEGO_EVENT_TOKENS", sealed.get("PPAP_MEEGO_EVENT_TOKENS")) or "{}")
plugin_ids = list(dict.fromkeys(p for p in [default, *(str(k).strip() for k in others)] if p))
plugins = sorted(d([p, p == default, fp(default_secret if p == default else others.get(p)), fp(tokens.get(p))]) for p in plugin_ids)
allow = listed(values.get("PPAP_CURRENT_TENANT_ALLOWLIST"))
admit_all = not allow and (env.get("PPAP_PROFILE") or "") != "production"
try:
    quotas = json.loads(values.get("FEISHU_TRIAL_QUOTA_OVERRIDES") or "{}")
    quotas = {str(k): int(v) for k, v in quotas.items()} if isinstance(quotas, dict) else {}
except ValueError:
    quotas = {}
own = {r[0]: [r[1], r[2], r[3], r[4], r[5] or "", r[6] or "", r[7] or "", r[8] or ""] for r in models}
feishu_own = {r[0] for r in models if r[9] == "feishu"}
def state(r):
    return "active" if r[5] is None else ("uninstalled" if r[6] == "uninstalled" else "disabled")
active = {}
for r in spaces:
    if r[5] is None:
        active[r[3]] = active.get(r[3], 0) + 1
configured = {d(k): [k in allow or admit_all, quotas.get(k), k in feishu_own, active.get(k, 0)] for k in set(allow) | set(quotas) | feishu_own | set(active)}
space_payers = sorted({d(r[3]) for r in spaces})
model_digests = {d(k): d(v) for k, v in own.items()}
space_digests = sorted(d([r[0], r[1], r[2], r[3], sorted(r[4] or []), state(r)]) for r in spaces)
operator_digests = sorted(d([i, name_of(i), i in fallback]) for i in operators)
reviewer_digests = sorted(d([i, name_of(i)]) for i in reviewers)
print(json.dumps({"ok": True, "now": now.isoformat(), "revision": rid, "created_at": created.isoformat(), "author": d(author),
    "values": {n: d([n, v]) for n, v in values.items()}, "secrets": {n: s.get("fingerprint") for n, s in sealed.items()},
    "plugins": plugins, "allowlist": sorted(d(k) for k in allow), "admit_all": admit_all,
    "quotas": {d(k): v for k, v in quotas.items()}, "shared_quota": values.get("FEISHU_FREE_TRIAL_QUOTA_POINTS"),
    "models": model_digests, "configured": configured,
    "spaces": space_digests, "page_spaces": sorted(d([r[0], r[3], len(r[4] or []), state(r)]) for r in spaces),
    "space_counts": [len(spaces), sum(r[5] is None for r in spaces)], "space_payers": space_payers,
    "operators": operator_digests, "operator_names": sorted(d([name_of(i), i in fallback]) for i in operators),
    "reviewers": reviewer_digests, "reviewer_names": sorted(d(name_of(i)) for i in reviewers),
    "loads": loads,
    "stable": d([rid, model_digests, space_digests])}))
"""
)

# Plaintext in the text on stdin, in a container that holds or can read the values (公共约定「明文」): every secret of every
# revision this role may read, enterprises' own model keys and the deployment Secret's items named on stdin, or a piece
# of 8 characters of one; a piece also found in a non-secret value, a plugin ID or a listed person's identity is not
# counted. Content derived from a value (a full digest, base64, a ciphertext) is looked for by pieces of 16 characters.
# Only counts leave the container.
PLAINTEXT = (
    COMMON
    + r"""
PER_PLUGIN = ("PPAP_MEEGO_PLUGINS", "PPAP_MEEGO_EVENT_TOKENS")
with conn.transaction():
    revisions = conn.execute("SELECT config_values, config_secrets" + (", api_secrets" if API else "") + " FROM product.config_revisions").fetchall()
    keys = [r[0] for r in conn.execute("SELECT key_ciphertext FROM product.tenant_model_credentials")]
values, plain, derived = [], identities(env.get("PPAP_PLATFORM_OPERATORS")), []
for row in revisions:
    plain += [str(v) for v in row[0].values()] + identities(row[0].get("PPAP_OPS_OPERATORS"))
    for name, sealed in {**row[1], **(row[2] if API else {})}.items():
        derived.append(sealed.get("ciphertext") or "")
        value = opened(name, sealed)
        if name == "PPAP_CLAUSE_REVIEWERS":
            plain += identities(value)
        elif name == "PPAP_MEEGO_PLUGIN_ID":
            plain.append((value or "").strip())
        elif name in PER_PLUGIN:
            parsed = json.loads(value or "{}")
            plain += [str(k).strip() for k in parsed]
            values += [str(v) for v in parsed.values() if v]
        elif value:
            values.append(value)
for sealed in keys:
    derived.append(sealed)
    found = json.loads(FERNET.decrypt(sealed.encode("ascii"))).get("api_key")
    if found:
        values.append(found)
# The fallback operators are a bootstrap item the people page shows by name: the Story's one exception.
values += [env[n] for n in data["bootstrap"] if env.get(n) and n != "PPAP_PLATFORM_OPERATORS"]
values = sorted(set(values))
for value in values:
    raw = value.encode()
    derived += [hashlib.sha256(raw).hexdigest(), hashlib.sha1(raw).hexdigest(), hashlib.md5(raw).hexdigest(), base64.b64encode(raw).decode(), base64.urlsafe_b64encode(raw).decode()]
text = data["text"]
def pieces(value, size):
    return {value} | {value[i:i + size] for i in range(0, max(0, len(value) - size + 1))}
hits = sum(any(p in text and not any(p in other for other in plain) for p in pieces(v, 8)) for v in values)
derived_hits = sum(any(p in text for p in pieces(v, 16)) for v in set(derived) if len(v) >= 16)
print(json.dumps({"ok": True, "secrets_checked": len(values), "revisions": len(revisions), "bootstrap": sum(bool(env.get(n)) for n in data["bootstrap"]),
    "hits": hits, "derived_hits": derived_hits}))
"""
)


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
    for key, title in (("bootstrap", "**引导项**"), ("release", "**发布与运行环境信息**"), ("items", "**后台配置项**"), ("rollback", "**回滚兼容项**")):
        if title not in section:
            classes[key] = []
            continue
        bullet = section[section.index(title) :].split("\n  - ", 1)[0]
        classes[key] = sorted({name for pattern in re.findall(r"`([A-Z][A-Z0-9_{},*]+)`", bullet) for name in _expand(pattern)})
    return classes


def _running() -> list[tuple[str, str]]:
    """Ready configuration-reading containers of running pods, as (pod, container)."""
    pods = json.loads(_kubectl("get", "pods", "-o", "json").stdout)["items"]
    out = []
    for pod in pods:
        app = (pod["metadata"].get("labels") or {}).get("k8s-app", "")
        if app not in SERVICES or pod["status"].get("phase") != "Running" or pod["metadata"].get("deletionTimestamp"):
            continue
        ready = {status["name"] for status in pod["status"].get("containerStatuses", []) if status.get("ready")}
        out += [(pod["metadata"]["name"], container) for container in SERVICES[app] if container in ready]
    return sorted(out)


def _readers() -> list[list[str]] | None:
    """Every configuration-reading container of every running pod, ready or not (公共约定「读配置的实例」)."""
    try:
        done = _kubectl("get", "pods", "-o", "json")
    except subprocess.TimeoutExpired:
        return None
    if done.returncode != 0:
        return None
    return sorted(
        [pod["metadata"]["name"], container["name"]]
        for pod in json.loads(done.stdout)["items"]
        if (pod["metadata"].get("labels") or {}).get("k8s-app") in SERVICES and pod["status"].get("phase") == "Running" and not pod["metadata"].get("deletionTimestamp")
        for container in pod["spec"]["containers"]
        if container["name"] in SERVICES[pod["metadata"]["labels"]["k8s-app"]]
    )


def _identity(commit: str) -> dict:
    return o1._deployed(commit)


def _secret_names(deployment: str, container: str) -> list[str] | None:
    """The deployment Secret's items a container references, from its Deployment; None when it takes the whole Secret
    (the names are then not known without reading it) or the Deployment was not read."""
    try:
        done = _kubectl("get", "deployment", deployment, "-o", "json")
    except subprocess.TimeoutExpired:
        return None
    if done.returncode != 0:
        return None
    found = next((c for c in json.loads(done.stdout)["spec"]["template"]["spec"]["containers"] if c["name"] == container), None)
    if found is None or any("secretRef" in source for source in found.get("envFrom") or []):
        return None
    return sorted(e["name"] for e in found.get("env") or [] if (e.get("valueFrom") or {}).get("secretKeyRef"))


def _exec(program: str, payload: dict, container: str = "api", timeout: int = 120) -> dict:
    """One read-only run in a ready container; the run's key and anything else arrive on stdin."""
    pod = next((p for p, c in _running() if c == container), None)
    if pod is None:
        return {"ok": False, "error": "no_container"}
    try:
        done = _kubectl("exec", "-i", pod, "-c", container, "--", "python", "-c", program, stdin=json.dumps(payload), timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timeout"}
    try:
        return json.loads(done.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"ok": False, "error": "no_answer", "exit": done.returncode}


def _blobs() -> dict[str, str]:
    return {name: _git("hash-object", name).strip() for name in SCRIPTS}


def _start(run: Path) -> dict:
    """The run's record; every step after `init` runs only with the scripts as `init` found them."""
    config = _read(run / "run.json")
    if not config:
        sys.exit("no run: `init` first")
    if config["blobs"] != _blobs():
        sys.exit("the scripts changed since `init`: this run cannot go on")
    return config


def _key(run: Path) -> str:
    return (run / "key").read_text().strip()


def _digest(key: str, value) -> str:
    return hmac.new(bytes.fromhex(key), json.dumps(value, ensure_ascii=False, sort_keys=True).encode(), "sha256").hexdigest()


def _deployed_all(found: dict) -> bool:
    return all(found.get(name) for name in ("version_matches", "manifest_build_matches", "pods_match"))


def init(run: Path, commit: str) -> None:
    if _git("status", "--porcelain", "--", "tests/live/ops", *TEST_FILES).strip():
        sys.exit("commit tests/live/ops and the contract tests first: the run uses them as committed")
    scripts = _git("rev-parse", "HEAD").strip()
    run.mkdir(mode=0o700, parents=True, exist_ok=False)
    (run / "key").write_text(secrets.token_hex(32))
    (run / "key").chmod(0o600)
    identity = _identity(commit)
    o1.TEST_FILES, o1.CONTRACT_TESTS = TEST_FILES, CONTRACT_TESTS
    tests = o1._contract_tests(run, commit, scripts)
    _write(run / "run.json", {"commit": commit, "scripts": scripts, "blobs": _blobs(), "identity": identity, "contract_tests_pass": tests["contract_tests_pass"], "classes": _readme_classes(commit)})
    shown = {**{k: identity[k] for k in ("version_matches", "manifest_build_matches", "pods_match")}, "contract_tests_pass": tests["contract_tests_pass"]}
    print(json.dumps(shown, sort_keys=True))
    print("may start" if all(shown.values()) else "do not start")


def reference(run: Path) -> None:
    """The reference: once before the first page, once after the last (then with the cluster's pods)."""
    _start(run)
    stage = "after" if (run / "reference-before.json").exists() else "before"
    if (run / "reference-after.json").exists():
        sys.exit("both references are taken")
    if stage == "after" and not list(run.glob("page-*.json")):
        sys.exit("no page was taken: the second reference comes after the last page")
    at = time.time()
    found = _exec(REFERENCE, {"key": _key(run)})
    result = {"at_local": at if stage == "after" else time.time(), "found": found}
    if stage == "after":
        result["readers"] = _readers()
    _write(run / f"reference-{stage}.json", result)
    print(json.dumps({"stage": stage, "read": bool(found.get("ok")), **({"error": found.get("error")} if not found.get("ok") else {})}, sort_keys=True))


def answer_file(answer: Path) -> dict:
    """A snippet's value from the browser tool's answer file: a JSON list of {type, text} whose first text is the
    value's JSON padded with spaces (more lines may follow). The file goes whether it is read or not; nothing of it is
    printed."""
    try:
        raw = answer.read_text()
    except OSError:
        sys.exit("no such answer file")
    finally:
        answer.unlink(missing_ok=True)
    try:
        content = json.loads(raw)
        text = content[0]["text"] if isinstance(content, list) else raw
        value, _ = json.JSONDecoder().raw_decode(text.strip())
        data = json.loads(value) if isinstance(value, str) else value
    except (ValueError, KeyError, IndexError, TypeError):
        sys.exit("the answer is not the snippet's JSON")
    if not isinstance(data, dict):
        sys.exit("the answer is not the snippet's JSON")
    return data


def take(run: Path, name: str, answer: Path) -> None:
    """Keep one page once, as it came from the site, read where it is meant after the first reference; a page read
    elsewhere or earlier is refused before it takes the name, so the snippet can run again."""
    data = answer_file(answer)
    _start(run)
    if not (run / "reference-before.json").exists():
        sys.exit("take after the first reference")
    if (run / "verdict.json").exists():
        sys.exit("the verdict is given: no more pages")
    page = data.get("name")
    if data.get("origin") != SITE or not isinstance(page, str) or not (page == name if name != "settings" else re.fullmatch(r"settings-\d{1,3}", page)):
        sys.exit(f"the answer is not of `snippet --page {name}` on {SITE}: run it again")
    if data.get("error"):
        sys.exit("the snippet answered that it did not read the page: see its answer")
    if not isinstance(data.get("captured_at"), (int, float)):
        sys.exit("the answer is not the snippet's JSON")
    at = (data.get("path"), data.get("search"))
    if not (_tenant(at[0]) is not None and at[1] == "?tab=settings" if name == "settings" else at == PAGES[name][0]):
        sys.exit(f"the page is not where {name} is read: open it there and run the snippet again")
    if not _read(run / "reference-before.json")["at_local"] < data["captured_at"] <= time.time():
        sys.exit("the page was read before the first reference: run the snippet again")
    path = run / f"page-{page}.json"
    if path.exists():
        # Each page is taken once: a second capture would replace what was read.
        sys.exit(f"the page {page} is taken once")
    _write(path, {"captured": data["captured_at"], "page": data})
    shown = {
        "kept": page,
        "ready": data.get("ready") is True,
        "wide": data.get("width", 0) >= 1280,
        "shown_ms": data.get("shown_ms") if isinstance(data.get("shown_ms"), (int, float)) else None,
        "table_rows": [len(table.get("rows") or []) for table in data.get("tables") or []],
        "answers_read": [answer.get("ok") is True for answer in data.get("answers") or []],
        "openings": _openings(data, _read(run / "reference-before.json")["at_local"]),
    }
    print(json.dumps(shown))


def _openings(page: dict, since: float) -> int:
    """How many times the page's address was opened in its tab since the moment given: each opening a snippet ran in,
    by when it first did."""
    return sum(isinstance(at, (int, float)) and at > since for at in page.get("openings") or [])


# Waits until the page has read its data, then takes its text, tables and sections, when it had each of its own
# back-office reads, which back-office paths it called, and the API answers named, and answers them padded so the browser
# tool keeps them in a file. On the configuration page already open, it first switches to the tab named, and times from
# the switch.
CAPTURE = """(async () => {
  const name = __NAME__, tab = __TAB__;
  // This opening of the address, in the tab: kept by its document's time origin, with when a snippet first ran in it.
  const seen = JSON.parse(sessionStorage.getItem('o3-openings') || '{}');
  const here = seen[location.pathname] = seen[location.pathname] || {};
  if (!(String(performance.timeOrigin) in here)) here[String(performance.timeOrigin)] = Date.now() / 1000;
  sessionStorage.setItem('o3-openings', JSON.stringify(seen));
  const busy = () => document.querySelector('main [role=status][aria-label^="正在读取"]');
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  let since = 0;
  if (tab) {
    const trigger = [...document.querySelectorAll('main [role=tablist][aria-label="配置分类"] [role=tab]')].find(node => node.innerText.trim() === tab);
    if (!trigger) return {name, error: 'no_tab'};
    // A tab already open, or switched to before in this opening, may read nothing on the press, so it could not be
    // timed: not read here (a reload starts a new opening).
    const switched = window.__o3Switched = window.__o3Switched || [];
    if (switched.includes(tab) || trigger.getAttribute('aria-selected') === 'true' || trigger.getAttribute('data-state') === 'active') return {name, error: 'already_open'};
    switched.push(tab);
    since = performance.now();
    // The tab list switches on a press of the main button, as a person's click starts.
    trigger.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true, button: 0}));
  }
  // Read only once the page is up and has said nothing is being read at two checks in a row, at most a minute.
  let quiet = 0, settled = null;
  for (let turn = 0; turn < 120 && quiet < 2; turn++) {
    await sleep(turn === 0 ? 100 : 500);
    quiet = document.readyState === 'complete' && document.querySelector('main') && !busy() ? quiet + 1 : 0;
    if (quiet === 1) settled = performance.now();
  }
  // The page's own back-office reads, before this snippet reads anything: when each first ended, and every path called.
  const firsts = {}, requests = new Set();
  for (const entry of performance.getEntriesByType('resource')) {
    if (!['fetch', 'xmlhttprequest'].includes(entry.initiatorType)) continue;
    const url = new URL(entry.name, location.href);
    if (!/^\\/ops\\//.test(url.pathname) || /runtime-config\\.json$/.test(url.pathname)) continue;
    requests.add(url.pathname);
    if (entry.startTime < since) continue;
    const key = url.origin + url.pathname + url.search;
    if (!(key in firsts) || entry.startTime < firsts[key].start) firsts[key] = {start: entry.startTime, end: entry.responseEnd};
  }
  const ends = Object.values(firsts).map(first => first.end);
  const shown = ends.length ? Math.max(...ends) : settled;
  const cell = node => ({text: node.innerText.trim(), links: [...node.querySelectorAll('a[href]')].map(link => link.getAttribute('href')),
    badges: node.querySelectorAll('[data-slot=badge]').length, mono: [...node.querySelectorAll('.font-mono')].map(part => part.innerText.trim())});
  const read = table => ({label: table.getAttribute('aria-label'), headers: [...table.querySelectorAll('thead th')].map(th => th.innerText.trim()),
    rows: [...table.querySelectorAll('tbody tr')].map(row => [...row.children].map(cell))});
  const main = document.querySelector('main');
  const sections = {};
  for (const node of main?.querySelectorAll('section[aria-labelledby], section[aria-label]') || []) sections[node.getAttribute('aria-labelledby') || node.getAttribute('aria-label')] = node.innerText;
  const page = {name, tab, origin: location.origin, path: location.pathname, search: location.search, opened: performance.timeOrigin, width: innerWidth, ready: quiet >= 2 && !busy(),
    shown_ms: shown === null ? null : Math.round(shown - since), requests: [...requests],
    text: main?.innerText || '', tables: [...(main?.querySelectorAll('table') || [])].map(read), sections,
    revision_time: main?.querySelector('header time')?.getAttribute('datetime') || null};
  // The page's heading, and the note beside it that tells apart an enterprise without a name.
  const heading = main?.querySelector('h1');
  page.openings = Object.values(here);
  page.heading = heading ? [heading.innerText.trim(), heading.nextElementSibling?.matches('span.text-xs') ? heading.nextElementSibling.innerText.trim() : ''] : null;
  __MORE__
  const runtime = await fetch('/ops/runtime-config.json', {cache: 'no-store'}).then(r => r.json(), () => ({}));
  const base = String(runtime.api_url || await fetch('/public-config').then(r => r.json()).then(c => c.api_url || '', () => '')).replace(/\\/$/, '');
  page.answers = [];
  for (const path of __PATHS__) {
    const response = await fetch(base + path, {credentials: 'include', cache: 'no-store'}).catch(() => null);
    page.answers.push({path, ok: !!response?.ok, text: response ? await response.text() : ''});
  }
  page.captured_at = Date.now() / 1000;
  return JSON.stringify(page) + ' '.repeat(120000);
})()"""
# The enterprise list may span pages: each next page is opened with the pager, read when loaded, and added; then the
# enterprises whose 「设置」 shows anything are lined up for P=next.
LIST_PAGES = """for (let turn = 0; turn < 50; turn++) {
    const next = document.querySelector('nav[aria-label="分页"] button[aria-label="下一页"]');
    if (!next || next.disabled) break;
    next.click();
    await sleep(800);
    const table = document.querySelector('main table[aria-label="各企业用量"]');
    if (table) page.tables.push(read(table));
  }
  const queue = [];
  for (const table of page.tables.filter(t => t.label === '各企业用量')) {
    const lead = table.headers.indexOf('企业'), settings = table.headers.indexOf('设置');
    for (const row of table.rows) {
      const href = row[lead]?.links[0], shown = row[settings]?.text || '';
      if (href && /已开通|单独额度|自带模型|飞书项目空间/.test(shown) && !queue.includes(href)) queue.push(href);
    }
  }
  sessionStorage.setItem('o3-queue', JSON.stringify(queue));
  sessionStorage.setItem('o3-index', '0');"""
NEXT = """(() => {
  const queue = JSON.parse(sessionStorage.getItem('o3-queue') || '[]');
  const next = queue.shift();
  sessionStorage.setItem('o3-queue', JSON.stringify(queue));
  if (!next) return {left: -1};
  setTimeout(() => location.assign(next.split('?')[0] + '?tab=settings'), 50);
  return {left: queue.length};
})()"""


def snippet(page: str) -> str:
    if page == "next":
        return NEXT
    if page == "settings":
        name = "'settings-' + (() => {const i = Number(sessionStorage.getItem('o3-index') || '0'); sessionStorage.setItem('o3-index', String(i + 1)); return i})()"
        paths, tab, more = "['/ops/tenants/' + location.pathname.split('/')[2]]", "null", ""
    else:
        name, paths, more = json.dumps(page), json.dumps(list(PAGES[page][1])), LIST_PAGES if page == "list" else ""
        tab = json.dumps(TAB_NAMES[page]) if page in TAB_NAMES else "null"
    return CAPTURE.replace("__NAME__", name).replace("__TAB__", tab).replace("__MORE__", more).replace("__PATHS__", paths)


# ---- reading the pages ----------------------------------------------------------------------------------------------


def _flat(text: str) -> str:
    return " ".join((text or "").split())


def _table(page: dict | None, label: str) -> list[dict]:
    """The rows of the tables so labelled, each as {header: cell}."""
    return [dict(zip(table["headers"], row, strict=False)) for table in (page or {}).get("tables", []) if table["label"] == label for row in table["rows"]]


def _tables(page: dict | None, label: str) -> bool:
    return any(table["label"] == label for table in (page or {}).get("tables", []))


def _answer(page: dict | None, path: str):
    """An API answer taken with a page, parsed; None when it was not read."""
    found = next((answer for answer in (page or {}).get("answers", []) if answer["path"] == path), None)
    if not found or not found["ok"]:
        return None
    try:
        return json.loads(found["text"])
    except ValueError:
        return None


def _tenant(href: str | None) -> str | None:
    if not href:
        return None
    parts = urllib.parse.urlsplit(href).path.split("/")
    return urllib.parse.unquote(parts[2]) if len(parts) == 3 and parts[1] == "ops" and parts[2] and parts[2] not in RESERVED else None


def _first_link(row: dict, column: str) -> str | None:
    return ((row.get(column) or {}).get("links") or [None])[0]


def _is_on(value: str | None) -> bool:
    return (value or "").strip().lower() in ("true", "1", "yes", "on")


def _effort_text(use: str, effort: str) -> str:
    if not effort:
        return "默认：中（medium）" if use == "coding" else "由模型决定"
    return f"{EFFORT_WORDS[effort]}（{effort}）" if effort in EFFORT_WORDS else effort


def _shows(item: dict, text: str) -> bool:
    """A cell shows the item as the configuration page draws it: a secret only as set and its fingerprint."""
    shown = _flat(text)
    if item.get("secret"):
        return shown == (f"已设置 指纹 {item.get('fingerprint')}" if item.get("set") else "未设置")
    if not item.get("set"):
        return shown.startswith("未设置")
    if item.get("kind") == "bool":
        return shown == ("开" if _is_on(item.get("value")) else "关")
    if item.get("value") == "":
        return shown == "空"
    return _flat(item.get("value")) in shown


def _points(text: str, pattern: str) -> int | None:
    match = re.search(pattern, _flat(text))
    return int(match.group(1).replace(",", "")) if match else None


def _model_shown(text: str, model: dict | None) -> bool:
    """An own model as a page shows it: endpoint, each use's model and effort, the key's fingerprint."""
    if not model:
        return False
    shown = _flat(text)
    uses = all(f"{label} {model['models'][use]} · {_effort_text(use, model['efforts'][use])}" in shown for use, label in USES)
    key = f"指纹 {model['fingerprint']}" if model["fingerprint"] else "指纹未记录"
    return model["base_url"] in shown and uses and key in shown


def _model_digest(key: str, model: dict) -> str:
    return _digest(key, [model["base_url"], *(model["models"][use] for use, _ in USES), *((model["efforts"][use] or "") for use, _ in USES), model["fingerprint"] or ""])


def _verdict_of(items: dict) -> str:
    if all(value is True for value in items.values()):
        return "PROVEN"
    return "INCONSISTENT" if any(value is False for value in items.values()) else "UNREAD"


def _known(ok: bool, value) -> bool | None:
    """An item read from both sides; unread when either was not read."""
    return bool(value) if ok else None


def verdict(run: Path) -> None:  # noqa: C901 - one Story's items, each in its own few lines
    config = _start(run)
    key = _key(run)
    if (run / "verdict.json").exists():
        sys.exit("the verdict is given once")
    before, after = _read(run / "reference-before.json"), _read(run / "reference-after.json")
    if not before or not after:
        sys.exit("both references first")
    ref, ref2 = before["found"], after["found"]
    ok = bool(ref.get("ok"))
    d = lambda value: _digest(key, value)  # noqa: E731
    classes = config["classes"]
    pages: dict[str, dict] = {}
    captured: list[float] = []
    for path in run.glob("page-*.json"):
        taken = _read(path)
        pages[path.stem.removeprefix("page-")] = taken["page"]
        captured.append(taken["captured"])
    settings_pages = {name: page for name, page in pages.items() if name.startswith("settings-")}
    items: dict[str, bool | None] = {}

    # ---- the run: tested build, contract tests, scripts, the window ----
    items["contract_tests"] = bool(config["contract_tests_pass"])
    items["tested_deployed_at_start"] = _deployed_all(config["identity"])
    items["tested_deployed_at_end"] = _deployed_all(_identity(config["commit"]))
    items["references_read"] = True if ok and ref2.get("ok") else None
    # What may not change did: the comparison is not trusted, so the run proves nothing (没证明), and says so.
    changed = ok and bool(ref2.get("ok")) and ref.get("stable") != ref2.get("stable")
    items["reference_unchanged"] = True if ok and ref2.get("ok") and not changed else None
    if ok:
        settled = datetime.fromisoformat(ref["now"]) - datetime.fromisoformat(ref["created_at"])
        items["revision_settled_5_minutes"] = settled.total_seconds() >= SETTLED_SECONDS
    else:
        items["revision_settled_5_minutes"] = None
    items["pages_in_window"] = bool(captured) and all(before["at_local"] < at < after["at_local"] for at in captured)
    # The browser only read: no page called a path only a change calls, and nothing it could change changed.
    called = {path for page in pages.values() for path in page.get("requests", [])}
    wrote = any(WRITE_ONLY.fullmatch(path) for path in called)
    items["browser_only_read"] = False if wrote else (True if pages and items["reference_unchanged"] else None)

    # ---- the pages: each where it should be, read when loaded, at a desktop width, within 30 seconds ----
    def placed(page: dict | None, where: tuple[str, str] | None) -> bool:
        if not page:
            return False
        at = (page["path"], page["search"]) == where if where else _tenant(page["path"]) is not None and page["search"] == "?tab=settings"
        return at and bool(page.get("ready")) and page.get("width", 0) >= 1280

    read = {name: placed(pages.get(name), where) for name, (where, _) in PAGES.items()}
    read["settings"] = bool(settings_pages) and all(placed(page, None) for page in settings_pages.values())
    # The configuration page was opened once: its four tabs were read in the same page.
    opened = {(pages.get(name) or {}).get("opened") for name in CONFIG_TABS}
    read["config_opened_once"] = len(opened) == 1 and None not in opened and all((pages.get(name) or {}).get("tab") == TAB_NAMES.get(name) for name in CONFIG_TABS)
    items["pages_read"] = True if all(read.values()) else None
    shown_ms = [page.get("shown_ms") for page in [*(pages.get(name) for name in PAGES), *settings_pages.values()] if page]
    # A page other than the configuration page opened more than once since the first reference: its time may be a later
    # opening's (the configuration page's openings are judged by config_opened_once).
    reopened = sum(_openings(page, before["at_local"]) != 1 for name, page in pages.items() if name not in CONFIG_TABS)
    timed = items["pages_read"] and not reopened and all(ms is not None for ms in shown_ms)
    items["each_shown_within_30s"] = all(ms <= SHOWN_MS for ms in shown_ms) if timed else None

    deploy, models_page, billing, feishu, listing, people = (pages.get(name) for name in ("deploy", "models", "billing", "feishu", "list", "people"))
    body = _answer(deploy, "/ops/config")
    api_items = {item["name"]: item for item in (body or {}).get("items", [])}
    usage = _answer(listing, "/ops/usage")
    own_models = _answer(models_page, "/ops/tenant-models")
    spaces = _answer(feishu, "/ops/meego-spaces")
    operators = _answer(people, "/ops/operators")

    # ---- platform items: the API against the reference, the four tabs and the intake bar against the API ----
    both = ok and body is not None
    items["items_listed"] = _known(both, set(api_items) == set(classes["items"]))
    values_same = all(
        (name in ref.get("values", {})) == bool(item.get("set")) and (not item.get("set") or ref["values"][name] == d([name, item.get("value")]))
        for name, item in api_items.items()
        if not item.get("secret")
    )
    items["values_as_revision"] = _known(both, values_same)
    secrets_same = all(
        item.get("set") == (name in ref.get("secrets", {}))
        and item.get("fingerprint") == ref.get("secrets", {}).get(name)
        and item.get("value") is None
        and item.get("default") is None
        and set(item) <= SECRET_FIELDS
        for name, item in api_items.items()
        if item.get("secret")
    )
    items["secrets_set_and_fingerprint"] = _known(both, secrets_same)
    revision = (body or {}).get("revision") or {}
    line = f"当前修订 {revision.get('id')} · {'导入' if revision.get('imported') else revision.get('author')} ·"
    same_time = bool(revision.get("created_at")) and all(
        page and page.get("revision_time") and datetime.fromisoformat(page["revision_time"]) == datetime.fromisoformat(ref.get("created_at") or revision["created_at"])
        for page in (pages.get(name) for name in CONFIG_TABS)
    )
    revision_same = revision.get("id") == ref.get("revision") and d(revision.get("author")) == ref.get("author") and same_time
    items["revision_line"] = _known(both and items["pages_read"] is True, revision_same and all(line in _flat(pages[name]["text"]) for name in CONFIG_TABS))
    # Where the page shows each item, once.
    shown: list[str] = []
    good = True
    by_label = {item["label"]: item for name, item in api_items.items() if name not in ELSEWHERE and name not in PLUGIN_ITEMS and not item["group"].endswith("模型")}
    for row in _table(models_page, "平台模型"):
        group = (row.get("用途") or {}).get("text", "")
        for column, suffix in MODEL_COLUMNS.items():
            item = next((i for i in api_items.values() if i["group"] == group and i["name"].endswith(suffix)), None)
            if item:
                shown.append(item["name"])
                good &= _shows(item, (row.get(column) or {}).get("text", ""))
    for label, page in (("计费", billing), ("飞书", feishu), ("接线", deploy)):
        for row in _table(page, label):
            lead = row.get("配置") or {}
            item = api_items.get((lead.get("mono") or [""])[0]) if label == "接线" else by_label.get(lead.get("text", ""))
            if item is None:
                good = False
                continue
            shown.append(item["name"])
            good &= _shows(item, (row.get("当前值") or {}).get("text", ""))
    whitelist = api_items.get("PPAP_TENANT_MODEL_ALLOWED_BASE_URLS")
    if whitelist and models_page and "ops-whitelist-title" in models_page.get("sections", {}):
        shown.append(whitelist["name"])
        listed = sorted({part.strip() for part in (whitelist.get("value") or "").split(",") if part.strip()})
        rows = sorted((row.get("端点") or {}).get("text", "") for row in _table(models_page, whitelist["label"]))
        good &= rows == listed
    intake = api_items.get("PPAP_INTAKE_PAUSED")
    bar = ((deploy or {}).get("sections") or {}).get("受理")
    if intake and bar is not None:
        shown.append(intake["name"])
        good &= ("已暂停受理" in bar) == _is_on(intake.get("value")) and ("正常受理" in bar) != _is_on(intake.get("value"))
    if deploy and (_tables(deploy, "飞书项目插件") or "没有设置飞书项目插件" in deploy["text"]):
        shown += [name for name in PLUGIN_ITEMS if name in api_items]
    expected = sorted(name for name in api_items if name not in ELSEWHERE)
    items["page_items_once_each"] = _known(body is not None and items["pages_read"] is True, sorted(shown) == expected)
    items["page_values_as_api"] = _known(body is not None and items["pages_read"] is True, good)
    # Plugins: the API and the 「部署」 table against the reference, by ID and fingerprints.
    api_plugins = (body or {}).get("plugins", [])
    items["plugins_api"] = _known(
        both,
        sorted(d([p["plugin_id"], p["default"], p["secret_fingerprint"], p["event_token_fingerprint"]]) for p in api_plugins) == ref.get("plugins")
        and all(set(p) == PLUGIN_FIELDS for p in api_plugins),
    )
    on_page = []
    for row in _table(deploy, "飞书项目插件"):
        prints = [re.search(r"指纹 ([0-9a-f]{12})", (row.get(name) or {}).get("text", "")) for name in ("插件密钥", "事件验签")]
        lead = row.get("插件 ID") or {}
        on_page.append(d([(lead.get("mono") or [""])[0], "默认" in lead.get("text", ""), *(m.group(1) if m else None for m in prints)]))
    items["plugins_page"] = _known(ok and read["deploy"], sorted(on_page) == ref.get("plugins"))
    # Bootstrap: names and places only, the same list; release names and what only a rollback reads nowhere.
    bootstrap = (body or {}).get("bootstrap", [])
    items["bootstrap"] = _known(
        body is not None and read["deploy"],
        sorted(row.get("name") for row in bootstrap) == sorted(classes["bootstrap"])
        and all(set(row) == {"name", "location"} and row["location"] in ("部署清单", "部署 Secret") for row in bootstrap)
        and f"部署里的引导项（{len(classes['bootstrap'])}）" in deploy["text"],
    )
    hidden = (set(classes["release"]) | set(classes["rollback"])) - set(classes["items"])
    texts = [page.get("text", "") for page in pages.values()]
    items["no_release_or_rollback_item"] = _known(
        body is not None and items["pages_read"] is True, not (hidden & (set(api_items) | {row.get("name") for row in bootstrap})) and not any(name in text for name in hidden for text in texts)
    )
    # Instances: the 「部署」 table against the cluster, one to one, each on the current revision.
    readers = after.get("readers")
    rows = [
        ((row.get("Pod") or {}).get("text", ""), (row.get("容器") or {}).get("text", ""), (row.get("已加载修订") or {}).get("text", ""), (row.get("状态") or {}).get("text", ""))
        for row in _table(deploy, "各服务已加载的修订")
    ]
    reporting = sorted([row["pod"], row["container"]] for row in (body or {}).get("instances", []) if row.get("reporting"))
    one_to_one = sorted([pod, container] for pod, container, _, _ in rows) == readers and reporting == readers
    current = all(loaded == str(ref.get("revision")) and state == "已是当前修订" for _, _, loaded, state in rows)
    items["instances"] = _known(ok and read["deploy"] and readers is not None and body is not None, bool(readers) and one_to_one and current)

    # ---- by enterprise: the overviews and each enterprise page against the reference ----
    configured = ref.get("configured", {})

    def expected_of(tenant_key: str) -> list:
        # An enterprise with nothing of its own set is listed as not admitted, as the API's overview has it.
        return configured.get(d(tenant_key)) or [False, None, False, 0]

    listed_rows = {}
    for row in _table(listing, "各企业用量"):
        tenant_key = _tenant(_first_link(row, "企业"))
        text = (row.get("设置") or {}).get("text", "")
        if tenant_key:
            listed_rows[tenant_key] = ["已开通" in text, _points(text, r"单独额度 ([\d,]+) 点"), "自带模型" in text, _points(text, r"飞书项目空间 (\d+) 个") or 0]
    covered = {d(k) for k in listed_rows} >= set(configured)
    items["list_settings"] = _known(ok and read["list"], bool(listed_rows) and covered and all(shown == expected_of(k) for k, shown in listed_rows.items()))
    api_rows = {row["tenant_key"]: row["settings"] for row in (usage or {}).get("tenants", [])}
    api_same = {d(k) for k in api_rows} >= set(configured) and all([s["admitted"], s["quota_points"], s["own_model"], s["spaces"]] == expected_of(k) for k, s in api_rows.items())
    items["list_settings_api"] = _known(ok and usage is not None, api_same)
    quotas = {}
    for row in _table(billing, "单独额度的企业"):
        quotas[d(_tenant(_first_link(row, "企业")))] = _points((row.get("单独额度") or {}).get("text", ""), r"([\d,]+) 点")
    no_quota = "没有企业设置单独额度" in (billing or {}).get("text", "")
    items["quota_overview"] = _known(ok and read["billing"], quotas == ref.get("quotas") and (bool(quotas) or no_quota))
    models_by_key = {model["tenant_key"]: model for model in (own_models or {}).get("models", [])}
    items["own_models_api"] = _known(
        ok and own_models is not None,
        {d(k): _model_digest(key, m) for k, m in models_by_key.items()} == ref.get("models") and all(set(m) <= MODEL_FIELDS for m in models_by_key.values()),
    )
    overview = {}
    for row in _table(models_page, "企业自带模型"):
        tenant_key = _tenant(_first_link(row, "企业"))
        overview[tenant_key] = _model_shown(" ".join((row.get(column) or {}).get("text", "") for column in ("端点", "模型 · 推理强度", "密钥")), models_by_key.get(tenant_key))
    no_model = "还没有企业设置自带模型" in (models_page or {}).get("text", "")
    items["own_models_overview"] = _known(read["models"] and own_models is not None, set(overview) == set(models_by_key) and all(overview.values()) and (bool(overview) or no_model))
    registered = []
    for row in _table(feishu, "飞书项目空间"):
        types = row.get("工作项类型") or {}
        count = 0 if types.get("text", "").startswith("不限") else types.get("badges", 0)
        plugin = ((row.get("插件 ID") or {}).get("mono") or [""])[0]
        registered.append(d([plugin, _tenant(_first_link(row, "付费企业")), count, SPACE_STATES.get((row.get("状态") or {}).get("text", ""))]))
    heading = re.search(r"飞书项目空间 (\d+) 个，(\d+) 个生效", _flat(((feishu or {}).get("sections") or {}).get("ops-spaces-title", "")))
    counts = [int(heading.group(1)), int(heading.group(2))] if heading else None
    empty = "还没有登记飞书项目空间" in (feishu or {}).get("text", "")
    items["spaces_overview"] = _known(
        ok and read["feishu"], sorted(registered) == ref.get("page_spaces") and (counts == ref.get("space_counts") or (empty and not registered and ref.get("space_counts") == [0, 0]))
    )

    def named(cell: dict | None, tenant_key: str | None, hinted: bool = True) -> bool:
        text = (cell or {}).get("text", "").strip()
        if not text or (tenant_key and tenant_key in text):
            return False
        return not hinted or not text.startswith(UNNAMED) or bool(text[len(UNNAMED) :].strip(" ·\n"))

    shown_names = [
        named(row.get(column), _tenant(_first_link(row, column)))
        for page, label, column in ((listing, "各企业用量", "企业"), (billing, "单独额度的企业", "企业"), (models_page, "企业自带模型", "企业"), (feishu, "飞书项目空间", "付费企业"))
        for row in _table(page, label)
    ]
    shown_names += [named(row.get("空间"), _tenant(_first_link(row, "付费企业")), hinted=False) for row in _table(feishu, "飞书项目空间")]
    # Each enterprise's 「设置」 page names it in its heading, the note beside it telling apart one without a name.
    shown_names += [named({"text": " · ".join(part for part in page.get("heading") or [] if part)}, _tenant(page["path"])) for page in settings_pages.values()]
    items["names_shown"] = _known(read["list"] and read["billing"] and read["models"] and read["feishu"] and read["settings"], all(shown_names))
    api_spaces = (spaces or {}).get("spaces", [])
    items["spaces_api"] = _known(
        ok and spaces is not None,
        sorted(d([s["plugin_id"], s["project_key"], s["meego_tenant_key"], s["tenant_key"], sorted(s["work_item_type_keys"] or []), s["state"]]) for s in api_spaces) == ref.get("spaces"),
    )
    # Each lined-up enterprise's 「设置」: admission, free points, own model, spaces; its API answer likewise.
    visited, pages_same, answers_same, answers_read = {}, True, True, True
    # The shared free points: the revision's, else the default the API states for it.
    shared = ref.get("shared_quota") if ref.get("shared_quota") is not None else (api_items.get("FEISHU_FREE_TRIAL_QUOTA_POINTS") or {}).get("default")
    shared = int(str(shared).strip()) if shared is not None and str(shared).strip().isdigit() else None
    for page in settings_pages.values():
        tenant_key = _tenant(page["path"])
        want = expected_of(tenant_key)
        visited[d(tenant_key)] = True
        sections = page.get("sections") or {}
        admission, quota, model, served = (sections.get(name, "") for name in ("ops-tenant-admission", "ops-tenant-quota", "ops-tenant-own-model", "ops-tenant-spaces"))
        own = _points(quota, r"单独额度 ([\d,]+) 点")
        shown_model = "企业自带模型" in model
        pages_same &= ("已开通" in admission and "未开通" not in admission) == want[0]
        pages_same &= own == want[1] and (own is not None or (shared is not None and _points(quota, r"共享额度 ([\d,]+) 点") == shared))
        pages_same &= shown_model == want[2] and (not shown_model or _model_shown(model, models_by_key.get(tenant_key))) and (shown_model or "没有设置自带模型" in model)
        pages_same &= (_points(served, r"生效 (\d+) 个") or 0) == want[3]
        answer = _answer(page, next((a["path"] for a in page.get("answers", []) if a["path"].startswith("/ops/tenants/")), ""))
        answers_read &= answer is not None
        answers_same &= answer is None or [answer.get("admitted"), answer.get("quota_points"), answer.get("own_model"), answer.get("spaces")] == want
        if answer:
            answers_same &= shared is not None and answer.get("shared_quota_points") == shared
    lined_up = {d(k) for k, shown in listed_rows.items() if shown[0] or shown[1] is not None or shown[2] or shown[3]}
    items["settings_pages_cover_the_overviews"] = _known(ok and read["list"] and read["settings"], set(visited) == lined_up | set(configured) | set(ref.get("space_payers") or []))
    items["settings_pages"] = _known(ok and read["settings"], pages_same)
    items["settings_api"] = _known(ok and read["settings"] and (answers_read or not answers_same), answers_same)

    # ---- people: the reference against the API by identity, the page against the API by name, enterprise, source ----
    api_operators, api_reviewers = (operators or {}).get("operators", []), (operators or {}).get("reviewers", [])
    # A person who signs in for the first time during the run gets a name: either reference matches.
    api_people = (sorted(d([p["identity"], p["name"], p["fallback"]]) for p in api_operators), sorted(d([p["identity"], p["name"]]) for p in api_reviewers))
    items["people_api"] = _known(ok and operators is not None, any(api_people == (r.get("operators"), r.get("reviewers")) for r in (ref, ref2)))

    # An enterprise without a name reads 「未取得名称 · <what tells it apart>」: compared by the name part, the hint only present.
    def enterprise(row: dict) -> str:
        text = (row.get("企业") or {}).get("text", "")
        if text.startswith(UNNAMED):
            return UNNAMED if text.startswith(UNNAMED + " · ") and text[len(UNNAMED) + 3 :].strip() else ""
        return text

    page_operators = sorted([(row.get("姓名") or {}).get("text", ""), enterprise(row), (row.get("来源") or {}).get("text", "") == "兜底（部署时设定），删不掉"] for row in _table(people, "运营人员"))
    page_reviewers = sorted([(row.get("姓名") or {}).get("text", ""), enterprise(row)] for row in _table(people, "条文审阅人"))
    items["people_page"] = _known(
        read["people"] and operators is not None,
        page_operators == sorted([p["name"], p["enterprise"] or UNNAMED, p["fallback"]] for p in api_operators)
        and page_reviewers == sorted([p["name"], p["enterprise"] or UNNAMED] for p in api_reviewers)
        and (bool(page_reviewers) or "还没有条文审阅人" in (people or {}).get("text", "")),
    )

    # ---- display: names, not storage; configuration names only on 「部署」 ----
    every_name = set(classes["items"]) | set(classes["bootstrap"]) | set(classes["release"]) | set(classes["rollback"]) | set(api_items)
    outside = [page.get("text", "") for name, page in pages.items() if name != "deploy"]
    items["names_only_on_deploy"] = _known(items["pages_read"] is True, not any(name in text for name in every_name for text in outside))
    items["no_stored_json"] = _known(items["pages_read"] is True, not any(re.search(r'[\[{]\s*"', text) for text in texts))
    identifiers = set(listed_rows) | {row["tenant_key"] for row in (usage or {}).get("tenants", [])} | set(models_by_key)
    identifiers |= {s[field] for s in api_spaces for field in ("tenant_key", "project_key", "meego_tenant_key")}
    identifiers |= {part for p in api_operators + api_reviewers for part in p["identity"].split(":", 1)}
    items["no_identifiers_shown"] = _known(items["pages_read"] is True, not any(value in text for value in identifiers if len(value) >= 6 for text in texts))

    # ---- plaintext and derived content, in the API and a worker container ----
    answers_text = [answer["text"] for page in pages.values() for answer in page.get("answers", [])]
    text = "\n".join(texts + answers_text)
    leaks = []
    for deployment, container in (("ppap-current-api", "api"), ("ppap-current-worker", "worker")):
        names = _secret_names(deployment, container)
        found = _exec(PLAINTEXT, {"key": key, "role": container, "bootstrap": names, "text": text}, container=container) if names is not None and items["pages_read"] else {"ok": False}
        leaks.append({**found, "referenced": len(names or [])})
    items["no_plaintext"] = all(found["hits"] == 0 and found["derived_hits"] == 0 and found["secrets_checked"] > 0 for found in leaks) if all(found.get("ok") for found in leaks) else None

    outcome = _verdict_of(items)
    evidence = {
        "tested": config["commit"],
        "reference_changed": changed,
        "items_expected": len(classes["items"]),
        "items_listed": len(api_items),
        "secret_items": sum(bool(item.get("secret")) for item in api_items.values()),
        "plugins": len(ref.get("plugins") or []),
        "bootstrap_expected": len(classes["bootstrap"]),
        "instances": len(readers or []),
        "enterprises_listed": len(listed_rows),
        "enterprises_with_settings": len(configured),
        "settings_pages_opened": len(settings_pages),
        "own_quotas": len(ref.get("quotas") or {}),
        "own_models": len(ref.get("models") or {}),
        "spaces": (ref.get("space_counts") or [None])[0],
        "operators": len(ref.get("operators") or []),
        "reviewers": len(ref.get("reviewers") or []),
        "slowest_page_ms": max((ms for ms in shown_ms if ms is not None), default=None),
        "pages_opened_other_than_once": reopened,
        "plaintext_checked_in": sum(bool(found.get("ok")) for found in leaks),
        "plaintext_secrets_checked": [found.get("secrets_checked", 0) for found in leaks],
        # Of the deployment Secret's items each container references, how many are set in it.
        "plaintext_bootstrap_set": [[found.get("bootstrap", 0), found["referenced"]] for found in leaks],
        "unread": sorted(name for name, value in items.items() if value is None),
        "inconsistent": sorted(name for name, value in items.items() if value is False),
        "items": items,
    }
    _write(run / "verdict.json", {**evidence, "outcome": outcome, "at": time.time()})
    for path in run.glob("page-*.json"):
        path.unlink()
    print(json.dumps(evidence, sort_keys=True, ensure_ascii=False))
    print({"PROVEN": "O3: PROVEN", "INCONSISTENT": "O3: NOT_PROVEN — inconsistent: report the items above", "UNREAD": "O3: NOT_PROVEN — unread only: report to the owner"}[outcome])


def clean(run: Path) -> None:
    """Deletes the run with its references once the verdict is recorded."""
    shutil.rmtree(run)
    print("cleaned")


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("init")
    start.add_argument("--run", type=Path, required=True)
    start.add_argument("--commit", required=True)
    for name in ("reference", "verdict", "clean"):
        sub.add_parser(name).add_argument("--run", type=Path, required=True)
    page = sub.add_parser("snippet")
    page.add_argument("--page", choices=(*PAGES, "next", "settings"), required=True)
    keep = sub.add_parser("take")
    keep.add_argument("--run", type=Path, required=True)
    keep.add_argument("--name", choices=(*PAGES, "settings"), required=True)
    keep.add_argument("answer", type=Path)
    args = parser.parse_args()
    if args.command == "snippet":
        print(snippet(args.page))
        return
    if args.command == "init":
        if not re.fullmatch(r"[0-9a-f]{40}", args.commit):
            sys.exit("give the full 40-character commit")
        init(args.run, args.commit)
        return
    if args.command == "take":
        take(args.run, args.name, args.answer)
        return
    {"reference": reference, "verdict": verdict, "clean": clean}[args.command](args.run)


if __name__ == "__main__":
    main()
