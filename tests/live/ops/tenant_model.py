"""Runner of the /ops live acceptance O9 (apps/web/README.md「运营后台验收」): an operator sets the own enterprise's own
model in the back office, an audit runs on it, removal waits for that audit, then succeeds. Not part of CI. One paid
step, approved per run: the operator re-audits one file of the own enterprise (500 free points).

The operator's sign-in stays in the browser. The key is typed by the owner in the page; this runner never sees it and
checks its absence only by fingerprint. The whitelist addition, the saves, the deletes and the re-audit are clicks in
the page. This runner only reads: the cluster (`get`, read-only `exec`), the live database (read-only transactions)
and what the browser snippets hand back. The reference queries the tables directly, by the Story's definitions.

    tenant_model.py init --run DIR --commit TESTED     # DIR new; TESTED deployed; contract tests pass
    tenant_model.py snippet --page config|changes|alert   # on /ops/config?tab=tenant-models, /ops/changes?tab=tenant-models
    tenant_model.py take --run DIR --name N FILE       # N: <stage>-page|<stage>-changes|refused-alert
    tenant_model.py ref --run DIR --name N             # N: given|accepted|<stage>-before|<stage>-after|wait
    tenant_model.py check --run DIR --stage given|set|accepted|refused|deleted
    tenant_model.py clean --run DIR

Order: init; (whitelist completed in the page's 模型 tab if it lacks the platform's endpoints, then back to the tab
企业自带模型); given-page, ref given, check given;
ref set-before, the owner saves, set-page, set-changes, ref set-after, check set; the re-audit, ref accepted, check
accepted; ref refused-before, delete, refused-alert, ref refused-after, check refused; `ref wait` until the audit ended;
ref deleted-before, delete, deleted-page, deleted-changes, ref deleted-after, check deleted (gives O9's verdict). After
any failure the own model is deleted in the page (waiting at most 60 minutes for unfinished work) and the run is not
repeated. Snapshots stay in DIR (0700, files 0600) until `clean`; printed evidence is counts and booleans only.
Run it with `uv run --no-sync python` (endpoints are compared with the product's own normalization). `ref wait` is
run at most every 2 minutes and at most 30 times.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import config as o3
import run as o1

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
TEST_FILES = ("apps/api/tests/test_ops_config.py", "packages/product/tests/test_tenant_models.py")
CONTRACT_TESTS = (
    "apps/api/tests/test_ops_config.py::test_every_config_route_is_for_an_operators_own_web_sign_in",
    "apps/api/tests/test_ops_config.py::test_an_enterprise_model_is_set_used_changed_and_removed_with_a_record_of_each",
    "apps/api/tests/test_ops_config.py::test_an_enterprise_model_waits_for_that_enterprises_accepted_work_only",
    "packages/product/tests/test_tenant_models.py::test_ciphertext_is_bound_to_tenant_endpoint_models_and_revision",
    "packages/product/tests/test_tenant_models.py::test_a_tenant_key_replaces_every_use_and_a_broken_one_is_never_swapped_for_the_platform",
    "packages/product/tests/test_tenant_models.py::test_each_use_runs_at_the_enterprises_effort_and_deep_freezes_it",
    "packages/product/tests/test_tenant_models.py::test_operation_scope_uses_only_the_frozen_selection",
    "packages/product/tests/test_tenant_models.py::test_acceptance_freezes_and_the_gateway_binds_an_enterprises_identity",
    "apps/api/tests/test_ops_config.py::test_a_stored_key_that_no_longer_reads_is_entered_again",
    "apps/api/tests/test_ops_config.py::test_a_change_needs_a_recent_sign_in_the_current_revision_and_a_confirmed_secret",
    "packages/product/tests/test_tenant_models.py::test_a_key_is_stored_only_after_text_structured_and_vision_succeed",
)
WHITELIST = "PPAP_TENANT_MODEL_ALLOWED_BASE_URLS"
ROUTE = "/ops/tenant-models/{tenant_key}"
# Writes a run may make on the route besides the three the Story names: sign-ins that were too old, and one
# confirmation of the new key before it is tried.
REAUTH, CONFIRM = (401, "reauthentication_required"), (409, "secret_confirmation_required")
SPENT_POINTS = 500
# The own enterprise's model, its changes and writes since the run began, its unfinished work (as O8 counts it), the
# platform's text model and whitelist, configuration revisions since the run began, the own audits since then, whether
# any record kept since then holds the platform text key (by its fingerprint), and the database's own clock.
REFERENCE = r"""
WITH own AS (SELECT id FROM product.tenants WHERE provider = 'feishu' AND external_key = :'own'),
active AS (SELECT id FROM product.audit_rounds WHERE execution IN ('queued', 'running') AND tenant_id IN (SELECT id FROM own)),
work AS (
  SELECT id FROM active
  UNION ALL
  SELECT j.id FROM engine.jobs j
  WHERE j.tenant_id IN (SELECT id FROM own) AND j.status IN ('queued', 'leased') AND j.payload ? 'model_identity'
    AND (j.audit_round_id IS NULL OR j.audit_round_id NOT IN (SELECT id FROM active))
),
cfg AS (SELECT * FROM product.config_revisions ORDER BY id DESC LIMIT 1)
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
  'config_since', (SELECT COALESCE(json_agg(json_build_object('id', r.id, 'author_tenant_key', r.author_tenant_key, 'author_subject', r.author_subject,
                                                              'names', (SELECT json_agg(x->>'name') FROM jsonb_array_elements(r.changes) x),
                                                              'at', extract(epoch FROM r.created_at)) ORDER BY r.id), '[]'::json)
                   FROM product.config_revisions r WHERE r.created_at >= to_timestamp(:'since'::double precision)),
  'changes', (SELECT COALESCE(json_agg(json_build_object('action', m.action, 'before', m.before, 'after', m.after, 'author', m.author_name,
                                                         'author_tenant_key', m.author_tenant_key, 'author_subject', m.author_subject,
                                                         'at', extract(epoch FROM m.created_at)) ORDER BY m.created_at, m.id), '[]'::json)
              FROM product.tenant_model_changes m WHERE m.tenant_id IN (SELECT id FROM own) AND m.created_at >= to_timestamp(:'since'::double precision)),
  'writes', (SELECT COALESCE(json_agg(json_build_object('method', a.method, 'status', a.status_code, 'error', a.error, 'user_id', a.user_id::text,
                                                        'own_path', a.path = '/ops/tenant-models/' || :'own', 'at', extract(epoch FROM a.at)) ORDER BY a.at), '[]'::json)
             FROM product.actions a WHERE a.route = '/ops/tenant-models/{tenant_key}' AND a.at >= to_timestamp(:'since'::double precision)),
  'unfinished', (SELECT count(*) FROM work),
  'rounds', (SELECT COALESCE(json_agg(json_build_object('execution', r.execution, 'created_by', r.created_by::text, 'deep_mode', r.deep_mode,
                                                        'sources', (SELECT COALESCE(json_agg(DISTINCT j.payload->'model_identity'->>'source'), '[]'::json)
                                                                    FROM engine.jobs j WHERE j.audit_round_id = r.id AND j.payload ? 'model_identity'))
                                     ORDER BY r.created_at), '[]'::json)
             FROM product.audit_rounds r WHERE r.tenant_id IN (SELECT id FROM own) AND r.created_at >= to_timestamp(:'since'::double precision)),
  'points_since', (SELECT COALESCE(sum(u.consumed_points), 0) FROM product.usage_events u
                   WHERE u.tenant_id IN (SELECT id FROM own) AND u.created_at >= to_timestamp(:'since'::double precision)),
  'key_in_records', (WITH RECURSIVE leaf(v) AS (
                       SELECT seed.v FROM (
                         SELECT a.params FROM product.actions a WHERE a.route LIKE '/ops/%' AND a.at >= to_timestamp(:'since'::double precision)
                         UNION ALL SELECT m.before FROM product.tenant_model_changes m WHERE m.before IS NOT NULL AND m.created_at >= to_timestamp(:'since'::double precision)
                         UNION ALL SELECT m.after FROM product.tenant_model_changes m WHERE m.after IS NOT NULL AND m.created_at >= to_timestamp(:'since'::double precision)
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
);
"""
# Each page snippet waits until the section shows what the back office's own read gives (so a render from before a
# reload is not taken), and hands back that read with what the page shows.
_READ = r"""
  const config = await (await fetch('/ops/runtime-config.json', {cache: 'no-store'})).json()
  const api = String(config.api_url || '').replace(/\/$/, '')
  const read = async path => {const response = await fetch(api + path, {credentials: 'include', cache: 'no-store'}); return {status: response.status, body: await response.text()}}
  const end = Date.now() + 31000
  let shown = null, me = null, models = null
  for (;;) {
    [me, models] = await Promise.all([read('/me'), read('/ops/tenant-models')])
    const body = models.status === 200 ? JSON.parse(models.body) : null
    if (body && settled(body)) {shown = performance.now(); break}
    if (Date.now() > end) break
    await new Promise(resolve => setTimeout(resolve, 1000))
  }
"""
CONFIG = (
    r"""(await (async () => {
  const section = () => document.querySelector('section[aria-label="企业自带模型"]')
  const rows = () => [...(section()?.querySelectorAll('table tbody tr') || [])].map(row => row.innerText)
  const settled = body => !!section() && (body.models.length ? rows().length === body.models.length : section().innerText.includes('还没有企业设置自带模型'))"""
    + _READ
    + r"""  const text = document.querySelector('main')?.innerText || ''
  const tab = new URLSearchParams(location.search).get('tab')
  return JSON.stringify({url: location.pathname, tab, shown_ms: shown, me, models, rows: rows(), section: section()?.innerText || '', text, captured_at: Date.now() / 1000})
})()) + ' '.repeat(120000)"""
)
CHANGES = (
    r"""(await (async () => {
  const section = () => document.querySelector('section[aria-labelledby="ops-tenant-model-changes"]')
  const entries = () => [...(section()?.querySelectorAll('ol > li') || [])].map(entry => entry.innerText)
  const settled = body => !!section() && (body.changes.length ? entries().length === body.changes.length : section().innerText.includes('还没有修改过企业自带模型'))"""
    + _READ
    + r"""  const text = document.querySelector('main')?.innerText || ''
  const tab = new URLSearchParams(location.search).get('tab')
  return JSON.stringify({url: location.pathname, tab, shown_ms: shown, me, models, entries: entries().slice(0, 5), text, captured_at: Date.now() / 1000})
})()) + ' '.repeat(120000)"""
)
ALERT = r"""(await (async () => {
  const end = Date.now() + 31000
  let text = ''
  for (;;) {
    text = document.querySelector('[role="dialog"]')?.innerText || ''
    if (/(\d+) 项/.test(text) || Date.now() > end) break
    await new Promise(resolve => setTimeout(resolve, 100))
  }
  const match = /(\d+) 项/.exec(text)
  const rows = [...document.querySelectorAll('section[aria-label="企业自带模型"] table tbody tr')].map(row => row.innerText)
  return JSON.stringify({url: location.pathname, tab: new URLSearchParams(location.search).get('tab'), dialog: text, unfinished: match ? Number(match[1]) : null, rows, captured_at: Date.now() / 1000})
})()) + ' '.repeat(120000)"""
SNIPPETS = {"config": CONFIG, "changes": CHANGES, "alert": ALERT}


def _write(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1))
    path.chmod(0o600)


def _read(run: Path, name: str):
    path = run / f"{name}.json"
    return json.loads(path.read_text()) if path.exists() else None


def _url(value: str) -> str:
    """An endpoint as the product stores it."""
    from product.model_endpoint import ModelEndpointError, normalize_base_url

    try:
        return normalize_base_url(value.strip())
    except ModelEndpointError:
        return value.strip().rstrip("/")


def init(run: Path, commit: str) -> None:
    if subprocess.run(["git", "-C", str(ROOT), "diff", "--quiet", "HEAD", "--", "tests/live/ops"]).returncode != 0:
        sys.exit("commit tests/live/ops first: the run uses it as committed")
    script = o3._git("rev-parse", "HEAD:tests/live/ops").strip()
    run.mkdir(mode=0o700, parents=True, exist_ok=False)
    identity = o3._identity(commit)
    o1.TEST_FILES, o1.CONTRACT_TESTS = TEST_FILES, CONTRACT_TESTS
    contracts = o1._contract_tests(run, commit, commit)
    # Records are compared on the database's clock.
    started = float(_psql("SELECT extract(epoch FROM clock_timestamp());"))
    _write(run / "run.json", {"commit": commit, "script": script, "started": started, "identity": identity, "contract_tests_pass": contracts["contract_tests_pass"]})
    ok = identity["version_matches"] and identity["manifest_build_matches"] and identity["pods_match"] and contracts["contract_tests_pass"]
    print(json.dumps({**{key: identity[key] for key in ("version_matches", "manifest_build_matches", "pods_match")}, "contract_tests_pass": contracts["contract_tests_pass"]}))
    print("may start" if ok else "do not start")


def _psql(sql: str, **variables: str) -> str:
    """One read-only query on the live database."""
    command = "PGOPTIONS='-c default_transaction_read_only=on' psql -U ${POSTGRES_USER:-postgres} -d ppap -At -v ON_ERROR_STOP=1"
    command += "".join(f" -v {name}='{value}'" for name, value in variables.items())
    return o3._kubectl("exec", "-i", "deploy/ppap-current-postgres", "--", "sh", "-c", command, stdin=sql, timeout=60).stdout.strip()


def ref(run: Path, name: str) -> None:
    meta, own = _read(run, "run"), _read(run, "own")
    if not own:
        sys.exit("take given-page first: the own enterprise comes from the page's sign-in")
    began = time.time()
    try:
        value = json.loads(_psql(REFERENCE, own=own["tenant_key"], since=str(meta["started"])))
    except ValueError:
        sys.exit("the reference query gave no answer")
    _write(run / f"{name}.json", {**value, "at": began, "done_at": time.time()})
    ended = [round_["execution"] not in ("queued", "running") for round_ in value["rounds"]]
    print(json.dumps({"own_model": value["model"] is not None, "unfinished": value["unfinished"], "audits": len(ended), "audits_ended": sum(ended)}))


def take(run: Path, name: str, answer: Path) -> None:
    raw = answer.read_text()
    try:
        content = json.loads(raw)
        text = content[0]["text"] if isinstance(content, list) else raw
        value, _ = json.JSONDecoder().raw_decode(text.strip())
        data = json.loads(value) if isinstance(value, str) else value
    except (ValueError, KeyError, IndexError, TypeError):
        sys.exit("the answer is not the snippet's JSON")
    # Each snapshot is of the pages' own-model tab; one of another tab is thrown away and taken again (a read only).
    if not isinstance(data, dict) or data.get("tab") != "tenant-models":
        answer.unlink()
        again = "in the browser tab whose dialog is still open, without deleting again" if name == "refused-alert" else "on ?tab=tenant-models"
        sys.exit(f"the snapshot is not of the tab ?tab=tenant-models: run the snippet again {again}")
    _write(run / f"{name}.json", data)
    if name == "given-page" and data.get("me", {}).get("status") == 200:
        me = json.loads(data["me"]["body"])
        identity = me.get("identity") or {}
        _write(run / "own.json", {"tenant_key": identity.get("tenant_key"), "subject": identity.get("subject"), "user_id": me.get("user_id"), "name": me.get("display_name")})
    answer.unlink()
    print("kept")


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


def _mine(row: dict, own: dict) -> bool:
    return (row["author_tenant_key"], row["author_subject"]) == (own["tenant_key"], own["subject"])


def _plaintext(fingerprint: str, *texts: str) -> bool:
    """Whether any text holds a key with this fingerprint: every 16–512 character stretch of key characters is hashed."""
    if not re.fullmatch(r"[0-9a-f]{12}", fingerprint or ""):
        return True
    for text in texts:
        for run in re.findall(r"[!-~]{16,}", text or ""):
            raw = run.encode()
            for start in range(len(raw) - 15):
                for end in range(start + 16, min(len(raw), start + 512) + 1):
                    if hashlib.sha256(raw[start:end]).hexdigest()[:12] == fingerprint:
                        return True
    return False


def _writes(after: dict, since: float, own: dict) -> tuple[list[tuple], bool]:
    """The writes on the route after `since`, as (method, status, error); and whether each was the operator's own, on the own enterprise."""
    rows = [row for row in after["writes"] if row["at"] > since]
    return [(row["method"], row["status"], row["error"]) for row in rows], all(row["own_path"] and row["user_id"] == own["user_id"] for row in rows)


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


def _bracket(before: dict | None, middle: list[dict | None], after: dict | None) -> bool:
    """Each middle read ended after `before` ended and before `after` began."""
    if not (before and after and all(middle)):
        return False
    return all(_ended(before) < _began(part) and _ended(part) < _began(after) for part in middle)  # type: ignore[arg-type]


def _shown(page: dict | None) -> bool:
    """The page showed the back office's own read of the enterprises' models."""
    return bool(page) and page["models"]["status"] == 200 and page["shown_ms"] is not None  # type: ignore[index]


def _name(models: dict, own: dict) -> str | None:
    """The own enterprise as the back office names it."""
    if models.get("status") != 200:
        return None
    body = json.loads(models["body"])
    rows = [*body.get("models", []), *body.get("tenants", []), *body.get("changes", [])]
    row = next((row for row in rows if row["tenant_key"] == own["tenant_key"]), None)
    return (row["name"] or "未取得名称") if row else None


def _entry(changes: dict, own: dict, action: str, *parts: str | None) -> bool:
    """Whether the own enterprise's newest change, the one this stage made, shows on the change log with every part.

    The log lists changes newest first, as the back office's read gives them; the database proves the stage made
    exactly one change, so the own enterprise's first row in that read is it."""
    if changes["models"].get("status") != 200:
        return False
    rows = json.loads(changes["models"]["body"])["changes"]
    index = next((i for i, row in enumerate(rows) if row["tenant_key"] == own["tenant_key"]), None)
    if index is None or index >= len(changes["entries"]) or rows[index]["action"] != action:
        return False
    return all(parts) and all(part in changes["entries"][index] for part in parts)  # type: ignore[operator]


def _listed(models: dict, own: dict) -> dict | None:
    body = json.loads(models["body"]) if models.get("status") == 200 else {}
    return next((row for row in body.get("models", []) if row["tenant_key"] == own["tenant_key"]), None)


def _row_shows(rows: list[str], model: dict, name: str | None) -> bool:
    for text in rows:
        named = bool(name) and name in text  # type: ignore[operator]
        uses = text.count(model["models"]["text"]) >= 3 and text.count("未设置") >= 3 and "按 medium" in text
        if named and model["base_url"] in text and uses and model["fingerprint"] in text:
            return True
    return False


def check(run: Path, stage: str) -> None:
    meta, own = _read(run, "run"), _read(run, "own") or {}
    result: dict = {}
    if stage == "given":
        page, now = _read(run, "given-page"), _read(run, "given")
        read = bool(page) and bool(now) and page["url"] == "/ops/config" and page["me"]["status"] == 200 and _shown(page) and page["captured_at"] < now["at"]
        result["page_read"] = read
        # The run began on the tested release, with the contract tests passing on its code.
        result["contract_tests_pass"] = meta["contract_tests_pass"] is True
        result["started_on_tested_release"] = all(meta["identity"][key] is True for key in ("version_matches", "manifest_build_matches", "pods_match"))
        if read:
            platform = now["platform"]
            allowed = {_url(value) for value in (platform["allowed"] or "").split(",") if value.strip()}
            result |= {
                "own_known": now["own"] == 1 and bool(own.get("subject")) and bool(own.get("user_id")),
                "no_own_model": now["model"] is None and _listed(page["models"], own) is None and len(page["rows"]) == len(json.loads(page["models"]["body"])["models"]),
                "no_unfinished": now["unfinished"] == 0,
                "platform_endpoint_allowed": _url(platform["base_url"] or "") in allowed,
                "platform_fingerprint_known": bool(re.fullmatch(r"[0-9a-f]{12}", platform["fingerprint"] or "")),
                # At most the one whitelist completion, by the operator.
                "config_writes_whitelist_only": len(now["config_since"]) <= 1 and all(row["names"] == [WHITELIST] and _mine(row, own) for row in now["config_since"]),
            }
    elif stage == "set":
        before, page, changes, after = (_read(run, name) for name in ("set-before", "set-page", "set-changes", "set-after"))
        given = _read(run, "given")
        result["bracket"] = (
            bool(given and before)
            and _ended(given) < _began(before)  # type: ignore[arg-type]
            and _bracket(before, [page, changes], after)
            and page["url"] == "/ops/config"
            and changes["url"] == "/ops/changes"
            and _shown(page)
            and _shown(changes)
        )
        if result["bracket"]:
            expected = _expected(given["platform"])
            name = _name(page["models"], own)
            writes, mine = _writes(after, before["db_at"], own)
            listed = _listed(page["models"], own)
            record = after["changes"]
            result |= {
                "saved_as_entered": before["model"] is None and after["model"] is not None and _setting(after["model"]) == expected,
                "fingerprint_is_platform_text": bool(after["model"]) and after["model"]["fingerprint"] == given["platform"]["fingerprint"],
                "one_save_tried_once": _only(writes, "PUT", 200, None) and mine,
                "recorded_created_by_operator": len(record) == 1
                and record[0]["action"] == "created"
                and record[0]["before"] is None
                and record[0]["after"] == expected
                and _mine(record[0], own)
                and record[0]["author"] == own["name"],
                "listed_as_stored": listed is not None and _setting(listed) == expected and listed["revision"] == after["model"]["revision"] and listed["updated_by"] == own["name"],
                "page_shows_it": _row_shows(page["rows"], expected, name),
                "change_log_shows_it": _entry(changes, own, "created", _name(changes["models"], own), "新设", own["name"], expected["base_url"], expected["models"]["text"], expected["fingerprint"]),
                "no_key_plaintext": not _plaintext(expected["fingerprint"], page["text"], page["models"]["body"], changes["text"], changes["models"]["body"]),
                "no_key_in_records": after["key_in_records"] is False,
                "no_config_write_since_given": after["platform"]["revision"] == given["platform"]["revision"],
            }
    elif stage == "accepted":
        now, given = _read(run, "accepted"), _read(run, "given")
        rounds = (now or {}).get("rounds", [])
        result |= {
            "one_own_audit": len(rounds) == 1 and rounds[0]["created_by"] == own["user_id"] and not rounds[0]["deep_mode"],
            "still_open": len(rounds) == 1 and rounds[0]["execution"] in ("queued", "running") and now["unfinished"] >= 1,
            "froze_own_model": len(rounds) == 1 and rounds[0]["sources"] == ["tenant"],
            "no_config_write_since_given": bool(now) and now["platform"]["revision"] == given["platform"]["revision"],
        }
    elif stage == "refused":
        before, alert, after = (_read(run, name) for name in ("refused-before", "refused-alert", "refused-after"))
        result["bracket"] = _bracket(before, [alert], after) and alert["url"] == "/ops/config"
        if result["bracket"]:
            writes, mine = _writes(after, before["db_at"], own)
            set_page = _read(run, "set-page") or {"models": {}}
            shown_name = _name(set_page["models"], own)
            result |= {
                "refused_once": _only(writes, "DELETE", 409, "tenant_work_unfinished") and mine,
                "nothing_changed": before["model"] is not None and before["model"] == after["model"] and len(before["changes"]) == len(after["changes"]),
                "count_steady": before["unfinished"] == after["unfinished"],
                "count_matches": alert["unfinished"] is not None and alert["unfinished"] == before["unfinished"] == after["unfinished"] >= 1,
                "says_where_to_look": "没处理完" in alert["dialog"] and "查看进行中" in alert["dialog"],
                "still_listed": bool(after["model"])
                and any(bool(shown_name) and shown_name in row and after["model"]["base_url"] in row and after["model"]["fingerprint"] in row for row in alert["rows"]),
            }
    else:
        before, page, changes, after = (_read(run, name) for name in ("deleted-before", "deleted-page", "deleted-changes", "deleted-after"))
        given = _read(run, "given")
        result["bracket"] = _bracket(before, [page, changes], after) and page["url"] == "/ops/config" and changes["url"] == "/ops/changes" and _shown(page) and _shown(changes)
        if result["bracket"]:
            writes, mine = _writes(after, before["db_at"], own)
            every, every_mine = _writes(after, 0, own)
            record = after["changes"]
            rounds = after["rounds"]
            stored = (before["model"] or {}).get("fingerprint", "")
            identity = o3._identity(meta["commit"])
            result |= {
                "audit_ended_on_own_model": len(rounds) == 1 and rounds[0]["execution"] == "completed" and rounds[0]["sources"] == ["tenant"],
                "deleted_once": _only(writes, "DELETE", 200, None) and mine,
                "gone": before["model"] is not None and after["model"] is None and _listed(page["models"], own) is None and not (stored and stored in page["section"]),
                "recorded_deleted_by_operator": [row["action"] for row in record] == ["created", "deleted"]
                and record[1]["before"] == record[0]["after"]
                and record[1]["after"] is None
                and _mine(record[1], own)
                and record[1]["author"] == own["name"],
                "change_log_shows_it": _entry(changes, own, "deleted", _name(changes["models"], own), "删除", own["name"]),
                "points": after["points_since"] == SPENT_POINTS,
                # The whole run: one save, one refused delete, one delete, besides too-old sign-ins and key confirmations.
                "writes_within_budget": every_mine
                and sum(write == ("PUT", 200, None) for write in every) == 1
                and sum(write == ("DELETE", 409, "tenant_work_unfinished") for write in every) == 1
                and sum(write == ("DELETE", 200, None) for write in every) == 1
                and sum(write[1:] == REAUTH for write in every) <= 2
                and _confirmations_allowed(every)
                and len(every) == 3 + sum(write[1:] == REAUTH or write == ("PUT", *CONFIRM) for write in every),
                "no_config_write_since_given": after["platform"]["revision"] == given["platform"]["revision"],
                "no_key_plaintext": not _plaintext(given["platform"]["fingerprint"], page["text"], page["models"]["body"], changes["text"], changes["models"]["body"]),
                "no_key_in_records": after["key_in_records"] is False,
                "same_release": identity["version_matches"] and identity["manifest_build_matches"] and identity["pods_match"],
                "same_script": o3._git("rev-parse", "HEAD:tests/live/ops").strip() == meta["script"]
                and subprocess.run(["git", "-C", str(ROOT), "diff", "--quiet", "HEAD", "--", "tests/live/ops"]).returncode == 0,
            }
    _write(run / f"verdict-{stage}.json", result)
    passed = bool(result) and all(value is True for value in result.values())
    out = {"stage": stage, **result, "pass": passed}
    if stage == "deleted":
        stages = ("given", "set", "accepted", "refused", "deleted")
        verdicts = [_read(run, f"verdict-{name}") or {} for name in stages]
        out["O9"] = "证明" if all(verdict and all(value is True for value in verdict.values()) for verdict in verdicts) else "没证明"
    print(json.dumps(out))


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "ref", "take", "check", "clean"):
        command = sub.add_parser(name)
        command.add_argument("--run", type=Path, required=True)
        if name == "init":
            command.add_argument("--commit", required=True)
        if name in ("ref", "take"):
            command.add_argument("--name", required=True)
        if name == "take":
            command.add_argument("answer", type=Path)
        if name == "check":
            command.add_argument("--stage", required=True, choices=("given", "set", "accepted", "refused", "deleted"))
    sub.add_parser("snippet").add_argument("--page", required=True, choices=tuple(SNIPPETS))
    args = parser.parse_args()
    if args.command == "init":
        init(args.run, args.commit)
    elif args.command == "ref":
        ref(args.run, args.name)
    elif args.command == "snippet":
        print(SNIPPETS[args.page])
    elif args.command == "take":
        take(args.run, args.name, args.answer)
    elif args.command == "check":
        check(args.run, args.stage)
    else:
        shutil.rmtree(args.run)
        print("cleaned")


if __name__ == "__main__":
    main()
