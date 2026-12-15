"""Runner of the /ops live acceptance O12 (apps/web/README.md「运营后台验收」): the release that moves the admission list
into the configuration and the Feishu Project spaces into their own table keeps every enterprise's admission, every
space's registration and the plugin credentials as they were. Not part of CI; run only for that release (again after a
rollback), inside the release SOP (deploy/tke/README.md「发布 SOP」), which the owner approves.

    (SOP: intake paused, unfinished work at 0; then, within the hour before the snapshot:)
    release.py init --run DIR --previous PREV --commit TESTED [--re-release]
                                       # DIR new; PREV: the build running now, the one main's deploy/tke/current.yaml
                                       # records; TESTED: the release, pushed; this folder and the contract tests
                                       # committed; contract tests on TESTED (they need the schema database of
                                       # tests/README.md「Schema」); --re-release: an earlier release migrated the spaces
                                       # and was rolled back (a first release must find nothing migrated)
    release.py snapshot --run DIR      # once, in a running PREV API container, right before init-db; it says whether
                                       # init-db may run (the Story's Given, a re-release after a rollback included); a
                                       # snapshot not taken (or interrupted, or init-db run since `init`) closes O12 not
                                       # proven
    (SOP: migrations ConfigMap, init-db; right after recreating its Job, `check` once: it records that Job; then roll
    out every Deployment; deploy/tke/current.yaml rewritten for TESTED)
    release.py check --run DIR         # once TESTED runs everywhere and init-db has finished (until then it reads nothing
                                       # and may be run again): the reference in a TESTED API container, read once (an
                                       # interrupted read is unread); init-db run more than once is not proven, the owner
                                       # decides; a Job first seen when earlier ones could have left no trace is unread
    release.py instances --run DIR     # when `check` did not find every instance on the revision (verdict asks for it),
                                       # 5 minutes after it
    release.py serve --run DIR         # in the background, after `check`: takes each page once, until `verdict`
    (browser, the operator signed in, window 1440x900) run what `release.py snippet --page P` prints with the browser
    tool's javascript call, on: /ops with no query (P=list); /ops/config?tab=feishu (P=feishu, then P=queue);
    /ops/config?tab=deploy (P=deploy); then P=next, which opens the next paying enterprise's 入口, and P=entries there,
    until P=next answers {"left": -1}; last, anywhere under /ops, P=api
    release.py verdict --run DIR       # once, before intake resumes: O12's verdict up to resuming, the evidence to record
    (SOP: resume intake)
    release.py watch --run DIR         # within 24 hours of resuming, at most 3 times; once 24 hours have passed, and
                                       # before the next release, the last look, which closes O12. Every look counts and
                                       # is kept, read or not (an interrupted one too); the last one unread closes O12 not
                                       # proven; a look finding intake not resumed is never the last one

On a NOT_PROVEN verdict (the Story's 出错收尾), intake stays paused. Only unread items or unclear endings, the rest
consistent: report to the owner, and once they resume intake, `close --run DIR`. Otherwise one of (also when the owner
decides on a rollback after resuming: pause intake and let unfinished work reach 0 first):
    release.py rolled-back --run DIR   # after the ConfigMap (if its list differed) and the Deployments and the CronJob
                                       # run PREV again: its admission list, spaces, plugins and the ConfigMap's list
                                       # against the snapshot, the old table still empty, every instance loading
    release.py corrected --run DIR     # after the owner approved opening or closing the differing enterprises in
                                       # TESTED's back office, 3 minutes after the last one: the list against the
                                       # snapshot, nothing else changed
    release.py close --run DIR         # after a rollback or correction readback, or init-db run more than once with
                                       # TESTED kept, once intake is resumed
    release.py clean --run DIR         # once O12's window is closed (or init-db failed, no snapshot was taken, or the
                                       # snapshot said not to release): deletes the run with its snapshot

init-db Jobs are seen through their object and Kubernetes' events (kept about an hour from their last update): one
created and deleted before `init` is not seen; when the events no longer reach back to `init` at the snapshot, or to the
snapshot when `check` first sees the Job, init-db is unread, not succeeded.

Nothing leaves a container but counts, salted digests (HMAC with a one-off key of this run, passed on stdin) and
fingerprints. Page answers go from the browser to the local listener into DIR (0700, files 0600), never through the
browser tool's answer, and `verdict` deletes them. Printed evidence is counts and booleans only. Each verdict item is
true (consistent), false (inconsistent: 出错收尾) or null (unread: report, do not roll back). Run it from the repository
root with `uv run --no-sync python tests/live/ops/release.py`.
"""

from __future__ import annotations

import argparse
import hmac
import http.server
import json
import re
import secrets
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import config as o3
import run as o1

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
SITE = "https://ppap.icoastline.com"
PORT = 58112
SCRIPTS = ("tests/live/ops/release.py", "tests/live/ops/config.py", "tests/live/ops/run.py")
TEST_FILES = (
    "tests/schema/test_meego_spaces_migration.py",
    "apps/api/tests/test_ops_tenants.py",
    "apps/api/tests/test_meego.py",
    "apps/api/tests/test_identity.py",
)
# The Story's 前提, each by the tests that prove it.
CONTRACT_TESTS = (
    # 迁移只新增 / 每次发布都重跑: carried over once, checked in the same transaction, the old table's rows stop it, no
    # revision or no list writes nothing.
    "tests/schema/test_meego_spaces_migration.py::test_the_static_registration_and_admission_list_are_carried_over_once",
    "tests/schema/test_meego_spaces_migration.py::test_rows_in_the_unused_registration_table_stop_the_migration",
    "tests/schema/test_meego_spaces_migration.py::test_without_a_revision_or_a_list_nothing_is_written",
    # 本版写的每份修订原样保留上一版要读的项; the static registration is kept but not served.
    "apps/api/tests/test_ops_tenants.py::test_writes_keep_what_the_previous_version_reads",
    "apps/api/tests/test_ops_tenants.py::test_a_revert_keeps_what_only_a_rollback_reads",
    # 新版只从修订读名单: the deployment's list admits an enterprise the revision closed, and it is refused.
    "apps/api/tests/test_ops_tenants.py::test_closing_an_enterprise_ends_its_sessions_and_its_refused_sign_ins_wait_for_an_operator",
    "apps/api/tests/test_ops_tenants.py::test_admission_is_never_emptied_nor_closed_to_an_operators_enterprise",
    "apps/api/tests/test_identity.py::HttpAuthTests::test_production_without_an_admission_list_admits_nobody",
    # 插件凭据的存储不变，后台显示插件 ID、按插件算指纹.
    "apps/api/tests/test_ops_tenants.py::test_clause_reviewers_are_people_kept_in_the_back_office_and_plugins_show_by_their_id",
    "apps/api/tests/test_ops_tenants.py::test_each_plugin_is_changed_alone_and_one_serving_spaces_is_kept",
    # 类型为空表示不限; 迁入的登记不设启用时间; 卸载与再登记.
    "apps/api/tests/test_ops_tenants.py::test_a_carried_over_space_ends_when_uninstalled_and_a_late_removal_spares_its_new_registration",
    "apps/api/tests/test_meego.py::test_only_registered_spaces_admit_and_a_moved_registration_rebuilds_the_member_in_the_new_enterprise",
)
LOOKS = 3  # looks within the 24 hours after resuming; the closing look comes once they have passed
WINDOW = timedelta(hours=24)
LAG = timedelta(minutes=3)  # instances load a new revision within about a minute; 3 minutes without is lagging
# Where each page is read: path and query exactly (the list unfiltered, on its first page).
PAGES = {"list": ("/ops", ""), "feishu": ("/ops/config", "?tab=feishu"), "deploy": ("/ops/config", "?tab=deploy")}
API_PATHS = ("/ops/config", "/ops/meego-spaces", "/ops/usage", "/ops/changes", "/ops/operators")
# The containers that read the configuration, by the Deployment's pod label (公共约定「读配置的实例」).
READERS = o3.SERVICES

# Shared by the container programs: the run's digest, an independent opening of a sealed configuration item (only the
# encryption algorithm, not the product's configuration loading), a read-only connection, and the memory check.
COMMON = r"""
import hashlib, hmac, json, os, sys
from datetime import datetime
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
if headroom() < data.get("headroom_mb", 64) << 20:
    print(json.dumps({"ok": False, "error": "too_little_memory"})); sys.exit()
import psycopg
from cryptography.fernet import Fernet
env = os.environ
FERNET = Fernet(env["PPAP_MODEL_CREDENTIAL_ENCRYPTION_KEY"].strip().encode("ascii"))
def opened(name, sealed):
    if not sealed:
        return None
    body = json.loads(FERNET.decrypt(sealed["ciphertext"].encode("ascii")))
    if body.get("name") != name or fp(body.get("value", "")) != sealed.get("fingerprint"):
        raise ValueError("unreadable sealed item " + name)
    return body["value"]
conn = psycopg.connect(host=env["PPAP_PG_HOST"], port=int(env.get("PPAP_PG_PORT") or 5432), dbname=env["PPAP_PG_DATABASE"],
                       user=env["PPAP_PG_API_USER"], password=env["PPAP_PG_API_PASSWORD"], connect_timeout=10,
                       options="-c default_transaction_read_only=on")
def latest():
    row = conn.execute("SELECT id, config_values, config_secrets, api_secrets, author_name, created_at FROM product.config_revisions ORDER BY id DESC LIMIT 1").fetchone()
    return {"id": row[0], "values": row[1], "shared": row[2], "api": row[3], "author": row[4], "at": row[5]}
def listed(value):
    return sorted({part.strip() for part in (value or "").split(",") if part.strip()})
def plugins(sealed):
    default = (opened("PPAP_MEEGO_PLUGIN_ID", sealed.get("PPAP_MEEGO_PLUGIN_ID")) or "").strip()
    default_secret = opened("PPAP_MEEGO_PLUGIN_SECRET", sealed.get("PPAP_MEEGO_PLUGIN_SECRET"))
    others = json.loads(opened("PPAP_MEEGO_PLUGINS", sealed.get("PPAP_MEEGO_PLUGINS")) or "{}")
    tokens = json.loads(opened("PPAP_MEEGO_EVENT_TOKENS", sealed.get("PPAP_MEEGO_EVENT_TOKENS")) or "{}")
    ids = list(dict.fromkeys(p for p in [default, *(str(k).strip() for k in others)] if p))
    return sorted(d([p, fp(default_secret if p == default else others.get(p)), fp(tokens.get(p))]) for p in ids)
def revision_digests(rev):
    return {"values": {n: d(v) for n, v in rev["values"].items() if n != "PPAP_CURRENT_TENANT_ALLOWLIST"},
            "shared": {n: d(v) for n, v in rev["shared"].items()}, "api": {n: d(v) for n, v in rev["api"].items()}}
def loads():
    return [{"pod": r[0], "container": r[1], "revision": r[2], "failed": r[3] is not None} for r in conn.execute("SELECT pod, container, revision, failure FROM product.config_loads")]
"""

# In the running previous API container, before init-db: the deployment's admission list, the static registration, the
# current revision item by item, the plugin credentials, and what is open in Feishu Project and notifications. After a
# rollback, the same reads in the previous version again.
SNAPSHOT = (
    COMMON
    + r"""
with conn.transaction():
    rev = latest()
    at = conn.execute("SELECT now()").fetchone()[0]
    old_rows = conn.execute("SELECT count(*) FROM product.meego_installations").fetchone()[0]
    static = json.loads((rev["values"].get("PPAP_MEEGO_CONFIGURATION_INSTALLATIONS") or "").strip() or "{}")
    spaces = [(str(p).strip(), s["project_key"].strip(), s["meego_tenant_key"].strip(), s["ppap_tenant_key"].strip(), sorted(s.get("work_item_type_keys") or []))
              for p, items in static.items() for s in items]
    open_ids = {
        "submissions": [r[0] for r in conn.execute("SELECT id::text FROM product.meego_submissions WHERE closed_at IS NULL")],
        "writebacks": [r[0] for r in conn.execute("SELECT id::text FROM engine.jobs WHERE kind = 'meego_writeback' AND status IN ('queued', 'leased')")],
        "notifications": [r[0] for r in conn.execute("SELECT id::text FROM engine.jobs WHERE kind = 'feishu_notification' AND status IN ('queued', 'leased')")],
    }
    admitted = listed(env.get("PPAP_CURRENT_TENANT_ALLOWLIST"))
    # Spaces migrated by an earlier release (a re-release after a rollback): what the new table serves now.
    migrated, new_active, new_dated = False, [], 0
    if conn.execute("SELECT to_regclass('product.meego_space_migration') IS NOT NULL").fetchone()[0]:
        migrated = conn.execute("SELECT count(*) FROM product.meego_space_migration").fetchone()[0] > 0
    if migrated:
        for r in conn.execute("SELECT plugin_id, project_key, meego_tenant_key, ppap_tenant_key, work_item_type_keys, enabled_at FROM product.meego_spaces WHERE disabled_at IS NULL"):
            new_active.append(d([r[0], r[1], r[2], r[3], sorted(r[4] or [])]))
            new_dated += r[5] is not None
    paused = str(rev["values"].get("PPAP_INTAKE_PAUSED", "")).strip().lower() == "true"
    # Unfinished work as the release SOP counts it (the back office's 进行中), by the running version's own query.
    try:
        from product.runtime_config import UNFINISHED_WORK
        unfinished = conn.execute(UNFINISHED_WORK + " SELECT count(*) FROM work").fetchone()[0]
    except Exception:
        unfinished = None
    print(json.dumps({"ok": True, "revision": rev["id"], "revision_at": rev["at"].isoformat(), "at": at.isoformat(), "old_rows": old_rows, "intake_paused": paused, "unfinished": unfinished,
        "revision_has_allowlist": "PPAP_CURRENT_TENANT_ALLOWLIST" in rev["values"],
        "revision_allowlist": sorted(d(k) for k in listed(rev["values"].get("PPAP_CURRENT_TENANT_ALLOWLIST"))),
        "migrated_before": migrated, "new_active": sorted(new_active), "new_active_dated": new_dated,
        "static_unrestricted": all(not types for *_, types in spaces),
        "allowlist": sorted(d(k) for k in admitted), "allowlist_count": len(admitted),
        "items": revision_digests(rev),
        "spaces": sorted(d([p, project, mt, payer, types]) for p, project, mt, payer, types in spaces),
        "page_spaces": sorted(d([p, payer, len(types)]) for p, _, _, payer, types in spaces),
        "payers": sorted({d(payer) for _, _, _, payer, _ in spaces}),
        "plugins": plugins({**rev["shared"], **rev["api"]}),
        "open": {kind: sorted(d(i) for i in ids) for kind, ids in open_ids.items()},
        "loads": loads()}))
"""
)

# Whether intake is paused in the current revision (出错收尾 closes the window only once it is resumed).
INTAKE = (
    COMMON
    + r"""
with conn.transaction():
    rev = latest()
print(json.dumps({"ok": True, "paused": str(rev["values"].get("PPAP_INTAKE_PAUSED", "")).strip().lower() == "true"}))
"""
)

# In a TESTED API container after init-db and the rollout: the same reads on the migrated state, what became of the
# items open at the snapshot, and what ended in the window (since, until] for a reason registration or admission gives.
# Whether a registration covered an item at a moment is rebuilt from the snapshot's static registration and the change
# log of the spaces: the static one until its space's first change, then each registration until its space's next change
# (registered ones bound by their time: a submission created before it does not belong to it). Admission is the revision
# then in force, before any revision carried a list the snapshot's.
CHECK = (
    COMMON
    + r"""
from collections import Counter, defaultdict
from datetime import timedelta
since, until, wanted, admitted_then = data["since"], data.get("until"), data["open"], set(data["allowlist"])
PAUSED = ("true",)
# Instances load a new revision within about a minute and count as late after 3: an ending this close to a change of
# the enterprise's admission is unclear.
LAG = timedelta(minutes=3)
def object_of(ref):
    return (str(ref or "").split("/") + ["", ""])[:2]
with conn.transaction():
    now = conn.execute("SELECT now()").fetchone()[0]
    rev = latest()
    after = [{"id": r[0], "migration": r[1] == "上线迁移"} for r in conn.execute(
        "SELECT id, author_name FROM product.config_revisions WHERE id > %s ORDER BY id", (data["revision"],))]
    history = [(r[0], r[1]) for r in conn.execute("SELECT created_at, config_values->>'PPAP_CURRENT_TENANT_ALLOWLIST' FROM product.config_revisions ORDER BY id")]
    def with_secret(sealed):
        # The plugins whose secret the revision holds: the registration check refuses queued work of a plugin without one.
        default = (opened("PPAP_MEEGO_PLUGIN_ID", sealed.get("PPAP_MEEGO_PLUGIN_ID")) or "").strip()
        others = json.loads(opened("PPAP_MEEGO_PLUGINS", sealed.get("PPAP_MEEGO_PLUGINS")) or "{}")
        held = {str(k).strip() for k, v in others.items() if v}
        return held | {default} if default and opened("PPAP_MEEGO_PLUGIN_SECRET", sealed.get("PPAP_MEEGO_PLUGIN_SECRET")) else held
    secrets_history = [(r[0], with_secret({**r[1], **r[2]})) for r in conn.execute("SELECT created_at, config_secrets, api_secrets FROM product.config_revisions ORDER BY id")]
    def secret_at(at, plugin):
        held = None
        for created, plugins_then in secrets_history:
            if created > at:
                break
            held = plugins_then
        return None if held is None else plugin in held
    def admitted_at(at, key):
        value = None
        for created, admitted_value in history:
            if created > at:
                break
            value = admitted_value
        return d(key) in admitted_then if value is None else key in listed(value)
    first = conn.execute("SELECT config_values->>'PPAP_MEEGO_CONFIGURATION_INSTALLATIONS' FROM product.config_revisions WHERE id = %s", (data["revision"],)).fetchone()
    static = json.loads(((first and first[0]) or "").strip() or "{}")
    rows = conn.execute("SELECT plugin_id, project_key, meego_tenant_key, ppap_tenant_key, work_item_type_keys, enabled_at, disabled_at FROM product.meego_spaces").fetchall()
    tenant_of = {(r[0], r[1]): r[2] for r in rows}
    changes = defaultdict(list)
    for r in conn.execute("SELECT plugin_id, project_key, ppap_tenant_key, action, work_item_type_keys, created_at FROM product.meego_space_changes ORDER BY id"):
        changes[(r[0], r[1])].append(r)
    spans = []
    for plugin, items in static.items():
        for s in items:
            space = (str(plugin).strip(), s["project_key"].strip())
            later = changes.get(space)
            spans.append((*space, s["meego_tenant_key"].strip(), s["ppap_tenant_key"].strip(), set(s.get("work_item_type_keys") or []), None, later[0][5] if later else None))
    for space, items in changes.items():
        for i, (plugin, project, payer, action, types, at) in enumerate(items):
            if action == "registered":
                spans.append((plugin, project, tenant_of.get(space), payer, set(types or []), at, items[i + 1][5] if i + 1 < len(items) else None))
    moments = [created for created, _ in history]
    def changed(read, at, arg):
        # Whether some revision within (at - 3 minutes, at] changed what `read` gives.
        points = [at - LAG, *(m for m in moments if at - LAG < m <= at)]
        return len({read(point, arg) for point in points}) > 1
    def admitted_state(at, key):
        # Not admitted then: not covered. Admitted, but the admission changed just before: unclear.
        if not admitted_at(at, key):
            return False
        return None if changed(admitted_at, at, key) else True
    def secret_state(at, plugin):
        held = secret_at(at, plugin)
        if held is None:
            return None
        if not held:
            return False
        return None if changed(secret_at, at, plugin) else True
    def both(*states):
        return False if False in states else None if None in states else True
    def settled(starts, admitted=True):
        # True: a migrated registration served it and its enterprise was admitted; None: unclear (served by one
        # registered after the release, which is also checked against Feishu Project's installs, or admission just
        # changed); False: not served.
        if not starts or admitted is False:
            return False
        return None if admitted is None or any(start is not None for start in starts) else True
    def covered(plugin, ref, meego_tenant, payer, created, at):
        project, kind = object_of(ref)
        starts = [start for p, k, t, y, types, start, end in spans
                  if (p, k, t, y) == (plugin, project, meego_tenant, payer) and (not types or kind in types)
                  and (start is None or start <= at and created >= start) and (end is None or at < end)]
        return settled(starts, both(admitted_state(at, payer), secret_state(at, plugin)) if starts else True)
    def entered(plugin, meego_tenant, at):
        # Covered by a serving registration of that plugin and Feishu Project tenant; unclear as well when a paying
        # enterprise's admission changed just before.
        serving = [(start, payer) for p, k, t, y, types, start, end in spans if (p, t) == (plugin, meego_tenant) and (start is None or start <= at) and (end is None or at < end)]
        lagging = any(changed(admitted_at, at, payer) for _, payer in serving) or changed(secret_at, at, plugin)
        return settled([start for start, _ in serving], None if lagging else True)
    migration = None
    if conn.execute("SELECT to_regclass('product.meego_space_migration') IS NOT NULL").fetchone()[0]:
        ran = conn.execute("SELECT spaces, migrated_at FROM product.meego_space_migration").fetchone()
        migration = ran and {"spaces": ran[0], "after_snapshot": ran[1] > datetime.fromisoformat(since)}
    active = [r for r in rows if r[6] is None]
    old_rows = conn.execute("SELECT count(*) FROM product.meego_installations").fetchone()[0]
    # What became of the items open at the snapshot, by state and reason (diagnostic only).
    became = Counter()
    for r in conn.execute("SELECT id::text, state, reason_code, closed_at IS NULL FROM product.meego_submissions"):
        if d(r[0]) in wanted["submissions"]:
            became["submission:" + ("open" if r[3] else f"{r[1]}:{r[2]}")] += 1
    for kind, job in (("writeback", "meego_writeback"), ("notification", "feishu_notification")):
        for r in conn.execute("SELECT id::text, status, result->>'state', result->>'reason' FROM engine.jobs WHERE kind = %s", (job,)):
            if d(r[0]) in wanted[kind + "s"]:
                became[f"{kind}:" + ("open" if r[1] in ("queued", "leased") else f"{r[1]}:{r[2]}:{r[3]}")] += 1
    resumed, resume_only_intake = None, None
    if data.get("resumed_after") is not None:
        found = conn.execute(
            "SELECT id, created_at FROM product.config_revisions WHERE id > %s AND lower(btrim(coalesce(config_values->>'PPAP_INTAKE_PAUSED', ''))) <> ALL(%s) ORDER BY id LIMIT 1",
            (data["resumed_after"], list(PAUSED))).fetchone()
        if found:
            resumed = found[1]
            # The resuming revision changes nothing but the pause: coverage follows the revisions, so one that lost an
            # enterprise or a plugin's secret there would hide what it ends.
            pair = conn.execute("SELECT config_values, config_secrets, api_secrets FROM product.config_revisions WHERE id <= %s ORDER BY id DESC LIMIT 2", (found[0],)).fetchall()
            def kept(r):
                return ({n: v for n, v in r[0].items() if n != "PPAP_INTAKE_PAUSED"}, r[1], r[2])
            resume_only_intake = len(pair) == 2 and kept(pair[0]) == kept(pair[1])
    steps = None
    if data.get("changes_after") is not None:
        steps, prior = [], None
        for value, in conn.execute("SELECT config_values->>'PPAP_CURRENT_TENANT_ALLOWLIST' FROM product.config_revisions WHERE id >= %s ORDER BY id", (data["changes_after"],)):
            if prior is not None:
                steps.append(sorted(d(k) for k in set(prior) ^ set(listed(value))))
            prior = listed(value)
    end = resumed + timedelta(hours=data["window_hours"]) if resumed and data.get("window_hours") else None
    bounds = {"since": since, "until": min(now, end) if end else (until or now)}
    WINDOW = "{at} > %(since)s::timestamptz AND {at} <= %(until)s::timestamptz"
    # Writebacks the registration refused: by the release when covered, unclear without their submission.
    writebacks = conn.execute(
        "SELECT j.id::text, j.updated_at, s.plugin_id, s.object_ref, s.meego_tenant_key, t.external_key, s.created_at FROM engine.jobs j "
        "LEFT JOIN product.meego_submissions s ON s.round_id::text = j.payload->>'round_id' AND s.tenant_id = j.tenant_id AND s.state = 'accepted' AND s.contract IS NOT NULL "
        "LEFT JOIN product.tenants t ON t.id = s.tenant_id "
        "WHERE j.kind = 'meego_writeback' AND j.result->>'reason' = 'installation_not_registered' AND " + WINDOW.format(at="j.updated_at"), bounds).fetchall()
    verdicts = defaultdict(set)
    for job_id, at, plugin, ref, meego_tenant, payer, created_at in writebacks:
        verdicts[job_id].add(None if plugin is None else covered(plugin, ref, meego_tenant, payer, created_at, at))
    writebacks_covered = sum(v == {True} for v in verdicts.values())
    writebacks_unknown = sum(None in v or v == {True, False} for v in verdicts.values())
    # Refusals that leave no submission: opening the plugin in a Feishu Project tenant with no registered space, and a
    # Feishu sign-in of an enterprise not admitted (each kept with its latest time).
    entries = [entered(r[0], r[1], r[2]) for r in conn.execute("SELECT plugin_id, meego_tenant_key, last_at FROM product.meego_entry_attempts WHERE " + WINDOW.format(at="last_at"), bounds)]
    sign_ins = [admitted_state(r[1], r[0]) for r in conn.execute("SELECT tenant_key, last_at FROM product.tenant_access_denials WHERE " + WINDOW.format(at="last_at"), bounds)]
    denied = conn.execute(
        "SELECT s.closed_at, s.plugin_id, s.object_ref, s.meego_tenant_key, t.external_key, s.created_at "
        "FROM product.meego_submissions s JOIN product.tenants t ON t.id = s.tenant_id "
        "WHERE s.state = 'blocked' AND s.reason_code = 'meego_access_denied' AND " + WINDOW.format(at="s.closed_at"), bounds).fetchall()
    denied_covered = sum(covered(r[1], r[2], r[3], r[4], r[5], r[0]) is not False for r in denied)
    suppressed = conn.execute(
        "SELECT j.updated_at, t.external_key FROM engine.jobs j JOIN product.tenants t ON t.id = j.tenant_id WHERE j.kind = 'feishu_notification' "
        "AND j.result->>'state' = 'suppressed' AND j.result->>'reason' = 'notification_tenant_not_admitted' AND " + WINDOW.format(at="j.updated_at"), bounds).fetchall()
    suppressed_states = [admitted_state(r[0], r[1]) for r in suppressed]
    suppressed_covered = suppressed_states.count(True)
    # A real submission got through the registration check: accepted, waiting for approval, or stopped for a reason
    # other than no access, the preparation timing out or Feishu Project being unavailable (a replaced one does not count).
    created = conn.execute(
        "SELECT count(*), count(*) FILTER (WHERE state IN ('accepted', 'waiting') OR (state = 'blocked' AND reason_code NOT IN ('meego_access_denied', 'preparation_timeout', 'meego_unavailable'))) "
        "FROM product.meego_submissions WHERE " + WINDOW.format(at="created_at"), {**bounds, "since": max(datetime.fromisoformat(since), resumed) if resumed else since}).fetchone()
    print(json.dumps({"ok": True, "now": now.isoformat(), "revision": rev["id"], "revision_at": rev["at"].isoformat(), "after": after,
        "intake_paused": str(rev["values"].get("PPAP_INTAKE_PAUSED", "")).strip().lower() in PAUSED,
        "has_allowlist": "PPAP_CURRENT_TENANT_ALLOWLIST" in rev["values"],
        "allowlist": sorted(d(k) for k in listed(rev["values"].get("PPAP_CURRENT_TENANT_ALLOWLIST"))), "items": revision_digests(rev), "migration": migration,
        "spaces": sorted(d([r[0], r[1], r[2], r[3], sorted(r[4])]) for r in active), "spaces_total": len(rows),
        "spaces_with_enabled_at": sum(r[5] is not None for r in active), "old_rows": old_rows,
        "plugins": plugins({**rev["shared"], **rev["api"]}), "became": dict(became),
        "by_release": writebacks_covered + suppressed_covered + entries.count(True) + sign_ins.count(True),
        "unclear": denied_covered + writebacks_unknown + suppressed_states.count(None) + entries.count(None) + sign_ins.count(None),
        "ended": {"writebacks_not_registered": len(verdicts), "writebacks_covered": writebacks_covered, "writebacks_unclear": writebacks_unknown,
                  "submissions_denied": len(denied), "submissions_denied_covered": denied_covered,
                  "notifications_suppressed": len(suppressed), "notifications_suppressed_covered": suppressed_covered, "notifications_suppressed_unclear": suppressed_states.count(None),
                  "entries_refused": len(entries), "entries_refused_covered": entries.count(True), "entries_refused_unclear": entries.count(None),
                  "sign_ins_refused": len(sign_ins), "sign_ins_refused_admitted": sign_ins.count(True), "sign_ins_refused_unclear": sign_ins.count(None)},
        "submissions_since": created[0], "submissions_passed": created[1], "resumed_at": resumed and resumed.isoformat(), "resume_only_intake": resume_only_intake, "admission_steps": steps,
        "window_end": end and end.isoformat(), "loads": loads()}))
"""
)

# Whether a secret, or a piece of 8 characters of one, is in the text on stdin. Secrets: every secret item of every
# revision, from both sealed columns (each plugin's secret and event token on its own, never the stored maps; the
# plugin IDs and the clause reviewers are not secrets), every enterprise's own model key, and the deployment Secret's
# items this container references, as its Deployment names them (the worker's database password is not here, and no API answer can carry it). Pieces also
# found in a non-secret value of any revision, a plugin ID or a person's identity are not counted. Only counts leave.
LEAK = (
    COMMON
    + r"""
BOOTSTRAP_SECRETS = data["bootstrap"]
PER_PLUGIN = ("PPAP_MEEGO_PLUGINS", "PPAP_MEEGO_EVENT_TOKENS")
values, plain, ids, people = [], [], [], listed(env.get("PPAP_PLATFORM_OPERATORS"))
with conn.transaction():
    revisions = conn.execute("SELECT config_values, config_secrets, api_secrets FROM product.config_revisions").fetchall()
    own = [json.loads(FERNET.decrypt(r[0].encode("ascii"))).get("api_key") for r in conn.execute("SELECT key_ciphertext FROM product.tenant_model_credentials")]
for config_values, shared, api in revisions:
    plain += [str(v) for v in config_values.values()]
    people += listed(config_values.get("PPAP_OPS_OPERATORS"))
    for name, sealed in {**shared, **api}.items():
        value = opened(name, sealed)
        if name == "PPAP_CLAUSE_REVIEWERS":
            people += listed(value)
        elif name == "PPAP_MEEGO_PLUGIN_ID":
            ids.append((value or "").strip())
        elif name in PER_PLUGIN:
            parsed = json.loads(value or "{}")
            ids += [str(k).strip() for k in parsed]
            values += [str(v) for v in parsed.values() if v]
        elif value:
            values.append(value)
values = sorted(set(values + [v for v in own if v] + [env[n] for n in BOOTSTRAP_SECRETS if env.get(n)]))
plain += [i for i in ids if i] + people
text = data["text"]
def pieces(value):
    return {value} | {value[i:i + 8] for i in range(0, max(0, len(value) - 7))}
hits = sum(any(p in text and not any(p in other for other in plain) for p in pieces(v)) for v in values)
print(json.dumps({"ok": True, "secrets_checked": len(values), "revisions": len(revisions), "bootstrap": sum(bool(env.get(n)) for n in BOOTSTRAP_SECRETS),
                  "bootstrap_unset": sorted(n for n in BOOTSTRAP_SECRETS if not env.get(n)), "hits": hits}))
"""
)


def _write(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1))
    path.chmod(0o600)


def _read(path: Path):
    return json.loads(path.read_text()) if path.exists() else None


def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=check)


def _blobs() -> dict[str, str]:
    return {name: _git("hash-object", name).stdout.strip() for name in SCRIPTS}


def _start(run: Path) -> dict:
    """The run's record; every step after `init` runs only with the scripts as `init` found them."""
    config = _read(run / "run.json")
    if not config:
        sys.exit("no run: `init` first")
    if config["blobs"] != _blobs():
        sys.exit("the scripts changed since `init`: this run cannot go on")
    return config


def _expected(manifest: str) -> dict:
    """What a deployment record says runs: the build and each image by digest."""
    build = re.search(r"PPAP_BUILD_SHA:\s*\"?([0-9a-f]{40})", manifest)
    images = {name: sorted(set(re.findall(rf"\S*/{name}@sha256:[0-9a-f]{{64}}", manifest))) for name in ("current-app", "current-deep", "current-web")}
    return {"build": build.group(1) if build else None, "images": images}


def _main_expected() -> dict:
    _git("fetch", "-q", "origin", "main")
    return _expected(_git("show", "origin/main:deploy/tke/current.yaml").stdout)


def _tested_expected(commit: str) -> dict:
    """The tested release's record: main's once it is committed there, until then the one this release applied."""
    recorded = _main_expected()
    return recorded if recorded["build"] == commit else _expected((ROOT / "deploy/tke/current.yaml").read_text())


def _deployed(commit: str, expected: dict) -> dict:
    """Whether the public version and every pod of the three Deployments run `commit` as `expected` records it."""
    try:
        with urllib.request.urlopen(f"{SITE}/ppap/version", timeout=15) as response:
            version = json.load(response).get("git_sha")
    except (OSError, ValueError):
        version = None
    checked = mismatched = 0
    for pod in json.loads(o3._kubectl("get", "pods", "-o", "json").stdout)["items"]:
        containers = next((wanted for prefix, wanted in o1.PODS.items() if pod["metadata"]["name"].startswith(prefix)), None)
        if containers is None or pod["status"].get("phase") != "Running" or pod["metadata"].get("deletionTimestamp"):
            continue
        for container in pod["spec"]["containers"]:
            if container["name"] in containers:
                checked += 1
                mismatched += expected["images"][containers[container["name"]]] != [container["image"]]
    found = {
        "version": version == commit,
        "manifest_build": expected["build"] == commit,
        "pods_checked": checked,
        "pods": checked > 0 and mismatched == 0 and all(len(value) == 1 for value in expected["images"].values()),
    }
    found["all"] = found["version"] and found["manifest_build"] and found["pods"]
    return found


def _digest(key: str, value) -> str:
    return hmac.new(bytes.fromhex(key), json.dumps(value, ensure_ascii=False, sort_keys=True).encode(), "sha256").hexdigest()


def _configmap_allowlist(key: str) -> list[str] | None:
    """The admission list the deployment's ConfigMap carries (a read-only get), as the run's digests; None unread."""
    try:
        done = o3._kubectl("get", "configmap", "ppap-current", "-o", "json")
    except subprocess.TimeoutExpired:
        return None
    if done.returncode != 0:
        return None
    value = (json.loads(done.stdout).get("data") or {}).get("PPAP_CURRENT_TENANT_ALLOWLIST")
    return [] if value is None else sorted(_digest(key, part) for part in {part.strip() for part in value.split(",") if part.strip()})


def _bootstrap_names() -> dict[str, bool] | None:
    """The deployment Secret's items the API container references, from its Deployment, each with whether it may be
    unset; None when it takes the whole Secret (then the names are not known without reading it)."""
    try:
        done = o3._kubectl("get", "deployment", "ppap-current-api", "-o", "json")
    except subprocess.TimeoutExpired:
        return None
    if done.returncode != 0:
        return None
    container = next((c for c in json.loads(done.stdout)["spec"]["template"]["spec"]["containers"] if c["name"] == "api"), None)
    if container is None or any("secretRef" in source for source in container.get("envFrom") or []):
        return None
    return {e["name"]: bool(e["valueFrom"]["secretKeyRef"].get("optional")) for e in container.get("env") or [] if (e.get("valueFrom") or {}).get("secretKeyRef")}


def _exec(program: str, payload: dict, timeout: int = 120) -> dict:
    """One read-only run in a running API container; the key and anything else arrive on stdin."""
    pod = next((p for p, c in o3._running() if c == "api"), None)
    if pod is None:
        return {"ok": False, "error": "no_api_container"}
    try:
        done = o3._kubectl("exec", "-i", pod, "-c", "api", "--", "python", "-c", program, stdin=json.dumps(payload), timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timeout"}
    try:
        return json.loads(done.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"ok": False, "error": "no_answer", "exit": done.returncode}


def _no_plaintext(key: str, text: str) -> tuple[bool | None, dict]:
    """One plaintext check (公共约定「明文」) of `text` in an API container, judged as `verdict` judges its own: True none
    found, False found, None not judged (no answer, no secret read, or a referenced deployment item that must be set is
    not). Also the check's answer, counts only."""
    bootstrap = _bootstrap_names()
    leak = _exec(LEAK, {"key": key, "text": text, "bootstrap": sorted(bootstrap)}) if bootstrap is not None else {"ok": False, "error": "deployment_unread"}
    if not leak.get("ok"):
        return None, leak
    required_unset = [name for name in leak.get("bootstrap_unset", []) if not (bootstrap or {}).get(name)]
    return (False if leak["hits"] else None if required_unset or not leak.get("secrets_checked") else True), leak


def _key(run: Path) -> str:
    return (run / "key").read_text().strip()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _verdict_of(items: dict) -> str:
    """PROVEN only when every item holds; an inconsistent one leads to 出错收尾, unread ones only to the owner."""
    if all(value is True for value in items.values()):
        return "PROVEN"
    return "INCONSISTENT" if any(value is False for value in items.values()) else "UNREAD"


def _instances(found: dict) -> dict:
    """Every configuration-reading container of every running pod, ready or not, on the revision without a failure."""
    pods = json.loads(o3._kubectl("get", "pods", "-o", "json").stdout)["items"]
    expected = sorted(
        (pod["metadata"]["name"], container["name"])
        for pod in pods
        if (pod["metadata"].get("labels") or {}).get("k8s-app") in READERS and pod["status"].get("phase") == "Running" and not pod["metadata"].get("deletionTimestamp")
        for container in pod["spec"]["containers"]
        if container["name"] in READERS[pod["metadata"]["labels"]["k8s-app"]]
    )
    loads = {(row["pod"], row["container"]): row for row in found["loads"]}
    current = [loads.get(pair) for pair in expected]
    matched = sum(bool(row) and row["revision"] == found["revision"] and not row["failed"] for row in current)
    starts = [pod["status"].get("startTime") for pod in pods if (pod["metadata"].get("labels") or {}).get("k8s-app") in READERS]
    newest = max([datetime.fromisoformat(found["revision_at"]), *(datetime.fromisoformat(t.replace("Z", "+00:00")) for t in starts if t)])
    settled = _now() - newest >= LAG
    whole = len(expected) > 0 and matched == len(expected)
    return {"instances": len(expected), "instances_matched": matched, "instances_current": True if whole else (False if settled else None)}


def _settling() -> bool:
    """Whether a configuration-reading pod started less than 3 minutes ago (read-only get; unreadable counts as settling)."""
    try:
        pods = json.loads(o3._kubectl("get", "pods", "-o", "json").stdout)["items"]
    except (subprocess.SubprocessError, ValueError, KeyError):
        return True
    starts = [pod["status"].get("startTime") for pod in pods if (pod["metadata"].get("labels") or {}).get("k8s-app") in READERS]
    return any(_now() - datetime.fromisoformat(t.replace("Z", "+00:00")) < LAG for t in starts if t)


def init(run: Path, previous: str, commit: str, re_release: bool) -> None:
    if _git("status", "--porcelain", "--", "tests/live/ops", *TEST_FILES).stdout.strip():
        sys.exit("commit tests/live/ops and the contract tests first: the run uses them as committed")
    expected = _main_expected()
    if expected["build"] != previous:
        sys.exit("main's deploy/tke/current.yaml does not record PREV: init before the release's record is pushed")
    scripts = _git("rev-parse", "HEAD").stdout.strip()
    run.mkdir(mode=0o700, parents=True, exist_ok=False)
    (run / "key").write_text(secrets.token_hex(32))
    (run / "key").chmod(0o600)
    o1.TEST_FILES, o1.CONTRACT_TESTS = TEST_FILES, CONTRACT_TESTS
    tests = o1._contract_tests(run, commit, scripts)
    running = _deployed(previous, expected)
    _write(
        run / "run.json",
        {
            "previous": previous,
            "previous_expected": expected,
            "commit": commit,
            "scripts": scripts,
            "blobs": _blobs(),
            "contract_tests_pass": tests["contract_tests_pass"],
            "previous_running": running,
            # Declared before anything is read: a first release must find nothing migrated at the snapshot.
            "re_release": re_release,
            "at": _now().isoformat(),
        },
    )
    print(
        json.dumps(
            {"contract_tests_pass": tests["contract_tests_pass"], "contract_tests_on_tested_code": tests["contract_tests_on_tested_code"], **{f"previous_{k}": v for k, v in running.items()}},
            sort_keys=True,
        )
    )
    print("may continue" if tests["contract_tests_pass"] and running["all"] else "do not release")


def snapshot(run: Path) -> None:
    config = _start(run)
    if (run / "snapshot.json").exists() or (run / "closed.json").exists():
        sys.exit("the snapshot is taken once")
    if not config["contract_tests_pass"]:
        sys.exit("the contract tests did not pass on the tested commit: do not release")
    running = _deployed(config["previous"], config["previous_expected"])
    if not running["all"]:
        sys.exit("the previous build is not what runs: no snapshot, do not run init-db")
    key = _key(run)

    def failed(reason: str) -> None:
        # 出错收尾: no snapshot, no release; O12 is not proven and its window closes (nothing else to keep).
        _write(run / "closed.json", {"proven": False, "reason": reason, "at": _now().isoformat()})
        sys.exit(f"no snapshot ({reason}): O12 not proven, the window is closed; do not run init-db, report to the owner")

    if (run / "snapshot-started.json").exists():
        failed("interrupted")
    # The init-db Job now: an earlier release's, finished. One created since `init` (or seen creating pods since) means
    # init-db ran before the snapshot; an earlier one that did not succeed waits for the owner (nothing read or written).
    job, events = _job(), _jobs_since(config["at"])
    if job is None or events is None:
        sys.exit("the init-db Job or its events could not be read: try again (nothing read or written)")
    meta, status = job.get("metadata") or {}, job.get("status") or {}
    since_init = meta and datetime.fromisoformat(meta["creationTimestamp"].replace("Z", "+00:00")) >= datetime.fromisoformat(config["at"])
    if meta and not since_init and not status.get("succeeded"):
        sys.exit("an init-db Job from before `init` did not succeed: report to the owner; once they approve deleting it, take the snapshot (nothing read)")
    if not since_init and not events[0] and not events[1]:
        # Events no longer reach back to `init`: a Job run and deleted since may be unseen. Nothing is read or written;
        # a run started again right before the snapshot can still prove it.
        sys.exit("`init` was more than about an hour ago: start a new run (new DIR, `init`) right before the snapshot (nothing read or written)")
    _write(run / "snapshot-started.json", {"at": _now().isoformat()})
    if since_init or events[0]:
        failed("init_db_ran_before_the_snapshot")
    seen_since_init = events[1]
    found = _exec(SNAPSHOT, {"key": key, "headroom_mb": 256})
    if not found.get("ok"):
        failed(found.get("error") or "unread")
    listed = _configmap_allowlist(key)
    if found["migrated_before"] != bool(config.get("re_release")):
        # A first release finding the spaces migrated ran init-db before the snapshot (or the declaration is wrong).
        failed("migrated_before_differs_from_the_declaration")
    # The Story's Given, judged again in the verdict.
    ready = {
        "old_table_empty": found["old_rows"] == 0,
        "intake_paused": found["intake_paused"],
        "unfinished_work_zero": None if found["unfinished"] is None else found["unfinished"] == 0,
        "allowlist_present": found["allowlist_count"] > 0,
        "configmap_carries_the_list": None if listed is None else listed == found["allowlist"],
        # A re-release after a rollback: the spaces an earlier release migrated serve as the snapshot's do, none bound by
        # time, and the revision's list is the deployment's.
        "re_release_consistent": not found["migrated_before"]
        or (found["new_active"] == found["spaces"] and found["new_active_dated"] == 0 and (not found["revision_has_allowlist"] or found["revision_allowlist"] == found["allowlist"])),
        # The Issue migrates the existing spaces as unrestricted: a static registration limited to types stops the release.
        "static_unrestricted": found["static_unrestricted"],
    }
    _write(run / "snapshot.json", {**found, "previous_running": running, "configmap_allowlist": listed, "ready": ready, "init_db_seen_since_init": seen_since_init})
    shown = {
        "allowlist": found["allowlist_count"],
        "spaces": len(found["spaces"]),
        "plugins": len(found["plugins"]),
        "revision_has_allowlist": found["revision_has_allowlist"],
        **{f"open_{k}": len(v) for k, v in found["open"].items()},
        **ready,
    }
    print(json.dumps(shown, sort_keys=True))
    print("init-db may run; once its Job is recreated, run `check` at once (it records the Job)" if all(value is True for value in ready.values()) else "do not release; report to the owner")


def _check_payload(run: Path, snap: dict, **extra) -> dict:
    return {"key": _key(run), "since": snap["at"], "revision": snap["revision"], "allowlist": snap["allowlist"], "open": {"submissions": [], "writebacks": [], "notifications": []}, **extra}


def _job() -> dict | None:
    """The init-db Job now (read-only get): the object, {} when there is none, None when it cannot be read."""
    try:
        done = o3._kubectl("get", "job", "ppap-current-init-db", "-o", "json")
        if done.returncode != 0:
            return {} if "NotFound" in done.stderr else None
        return json.loads(done.stdout or "{}")
    except (subprocess.TimeoutExpired, ValueError):
        return None


def _jobs_since(since: str) -> tuple[set[str], bool] | None:
    """From Kubernetes' events (read-only), the init-db Jobs that created a pod since `since`, as far as events are kept,
    and whether they reach back to it: events are kept about an hour from their last update, so they do when one last
    updated no later than `since` is still there, or `since` is less than 55 minutes back. None when unreadable."""
    try:
        done = o3._kubectl("get", "events", "--field-selector", "involvedObject.kind=Job,involvedObject.name=ppap-current-init-db", "-o", "json")
        if done.returncode != 0:
            return None
        events = json.loads(done.stdout or "{}").get("items") or []
    except (subprocess.TimeoutExpired, ValueError):
        return None
    start = datetime.fromisoformat(since)

    def last(event: dict) -> datetime | None:
        value = (
            (event.get("series") or {}).get("lastObservedTime")
            or event.get("lastTimestamp")
            or event.get("eventTime")
            or event.get("firstTimestamp")
            or event.get("metadata", {}).get("creationTimestamp")
        )
        return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None

    moments = [(event, last(event)) for event in events]
    reaches = _now() - start < timedelta(minutes=55) or any(moment is not None and moment <= start for _, moment in moments)
    jobs = {
        event["involvedObject"]["uid"]
        for event, moment in moments
        if event.get("reason") == "SuccessfulCreate" and event.get("involvedObject", {}).get("uid") and moment is not None and moment > start
    }
    return jobs, reaches


def _init_db(snap: dict) -> tuple[str, str | None]:
    """The init-db Job of this release: recreated after the snapshot and `succeeded`, `failed`, or still `running`;
    with its uid (None while there is none after the snapshot)."""
    job = _job()
    if job is None:
        return "running", None
    meta = job.get("metadata") or {}
    started = meta.get("creationTimestamp")
    if not started or datetime.fromisoformat(started.replace("Z", "+00:00")) <= datetime.fromisoformat(snap["at"]):
        return "running", None
    status = job.get("status") or {}
    if status.get("succeeded"):
        return "succeeded", meta.get("uid")
    failed = any(c.get("type") == "Failed" and c.get("status") == "True" for c in status.get("conditions") or [])
    return ("failed" if failed else "running"), meta.get("uid")


def check(run: Path) -> None:
    config, snap = _start(run), _read(run / "snapshot.json")
    if not snap:
        sys.exit("no snapshot")
    if (run / "check.json").exists():
        sys.exit("the check runs once; use `instances` for a later look at the instances")
    expected = _tested_expected(config["commit"])
    deployed = _deployed(config["commit"], expected)
    job, uid = _init_db(snap)
    seen = _read(run / "init-db.json")
    events = _jobs_since(snap["at"]) if uid else None
    if uid and not seen and events is None:
        sys.exit("the init-db Job's events could not be read: run `check` again (nothing read or written)")
    if uid and not seen:
        # Events expire: when they are unreadable or may no longer reach back to the snapshot (or, at the snapshot, to
        # `init`), a Job run in between may have left no trace.
        blind = events is None or not events[1] or not snap.get("init_db_seen_since_init")
        seen = {"uid": uid, "blind": blind, "at": _now().isoformat()}
        _write(run / "init-db.json", seen)
    # Another Job than the one first seen, or more than one Job creating pods since the snapshot: init-db ran again.
    again = bool(uid and (seen["uid"] != uid or len((events[0] if events else set()) | {uid}) > 1))
    if again:
        # init-db was run again after the one this run saw: 出错收尾 says not again before the cause is known.
        job = "failed"
    # Still on the way (the rollout, the Job): nothing is read or written, and `check` may be run again.
    if job == "running" or (job == "succeeded" and not deployed["all"]):
        print(json.dumps({"init_db": job, "tested_deployed": deployed["all"]}, sort_keys=True))
        sys.exit("not ready yet: nothing was read or written; run `check` again once it is")
    listed = _configmap_allowlist(_key(run))
    # init-db succeeded once: unread when an earlier Job since `init` could have gone unseen.
    once = False if job == "failed" else (None if seen.get("blind") else True)
    ready = {"tested_deployed": deployed["all"], "init_db_job": once, "configmap_carries_the_list": None if listed is None else listed == snap["allowlist"]}
    result = {"deployed": deployed, "expected": expected, "ready": ready, "at": _now().isoformat()}
    if job == "failed":
        # Terminal: the verdict reads it as it is.
        _write(run / "check.json", {**result, "init_db_again": again, "found": {"ok": False, "error": "not_checked"}})
        print(json.dumps({**ready, "init_db_again": again}, sort_keys=True))
        sys.exit(
            "init-db ran more than once: O12 not proven; TESTED may be running, the owner decides (roll back or keep)" if again else "init-db failed: the new version is not up; report to the owner"
        )
    # The one reference read: an interrupted one is not read again.
    _write(run / "check.json", {**result, "found": {"ok": False, "error": "interrupted"}})
    found = _exec(CHECK, _check_payload(run, snap, open=snap["open"]))
    result["found"] = found
    _write(run / "check.json", result)
    if found.get("ok"):
        try:
            result |= _instances(found)
        except (subprocess.SubprocessError, ValueError, KeyError):
            result["instances_current"] = None
        _write(run / "check.json", result)
    print(json.dumps({**ready, "reference": bool(found.get("ok")), **{k: result.get(k) for k in ("instances", "instances_matched", "instances_current")}}, sort_keys=True))


def instances(run: Path) -> None:
    _start(run)
    result = _read(run / "check.json")
    if not result or not result["found"].get("ok") or result.get("instances_current") is True or "instances_again" in result:
        sys.exit("only once, after a check that did not find every instance on the revision")
    if _now() < datetime.fromisoformat(result["at"]) + timedelta(minutes=5):
        sys.exit("at least 5 minutes after the check")
    result["instances_again"] = {"instances_current": None}
    _write(run / "check.json", result)
    found = _exec(CHECK, _check_payload(run, _read(run / "snapshot.json")))
    again = {"instances_current": None}
    if found.get("ok") and found["revision"] == result["found"]["revision"]:
        try:
            again = _instances(found)
        except (subprocess.SubprocessError, ValueError, KeyError):
            pass
    result["instances_again"] = again
    _write(run / "check.json", result)
    print(json.dumps(again, sort_keys=True))


class _Take(http.server.BaseHTTPRequestHandler):
    run: Path

    def _headers(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Access-Control-Allow-Origin", SITE)
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Allow-Methods", "POST")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._headers(204)

    def do_POST(self) -> None:  # noqa: N802
        name = self.path.removeprefix("/take/")
        if self.headers.get("Origin") != SITE or not re.fullmatch(r"(list|feishu|deploy|api|entries-\d{1,2})", name):
            self._headers(403)
            return
        path = self.run / f"page-{name}.json"
        kept = _read(path) if path.exists() else None
        if kept and (name == "api" or _well_read(name, kept.get("page"), _read(self.run / "snapshot.json"))):
            # A page read once, or the API answers once taken, stay: a second capture would replace what was read.
            self._headers(409)
            return
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            page = json.loads(body)
        except ValueError:
            self._headers(400)
            return
        _write(path, {"received": _now().isoformat(), "page": page})
        self._headers(204)

    def log_message(self, *args) -> None:
        pass


def serve(run: Path) -> None:
    _start(run)
    checked = _read(run / "check.json")
    if not checked or not checked["found"].get("ok"):
        sys.exit("serve after a check that read the reference")
    _Take.run = run
    with http.server.ThreadingHTTPServer(("127.0.0.1", PORT), _Take) as server:
        server.timeout = 1
        while not (run / "verdict.json").exists() and run.exists():
            server.handle_request()


# Waits until the page has read its data, then takes its text and tables (each cell's text, links, badges and what it
# sets in a monospace font) and posts them to the local listener.
CAPTURE = """(async () => {
  const name = %s;
  const busy = () => document.querySelector('main [role=status][aria-label^="正在读取"]');
  for (let turn = 0; turn < 60 && busy(); turn++) await new Promise(resolve => setTimeout(resolve, 500));
  const read = table => ({label: table.getAttribute('aria-label'), headers: [...table.querySelectorAll('thead th')].map(th => th.innerText.trim()),
    rows: [...table.querySelectorAll('tbody tr')].map(row => [...row.children].map(cell => ({text: cell.innerText.trim(),
      links: [...cell.querySelectorAll('a[href]')].map(link => link.getAttribute('href')), badges: cell.querySelectorAll('[data-slot=badge]').length,
      mono: [...cell.querySelectorAll('.font-mono')].map(node => node.innerText.trim())})))});
  const page = {name, path: location.pathname, search: location.search, width: innerWidth, ready: !busy(), alerts: document.querySelectorAll('main [role=alert][class*="text-destructive"]').length,
    total: Number((/共 (\\d+) 条/.exec(document.querySelector('main nav[aria-label="分页"]')?.innerText || '') || [])[1]) || null,
    text: document.querySelector('main')?.innerText || '', tables: [...document.querySelectorAll('main table')].map(read)};
  %s
  const stored = await fetch('http://127.0.0.1:%d/take/' + name, {method: 'POST', body: JSON.stringify(page)}).then(r => r.ok, () => false);
  return {name, ready: page.ready, width: innerWidth, tables: page.tables.map(t => [t.label, t.rows.length]), stored};
})()"""
# The enterprise list may span pages: each next page is opened with the pager, read when loaded, and added.
LIST_PAGES = """for (let turn = 0; turn < 20; turn++) {
    const next = document.querySelector('nav[aria-label="分页"] button[aria-label="下一页"]');
    if (!next || next.disabled) break;
    next.click();
    await new Promise(resolve => setTimeout(resolve, 800));
    const table = document.querySelector('main table[aria-label="各企业用量"]');
    if (table) page.tables.push(read(table));
  }"""
QUEUE = """(() => {
  const table = document.querySelector('main table[aria-label="飞书项目空间"]');
  const column = table ? [...table.querySelectorAll('thead th')].map(th => th.innerText.trim()).indexOf('付费企业') : -1;
  const payers = [...new Set([...(table?.querySelectorAll('tbody tr') || [])].map(row => row.children[column]?.querySelector('a[href]')?.getAttribute('href')).filter(Boolean))];
  sessionStorage.setItem('o12-queue', JSON.stringify(payers));
  sessionStorage.setItem('o12-index', '0');
  return {payers: payers.length};
})()"""
NEXT = """(() => {
  const queue = JSON.parse(sessionStorage.getItem('o12-queue') || '[]');
  const next = queue.shift();
  sessionStorage.setItem('o12-queue', JSON.stringify(queue));
  if (!next) { sessionStorage.removeItem('o12-queue'); sessionStorage.removeItem('o12-index'); return {left: -1}; }
  setTimeout(() => location.assign(next), 50);
  return {left: queue.length};
})()"""
# The back office's own API answers, read from the API the page itself uses: runtime-config.json names it, else the
# public configuration does (as the page's connect() does).
API = """(async () => {
  const runtime = await fetch('/ops/runtime-config.json').then(r => r.json(), () => ({}));
  const base = runtime.api_url || await fetch('/public-config').then(r => r.json()).then(c => c.api_url || '', () => '');
  const answers = [];
  for (const path of %s) {
    const response = await fetch(base + path, {credentials: 'include'}).catch(() => null);
    answers.push({path, ok: !!response?.ok, json: (response?.headers.get('content-type') || '').includes('application/json'), text: response ? await response.text() : ''});
  }
  const page = {name: 'api', path: location.pathname, answers};
  const stored = await fetch('http://127.0.0.1:%d/take/api', {method: 'POST', body: JSON.stringify(page)}).then(r => r.ok, () => false);
  return {answers: answers.map(answer => [answer.path, answer.ok, answer.json]), stored};
})()"""


def snippet(page: str) -> str:
    if page == "queue":
        return QUEUE
    if page == "next":
        return NEXT
    if page == "api":
        return API % (json.dumps(list(API_PATHS)), PORT)
    if page == "entries":
        name = "'entries-' + (() => {const i = Number(sessionStorage.getItem('o12-index') || '0'); sessionStorage.setItem('o12-index', String(i + 1)); return i})()"
        return CAPTURE % (name, "", PORT)
    return CAPTURE % (json.dumps(page), LIST_PAGES if page == "list" else "", PORT)


def _tenant(href: str | None) -> str | None:
    if not href:
        return None
    parts = urllib.parse.urlsplit(href).path.split("/")
    return urllib.parse.unquote(parts[2]) if len(parts) > 2 and parts[1] == "ops" and parts[2] else None


def _table(page: dict | None, label: str) -> list[dict]:
    """The rows of the tables so labelled, each as {header: cell}."""
    return [dict(zip(table["headers"], row, strict=False)) for table in (page or {}).get("tables", []) if table["label"] == label for row in table["rows"]]


def _first_link(row: dict, column: str) -> str | None:
    return ((row.get(column) or {}).get("links") or [None])[0]


def _space_on_page(key: str, row: dict, payer: str | None) -> tuple[str, str]:
    """A space as a page shows it: plugin, paying enterprise and how many types (none: any), and its state."""
    types = row.get("工作项类型") or {}
    count = 0 if types.get("text", "").startswith("不限") else types.get("badges", 0)
    plugin = ((row.get("插件 ID") or {}).get("mono") or [""])[0]
    return _digest(key, [plugin, payer, count]), (row.get("状态") or {}).get("text", "")


def _known(ok: bool, value: bool) -> bool | None:
    """An item read from the reference: unread when the reference was not read."""
    return value if ok else None


def _well_read(name: str, page: dict | None, snap: dict) -> bool:
    """A page read well: where it should be, loaded, at a desktop width, with no error notice, with its table when there
    is something to show, and the enterprise list whole (as many rows as its pager counts)."""
    if not page:
        return False
    if name.startswith("entries-"):
        placed, label, expected = _tenant(page["path"]) is not None and page["search"] == "?tab=entries", "飞书项目空间", True
    else:
        placed = (page["path"], page["search"]) == PAGES[name]
        label, expected = {"list": ("各企业用量", True), "feishu": ("飞书项目空间", bool(snap["spaces"])), "deploy": ("飞书项目插件", bool(snap["plugins"]))}[name]
    tabled = not expected or any(table["label"] == label for table in page.get("tables", []))
    whole = name != "list" or page.get("total") is None or len(_table(page, label)) == page["total"]
    return placed and bool(page.get("ready")) and page.get("width", 0) >= 1280 and not page.get("alerts") and tabled and whole


def verdict(run: Path) -> None:
    config = _start(run)
    key, snap, checked = _key(run), _read(run / "snapshot.json"), _read(run / "check.json")
    if not snap or not checked:
        sys.exit("snapshot and check first")
    if (run / "verdict.json").exists():
        sys.exit("the verdict is given once")
    if checked["found"].get("ok") and checked.get("instances_current") is not True and "instances_again" not in checked:
        sys.exit("the check did not find every instance on the revision: run `instances` (5 minutes after the check) first; nothing written")
    found = checked["found"]
    checked_at = datetime.fromisoformat(checked["at"])
    # Pages taken after the check only; each its page as read then.
    pages = {}
    for path in run.glob("page-*.json"):
        taken = _read(path)
        if taken and datetime.fromisoformat(taken["received"]) > checked_at:
            pages[path.stem.removeprefix("page-")] = taken["page"]
    ok = bool(found.get("ok"))
    items: dict[str, bool | None] = {f"given_{name}": value for name, value in snap["ready"].items()}
    items["contract_tests"] = bool(config["contract_tests_pass"])
    items["tested_deployed"] = checked["ready"]["tested_deployed"] and _deployed(config["commit"], checked["expected"])["all"]
    migration = found.get("migration") or {}
    items["init_db"] = checked["ready"]["init_db_job"] and _known(ok, bool(migration) and migration.get("spaces") is not None)
    items["configmap_carries_the_list"] = checked["ready"]["configmap_carries_the_list"]
    items["intake_still_paused"] = True if ok and found.get("intake_paused") else None
    after = found.get("after", [])
    migrated = [entry for entry in after if entry["migration"]]
    items["allowlist_source"] = _known(
        ok,
        bool(found.get("has_allowlist"))
        and ((snap["revision_has_allowlist"] and not migrated) or (not snap["revision_has_allowlist"] and len(after) == 1 and len(migrated) == 1 and after[0]["id"] == found.get("revision"))),
    )
    items["allowlist_same"] = _known(ok, found.get("allowlist") == snap["allowlist"])
    items["revision_items_same"] = _known(ok, found.get("items") == snap["items"])
    items["spaces_same"] = _known(ok, found.get("spaces") == snap["spaces"])
    items["old_table_still_empty"] = _known(ok, found.get("old_rows") == 0)
    items["spaces_without_enabled_at"] = _known(ok, found.get("spaces_with_enabled_at") == 0)
    items["plugins_same"] = _known(ok, found.get("plugins") == snap["plugins"])
    items["nothing_ended_by_the_release"] = _known(ok, found.get("by_release") == 0)
    items["nothing_unclear"] = None if not ok or found.get("unclear") else True
    again = checked.get("instances_again") or {}
    looks = [checked.get("instances_current"), *([again.get("instances_current")] if again else [])]
    # Any look with every instance on the revision; else the last look as it read.
    items["instances_current"] = True if True in looks else (None if not ok else looks[-1])

    # The pages: each where it should be, read when loaded, at a desktop width, with no error notice and with its table
    # when there is something to show. A page not so read is unread, not a difference; what a well-read page shows is
    # compared. Only what shows as serving is compared with the snapshot (a re-release may show disabled ones too).
    read = {name: _well_read(name, pages.get(name), snap) for name in PAGES}
    # Each paying enterprise's 入口, by enterprise: taken twice it must read the same; a capture elsewhere is left out.
    by_payer: dict[str, list[list[tuple[str, str]]]] = defaultdict(list)
    entries = [page for name, page in pages.items() if name.startswith("entries-") and _well_read(name, page, snap)]
    for page in entries:
        tenant = _tenant(page["path"])
        by_payer[_digest(key, tenant)].append(sorted(_space_on_page(key, row, tenant) for row in _table(page, "飞书项目空间")))
    conflict = any(any(view != views[0] for view in views) for views in by_payer.values())
    read["entries"] = not conflict and set(snap["payers"]) <= set(by_payer)
    items["pages_read"] = True if all(read.values()) else None
    # The enterprise list: those on the snapshot's list admitted, the others not.
    listed = {}
    for row in _table(pages.get("list"), "各企业用量"):
        tenant = _tenant(_first_link(row, "企业"))
        if tenant:
            listed[_digest(key, tenant)] = "已开通" in (row.get("设置") or {}).get("text", "")
    admitted = set(snap["allowlist"])
    items["list_admission"] = (bool(listed) and admitted <= set(listed) and all(listed[t] == (t in admitted) for t in listed)) if read["list"] else None
    # The spaces overview and each paying enterprise's 入口: every snapshot space serving, unrestricted or with as many types.
    overview = [_space_on_page(key, row, _tenant(_first_link(row, "付费企业"))) for row in _table(pages.get("feishu"), "飞书项目空间")]
    items["overview_spaces"] = sorted(d for d, state in overview if state == "生效") == snap["page_spaces"] if read["feishu"] else None
    payers = {payer for payer, views in by_payer.items() if any(state == "生效" for _, state in views[0])}
    on_entries = sorted(d for views in by_payer.values() for d, state in views[0] if state == "生效")
    items["entries_spaces"] = (payers == set(snap["payers"]) and on_entries == snap["page_spaces"]) if read["entries"] else None
    # The plugins on 「部署」: each ID and its fingerprints.
    plugins = []
    for row in _table(pages.get("deploy"), "飞书项目插件"):
        prints = [re.search(r"指纹 ([0-9a-f]{12})", (row.get(name) or {}).get("text", "")) for name in ("插件密钥", "事件验签")]
        plugins.append(_digest(key, [((row.get("插件 ID") or {}).get("mono") or [""])[0], *(m.group(1) if m else None for m in prints)]))
    items["plugins_shown"] = sorted(plugins) == snap["plugins"] if read["deploy"] else None
    # The API answers the back office reads: each a JSON answer; the registration by key, as the API gives it.
    answers = {answer["path"]: answer for answer in (pages.get("api") or {}).get("answers", [])}
    items["api_read"] = True if set(answers) == set(API_PATHS) and all(answer["ok"] and answer["json"] for answer in answers.values()) else None
    try:
        served = [space for space in json.loads(answers["/ops/meego-spaces"]["text"])["spaces"] if space["state"] == "active"]
        on_api = sorted(_digest(key, [space["plugin_id"], space["project_key"], space["meego_tenant_key"], space["tenant_key"], sorted(space["work_item_type_keys"])]) for space in served)
        items["api_spaces"] = on_api == snap["spaces"] and all(space["enabled_at"] is None for space in served)
    except (KeyError, TypeError, ValueError):
        items["api_spaces"] = None
    # Plaintext over everything read (every table cell too: the list's later pages are only there); a check over part of
    # it is no check. A referenced deployment item may be unset only where the Deployment says it may.
    shown = [page for page in [*(pages.get(name) for name in PAGES), *(page for name, page in pages.items() if name.startswith("entries-"))] if page]
    cells = [cell["text"] for page in shown for table in page.get("tables", []) for row in table["rows"] for cell in row]
    text = "\n".join([*(page.get("text", "") for page in shown), *cells, *(answer["text"] for answer in answers.values())])
    bootstrap = _bootstrap_names()
    complete = items["pages_read"] and items["api_read"] and bootstrap is not None
    leak = _exec(LEAK, {"key": key, "text": text, "bootstrap": sorted(bootstrap or {})}) if complete else {"ok": False}
    required_unset = [name for name in leak.get("bootstrap_unset", []) if not (bootstrap or {}).get(name)]
    items["no_plaintext"] = (False if leak["hits"] else None if required_unset or not leak.get("secrets_checked") else True) if leak.get("ok") else None
    # Diagnostic: nothing was saved between the check and the pages (the acceptance sends reads only).
    try:
        unchanged = json.loads(answers["/ops/config"]["text"])["revision"]["id"] == found.get("revision")
    except (KeyError, TypeError, ValueError):
        unchanged = None
    outcome = _verdict_of(items)
    evidence = {
        "tested": config["commit"],
        "allowlist_enterprises": snap["allowlist_count"],
        "unfinished_at_snapshot": snap.get("unfinished"),
        "spaces": len(snap["spaces"]),
        "plugins": len(snap["plugins"]),
        "open_at_snapshot": {k: len(v) for k, v in snap["open"].items()},
        "open_items_now": found.get("became"),
        "ended": found.get("ended"),
        "instances": checked.get("instances"),
        "instances_matched": (again or checked).get("instances_matched"),
        "enterprises_listed": len(listed),
        "paying_enterprises_opened": len(by_payer),
        "plaintext_secrets_checked": leak.get("secrets_checked", 0),
        "plaintext_revisions_checked": leak.get("revisions", 0),
        "revision_unchanged_since_check": unchanged,
        "unread": sorted(name for name, value in items.items() if value is None),
        "inconsistent": sorted(name for name, value in items.items() if value is False),
        "items": items,
    }
    _write(
        run / "verdict.json",
        {**evidence, "outcome": outcome, "proven_before_resuming": outcome == "PROVEN", "check_now": found.get("now"), "check_revision": found.get("revision"), "at": _now().isoformat()},
    )
    for path in run.glob("page-*.json"):
        path.unlink()
    print(json.dumps(evidence, sort_keys=True, ensure_ascii=False))
    if checked.get("init_db_again"):
        print("O12: NOT_PROVEN — init-db ran more than once; TESTED may be running: the owner decides (`rolled-back` after a rollback, else `close` once intake resumes)")
        return
    if items["init_db"] is False:
        print("O12: NOT_PROVEN — init-db failed, the new version is not up; report to the owner, then `clean`")
        return
    print(
        {
            "PROVEN": "O12 before resuming: PROVEN (resume intake, then `watch`)",
            "INCONSISTENT": "O12: NOT_PROVEN, inconsistent — do not resume intake; follow the Story's 出错收尾 (roll back or correct)",
            "UNREAD": "O12: NOT_PROVEN, unread or unclear only — do not resume intake, do not roll back; report to the owner",
        }[outcome]
    )


def watch(run: Path) -> None:
    config = _start(run)
    result = _read(run / "verdict.json")
    if not result or not result.get("proven_before_resuming"):
        sys.exit("watch only after a proven verdict and resumed intake")
    if (run / "closed.json").exists():
        sys.exit("the window is closed")
    done = [_read(path) for path in sorted(run.glob("watch-*.json"))]

    def shut(reason: str) -> None:
        _write(run / "closed.json", {"proven": False, "reason": reason, "at": _now().isoformat()})
        sys.exit(f"O12: NOT_PROVEN ({reason}); the window is closed, report to the owner")

    # The closing look comes once: one that began and did not close the window (interrupted) was it, unread.
    if any(look.get("closing") for look in done):
        shut("closing_look_interrupted")
    if len(done) >= LOOKS + 2:
        shut("no_closing_look_within_the_reads")
    # The window's end as an earlier look read it from the database; before any did, no earlier than 24 hours after the
    # verdict (intake resumed after it).
    known_end = next((look["window_end"] for look in done if look.get("window_end")), None)
    floor = datetime.fromisoformat(known_end or (datetime.fromisoformat(result["at"]) + WINDOW).isoformat())
    if len(done) >= LOOKS and _now() < floor:
        sys.exit(f"{LOOKS} looks are taken; the closing look comes 24 hours after resuming (nothing read)")
    # Kept before reading: an interrupted look still counts, unread (past the window's end, as the closing one).
    path = run / f"watch-{len(done) + 1}.json"
    _write(path, {"read": False, "window_end": known_end, "closing": _now() >= floor})
    # From the snapshot on (overlapping the check, harmless where the criterion is none), up to 24 hours after the
    # resuming moment the database records.
    snap = _read(run / "snapshot.json")
    payload = _check_payload(run, snap, since=snap["at"], resumed_after=result["check_revision"], window_hours=WINDOW.total_seconds() / 3600)
    found = _exec(CHECK, payload)
    read = bool(found.get("ok"))
    resumed = read and bool(found.get("resumed_at"))
    end = (found.get("window_end") if resumed else None) or known_end
    # The closing look: past the window's end as the database gives it; unread, past it as known or its lower bound. A
    # look finding intake not resumed is never the closing one.
    closing = (resumed and datetime.fromisoformat(found["now"]) >= datetime.fromisoformat(end)) or (not read and _now() >= floor)
    look = {
        "read": read,
        "resumed": resumed,
        "window_end": end,
        "ended_by_the_release": found.get("by_release"),
        "unclear": found.get("unclear"),
        "ended": found.get("ended"),
        "submissions_since_check": found.get("submissions_since"),
        "submissions_passed": found.get("submissions_passed"),
        "old_rows": found.get("old_rows"),
        "resume_only_intake": found.get("resume_only_intake"),
        "closing": closing,
    }
    _write(path, look)
    if closing:
        try:
            look["tested_still_deployed"] = _deployed(config["commit"], _read(run / "check.json")["expected"])["all"]
        except (subprocess.SubprocessError, ValueError, KeyError):
            look["tested_still_deployed"] = None
        _write(path, look)
    print(json.dumps({k: v for k, v in look.items() if k != "window_end"}, sort_keys=True))
    bad = bool(look["ended_by_the_release"]) or bool(look["unclear"]) or look["resume_only_intake"] is False
    if not closing:
        if not read:
            print(f"nothing read ({found.get('error')}): this look counts; report to the owner if it stays so")
        elif not resumed:
            print("intake has not resumed since the check: this look counts; watch again after resuming")
        elif look["resume_only_intake"] is False:
            print("O12 不算完成: the resuming revision changed more than the pause; report to the owner now, who reverts to the revision before it or rolls back")
        else:
            print("NOT_PROVEN so far: report to the owner, who decides on a rollback" if bad else "nothing against O12 so far")
        return
    # An ending seen by an earlier look counts even if it was rewritten since.
    bad = bad or any(earlier.get("ended_by_the_release") or earlier.get("unclear") for earlier in done)
    # Real submissions: at least one got through the registration check by the end of the window.
    bad = bad or not resumed or (bool(look["submissions_since_check"]) and not look["submissions_passed"])
    bad = bad or look["tested_still_deployed"] is not True
    # The resuming revision is fixed once written: some look must have read it as changing only the pause, none otherwise.
    resumes = [each.get("resume_only_intake") for each in [*done, look]]
    bad = bad or False in resumes or True not in resumes
    _write(run / "closed.json", {"proven": not bad, "at": _now().isoformat()})
    note = "" if not read or look["submissions_since_check"] else " (no real submission in the window)"
    print(("O12: NOT_PROVEN" if bad else "O12: PROVEN") + note + "; the window is closed" + ("" if read else ": the closing look read nothing, report to the owner"))


def rolled_back(run: Path) -> None:
    """出错收尾 after a rollback: the previous build runs again with the ConfigMap's list, and reads the admission list,
    spaces and plugins it read before, the old table still empty, every instance loading."""
    config, snap = _start(run), _read(run / "snapshot.json")
    if not snap or (run / "rollback.json").exists():
        sys.exit("once, after a snapshot")
    if not _deployed(config["previous"], config["previous_expected"])["all"]:
        sys.exit("the previous build does not run everywhere yet: nothing was read in a container")
    if _settling():
        sys.exit("an instance started less than 3 minutes ago: run it again in a few minutes (nothing read)")
    key = _key(run)
    _write(run / "rollback.json", {"items": {}, "outcome": "UNREAD", "at": _now().isoformat()})
    found = _exec(SNAPSHOT, {"key": key, "headroom_mb": 256})
    _write(run / "rollback.json", {"found": found, "items": {}, "outcome": "UNREAD", "at": _now().isoformat()})
    ok = bool(found.get("ok"))
    try:
        listed = _configmap_allowlist(key)
        loaded = _instances(found)["instances_current"] if ok else None
    except (subprocess.SubprocessError, ValueError, KeyError):
        listed, loaded = None, None
    items = {
        "configmap_carries_the_list": None if listed is None else listed == snap["allowlist"],
        "allowlist_same": _known(ok, found.get("allowlist") == snap["allowlist"]),
        "spaces_same": _known(ok, found.get("spaces") == snap["spaces"]),
        "plugins_same": _known(ok, found.get("plugins") == snap["plugins"]),
        "old_table_empty": _known(ok, found.get("old_rows") == 0),
        "instances_current": loaded,
    }
    outcome = _verdict_of(items)
    _write(run / "rollback.json", {"items": items, "outcome": outcome, "at": _now().isoformat()})
    print(json.dumps(items, sort_keys=True))
    print("O12: NOT_PROVEN; " + ("the previous build reads what it read before: resume intake, report to the owner" if outcome == "PROVEN" else "report to the owner before resuming intake"))


def corrected(run: Path) -> None:
    """出错收尾 by opening or closing the differing enterprises in the tested build's back office, as the owner approved:
    the list is the snapshot's again, nothing else changed since the migration, and how many enterprises were corrected."""
    config, snap, checked, result = _start(run), _read(run / "snapshot.json"), _read(run / "check.json"), _read(run / "verdict.json") or {}
    if not checked or not checked["found"].get("ok") or (run / "corrected.json").exists():
        sys.exit("once, after a check that read the reference")
    # Only when nothing but some enterprises' admission differed (the Story's 出错收尾), everything else consistent.
    if result.get("outcome") != "INCONSISTENT" or "allowlist_same" not in result["inconsistent"] or not set(result["inconsistent"]) <= {"allowlist_same", "list_admission"} or result["unread"]:
        sys.exit("a correction is only for a verdict where some enterprises' admission alone differed")
    if not _deployed(config["commit"], checked["expected"])["all"]:
        sys.exit("the tested build does not run everywhere: nothing was read in a container")
    if _settling():
        sys.exit("an instance started less than 3 minutes ago: run it again in a few minutes (nothing read)")
    _write(run / "corrected.json", {"items": {}, "outcome": "UNREAD", "at": _now().isoformat()})
    found = _exec(CHECK, _check_payload(run, snap, changes_after=checked["found"]["revision"]))
    _write(run / "corrected.json", {"found": found, "items": {}, "outcome": "UNREAD", "at": _now().isoformat()})
    ok = bool(found.get("ok"))
    try:
        loaded = _instances(found)["instances_current"] if ok else None
    except (subprocess.SubprocessError, ValueError, KeyError):
        loaded = None
    differing = sorted(set(checked["found"]["allowlist"]) ^ set(snap["allowlist"]))
    steps = found.get("admission_steps") or []
    changed = [enterprise for step in steps for enterprise in step]
    items = {
        # 每家改一次: one enterprise a revision, each of the differing ones exactly once.
        "each_corrected_once": _known(ok, all(len(step) == 1 for step in steps) and sorted(changed) == differing),
        "allowlist_same": _known(ok, found.get("allowlist") == snap["allowlist"]),
        "revision_items_same": _known(ok, found.get("items") == snap["items"]),
        "spaces_same": _known(ok, found.get("spaces") == snap["spaces"]),
        "plugins_same": _known(ok, found.get("plugins") == snap["plugins"]),
        "instances_current": loaded,
        "intake_still_paused": _known(ok, bool(found.get("intake_paused"))),
        "nothing_ended_by_the_release": _known(ok, found.get("by_release") == 0),
        "nothing_unclear": None if not ok or found.get("unclear") else True,
    }
    count = len(differing)
    outcome = _verdict_of(items)
    _write(run / "corrected.json", {"items": items, "outcome": outcome, "corrected_enterprises": count, "at": _now().isoformat()})
    print(json.dumps({**items, "corrected_enterprises": count}, sort_keys=True))
    print("O12: NOT_PROVEN; " + ("corrected: resume intake, report to the owner" if outcome == "PROVEN" else "report to the owner before resuming intake"))


def close(run: Path) -> None:
    """出错收尾's end once the owner resumed intake: after a verdict with only unread items or unclear endings, or after a
    rollback or correction whose readback held. The window closes, not proven."""
    _start(run)
    if (run / "closed.json").exists():
        sys.exit("the window is closed")
    verdict, rollback, corrected, checked = (_read(run / name) or {} for name in ("verdict.json", "rollback.json", "corrected.json", "check.json"))
    if not (verdict.get("outcome") == "UNREAD" or checked.get("init_db_again") or rollback or corrected):
        sys.exit("only after a verdict with unread or unclear items alone, init-db run more than once, or a rollback or correction readback")
    found = _exec(INTAKE, {"key": _key(run)})
    if not found.get("ok") or found["paused"]:
        sys.exit("intake is not resumed (or was not read): close once the owner resumed it")
    _write(run / "closed.json", {"proven": False, "at": _now().isoformat()})
    print("O12: NOT_PROVEN; the window is closed")


def clean(run: Path) -> None:
    """Deletes the run with its snapshot once O12's window is closed, init-db failed, no snapshot was taken, or the
    snapshot said not to release."""
    checked, snap = _read(run / "check.json") or {}, _read(run / "snapshot.json") or {}
    failed_db = checked.get("ready", {}).get("init_db_job") is False and not checked.get("init_db_again")
    not_released = bool(snap) and not checked and not all(value is True for value in snap["ready"].values()) and _job() is not None and _init_db(snap)[1] is None
    if snap and not (run / "closed.json").exists() and not failed_db and not not_released:
        sys.exit("O12's window is still open: clean once it is closed")
    shutil.rmtree(run)
    print("cleaned")


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("init")
    start.add_argument("--run", type=Path, required=True)
    start.add_argument("--previous", required=True)
    start.add_argument("--commit", required=True)
    start.add_argument("--re-release", action="store_true", help="a release again after a rollback (an earlier release migrated the spaces)")
    for name in ("snapshot", "check", "instances", "serve", "verdict", "watch", "rolled-back", "corrected", "close", "clean"):
        sub.add_parser(name).add_argument("--run", type=Path, required=True)
    page = sub.add_parser("snippet")
    page.add_argument("--page", choices=("list", "feishu", "queue", "deploy", "next", "entries", "api"), required=True)
    args = parser.parse_args()
    if args.command == "snippet":
        print(snippet(args.page))
        return
    for commit in (getattr(args, "previous", ""), getattr(args, "commit", "")):
        if commit and not re.fullmatch(r"[0-9a-f]{40}", commit):
            sys.exit("give full 40-character commits")
    {
        "init": lambda: init(args.run, args.previous, args.commit, args.re_release),
        "snapshot": lambda: snapshot(args.run),
        "check": lambda: check(args.run),
        "instances": lambda: instances(args.run),
        "serve": lambda: serve(args.run),
        "verdict": lambda: verdict(args.run),
        "watch": lambda: watch(args.run),
        "rolled-back": lambda: rolled_back(args.run),
        "corrected": lambda: corrected(args.run),
        "close": lambda: close(args.run),
        "clean": lambda: clean(args.run),
    }[args.command]()


if __name__ == "__main__":
    main()
