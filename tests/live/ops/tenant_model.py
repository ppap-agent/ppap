"""Runner of the /ops live acceptance O9 (apps/web/README.md「运营后台验收」): an operator sets the own enterprise's own
model on its enterprise page's 「设置」 and checks it there, an audit runs on it, removal waits for that audit, then
succeeds. Not part of CI. One paid step, approved per run: the operator re-audits one file of the own enterprise (500
free points); the check calls each model once and charges no points.

The operator's sign-in stays in the browser. The key is typed by the owner in the page; this runner never sees it. The
whitelist addition, the save, the deletes and the re-audit are clicks in the page; the check is one click a snippet
makes (model_check.py, O13's snippets and judgement). This runner only reads: the cluster
(`get`, read-only `exec`), the live database through a running API container (read-only connection, its memory checked
first; identifiers go on stdin) and what the browser snippets hand back. The reference queries the tables directly, by
the Story's definitions.

    tenant_model.py init --run DIR --commit TESTED      # DIR new; TESTED deployed; contract tests pass
    tenant_model.py snippet --page go-settings|go-tenant-changes|go-overview|go-changes|go-usage
        # opens the page from inside the page: the own enterprise is the one the page's sign-in belongs to, so nobody
        # types an address with an enterprise key
    tenant_model.py snippet --page settings|overview|changes|alert|usage|model-check-result
        # settings: the own enterprise page's 「设置」; overview: 配置页「模型」; changes: the own enterprise page's
        # 「修改记录」 or the change log page; alert: 「设置」 with the refused delete's dialog still open; usage: the
        # operator's own /usage page; model-check-result: the check's outcome on 「设置」 (it waits at most 30 seconds:
        # run it again while its answer is not ready). Run it with the browser tool's javascript call; its answer is
        # saved to a file
    tenant_model.py snippet --page model-check --run DIR # given once: clicks 「检查自带模型」 once on 「设置」
    tenant_model.py take --run DIR --name N FILE        # N: given-settings | given-usage | refused-alert | set-check |
                                                         #    (set|deleted)-(settings|overview|tenant-changes|changes)
    tenant_model.py ref --run DIR --name N              # N: given | accepted | wait | set-saved |
                                                         #    (set|refused|deleted)-(before|after)
    tenant_model.py check --run DIR --stage given|set|accepted|refused|deleted
    tenant_model.py cleanup --run DIR                   # 出错收尾: whether the own model is still there, and what to do
    tenant_model.py clean --run DIR

Every reference and every page is taken once (`wait` and `cleanup` add a read each, at most 30, 2 minutes apart); a
page that had not finished reading, or that shows something other than what it read itself, is not kept: run the
snippet again (a read only). set-before, accepted and deleted-before are kept only once what they wait for holds; their
reads until then count with `wait`. Each check is given once.

Order: init; (whitelist completed in 配置页「模型」 if it lacks the platform's endpoints); given-settings, given-usage,
ref given, check given (it says whether to start);
step 1: ref set-before (after a whitelist completion it is taken only once every instance runs that revision), the
owner saves in 「设置」, ref set-saved (right after the save, before the check), on that same page `snippet --page
model-check --run DIR` (it clicks 「检查自带模型」 once), `snippet --page model-check-result` until its answer is ready,
set-check, then set-settings, set-overview, set-tenant-changes, set-changes, ref set-after (after the check), check set:
it says whether steps 2 and 3 run. A check where 文本, 结构化输出 or 识图 did not pass is still a valid check, but steps 2
and 3 are not done (no 500 points; O9 没证明): step 4 follows at once;
step 2: the re-audit, ref accepted (not kept until the operator's re-audit is accepted), check accepted;
step 3: ref refused-before; only when it answers "step3": "do", delete in 「设置」; if the page shows the refusal,
refused-alert; then ref refused-after, which says whether the delete went through: if it did and nothing is unfinished
(the audit ended between the reference and the delete), step 3 is 没证明 and there is no second delete: take
deleted-settings, deleted-overview, deleted-tenant-changes, deleted-changes, then ref deleted-after; check refused either
way (a skipped step 3 is 没证明);
step 4 (after a refused or skipped step 3, or a check that skips steps 2 and 3): `ref wait` until the audit ended; ref deleted-before (not taken while
anything of the own enterprise is unfinished), delete in 「设置」, deleted-settings, deleted-overview,
deleted-tenant-changes, deleted-changes, ref deleted-after; check deleted (gives O9's verdict, with the run's one
plaintext check in an API container; the references and pages are deleted then). A step-4 delete refused because
other work came in after deleted-before (someone else's audit, or a file check or reading not this audit's) leaves
step 4 没证明: 出错收尾.
After any failure or unclear result (a check item false or null): `cleanup`, and do what it answers (delete in 「设置」,
or wait and run it again, at most 60 minutes, or stop and report to the owner; it asks for one delete at most: tried
and the model still there, it says stop); once it answers "nothing", the run ends and its references and pages are
deleted; a failed re-audit is 没证明 and is not repeated. Each check item is true (consistent), false (inconsistent) or
null (unread, or 没证明: someone else's activity, a failure outside PPAP, a Given no longer holding; each counted in the
evidence). Snapshots stay in DIR (0700, files 0600) until judged, without an address that carries an enterprise key or
a search word; printed evidence is counts, points and booleans only.
Run it with `uv run --no-sync python` (endpoints are compared with the product's own normalization).
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import shutil
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import config as o3
import model_check as o13
import release as o12
import run as o1

TEST_FILES = (
    "apps/api/tests/test_ops_config.py",
    "packages/product/tests/test_tenant_models.py",
    "tests/integration/product/test_checker_admission.py",
)
CONTRACT_TESTS = (
    "apps/api/tests/test_ops_config.py::test_every_config_route_is_for_an_operators_own_web_sign_in",
    "apps/api/tests/test_ops_config.py::test_an_enterprise_model_is_set_used_changed_and_removed_with_a_record_of_each",
    "apps/api/tests/test_ops_config.py::test_an_enterprise_model_waits_for_that_enterprises_accepted_work_only",
    "packages/product/tests/test_tenant_models.py::test_ciphertext_is_bound_to_tenant_endpoint_models_and_revision",
    "packages/product/tests/test_tenant_models.py::test_a_tenant_key_replaces_every_use_and_a_broken_one_is_never_swapped_for_the_platform",
    "packages/product/tests/test_tenant_models.py::test_each_use_runs_at_the_enterprises_effort_and_deep_freezes_it",
    "packages/product/tests/test_tenant_models.py::test_operation_scope_uses_only_the_frozen_selection",
    "tests/integration/product/test_checker_admission.py::test_acceptance_freezes_and_the_gateway_binds_an_enterprises_identity[tenant]",
    "tests/integration/product/test_checker_admission.py::test_acceptance_freezes_and_the_gateway_binds_an_enterprises_identity[platform]",
    "apps/api/tests/test_ops_config.py::test_a_stored_key_that_no_longer_reads_is_entered_again",
    "apps/api/tests/test_ops_config.py::test_a_change_needs_a_recent_sign_in_the_current_revision_and_a_confirmed_secret",
    "packages/product/tests/test_tenant_models.py::test_endpoint_outside_the_operator_allowlist_is_rejected",
    "packages/product/tests/test_tenant_models.py::test_without_a_new_key_the_current_one_stays_for_the_same_endpoint_only",
    # 保存不调用模型; the check (O13's 口径): the saved setting, each use once, nothing written.
    "apps/api/tests/test_ops_config.py::test_saving_models_calls_no_model",
    "apps/api/tests/test_ops_config.py::test_a_model_check_reports_each_use_and_changes_nothing",
    "apps/api/tests/test_ops_config.py::test_a_model_check_reports_a_providers_refusal_by_its_status_only",
)
WHITELIST = "PPAP_TENANT_MODEL_ALLOWED_BASE_URLS"
# Writes a run may make on the route besides the three the Story names: sign-ins that were too old, and one
# confirmation of the new key.
REAUTH, CONFIRM = (401, "reauthentication_required"), (409, "secret_confirmation_required")
SPENT_POINTS = 500
# What the acceptance window may use of the own enterprise's free points besides the re-audit, estimated from above:
# all its points over this many hours before the Given (a run takes a few hours at most; any acceptance in the window,
# whoever starts it, draws free points first, so paid points count too).
POSSIBLE_USE_HOURS = 24
# `ref wait` and `cleanup` read again at most this often and this many times (cleanup: 60 minutes of waiting).
WAIT_EVERY, WAIT_TIMES = 120, 30
STAGES = ("given", "set", "accepted", "refused", "deleted")
# The platform text model's items in the configuration.
TEXT_ITEMS = {"PPAP_MODEL_TEXT_BASE_URL", "PPAP_MODEL_TEXT_MODEL", "PPAP_MODEL_TEXT_API_KEY"}
# References taken once each; `wait` and `cleanup` add a read each.
ONCE = ("given", "set-before", "set-saved", "set-after", "accepted", "refused-before", "refused-after", "deleted-before", "deleted-after")
# References kept only once what they wait for holds.
GATED = ("set-before", "accepted", "deleted-before")
# What a check needs before it judges (pages missing are judged unread).
NEEDS = {"given": ("given", "given-settings", "given-usage"), "set": ("set-before", "set-saved", "set-after"), "accepted": ("accepted",), "refused": ("refused-before",), "deleted": ("deleted-after",)}
PAGES = ("settings", "overview", "tenant-changes", "changes")
NAMES = ("given-settings", "given-usage", "refused-alert", "set-check", *(f"{stage}-{page}" for stage in ("set", "deleted") for page in PAGES))
# Which snippet each page is taken with (the check's outcome: the kind model_check.py's result snippet gives).
SNIPPET_OF = {"settings": "settings", "alert": "alert", "overview": "overview", "tenant-changes": "changes", "changes": "changes", "usage": "usage", "check": "model-check"}
# 「检查自带模型」 on the own enterprise's 「设置」; the check request's path as the snippets keep it.
OWN_CHECK = {"scope": 'section[aria-labelledby="ops-tenant-own-model"]', "button": "检查自带模型", "result": 'section[aria-label="自带模型的检查结果"]', "check": r"^/ops/tenant-models/\{own\}/check$"}
# The uses whose failure stops steps 2 and 3 (深度模式 does not).
GATING_USES = ("text", "structured", "vision")
USES = (("text", "文本"), ("vision", "识图"), ("coding", "深度模式"))
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")
ACTIONS = {"created": "新设", "deleted": "删除"}
BEIJING = timezone(timedelta(hours=8))
# The own enterprise's model, its changes (own enterprise only), the writes on the route and the check requests since
# the run began (whether each was the operator's, on the own enterprise), its unfinished work (as O8 counts it), the platform's text model and
# whitelist, configuration revisions since the run began (whether each was the operator's), the own enterprise's audits
# since then (whether each was the operator's re-audit of a file as the Story asks, what it froze, was charged, and when
# its jobs last moved), its work with a model identity since then (when each was created, and whether it is that
# re-audit's), the files the operator audited before alone and outside Feishu Project, the own points over the
# hours before, whether any record kept since then holds the platform text key (by its fingerprint), the database's own
# clock, the current revision and what each instance loaded. Identifiers arrive on stdin and are only compared, never
# handed back. Run in an API container (release._exec: read-only connection, memory checked first).
_SQL = """
WITH own AS (SELECT id FROM product.tenants WHERE provider = 'feishu' AND external_key = %(own)s),
active AS (SELECT id FROM product.audit_rounds WHERE execution IN ('queued', 'running') AND tenant_id IN (SELECT id FROM own)),
work AS (
  SELECT id FROM active
  UNION ALL
  SELECT j.id FROM engine.jobs j
  WHERE j.tenant_id IN (SELECT id FROM own) AND j.status IN ('queued', 'leased') AND j.payload ? 'model_identity'
    AND (j.audit_round_id IS NULL OR j.audit_round_id NOT IN (SELECT id FROM active))
),
cfg AS (SELECT * FROM product.config_revisions ORDER BY id DESC LIMIT 1),
fits AS (
  SELECT r.id FROM product.audit_rounds r
  WHERE r.tenant_id IN (SELECT id FROM own) AND r.created_by::text = %(operator)s AND r.execution = 'completed'
    AND (SELECT count(*) FROM product.round_inputs i WHERE i.round_id = r.id AND i.role = 'target') = 1
    AND NOT EXISTS (SELECT 1 FROM product.round_writeback_targets w WHERE w.round_id = r.id AND w.provider = 'meego')
    AND NOT EXISTS (SELECT 1 FROM product.meego_submissions s WHERE s.round_id = r.id)
    AND NOT EXISTS (SELECT 1 FROM product.round_inputs i JOIN product.file_version_sources f ON f.file_version_id = i.file_version_id
                    WHERE i.round_id = r.id AND f.provider = 'meego')
)
SELECT json_build_object(
  'db_at', extract(epoch FROM clock_timestamp()),
  'own', (SELECT count(*) FROM own),
  'model', (SELECT json_build_object('base_url', c.base_url, 'models', json_build_object('text', c.text_model, 'vision', c.vision_model, 'coding', c.coding_model),
                                     'efforts', json_build_object('text', c.text_effort, 'vision', c.vision_effort, 'coding', c.coding_effort),
                                     'fingerprint', c.key_fingerprint, 'revision', c.revision::text)
            FROM product.tenant_model_credentials c WHERE c.tenant_id IN (SELECT id FROM own)),
  'platform', (SELECT json_build_object('revision', id, 'base_url', config_values->>'PPAP_MODEL_TEXT_BASE_URL', 'model', config_values->>'PPAP_MODEL_TEXT_MODEL',
                                        'fingerprint', config_secrets->'PPAP_MODEL_TEXT_API_KEY'->>'fingerprint', 'allowed', config_values->>'PPAP_TENANT_MODEL_ALLOWED_BASE_URLS')
               FROM cfg),
  'config_since', (SELECT COALESCE(json_agg(json_build_object('id', r.id, 'mine', COALESCE(r.author_tenant_key = %(own)s AND r.author_subject = %(subject)s, false),
                                                              'names', (SELECT json_agg(x->>'name') FROM jsonb_array_elements(r.changes) x),
                                                              'at', extract(epoch FROM r.created_at)) ORDER BY r.id), '[]'::json)
                   FROM product.config_revisions r WHERE r.created_at >= to_timestamp(%(since)s::double precision)),
  'changes', (SELECT COALESCE(json_agg(json_build_object('action', m.action, 'before', m.before, 'after', m.after, 'author', m.author_name,
                                                         'mine', COALESCE(m.author_tenant_key = %(own)s AND m.author_subject = %(subject)s, false),
                                                         'at', extract(epoch FROM m.created_at)) ORDER BY m.created_at, m.id), '[]'::json)
              FROM product.tenant_model_changes m WHERE m.tenant_id IN (SELECT id FROM own) AND m.created_at >= to_timestamp(%(since)s::double precision)),
  'writes', (SELECT COALESCE(json_agg(json_build_object('method', a.method, 'status', a.status_code, 'error', a.error, 'mine', COALESCE(a.user_id::text = %(operator)s, false),
                                                        'own_path', a.path = '/ops/tenant-models/' || %(own)s, 'at', extract(epoch FROM a.at)) ORDER BY a.at), '[]'::json)
             FROM product.actions a WHERE a.route = '/ops/tenant-models/{tenant_key}' AND a.at >= to_timestamp(%(since)s::double precision)),
  'checks', (SELECT COALESCE(json_agg(json_build_object('status', a.status_code, 'error', a.error, 'mine', COALESCE(a.user_id::text = %(operator)s, false),
                                                        'own_path', a.path = '/ops/tenant-models/' || %(own)s || '/check', 'at', extract(epoch FROM a.at)) ORDER BY a.at), '[]'::json)
             FROM product.actions a WHERE a.route = '/ops/tenant-models/{tenant_key}/check' AND a.at >= to_timestamp(%(since)s::double precision)),
  'unfinished', (SELECT count(*) FROM work),
  'jobs', (SELECT COALESCE(json_agg(json_build_object('at', extract(epoch FROM j.created_at),
                                                      'this_audit', COALESCE(j.audit_round_id IN (
                                                        SELECT r.id FROM product.audit_rounds r WHERE r.tenant_id IN (SELECT id FROM own)
                                                          AND r.created_by::text = %(operator)s AND r.predecessor_id IN (SELECT id FROM fits)), false))
                                    ORDER BY j.created_at), '[]'::json)
           FROM engine.jobs j WHERE j.tenant_id IN (SELECT id FROM own) AND j.payload ? 'model_identity'
             AND j.created_at >= to_timestamp(%(since)s::double precision)),
  'reaudit_candidates', (SELECT count(*) FROM fits),
  'points_before', (SELECT COALESCE(sum(u.consumed_points), 0) FROM product.usage_events u
                    WHERE u.tenant_id IN (SELECT id FROM own) AND u.created_at > clock_timestamp() - make_interval(hours => %(hours)s::int)),
  'rounds', (SELECT COALESCE(json_agg(json_build_object('execution', r.execution, 'mine', COALESCE(r.created_by::text = %(operator)s, false), 'deep_mode', r.deep_mode,
                                                        'reaudit_of_a_fit', r.predecessor_id IS NOT NULL AND r.predecessor_id IN (SELECT id FROM fits),
                                                        'at', extract(epoch FROM r.created_at),
                                                        'jobs_last_at', (SELECT extract(epoch FROM max(j.updated_at)) FROM engine.jobs j WHERE j.audit_round_id = r.id),
                                                        'usage', (SELECT json_build_object('points', COALESCE(sum(u.consumed_points), 0), 'events', count(*),
                                                                                           'free', COALESCE(bool_and(u.is_free_trial), false))
                                                                  FROM product.usage_events u WHERE u.round_id = r.id),
                                                        'sources', (SELECT COALESCE(json_agg(DISTINCT j.payload->'model_identity'->>'source'), '[]'::json)
                                                                    FROM engine.jobs j WHERE j.audit_round_id = r.id AND j.payload ? 'model_identity'))
                                     ORDER BY r.created_at), '[]'::json)
             FROM product.audit_rounds r WHERE r.tenant_id IN (SELECT id FROM own) AND r.created_at >= to_timestamp(%(since)s::double precision)),
  'key_in_records', (WITH RECURSIVE leaf(v) AS (
                       SELECT seed.v FROM (
                         SELECT a.params FROM product.actions a WHERE a.route LIKE '/ops/%%' AND a.at >= to_timestamp(%(since)s::double precision)
                         UNION ALL SELECT m.before FROM product.tenant_model_changes m WHERE m.before IS NOT NULL AND m.created_at >= to_timestamp(%(since)s::double precision)
                         UNION ALL SELECT m.after FROM product.tenant_model_changes m WHERE m.after IS NOT NULL AND m.created_at >= to_timestamp(%(since)s::double precision)
                       ) seed(v)
                       UNION ALL
                       SELECT x.v FROM leaf, LATERAL (
                         SELECT value FROM jsonb_each(CASE WHEN jsonb_typeof(leaf.v) = 'object' THEN leaf.v ELSE '{}'::jsonb END)
                         UNION ALL SELECT value FROM jsonb_array_elements(CASE WHEN jsonb_typeof(leaf.v) = 'array' THEN leaf.v ELSE '[]'::jsonb END)
                       ) x(v)
                     )
                     SELECT COALESCE(bool_or(left(encode(sha256(convert_to(v #>> '{}', 'UTF8')), 'hex'), 12)
                                             = (SELECT config_secrets->'PPAP_MODEL_TEXT_API_KEY'->>'fingerprint' FROM cfg)), false)
                     FROM leaf WHERE jsonb_typeof(v) = 'string')
)
"""
REFERENCE = (
    o12.COMMON
    + "SQL = "
    + repr(_SQL)
    + r"""
with conn.transaction():
    found = conn.execute(SQL, {name: data[name] for name in ("own", "operator", "subject", "since", "hours")}).fetchone()[0]
    rev = latest()
    found["loads"] = loads()
found["revision"], found["revision_at"] = rev["id"], rev["at"].isoformat()
print(json.dumps({"ok": True, **found}))
"""
)
# The database's clock, when the run begins.
CLOCK = (
    o12.COMMON
    + r"""
with conn.transaction():
    now = conn.execute("SELECT extract(epoch FROM clock_timestamp())").fetchone()[0]
print(json.dumps({"ok": True, "now": float(now)}))
"""
)
# Each back-office snippet waits (at most 31 seconds) until the page has read its data and shows what the back office's
# own read gives, then hands back where it is, what it shows, that read, whether it is ready (not reading, and showing
# what it read: a render from before a reload is not ready) and the page's other reads (GET only, for the plaintext
# check, kept without their addresses). Its answer is padded so the browser tool keeps it in a file.
_START = r"""(await (async () => {
  const config = await (await fetch('/ops/runtime-config.json', {cache: 'no-store'})).json()
  const api = String(config.api_url || '').replace(/\/$/, '')
  const read = async path => {const response = await fetch(api + path, {credentials: 'include', cache: 'no-store'}); return {status: response.status, body: await response.text()}}
  const also = paths => Promise.all(paths.map(read))
  const busy = () => document.querySelector('main [role=status][aria-label^="正在读取"]')
  const tenant = () => decodeURIComponent(location.pathname.split('/')[2] || '')
  const parsed = answer => answer && answer.status === 200 ? JSON.parse(answer.body) : null
  let ready = false
  const wait = async (paths, shown) => {
    const end = Date.now() + 31000
    for (;;) {
      const answers = await Promise.all(paths.map(read))
      ready = !busy() && shown(answers)
      if (ready || Date.now() > end) return answers
      await new Promise(resolve => setTimeout(resolve, 1000))
    }
  }
  const done = (kind, answers, more) => JSON.stringify({kind, path: location.pathname, search: location.search, ready, me: answers[0], read: answers[1],
    text: document.querySelector('main')?.innerText || '', ...more, captured_at: Date.now() / 1000})
  const section = () => document.querySelector('section[aria-labelledby="ops-tenant-own-model"]')
  const pairs = () => [...(section()?.querySelectorAll('dl > dt') || [])].map(term => [term.innerText.trim(), (term.nextElementSibling?.innerText || '').trim(),
    [...(term.nextElementSibling?.querySelectorAll(':scope > span > span') || [])].map(line => line.innerText.replace(/\s+/g, ' ').trim())])
  const own = answers => (parsed(answers[1])?.models || []).find(row => row.tenant_key === tenant())
  const setting = () => ({section: section()?.innerText || null, pairs: pairs()})
  const tenantReads = () => also(['/ops/tenants/' + encodeURIComponent(tenant()), '/ops/config'])
"""
_END = r"""
})()) + ' '.repeat(120000)"""
SETTINGS = (
    _START
    + r"""  const shows = answers => {
    if (!section() || !parsed(answers[1])) return false
    const model = own(answers)
    return model ? section().innerText.includes(model.base_url) && pairs().some(([, value]) => value.includes(model.fingerprint || '指纹未记录')) : !section().querySelector('dl')
  }
  const answers = await wait(['/me', '/ops/tenant-models'], shows)
  return done('settings', answers, {...setting(), reads: await tenantReads()})"""
    + _END
)
OVERVIEW = (
    _START
    + r"""  const overview = () => document.querySelector('section[aria-labelledby="ops-own-models"]')
  const rows = () => [...(overview()?.querySelectorAll('table tbody tr') || [])].map(row => ({text: row.innerText, links: [...row.querySelectorAll('a[href]')].map(link => link.getAttribute('href'))}))
  const shows = answers => {
    const body = parsed(answers[1])
    return !!overview() && !!body && (body.models.length ? rows().length === body.models.length : overview().innerText.includes('还没有企业设置自带模型'))
  }
  const answers = await wait(['/me', '/ops/tenant-models'], shows)
  return done('overview', answers, {section: overview()?.innerText || null, rows: rows(), reads: await also(['/ops/config', '/ops/usage'])})"""
    + _END
)
CHANGES = (
    _START
    + r"""  const log = location.pathname === '/ops/changes'
  const key = log ? new URLSearchParams(location.search).get('tenant') : tenant()
  const entries = () => [...(document.querySelector('main ol.divide-y')?.children || [])].map(entry => entry.innerText)
  const shows = answers => {
    const body = parsed(answers[1])
    return !!body && (body.entries.length ? entries().length === body.entries.length : /还没有/.test(document.querySelector('main')?.innerText || ''))
  }
  const answers = await wait(['/me', '/ops/changes' + (key ? '?tenant=' + encodeURIComponent(key) : '')], shows)
  return done('changes', answers, {entries: entries(), reads: await (log ? also(['/ops/config', ...(key ? ['/ops/changes'] : [])]) : tenantReads())})"""
    + _END
)
ALERT = (
    _START
    + r"""  const dialog = () => document.querySelector('[role="dialog"]')?.innerText || ''
  const answers = await wait(['/me', '/ops/tenant-models'], () => /还没处理完的审核和文件检查 (\d+) 项/.test(dialog()))
  const match = /还没处理完的审核和文件检查 (\d+) 项/.exec(dialog())
  return done('alert', answers, {dialog: dialog(), unfinished: match ? Number(match[1]) : null, ...setting(), reads: await tenantReads()})"""
    + _END
)
# The operator's own /usage page (PPAP itself): its free points 「U / T」, who is signed in, the summary's text only, and
# the page's own read of its summary (for the plaintext check; never kept past the verdict). Ready once the summary
# shows the used and total points that read gives.
USAGE = r"""(await (async () => {
  const config = await (await fetch('/runtime-config.json', {cache: 'no-store'})).json()
  const api = String(config.api_url || '').replace(/\/$/, '')
  const read = async path => {const response = await fetch(api + path, {credentials: 'include', cache: 'no-store'}); return {status: response.status, body: await response.text()}}
  const query = new URLSearchParams(location.search), range = ['7d', '90d', 'all'].includes(query.get('usageRange')) ? query.get('usageRange') : '30d'
  const own = () => read('/audit-usage?' + new URLSearchParams({range, search: '', settlement: '', page: '1', page_size: '10'}))
  const side = text => text === '—' ? null : Number(text.replace(/,/g, ''))
  const end = Date.now() + 31000
  let summary = null, busy = true, answer = null, match = null, ready = false
  for (;;) {
    summary = document.querySelector('section[aria-label="自然月用量汇总"]')
    busy = [...document.querySelectorAll('[role=status]')].some(node => /正在读取企业用量|尚未确认当前状态/.test(node.textContent || ''))
    match = /^([\d,]+|—) \/ ([\d,]+|—)/.exec((summary?.querySelector('[role=group][aria-label="免费额度"] p + p')?.textContent || '').trim())
    answer = await own()
    const body = answer.status === 200 ? JSON.parse(answer.body).summary : null
    const total = body?.free_total?.value ?? null, left = body?.free_remaining?.value ?? null
    ready = !!summary && !busy && !!match && total !== null && left !== null && side(match[1]) === total - left && side(match[2]) === total
    if (ready || Date.now() > end) break
    await new Promise(resolve => setTimeout(resolve, 1000))
  }
  return JSON.stringify({kind: 'usage', path: location.pathname, search: '', ready, me: await read('/me'), read: answer,
    text: summary?.innerText || '', used: match ? side(match[1]) : null, total: match ? side(match[2]) : null, captured_at: Date.now() / 1000})
})()) + ' '.repeat(120000)"""
# Opens a page from inside the page (公共约定「证据」: nobody types an address with an enterprise key): the own enterprise
# is the one the page's own sign-in belongs to.
GO = r"""(async () => {
  const config = await fetch('/ops/runtime-config.json', {cache: 'no-store'}).then(r => r.json(), () => ({}))
  const api = String(config.api_url || '').replace(/\/$/, '')
  const me = await fetch(api + '/me', {credentials: 'include', cache: 'no-store'}).then(r => r.ok ? r.json() : null, () => null)
  const own = me?.identity?.tenant_key
  const to = {settings: own && '/ops/' + encodeURIComponent(own) + '?tab=settings', 'tenant-changes': own && '/ops/' + encodeURIComponent(own) + '?tab=changes',
    overview: '/ops/config?tab=models', changes: '/ops/changes', usage: '/usage'}[%s]
  if (!to) return {opened: false, signed_in: !!own}
  setTimeout(() => location.assign(to), 50)
  return {opened: true}
})()"""
SNIPPETS = {
    "model-check-result": o13.result_snippet(OWN_CHECK, ("/ops/tenant-models",)),
    "settings": SETTINGS,
    "overview": OVERVIEW,
    "changes": CHANGES,
    "alert": ALERT,
    "usage": USAGE,
    **{f"go-{page}": GO % json.dumps(page) for page in ("settings", "tenant-changes", "overview", "changes", "usage")},
}


def _write(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1))
    path.chmod(0o600)


def _read(run: Path, name: str):
    path = run / f"{name}.json"
    return json.loads(path.read_text()) if path.exists() else None


def _url(value: str | None) -> str:
    """An endpoint as the product stores it."""
    from product.model_endpoint import ModelEndpointError, normalize_base_url

    value = (value or "").strip()
    try:
        return normalize_base_url(value)
    except ModelEndpointError:
        return value.rstrip("/")


def _scripts_changed() -> bool:
    """Anything in tests/live/ops not as committed, untracked files included."""
    return bool(o3._git("status", "--porcelain", "--", "tests/live/ops").strip())


def init(run: Path, commit: str) -> None:
    if _scripts_changed():
        sys.exit("commit tests/live/ops first (untracked files too): the run uses it as committed")
    script = o3._git("rev-parse", "HEAD:tests/live/ops").strip()
    run.mkdir(mode=0o700, parents=True, exist_ok=False)
    identity = o3._identity(commit)
    o1.TEST_FILES, o1.CONTRACT_TESTS = TEST_FILES, CONTRACT_TESTS
    contracts = o1._contract_tests(run, commit, commit)
    # Records are compared on the database's clock.
    clock = o12._exec(CLOCK, {"key": secrets.token_hex(32)})
    if not clock.get("ok"):
        shutil.rmtree(run)
        sys.exit("the database's clock was not read: nothing was kept; init again")
    _write(run / "run.json", {"commit": commit, "script": script, "started": clock["now"], "identity": identity, "contract_tests_pass": contracts["contract_tests_pass"]})
    ok = identity["version_matches"] and identity["manifest_build_matches"] and identity["pods_match"] and contracts["contract_tests_pass"]
    print(json.dumps({**{key: identity[key] for key in ("version_matches", "manifest_build_matches", "pods_match")}, "contract_tests_pass": contracts["contract_tests_pass"]}))
    print("may start" if ok else "do not start")


def _reference(run: Path, instances: bool = False) -> dict:
    """One read of the reference in an API container; unread (`ok` false) when it gives no answer. With `instances`,
    the running configuration readers are counted against the loads it read, at the same time."""
    meta, own = _read(run, "run"), _read(run, "own")
    began = time.time()
    payload = {"key": secrets.token_hex(32), "own": own["tenant_key"], "operator": str(own["user_id"]), "subject": own["subject"], "since": meta["started"], "hours": POSSIBLE_USE_HOURS}
    value = o12._exec(REFERENCE, payload)
    if value.get("ok") and instances:
        value["instances"] = o12._instances(value)
    value.pop("loads", None)
    return {**value, "at": began, "done_at": time.time()}


def _ok(found: dict | None) -> bool:
    return bool(found and found.get("ok"))


def _whitelisted_this_run(found: dict) -> bool:
    """The operator completed the whitelist in this run (the one configuration write the Given allows)."""
    return any(row["mine"] and WHITELIST in (row["names"] or []) for row in found["config_since"])


def _steps_2_3_skipped(run: Path) -> bool | None:
    """Whether step 1's check stops steps 2 and 3: 文本、结构化输出、识图 has one that did not pass (a valid check all the
    same). None: the check gave no result to tell by."""
    found = o13.outcomes(_read(run, "set-check"), OWN_CHECK["check"])
    if found is None:
        return None
    return not all(found[use] for use in GATING_USES)


def _step3(run: Path) -> str | None:
    """How step 3 went: "skip" (nothing unfinished before it, or the check skipped steps 2 and 3), "refused", "raced" (the delete went through: the audit
    ended between the reference and the delete, or not, which is a failure), or None (not read yet)."""
    if _steps_2_3_skipped(run):
        return "skip"
    before, after = _read(run, "refused-before"), _read(run, "refused-after")
    if not _ok(before):
        return None
    if before["unfinished"] < 1:
        return "skip"
    if not _ok(after):
        return None
    return "raced" if after["model"] is None else "refused"


def _not_yet(name: str, value: dict) -> dict | None:
    """Why a gated reference is not kept yet (None: keep it). deleted-before: 这份审核结束后再删除, so nothing of the own
    enterprise unfinished; set-before after the whitelist was completed in this run: every instance runs that revision;
    accepted: the operator's re-audit is there and accepted (it froze a model source)."""
    if not _ok(value):
        return None
    if name == "deleted-before" and value["unfinished"] > 0:
        return {"unfinished": value["unfinished"]}
    if name == "set-before" and _whitelisted_this_run(value) and value["instances"]["instances_current"] is not True:
        return {"instances_current": value["instances"]["instances_current"]}
    if name == "accepted":
        audit, count = _this_audit(value)
        if count == 0 or (audit is not None and not audit["sources"]):
            return {"reaudits_by_operator": count, "accepted": False}
    return None


def ref(run: Path, name: str) -> None:
    if name not in (*ONCE, "wait"):
        sys.exit(f"unknown name: one of {', '.join((*ONCE, 'wait'))}")
    if not _read(run, "own"):
        sys.exit("take given-settings first: the own enterprise comes from the page's sign-in")
    if name in ONCE and (run / f"{name}.json").exists():
        sys.exit(f"the reference {name} is taken once")
    if name == "deleted-before" and _step3(run) == "raced":
        sys.exit("step 3's delete went through: no second delete; take the deleted-* pages, then `ref deleted-after`")
    if name == "set-saved" and (not (run / "set-before.json").exists() or (run / "set-after.json").exists()):
        sys.exit("set-saved is taken right after the save: after set-before, before the check and set-after")
    if name == "set-after" and not (run / "set-saved.json").exists():
        sys.exit("take set-saved right after the save, before the check")
    if name in ("accepted", "refused-before"):
        # Steps 2 and 3 only after a proven step 1 whose check does not stop them.
        held = _read(run, "verdict-set")
        if held is None:
            sys.exit("`check --stage set` first: it says whether steps 2 and 3 run")
        if _stage_verdict(held) != "PROVEN":
            sys.exit("step 1 was not proven: no step 2 or 3; 出错收尾 (`cleanup`)")
        if _steps_2_3_skipped(run):
            sys.exit("the check skips steps 2 and 3 (O9 没证明): go to step 4, `ref deleted-before`")
    # `wait` and the gated references' unkept reads: at most 30, 2 minutes apart (a gated reference right after a
    # `wait` may follow at once).
    log = _read(run, "wait") or []
    if name == "wait" or name in GATED:
        if len(log) >= WAIT_TIMES:
            sys.exit(f"read {WAIT_TIMES} times without it: stop; 出错收尾 (`cleanup`), 没证明")
        if log and not (name in GATED and log[-1].get("name") == "wait") and time.time() - log[-1]["at"] < WAIT_EVERY:
            sys.exit(f"read again in {int(WAIT_EVERY - (time.time() - log[-1]['at'])) + 1} seconds at the earliest")
    value = _reference(run, instances=name == "set-before")
    held = _not_yet(name, value) if name in GATED else None
    if name == "wait" or held is not None:
        _write(run / "wait.json", [*log, {**value, "name": name}])
    if held is not None:
        if held.get("instances_current") is False:
            then = "an instance lags behind the whitelist revision: stop; 出错收尾 (`cleanup`), 没证明"
        else:
            then = f"not kept: run `ref {name}` again in {WAIT_EVERY // 60} minutes ({WAIT_TIMES - len(log) - 1} reads left)"
        print(json.dumps({**held, "kept": False, "next": then}, ensure_ascii=False))
        return
    if name != "wait":
        _write(run / f"{name}.json", value)
    if not _ok(value):
        print(json.dumps({"read": False, "next": "unread: what depends on it is 没证明; 出错收尾 (`cleanup`) if a write may have happened"}))
        return
    ended = [round_["execution"] not in ("queued", "running") for round_ in value["rounds"]]
    out = {"own_model": value["model"] is not None, "unfinished": value["unfinished"], "audits": len(ended), "audits_ended": sum(ended)}
    if name == "set-saved":
        # The check runs on what the save stored; without an own model there is nothing to check.
        out["check"] = "do" if value["model"] is not None else "skip"
        out["next"] = (
            "on the same page: `snippet --page model-check --run DIR` once, then `snippet --page model-check-result` until ready, take set-check"
            if value["model"] is not None
            else "no own model stored: no check; take the set-* pages, then `ref set-after`, `check set`"
        )
    if name == "refused-before":
        # Step 3 only while the own enterprise has unfinished work; otherwise it is skipped and 没证明.
        out["step3"] = "do" if value["unfinished"] >= 1 else "skip"
    if name == "refused-after" and _step3(run) == "raced":
        out["deleted"] = True
        out["next"] = (
            "the audit ended between the reference and the delete: step 3 is 没证明, no second delete; take deleted-settings, deleted-overview, "
            "deleted-tenant-changes, deleted-changes, then `ref deleted-after`, `check refused`, `check deleted`"
            if value["unfinished"] == 0
            else "deleted while work is unfinished (不算完成): `check refused`, then 出错收尾 (`cleanup`)"
        )
    print(json.dumps(out))


def snippet(page: str, run: Path | None) -> None:
    """A page's snippet; the check's click is given once per run, after set-saved found the saved own model and before
    set-after (出错收尾: never a second click)."""
    if page != "model-check":
        print(SNIPPETS[page])
        return
    if run is None:
        sys.exit("model-check takes --run DIR: it is given once")
    if not (run / "set-saved.json").exists() or (run / "set-after.json").exists():
        sys.exit("the check comes after `ref set-saved` and before `ref set-after`")
    if not (_read(run, "set-saved") or {}).get("model"):
        sys.exit("set-saved found no own model stored: nothing to check; take the set-* pages, then `ref set-after`, `check --stage set`")
    given = run / "model-check.json"
    if given.exists():
        sys.exit("the check was given once already: it is never clicked twice")
    _write(given, {"given_at": time.time()})
    print(o13.click_snippet(OWN_CHECK, ()))


def cleanup(run: Path) -> None:
    """出错收尾: delete only an own model that is still there, once the own enterprise has no unfinished work, waiting at
    most 60 minutes (unread or waiting, 30 reads, 2 minutes apart); never a write when there is none. At most one
    delete of its own (the Story's budget): once one was tried (refused other than for a too-old sign-in, or unclear)
    and the model is still there, stop and report to the owner."""
    if not _read(run, "own"):
        print(json.dumps({"own_model": None, "do": "nothing"}))
        return
    log = _read(run, "cleanup") or []
    tries = sum(entry.get("do") in ("wait", "unread") for entry in log)
    if tries >= WAIT_TIMES:
        sys.exit(f"read {WAIT_TIMES} times without an end: stop and report to the owner")
    if log and log[-1].get("do") in ("wait", "unread") and time.time() - log[-1]["at"] < WAIT_EVERY:
        sys.exit(f"read again in {int(WAIT_EVERY - (time.time() - log[-1]['at'])) + 1} seconds at the earliest")
    value = _reference(run)
    last = tries + 1 >= WAIT_TIMES
    if not _ok(value):
        _write(run / "cleanup.json", [*log, {**value, "do": "unread"}])
        sys.exit("the reference gave no answer: " + ("stop and report to the owner" if last else f"run cleanup again in {WAIT_EVERY // 60} minutes"))
    asked = next((entry for entry in log if entry.get("do") == "delete"), None)
    tried = asked is not None and any(
        row["mine"] and row["own_path"] and row["method"] == "DELETE" and row["at"] > asked["db_at"] and (row["status"], row["error"]) != REAUTH for row in value["writes"]
    )
    if value["model"] is None:
        do = "nothing"
    elif tried:
        do = "stop and report to the owner"
    elif value["unfinished"] == 0:
        do = "delete"
    else:
        do = "stop and report to the owner" if last else "wait"
    _write(run / "cleanup.json", [*log, {**value, "do": do}])
    if do == "nothing":
        # The run is closed: its references, pages and this log go (判完即删).
        _discard(run, closed=True)
    print(json.dumps({"own_model": value["model"] is not None, "unfinished": value["unfinished"], "reads_waiting": tries + (do == "wait"), "do": do}))


def _own_from(data: dict) -> str | None:
    """The signed-in person's enterprise, from the page's own read of /me."""
    try:
        return (json.loads(data["me"]["body"]).get("identity") or {}).get("tenant_key") if data["me"]["status"] == 200 else None
    except (KeyError, TypeError, ValueError):
        return None


def _at(data: dict, where: str, own: str | None) -> bool:
    """Whether a snapshot is of the page this name is taken on."""
    path, search = data.get("path") or "", data.get("search") or ""
    mine = bool(own) and path.startswith("/ops/") and urllib.parse.unquote(path[len("/ops/") :]) == own
    if where in ("settings", "alert", "check"):
        return mine and search == "?tab=settings"
    if where == "tenant-changes":
        return mine and search == "?tab=changes"
    if where == "overview":
        return path == "/ops/config" and search == "?tab=models"
    if where == "usage":
        return path == "/usage" and _own_from(data) == own
    return path == "/ops/changes" and urllib.parse.parse_qs(search.removeprefix("?")) in ({}, {"tenant": [own]})


def _links_to(hrefs: list[str], own: str) -> bool:
    return any(urllib.parse.unquote(urllib.parse.urlsplit(href).path.removeprefix("/ops/")) == own for href in hrefs)


def _kept(data: dict, where: str, own: str) -> dict:
    """A snapshot as kept: no address that carries an enterprise key or a search word (公共约定「证据」). The own
    enterprise's page is kept as `/ops/{own}`, of the query only the tab, the change log's filter as whether there was
    one (it can only be the own enterprise's), the overview's row links as whether a row is the own enterprise's."""
    params = urllib.parse.parse_qs((data.get("search") or "").removeprefix("?"))
    kept = {**data, "search": f"?tab={params['tab'][0]}" if params.get("tab") else ""}
    if where in ("settings", "alert", "tenant-changes", "check"):
        kept["path"] = "/ops/{own}"
    if where == "changes":
        kept["filtered_to_own"] = "tenant" in params
    if where == "overview":
        kept["rows"] = [{"text": row["text"], "own": _links_to(row["links"][:1], own)} for row in data["rows"]]
    return kept


def take(run: Path, name: str, answer: Path) -> None:
    """Keep a snippet's page once; the browser tool's answer file goes whether it is kept or not."""
    try:
        raw = answer.read_text()
    finally:
        answer.unlink(missing_ok=True)
    if name not in NAMES:
        sys.exit(f"unknown name: one of {', '.join(NAMES)}")
    if (run / f"{name}.json").exists():
        sys.exit(f"the page {name} is taken once")
    try:
        content = json.loads(raw)
        text = content[0]["text"] if isinstance(content, list) else raw
        value, _ = json.JSONDecoder().raw_decode(text.strip())
        data = json.loads(value) if isinstance(value, str) else value
    except (ValueError, KeyError, IndexError, TypeError):
        sys.exit("the answer is not the snippet's JSON")
    where = name.split("-", 1)[1]
    own = _own_from(data) if name == "given-settings" and isinstance(data, dict) else (_read(run, "own") or {}).get("tenant_key")
    if not own:
        sys.exit(
            "the page's read of /me gave no enterprise: sign in and run the snippet again"
            if name == "given-settings"
            else "take given-settings first: the own enterprise comes from the page's sign-in"
        )
    # A snapshot of another page, by another snippet, or (/usage) of someone outside the own enterprise is thrown away
    # and taken again (a read only); so is one that had not finished reading or did not show what it read.
    if not isinstance(data, dict) or data.get("kind") != SNIPPET_OF[where] or not _at(data, where, own):
        again = "in the tab whose dialog is still open, without deleting again" if name == "refused-alert" else f"on the page meant, with `snippet --page {SNIPPET_OF[where]}`"
        sys.exit(f"the snapshot is not of the page {name} is taken on: run the snippet again {again}")
    if data.get("ready") is not True:
        sys.exit("the page had not finished reading or did not show what it read: run the snippet again (a read only)")
    if name == "given-settings":
        me = json.loads(data["me"]["body"])
        identity = me.get("identity") or {}
        _write(run / "own.json", {"tenant_key": identity.get("tenant_key"), "subject": identity.get("subject"), "user_id": me.get("user_id"), "name": me.get("display_name")})
    if name == "set-check" and (not (run / "set-saved.json").exists() or (run / "set-after.json").exists()):
        sys.exit("set-check is taken after set-saved and before set-after")
    _write(run / f"{name}.json", _kept(data, where, own))
    if name == "set-check":
        found, skipped = o13.evidence_of(data, OWN_CHECK["check"]), _steps_2_3_skipped(run)
        summary = {key: found[key] for key in ("state", "uses_shown", "passed", "seconds")}
        steps = "skip" if skipped else "run" if skipped is False else "unknown"
        print(json.dumps({"kept": name, **summary, "steps_2_3": steps, "next": "take set-settings, set-overview, set-tenant-changes, set-changes, then `ref set-after`, `check --stage set`"}))
        return
    print(json.dumps({"kept": name}))


def _setting(model: dict) -> dict:
    return {key: model[key] for key in ("base_url", "models", "efforts", "fingerprint")}


def _expected(platform: dict) -> dict:
    """Step 1 as the Story sets it: the platform text model's endpoint, model and key for every use, no effort set."""
    model = platform["model"]
    return {
        "base_url": _url(platform["base_url"]),
        "models": dict.fromkeys(("text", "vision", "coding"), model),
        "efforts": dict.fromkeys(("text", "vision", "coding"), ""),
        "fingerprint": platform["fingerprint"],
    }


def _texts(*pages: dict | None) -> list[str]:
    """What the pages showed and every answer they read (GET only; a write's answer is not a page's)."""
    out = []
    for page in pages:
        if page:
            out += [page["text"], page.get("dialog") or "", page["me"]["body"], (page.get("read") or {}).get("body") or "", *(answer["body"] for answer in page.get("reads") or [])]
    return out


def _no_plaintext(run: Path, pages: list[dict | None]) -> bool | None:
    """The run's one plaintext check (公共约定「明文」), in an API container, over every page taken and what each read.
    Only once every page of the run is there (a check over part of it is no check); its answer is kept and never asked
    again. The own model's key is no longer stored by then: the check covers it only because step 1 stored the platform
    text key (same fingerprint), which it takes from the configuration revisions (otherwise the item is not judged)."""
    kept = _read(run, "leak")
    if kept is None:
        if not all(_ready(page) for page in pages):
            return None
        found, leak = o12._no_plaintext(secrets.token_hex(32), "\n".join(_texts(*pages)))
        kept = {"no_plaintext": found, "secrets_checked": leak.get("secrets_checked", 0), "revisions": leak.get("revisions", 0), "pages": len(pages)}
        _write(run / "leak.json", kept)
    return kept["no_plaintext"]


def _writes(after: dict, since: float) -> tuple[list[tuple], bool | None, dict]:
    """The operator's writes on the own enterprise's model after `since`, as (method, status, error); whether the route
    was otherwise left alone: False when the operator wrote another enterprise's model, None (没证明) when someone else
    wrote the own enterprise's; and how many writes were someone else's (another operator on another enterprise is no
    concern of the run)."""
    rows = [row for row in after["writes"] if row["at"] > since]
    mine = [(row["method"], row["status"], row["error"]) for row in rows if row["own_path"] and row["mine"]]
    on_own = sum(row["own_path"] and not row["mine"] for row in rows)
    clean = False if any(row["mine"] and not row["own_path"] for row in rows) else None if on_own else True
    return mine, clean, {"writes_by_others_on_own": on_own, "writes_by_others_elsewhere": sum(not row["own_path"] and not row["mine"] for row in rows)}


def _judged(read: bool, clean: bool | None, value) -> bool | None:
    """An item on the operator's writes: null unread or when someone else wrote the own enterprise's model meanwhile."""
    if not read or clean is None:
        return None
    return bool(value) and clean


def _unproven_when(items: dict, condition: bool) -> dict:
    """Someone else's activity on what a step reads: what then differs is 没证明, not an inconsistency."""
    return {name: None if condition and value is False else value for name, value in items.items()}


def _confirmations_allowed(writes: list[tuple]) -> bool:
    """A save asks once to confirm the new key, and once more after each too-old sign-in on it."""
    return sum(write == ("PUT", *CONFIRM) for write in writes) <= 1 + sum(write == ("PUT", *REAUTH) for write in writes)


def _only(writes: list[tuple], method: str, status: int, error: str | None) -> bool:
    """Exactly one write of this kind, the others only too-old sign-ins or the key confirmations of a save."""
    named = [write for write in writes if write[:2] == (method, status) and write[2] == error]
    others = [write for write in writes if write not in named]
    allowed = all(write[1:] == REAUTH or (method == "PUT" and write == ("PUT", *CONFIRM)) for write in others)
    return len(named) == 1 and allowed and _confirmations_allowed(others)


def _began(part: dict) -> float:
    return part["at"] if "at" in part else part["captured_at"]


def _ended(part: dict) -> float:
    return part.get("done_at", part["at"]) if "at" in part else part["captured_at"]


def _in_order(before: dict | None, middle: list[dict | None], after: dict | None) -> bool | None:
    """Each page was taken after `before` ended and before `after` began; null when one of them was not taken or not
    read in full (a page that never finished reading)."""
    if not (before and after and all(page and page.get("ready") for page in middle)):
        return None
    return all(_ended(before) < _began(page) and _ended(page) < _began(after) for page in middle) and _ended(before) < _began(after) or None  # type: ignore[arg-type]


def _minute(epoch: float) -> str:
    """A time as the back office shows it: Beijing time, to the minute."""
    return datetime.fromtimestamp(epoch, BEIJING).strftime("%Y-%m-%d %H:%M")


def _pairs(page: dict) -> dict[str, tuple[str, list[str]]]:
    return {term: (value, lines) for term, value, lines in page.get("pairs") or []}


# 推理强度显示未设置: as the Story words it, per use.
UNSET_EFFORT = {"text": "由模型决定", "vision": "由模型决定", "coding": "默认：中（medium）"}


def _shows_model(page: dict, model: dict) -> bool:
    """「设置」 shows this own model: the endpoint, each use's model with no effort set (文本、识图「由模型决定」, 深度模式
    「默认：中（medium）」) and only the key's fingerprint."""
    pairs = _pairs(page)
    lines = pairs.get("模型 · 推理强度", ("", []))[1]
    uses = len(lines) == len(USES)
    for (use, label), line in zip(USES, lines, strict=False):
        shown, _, effort = line.partition(" · ")
        uses = uses and shown == f"{label} {model['models'][use]}" and effort == UNSET_EFFORT[use]
    return "企业自带模型" in pairs.get("现在用", ("",))[0] and pairs.get("端点", ("",))[0] == model["base_url"] and uses and pairs.get("密钥", ("",))[0] == f"指纹 {model['fingerprint']}"


def _shows_platform(page: dict, fingerprint: str | None) -> bool:
    """「设置」 shows the platform model and nothing of an own one."""
    section = page.get("section") or ""
    return not page.get("pairs") and "平台模型" in section and not (fingerprint and fingerprint in section)


def _listed(page: dict) -> bool:
    """The overview lists the own enterprise: a row links to its page."""
    return any(row["own"] for row in page["rows"])


def _logged(page: dict, words: list[str]) -> bool:
    """A change log entry shows every word."""
    return any(all(word in entry for word in words) for entry in page["entries"])


def _record_words(page: dict, record: dict, own: str) -> list[str]:
    """What a page's entry of this record shows: its time, author, kind, action and enterprise (as that page's read
    names it: the name, or without one 「未取得名称」 and something that tells it apart), and for a new setting its
    endpoint, model and fingerprint."""
    body = json.loads(page["read"]["body"]) if page["read"]["status"] == 200 else {}
    name = (body.get("tenants") or {}).get(own)
    words = [_minute(record["at"]), record["author"], "企业自带模型", ACTIONS[record["action"]]]
    words += [name] if name else ["未取得名称", (body.get("hints") or {}).get(own) or f"标识尾号 {own[-4:]}"]
    if record["after"]:
        words += [record["after"]["base_url"], record["after"]["models"]["text"], record["after"]["fingerprint"]]
    return words


def _new(before: dict | None, after: dict | None) -> list[dict] | None:
    """The own enterprise's model changes recorded between two references (the reference counts the own enterprise's only)."""
    if not (before and after) or after["changes"][: len(before["changes"])] != before["changes"]:
        return None
    return after["changes"][len(before["changes"]) :]


def _tri(read: bool, value) -> bool | None:
    """An item: null when what it is judged on was not read."""
    return bool(value) if read else None


def _ready(page: dict | None) -> bool:
    return bool(page) and page.get("ready") is True  # type: ignore[union-attr]


def _verdict_of(items: dict) -> str:
    if all(value is True for value in items.values()):
        return "PROVEN"
    return "INCONSISTENT" if any(value is False for value in items.values()) else "UNREAD"


def _this_audit(found: dict) -> tuple[dict | None, int]:
    """这份审核: the operator's re-audit of a file they audited before, alone and outside Feishu Project; exactly one, and
    how many there are. Anyone else's audits are only counted."""
    mine = [round_ for round_ in found["rounds"] if round_["mine"] and round_["reaudit_of_a_fit"]]
    return (mine[0] if len(mine) == 1 else None), len(mine)


def _frozen_own(audit: dict | None) -> bool | None:
    """它受理时冻结的模型来源是企业自带: null before any of its jobs recorded one."""
    if not audit or not audit["sources"]:
        return None
    return audit["sources"] == ["tenant"]


def _came_since(found: dict, since: float) -> int:
    """Work of the own enterprise come in after `since` that is not the operator's re-audit: someone else's audits, and
    work with a model identity (as the unfinished count counts it) not that re-audit's."""
    rounds = sum(not round_["mine"] and round_["at"] > since for round_ in found["rounds"])
    return rounds + sum(not job["this_audit"] and job["at"] > since for job in found["jobs"])


def _my_revisions(found: dict, since: float) -> list[dict]:
    return [row for row in found["config_since"] if row["mine"] and row["at"] > since]


def _their_revisions(found: dict, since: float) -> int:
    return sum(not row["mine"] and row["at"] > since for row in found["config_since"])


def _platform_moved(given: dict, after: dict) -> bool:
    """The platform text model's endpoint, model or key changed since the Given, by a revision not the operator's: what
    step 1 is compared with no longer holds (没证明). The operator's own such revision fails
    `no_config_write_since_given` instead."""
    keys = ("base_url", "model", "fingerprint")
    changed = any(given["platform"][key] != after["platform"][key] for key in keys)
    mine = any(row["mine"] and TEXT_ITEMS & set(row["names"] or []) for row in after["config_since"] if row["at"] > given["db_at"])
    return changed and not mine


def _free(run: Path) -> tuple[int | None, int | None]:
    """The own free points left as /usage shows them (total less used), and what the run may need of them: the possible
    use in the window (the own points over the hours before the Given) and the re-audit."""
    usage, now = _read(run, "given-usage"), _read(run, "given")
    left = usage["total"] - usage["used"] if _ready(usage) and usage.get("used") is not None and usage.get("total") is not None else None  # type: ignore[index]
    return left, (now["points_before"] + SPENT_POINTS if _ok(now) else None)


def _given(run: Path, meta: dict, own: dict) -> dict:
    page, now = _read(run, "given-settings"), _read(run, "given")
    known = _ok(now)
    read = known and _ready(page)
    platform = (now or {}).get("platform") or {}
    allowed = {_url(value) for value in (platform.get("allowed") or "").split(",") if value.strip()}
    left, needed = _free(run)
    mine = [row for row in (now or {}).get("config_since", []) if row["mine"]]
    return {
        # The run began on the tested release, with the contract tests passing on its code.
        "contract_tests_pass": meta["contract_tests_pass"] is True,
        "started_on_tested_release": all(meta["identity"][key] is True for key in ("version_matches", "manifest_build_matches", "pods_match")),
        "own_known": _tri(known, known and now["own"] == 1 and own.get("subject") and own.get("user_id")),
        "no_own_model": _tri(read, read and now["model"] is None and _shows_platform(page, None)),  # type: ignore[arg-type,index]
        "no_unfinished": _tri(known, known and now["unfinished"] == 0),
        "free_points_enough": _tri(left is not None and needed is not None, left is not None and needed is not None and left >= needed),
        "reaudit_file_available": _tri(known, known and now["reaudit_candidates"] >= 1),
        "platform_endpoint_allowed": _tri(known, _url(platform.get("base_url") or "") in allowed),
        "platform_fingerprint_known": _tri(known, re.fullmatch(r"[0-9a-f]{12}", platform.get("fingerprint") or "")),
        # The operator's configuration writes: at most the one whitelist completion (anyone else's are only counted).
        "config_writes_whitelist_only": _tri(known, len(mine) <= 1 and all(row["names"] == [WHITELIST] for row in mine)),
    }


def _set(run: Path, own: dict) -> dict:
    given, before, after = _read(run, "given"), _read(run, "set-before"), _read(run, "set-after")
    if not (_ok(given) and _ok(before) and _ok(after)):
        return {"set_read": None}
    writes, clean, _ = _writes(after, before["db_at"])  # type: ignore[index]
    refused = ("PUT", 200, None) not in writes and any(w[0] == "PUT" and w[1:] not in (REAUTH, CONFIRM) for w in writes)
    if refused and _whitelisted_this_run(after) and ((before.get("instances") or {}).get("instances_current") is not True):  # type: ignore[union-attr,arg-type]
        # A save refused while an instance may not have loaded the whitelist just completed: 没证明.
        return {"saved": None}
    pages = {page: _read(run, f"set-{page}") for page in PAGES}
    order = _in_order(before, list(pages.values()), after)
    read = order is True
    expected = _expected(given["platform"])  # type: ignore[index]
    moved = _platform_moved(given, after)  # type: ignore[arg-type]
    new = _new(before, after) if read else None
    created = new[0] if new is not None and len(new) == 1 else None
    stored = after["model"]  # type: ignore[index]
    items = {
        "in_order": order,
        "saved_as_entered": None if moved else _tri(read, read and before["model"] is None and stored and _setting(stored) == expected),  # type: ignore[index]
        "fingerprint_is_platform_text": None if moved else _tri(read, read and stored and stored["fingerprint"] == given["platform"]["fingerprint"]),  # type: ignore[index]
        "one_save_tried_once": _judged(read, clean, _only(writes, "PUT", 200, None)),
        # Exactly one more of the own enterprise's model changes, a new setting by the operator.
        "recorded_created_by_operator": None
        if moved
        else _tri(read, created and created["action"] == "created" and created["before"] is None and created["after"] == expected and created["mine"] and created["author"] == own["name"]),
        "settings_shows_it": _tri(read, read and stored and _shows_model(pages["settings"], stored)),  # type: ignore[arg-type]
        "overview_lists_it": _tri(read, read and _listed(pages["overview"])),  # type: ignore[arg-type]
        "tenant_change_log_shows_it": _tri(read, read and created and _logged(pages["tenant-changes"], _record_words(pages["tenant-changes"], created, own["tenant_key"]))),  # type: ignore[arg-type]
        "change_log_shows_it": _tri(read, read and created and _logged(pages["changes"], _record_words(pages["changes"], created, own["tenant_key"]))),  # type: ignore[arg-type]
        "no_key_in_records": _tri(read, read and after["key_in_records"] is False),  # type: ignore[index]
        # The operator's configuration revisions since the Given (anyone else's are only counted).
        "no_config_write_since_given": not _my_revisions(after, given["db_at"]),  # type: ignore[arg-type,index]
    }
    checked, others_checked = _checked(run, own, before, _read(run, "set-saved"), after)  # type: ignore[arg-type]
    return {**_unproven_when(items, clean is None), **_unproven_when(checked, others_checked or clean is None)}


def _checked(run: Path, own: dict, before: dict, saved: dict | None, after: dict) -> tuple[dict, bool]:
    """Step 1's check: O13's 口径 on the page (model_check.judge: four uses each passed or failed with a reason, within 3
    minutes, as the one check request this click sent answered), of the setting this save stored, after the save and
    before the reference after it, the own enterprise's model changes as many after it as before it, and one check
    request by the operator on the own enterprise (the server's record of requests). Also whether someone else checked
    the own enterprise's model meanwhile (then what differs is 没证明)."""
    capture = _read(run, "set-check")
    check = OWN_CHECK["check"]
    items = {f"check_{name}": value for name, value in o13.judge(capture, check, "setting").items()}
    clicked = capture is not None and capture.get("state") != "not_clicked"
    read = clicked and _ok(saved)
    answer = o13.answer_of(capture, check)
    stored = (saved or {}).get("model")
    try:
        listed = json.loads(capture["read"]["body"]).get("models", []) if clicked and capture["read"]["status"] == 200 else []  # type: ignore[index]
    except (KeyError, TypeError, ValueError):
        listed = []
    shown = next((row for row in listed if row.get("tenant_key") == own["tenant_key"]), None)
    # 查的是这次保存的那份设置: the answer names the version this save stored, still stored after the check, as the page's
    # own read of the own models gives it, with the same saved time.
    items["check_of_the_saved_setting"] = _tri(
        read,
        answer is not None
        and stored is not None
        and after["model"] is not None
        and str(answer.get("revision")) == stored["revision"] == after["model"]["revision"]
        and shown is not None
        and shown.get("revision") == stored["revision"]
        and o13._when(answer.get("updated_at")) is not None
        and o13._when(shown.get("updated_at")) == o13._when(answer.get("updated_at")),
    )
    # The check ran between the reference after the save and the reference after the check.
    items["check_in_order"] = _tri(read, read and _ended(saved) < capture["clicked_at"] and capture["captured_at"] < _began(after))  # type: ignore[arg-type,index]
    # 检查前后本企业的企业模型变动条数不变.
    items["check_changed_nothing"] = _tri(read, read and _new(saved, after) == [] and stored == after["model"])
    # From the click on, the page sent reads only besides the one check (the recorder starts at the click).
    items["check_browser_only_read"] = o13.only_reads(capture, check)
    rows = [row for row in after["checks"] if row["at"] > before["db_at"]]
    mine = [row for row in rows if row["mine"] and row["own_path"]]
    others = any(row["own_path"] and not row["mine"] for row in rows)
    # The one check the budget allows: the operator's, on the own enterprise, answered, between set-saved and set-after.
    items["one_check_by_operator"] = _tri(
        clicked and _ok(saved),
        len(mine) == 1
        and mine[0]["status"] == 200
        and saved["db_at"] < mine[0]["at"] < after["db_at"]  # type: ignore[index]
        and not any(row["mine"] and not row["own_path"] for row in rows),
    )
    return items, others


def _accepted(run: Path, own: dict) -> dict:
    now, given = _read(run, "accepted"), _read(run, "given")
    if not (_ok(now) and _ok(given)):
        return {"accepted_read": None}
    audit, count = _this_audit(now)  # type: ignore[arg-type]
    return {
        # 这份审核: one re-audit by the operator of a file as the Story asks (none yet: not read; more: beyond the budget).
        "one_reaudit_by_operator": True if count == 1 else None if count == 0 else False,
        # The operator started no other audit (anyone else's are only counted).
        "no_other_audit_by_operator": not any(round_["mine"] and not round_["reaudit_of_a_fit"] for round_ in now["rounds"]),  # type: ignore[index]
        "standard_mode": _tri(audit is not None, audit and not audit["deep_mode"]),
        "froze_own_model": _frozen_own(audit),
        "no_config_write_since_given": not _my_revisions(now, given["db_at"]),  # type: ignore[arg-type,index]
    }


def _refused(run: Path, own: dict) -> dict:
    before, alert, after = (_read(run, name) for name in ("refused-before", "refused-alert", "refused-after"))
    state = _step3(run)
    if state == "skip":
        return {"skipped": True}
    if state is None:
        return {"refused_read": None}
    writes, clean, _ = _writes(after, before["db_at"])  # type: ignore[arg-type,index]
    if state == "raced":
        # The delete went through: only when the reference after it finds nothing unfinished (the audit ended between
        # the reference before and the delete) is it no failure; step 3 itself is 没证明 then.
        return {
            "in_order": _in_order(before, [], after),
            "deleted_only_once_nothing_was_unfinished": _judged(True, clean, after["unfinished"] == 0 and _only(writes, "DELETE", 200, None)),  # type: ignore[index]
            "refusal_seen": None,
        }
    order = _in_order(before, [alert], after)
    read = order is True
    counts = {before["unfinished"], after["unfinished"]} if read else set()  # type: ignore[index]
    items = {
        "in_order": order,
        "refused_once": _judged(read, clean, _only(writes, "DELETE", 409, "tenant_work_unfinished")),
        "says_unfinished_work": _tri(read, read and "没处理完" in alert["dialog"]),  # type: ignore[index]
        "count_matches": _tri(read, read and alert["unfinished"] is not None and alert["unfinished"] >= 1 and alert["unfinished"] in counts),  # type: ignore[index]
        "settings_still_shows_it": _tri(read, read and after["model"] and _shows_model(alert, after["model"])),  # type: ignore[arg-type,index]
        # The own enterprise's model changes: as many after as before.
        "nothing_changed": _tri(read, read and before["model"] is not None and before["model"] == after["model"] and _new(before, after) == []),  # type: ignore[index]
    }
    return _unproven_when(items, clean is None)


def _deleted(run: Path, meta: dict, own: dict) -> dict:
    state = _step3(run)
    raced = state == "raced"
    # After a raced step 3 its delete is the one step 4's Then is judged on: from the reference before it, the pages
    # taken after the reference that found it done.
    given, after = _read(run, "given"), _read(run, "deleted-after")
    before = _read(run, "refused-before" if raced else "deleted-before")
    floor = _read(run, "refused-after") if raced else before
    if not (_ok(given) and _ok(before) and _ok(after) and _ok(floor)):
        return {"deleted_read": None}
    pages = {page: _read(run, f"deleted-{page}") for page in PAGES}
    order = _in_order(floor, list(pages.values()), after)
    read = order is True
    record = after["changes"]  # type: ignore[index]
    new = _new(before, after) if read else None
    deleted = new[0] if new is not None and len(new) == 1 else None
    audit, _ = _this_audit(after)  # type: ignore[arg-type]
    stored = before["model"]["fingerprint"] if before["model"] else None  # type: ignore[index]
    writes, clean, _ = _writes(after, before["db_at"])  # type: ignore[arg-type,index]
    every, every_clean, _ = _writes(after, 0)  # type: ignore[arg-type]
    # The refused delete is a write of the run only when step 3 was refused (unknown while step 3 was not read).
    tries = {"refused": 1, "skip": 0, "raced": 0}.get(state)  # type: ignore[arg-type]
    # A delete refused because other work came in after the reference before it (which found nothing unfinished):
    # someone else's audit, or any work with a model identity not this audit's (a file check, a reading). The whole of
    # step 4 is then 没证明, and the run goes to 出错收尾.
    if not raced and ("DELETE", 409, "tenant_work_unfinished") in writes and _came_since(after, before["db_at"]):  # type: ignore[arg-type,index]
        return {"step4_refused_for_others_work": None}
    identity = o3._identity(meta["commit"])
    # The plaintext check covers the own key only when step 1 stored the platform text key (checked by fingerprint).
    step1 = _read(run, "set-after")
    covered = _ok(step1) and bool(step1["model"]) and step1["model"]["fingerprint"] == given["platform"]["fingerprint"]  # type: ignore[index]
    all_pages = [_read(run, name) for name in ("given-settings", "given-usage", *(f"set-{page}" for page in PAGES), *(f"deleted-{page}" for page in PAGES))]
    if state == "refused":
        all_pages.append(_read(run, "refused-alert"))
    completed = audit is not None and audit["execution"] == "completed"
    skipped = _steps_2_3_skipped(run) is True
    all_pages.append(_read(run, "set-check"))
    checks = [row for row in after["checks"] if row["mine"]]  # type: ignore[index]
    items = {
        "in_order": order,
        # Step 2's Then, once the audit ended: completed on the frozen own model (a failed audit is 没证明). When the
        # check skipped step 2: the operator audited nothing of the own enterprise in this run.
        **(
            {"no_reaudit_when_skipped": not any(round_["mine"] for round_ in after["rounds"])}  # type: ignore[index]
            if skipped
            else {"audit_completed_on_own_model": _frozen_own(audit) if completed else None}
        ),
        "deleted_once": _judged(read, clean, _only(writes, "DELETE", 200, None)),
        "gone": _tri(read, read and before["model"] is not None and after["model"] is None),  # type: ignore[index]
        "settings_shows_platform": _tri(read, read and _shows_platform(pages["settings"], stored)),  # type: ignore[arg-type]
        "overview_not_listed": _tri(read, read and not _listed(pages["overview"])),  # type: ignore[arg-type]
        # Exactly one more of the own enterprise's model changes: its removal by the operator; the run's are the new
        # setting and this removal.
        "recorded_deleted_by_operator": _tri(
            read,
            deleted
            and [row["action"] for row in record] == ["created", "deleted"]
            and deleted["action"] == "deleted"
            and deleted["before"] == record[0]["after"]
            and deleted["after"] is None
            and deleted["mine"]
            and deleted["author"] == own["name"],
        ),
        "tenant_change_log_shows_it": _tri(read, read and deleted and _logged(pages["tenant-changes"], _record_words(pages["tenant-changes"], deleted, own["tenant_key"]))),  # type: ignore[arg-type]
        "change_log_shows_it": _tri(read, read and deleted and _logged(pages["changes"], _record_words(pages["changes"], deleted, own["tenant_key"]))),  # type: ignore[arg-type]
        # The whole run: one save, the refused delete if step 3 was refused, one delete, besides too-old sign-ins (at
        # most 2) and key confirmations.
        "writes_within_budget": _judged(
            read and tries is not None,
            every_clean,
            sum(write == ("PUT", 200, None) for write in every) == 1
            and sum(write == ("DELETE", 409, "tenant_work_unfinished") for write in every) == tries
            and sum(write == ("DELETE", 200, None) for write in every) == 1
            and sum(write[1:] == REAUTH for write in every) <= 2
            and _confirmations_allowed(every)
            and len(every) == 2 + (tries or 0) + sum(write[1:] == REAUTH or write == ("PUT", *CONFIRM) for write in every),
        ),
        # The whole run's checks: the one of step 1, the operator's, on the own enterprise (someone else checking the own
        # enterprise's model is 没证明).
        "checks_within_budget": _judged(
            read,
            None if any(row["own_path"] and not row["mine"] for row in after["checks"]) else True,  # type: ignore[index]
            len(checks) == 1 and checks[0]["own_path"],
        ),
        "no_config_write_since_given": not _my_revisions(after, given["db_at"]),  # type: ignore[arg-type,index]
        "no_plaintext": _no_plaintext(run, all_pages) if read and covered else None,
        "no_key_in_records": _tri(read, read and after["key_in_records"] is False),  # type: ignore[index]
        # 版本: the tested commit still deployed at the end (changed: 没证明), and this runner as `init` found it.
        "same_release": True if identity["version_matches"] and identity["manifest_build_matches"] and identity["pods_match"] else None,
        "same_script": True if o3._git("rev-parse", "HEAD:tests/live/ops").strip() == meta["script"] and not _scripts_changed() else None,
    }
    return _unproven_when(items, clean is None or every_clean is None)


def _evidence(run: Path) -> dict:
    """Counts only: this audit's own usage record (证据「500 点、按免费额度结算」, which decides nothing), anyone else's
    audits, configuration revisions and writes meanwhile, and for a step 3 whose delete went through, whether this
    audit's jobs last moved before its deletion record (the audit had just ended) or after (PPAP let the delete
    through): a diagnosis only."""
    last = next((found for found in (_read(run, name) for name in ("deleted-after", "refused-after", "accepted")) if _ok(found)), None)
    given = _read(run, "given")
    if not last or not _ok(given):
        return {"read": False}
    audit, count = _this_audit(last)
    usage = (audit or {}).get("usage") or {}
    out = {
        "reaudits_by_operator": count,
        "audit_points": usage.get("points"),
        "audit_charged_to_free_points": usage.get("free") if usage.get("events") else None,
        "audits_by_others": sum(not round_["mine"] for round_ in last["rounds"]),
        # Work not this audit's come in after deleted-before (audits by others, and jobs with a model identity).
        "work_since_deleted_before": _came_since(last, _read(run, "deleted-before")["db_at"]) if _ok(_read(run, "deleted-before")) else None,
        "revisions_by_others_since_given": _their_revisions(last, given["db_at"]),
        **_writes(last, 0)[2],
        # Step 1's check (O13's 证据): uses shown, passed, failed by reason, seconds; whether it skipped steps 2 and 3.
        "check": {**o13.evidence_of(_read(run, "set-check"), OWN_CHECK["check"]), "steps_2_3_skipped": _steps_2_3_skipped(run)},
        "checks_by_others_on_own": sum(row["own_path"] and not row["mine"] for row in last["checks"]),
    }
    before, after = _read(run, "refused-before"), _read(run, "refused-after")
    if _step3(run) == "raced":
        removal = next((row for row in (_new(before, after) or []) if row["action"] == "deleted"), None)
        moved = (audit or {}).get("jobs_last_at")
        out["raced_audit_ended_before_delete"] = None if not (removal and moved) else moved < removal["at"]
    return out


def _stage_verdict(found: dict | None) -> str:
    if not found:
        return "UNREAD"
    return "SKIPPED" if found.get("skipped") else _verdict_of(found)


def _discard(run: Path, closed: bool = False) -> None:
    """判完即删: the references and pages go once the run is judged (the verdicts and the run's record stay). The cleanup
    log stays until cleanup itself finds nothing left (`closed`): it holds the one cleanup delete already asked for."""
    for name in (*ONCE, "wait", *NAMES, *(("cleanup",) if closed else ())):
        (run / f"{name}.json").unlink(missing_ok=True)


def check(run: Path, stage: str) -> None:
    meta, own = _read(run, "run"), _read(run, "own") or {}
    stored = _read(run, f"check-{stage}")
    if stored is not None:
        # Each check is given once; asking again shows it.
        print(json.dumps(stored, ensure_ascii=False))
        return
    missing = [name for name in NEEDS[stage] if not (run / f"{name}.json").exists()]
    if stage == "refused" and _step3(run) is None and not missing:
        missing = ["refused-after"]
    if missing:
        sys.exit(f"take {', '.join(missing)} first")
    if stage == "given":
        result = _given(run, meta, own)
    elif stage == "set":
        result = _set(run, own)
    elif stage == "accepted":
        result = _accepted(run, own)
    elif stage == "refused":
        result = _refused(run, own)
    else:
        result = _deleted(run, meta, own)
    _write(run / f"verdict-{stage}.json", result)
    verdict = _stage_verdict(result)
    out = {"stage": stage, **result, "verdict": verdict}
    ends = False
    if stage == "given":
        left, needed = _free(run)
        out["free_points_left"], out["free_points_needed"] = left, needed
        if verdict != "PROVEN":
            out["O9"] = "没证明：前提不成立，不跑" if verdict == "INCONSISTENT" else "没证明：前提没读到，不跑"
            ends = True
        out["next"] = "start" if verdict == "PROVEN" else "do not start: nothing was written"
    if stage == "set":
        skipped = _steps_2_3_skipped(run)
        if verdict != "PROVEN":
            out["next"] = "出错收尾 (`cleanup`)"
        elif skipped:
            # A valid check where 文本, 结构化输出 or 识图 did not pass: no step 2 or 3 (no 500 points), O9 没证明.
            out["next"] = "skip steps 2 and 3 (O9 没证明, no re-audit): step 4 now: `ref deleted-before`, delete in 「设置」, the deleted-* pages, `ref deleted-after`, `check --stage deleted`"
        else:
            out["next"] = "step 2: the re-audit"
    if stage == "deleted":
        verdicts = {name: _stage_verdict(_read(run, f"verdict-{name}")) for name in STAGES}
        skipped = _steps_2_3_skipped(run) is True
        if skipped:
            # The check stopped steps 2 and 3: neither was done.
            verdicts["accepted"] = verdicts["refused"] = "SKIPPED"
        out["stages"] = verdicts
        out["evidence"] = {**_evidence(run), **{key: value for key, value in (_read(run, "leak") or {}).items() if key != "no_plaintext"}}
        if all(value == "PROVEN" for value in verdicts.values()):
            out["O9"] = "证明"
        elif skipped and "INCONSISTENT" not in verdicts.values():
            out["O9"] = "没证明：检查里文本、结构化输出、识图有一项没通过，没做第 2、3 步"
        else:
            # Inconsistent: the page or the record differs from the reference; otherwise something was not read or
            # step 3 was not done (skipped, or its delete went through after the audit ended).
            out["O9"] = "没证明：不一致" if "INCONSISTENT" in verdicts.values() else "没证明：没读到或没做"
        if verdicts["deleted"] != "PROVEN":
            out["next"] = "出错收尾 (`cleanup`): the own model may still be there"
        ends = True
    _write(run / f"check-{stage}.json", out)
    if ends:
        _discard(run)
    print(json.dumps(out, ensure_ascii=False))


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "ref", "take", "check", "cleanup", "clean"):
        command = sub.add_parser(name)
        command.add_argument("--run", type=Path, required=True)
        if name == "init":
            command.add_argument("--commit", required=True)
        if name in ("ref", "take"):
            command.add_argument("--name", required=True)
        if name == "take":
            command.add_argument("answer", type=Path)
        if name == "check":
            command.add_argument("--stage", required=True, choices=STAGES)
    page = sub.add_parser("snippet")
    page.add_argument("--page", required=True, choices=(*SNIPPETS, "model-check"))
    page.add_argument("--run", type=Path)
    args = parser.parse_args()
    if args.command == "init":
        init(args.run, args.commit)
    elif args.command == "ref":
        ref(args.run, args.name)
    elif args.command == "snippet":
        snippet(args.page, args.run)
    elif args.command == "take":
        take(args.run, args.name, args.answer)
    elif args.command == "check":
        check(args.run, args.stage)
    elif args.command == "cleanup":
        cleanup(args.run)
    else:
        shutil.rmtree(args.run)
        print("cleaned")


if __name__ == "__main__":
    main()
