"""Runner of the /ops live acceptance O8 (apps/web/README.md「运营后台验收」): the list of work in progress. Not part of
CI. One paid step, approved per run: the operator re-audits one file of the own enterprise (500 free points).

The operator's sign-in stays in the browser; the re-audit is the operator's click. This runner only reads: the cluster
(`get`, read-only `exec`), the live database (read-only transactions) and what the browser snippets hand back. The
reference does not use the code under test: it queries the tables directly by the Story's definition.

    running.py init --run DIR --commit TESTED     # DIR new; TESTED deployed; contract tests pass
    running.py ref --run DIR --name N             # N: <stage>-before|<stage>-after around each page open
    running.py snippet --page list|config         # list: in a tab that just opened /ops/running; config: /ops/config
    running.py take --run DIR --name N FILE       # N: <stage>-page
    running.py check --run DIR --stage first|config|after
    running.py clean --run DIR

Stages: first (the own re-audit still queued or running), config, after (the own re-audit ended). Snapshots stay in DIR
(0700, files 0600) until `clean`; printed evidence is counts and booleans only.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import config as o3
import run as o1

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
TEST_FILES = ("apps/api/tests/test_ops_config.py",)
CONTRACT_TESTS = (
    "apps/api/tests/test_ops_config.py::test_every_config_route_is_for_an_operators_own_web_sign_in",
    "apps/api/tests/test_ops_config.py::test_the_work_a_model_switch_waits_for_is_listed_across_enterprises_and_counted_once",
    "apps/api/tests/test_ops_config.py::test_feishu_project_work_names_its_member_and_entrance_and_nameless_work_still_shows",
    "apps/api/tests/test_ops_config.py::test_a_model_switch_waits_for_paused_intake_no_open_work_and_current_instances",
)
SHOWN_SECONDS = 30
STATES = {True: "排队中", False: "执行中"}
# Work accepted and still queued or running, one row each: an audit (its own model jobs belong to it), or another model
# job. Files by their original names; initiators as the enterprise names them (Feishu first, then Feishu Project).
REFERENCE = r"""
WITH active AS (SELECT id FROM product.audit_rounds WHERE execution IN ('queued', 'running')),
x AS (
  SELECT a.id, 'audit' AS kind, a.tenant_id, a.created_by::text AS user_id, a.execution = 'queued' AS queued, a.deep_mode,
         a.id AS round_id, NULL::text AS version, a.created_at
  FROM product.audit_rounds a WHERE a.id IN (SELECT id FROM active)
  UNION ALL
  SELECT j.id, CASE WHEN j.audit_round_id IS NOT NULL THEN 'audit' WHEN j.kind IN ('file_validation', 'file_analysis') THEN j.kind ELSE 'other' END,
         j.tenant_id, COALESCE(r.created_by::text, j.payload->>'initiating_user_id'), j.status = 'queued', COALESCE(r.deep_mode, false),
         j.audit_round_id, j.payload->>'source_file_version_id', COALESCE(r.created_at, j.created_at)
  FROM engine.jobs j LEFT JOIN product.audit_rounds r ON r.id = j.audit_round_id
  WHERE j.status IN ('queued', 'leased') AND j.payload ? 'model_identity'
    AND (j.audit_round_id IS NULL OR j.audit_round_id NOT IN (SELECT id FROM active))
)
SELECT json_build_object('rows', COALESCE(json_agg(json_build_object(
  'id', x.id, 'kind', x.kind, 'tenant_key', COALESCE(t.external_key, x.tenant_id::text), 'queued', x.queued, 'deep_mode', x.deep_mode,
  'created_at', extract(epoch FROM x.created_at),
  'files', COALESCE((SELECT json_agg(fv.original_filename ORDER BY fv.original_filename) FROM product.round_inputs i
                     JOIN product.file_versions fv ON fv.id = i.file_version_id WHERE i.round_id = x.round_id AND i.role = 'target'),
                    (SELECT json_build_array(fv.original_filename) FROM product.file_versions fv WHERE fv.id::text = x.version AND fv.tenant_id = x.tenant_id),
                    '[]'::json),
  'initiator', COALESCE((SELECT NULLIF(i.display_name, '') FROM product.identities i
                         WHERE i.user_id::text = x.user_id AND i.tenant_key = t.external_key
                         ORDER BY (i.provider = t.provider AND (:'app' = '' OR i.app_id = :'app')) DESC, i.display_name <> '' DESC, i.created_at, i.id
                         LIMIT 1), '发起人信息不可用'),
  'channel', CASE WHEN x.round_id IS NULL THEN NULL
                  WHEN EXISTS (SELECT 1 FROM product.meego_submissions m WHERE m.round_id = x.round_id AND m.state = 'accepted') THEN 'meego'
                  ELSE 'other' END)), '[]'::json),
  'points_since', (SELECT COALESCE(sum(u.consumed_points), 0) FROM product.usage_events u JOIN product.tenants o ON o.id = u.tenant_id
                   WHERE o.external_key = :'own' AND u.created_at >= to_timestamp(:'since'::double precision)))
FROM x LEFT JOIN product.tenants t ON t.id = x.tenant_id;
"""
LIST = r"""(await (async () => {
  const end = Date.now() + 31000
  let shown = null
  for (;;) {
    const done = document.querySelector('table[aria-label="进行中的工作"]') || [...document.querySelectorAll('main p')].some(node => (node.textContent || '').startsWith('现在没有进行中的'))
    if (done) {shown = performance.now(); break}
    if (Date.now() > end) break
    await new Promise(resolve => setTimeout(resolve, 100))
  }
  const config = await (await fetch('/ops/runtime-config.json', {cache: 'no-store'})).json()
  const api = String(config.api_url || '').replace(/\/$/, '')
  const read = async path => {const response = await fetch(api + path, {credentials: 'include', cache: 'no-store'}); return {status: response.status, body: await response.text()}}
  const [me, running] = await Promise.all([read('/me'), read('/ops/running')])
  const rows = [...document.querySelectorAll('table[aria-label="进行中的工作"] tbody tr')].map(row => row.innerText)
  return JSON.stringify({url: location.pathname, shown_ms: shown, me, running, rows, captured_at: Date.now() / 1000})
})()) + ' '.repeat(120000)"""
CONFIG = r"""(await (async () => {
  const end = Date.now() + 31000
  let shown = null
  for (;;) {
    if (/还没处理完的审核和文件检查 \d+ 项/.test(document.body.innerText)) {shown = performance.now(); break}
    if (Date.now() > end) break
    await new Promise(resolve => setTimeout(resolve, 100))
  }
  const match = /还没处理完的审核和文件检查 (\d+) 项/.exec(document.body.innerText)
  return JSON.stringify({url: location.pathname, shown_ms: shown, unfinished: match ? Number(match[1]) : null, captured_at: Date.now() / 1000})
})())"""


def _write(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1))
    path.chmod(0o600)


def _read(run: Path, name: str):
    path = run / f"{name}.json"
    return json.loads(path.read_text()) if path.exists() else None


def init(run: Path, commit: str) -> None:
    if subprocess.run(["git", "-C", str(ROOT), "diff", "--quiet", "HEAD", "--", "tests/live/ops"]).returncode != 0:
        sys.exit("commit tests/live/ops first: the run uses it as committed")
    script = o3._git("rev-parse", "HEAD:tests/live/ops/running.py").strip()
    run.mkdir(mode=0o700, parents=True, exist_ok=False)
    identity = o3._identity(commit)
    o1.TEST_FILES, o1.CONTRACT_TESTS = TEST_FILES, CONTRACT_TESTS
    contracts = o1._contract_tests(run, commit, commit)
    app = o3._kubectl("get", "configmap", "ppap-current", "-o", "jsonpath={.data.FEISHU_APP_ID}").stdout.strip()
    _write(run / "run.json", {"commit": commit, "script": script, "started": time.time(), "app": app, "identity": identity, "contract_tests_pass": contracts["contract_tests_pass"]})
    ok = identity["version_matches"] and identity["manifest_build_matches"] and identity["pods_match"] and contracts["contract_tests_pass"]
    print(json.dumps({**{key: identity[key] for key in ("version_matches", "manifest_build_matches", "pods_match")}, "contract_tests_pass": contracts["contract_tests_pass"]}))
    print("may start" if ok else "do not start")


def ref(run: Path, name: str) -> None:
    meta = _read(run, "run")
    own = (_read(run, "own") or {}).get("tenant_key", "")
    command = f"PGOPTIONS='-c default_transaction_read_only=on' psql -U ${{POSTGRES_USER:-postgres}} -d ppap -At -v ON_ERROR_STOP=1 -v app='{meta['app']}' -v own='{own}' -v since='{meta['started']}'"
    done = o3._kubectl("exec", "-i", "deploy/ppap-current-postgres", "--", "sh", "-c", command, stdin=REFERENCE, timeout=60)
    try:
        value = json.loads(done.stdout.strip())
    except ValueError:
        sys.exit("the reference query gave no answer")
    _write(run / f"{name}.json", {**value, "at": time.time()})
    print(json.dumps({"rows": len(value["rows"])}))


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
    if name == "first-page" and data.get("me", {}).get("status") == 200:
        me = json.loads(data["me"]["body"])
        _write(run / "own.json", {"tenant_key": (me.get("identity") or {}).get("tenant_key"), "name": me.get("display_name")})
    answer.unlink()
    print("kept")


def _shape(row: dict) -> tuple:
    return (row["kind"], row["tenant_key"], "queued" if row["queued"] else "running", row["deep_mode"], row["initiator"], row["channel"], tuple(row["files"]))


def _listed(item: dict) -> tuple:
    return (item["kind"], item["tenant_key"], item["state"], item["deep_mode"], item["initiator"], item["channel"], tuple(item["files"]))


def _bracket(run: Path, stage: str) -> tuple[dict, set, set] | None:
    """The rows the same before and after a page open, the ids that changed, and every id seen."""
    before, after = _read(run, f"{stage}-before"), _read(run, f"{stage}-after")
    page = _read(run, f"{stage}-page")
    if not before or not after or not page or not before["at"] < page["captured_at"] < after["at"]:
        return None
    first, second = ({row["id"]: _shape(row) for row in side["rows"]} for side in (before, after))
    stable = {key: shape for key, shape in first.items() if second.get(key) == shape}
    return stable, (set(first) | set(second)) - set(stable), set(first) | set(second)


def _list_checks(run: Path, stage: str) -> dict:
    bracket = _bracket(run, stage)
    page = _read(run, f"{stage}-page")
    if bracket is None or page["running"]["status"] != 200 or page["url"] != "/ops/running":
        return {"list_read": False}
    stable, excluded, seen = bracket
    items = {item["id"]: item for item in json.loads(page["running"]["body"])["items"]}
    texts = page["rows"]
    in_order = list(items.values())

    def drawn(index: int, item: dict) -> bool:
        text = texts[index] if index < len(texts) else ""
        return item["initiator"] in text and STATES[item["state"] == "queued"] in text and all(name in text for name in item["files"][:3]) and item["tenant_key"] not in text

    return {
        "list_read": True,
        "shown_in_time": page["shown_ms"] is not None and page["shown_ms"] <= SHOWN_SECONDS * 1000,
        "rows": len(items),
        "excluded": len(excluded),
        "no_extra": set(items) <= seen,
        "none_missing": set(stable) <= set(items),
        "each_matches": all(_listed(items[key]) == shape for key, shape in stable.items() if key in items),
        "page_draws_each": len(texts) == len(in_order) and all(drawn(index, item) for index, item in enumerate(in_order)),
    }


def check(run: Path, stage: str) -> None:
    own = _read(run, "own") or {}
    meta = _read(run, "run")
    if stage == "config":
        bracket, page = _bracket(run, "config"), _read(run, "config-page")
        counts = (len(_read(run, "config-before")["rows"]), len(_read(run, "config-after")["rows"])) if bracket else (None, None)
        result = {
            "config_read": bracket is not None and page["url"] == "/ops/config",
            "shown_in_time": bool(page) and page["shown_ms"] is not None and page["shown_ms"] <= SHOWN_SECONDS * 1000,
            "reference_steady": counts[0] == counts[1],
            "count_matches": counts[0] == counts[1] and page["unfinished"] == counts[0],
        }
        print(json.dumps({"stage": stage, **result}))
        return
    result = _list_checks(run, stage)
    if not result.get("list_read"):
        print(json.dumps({"stage": stage, **result, "O8": "没证明"}))
        return
    stable, _, seen = _bracket(run, stage)  # type: ignore[misc]
    before = {row["id"]: row for row in _read(run, f"{stage}-before")["rows"]}
    # The own re-audit: an audit of the own enterprise the operator started after this run began.
    ours = (own.get("tenant_key"), own.get("name"))
    mine = [key for key, row in before.items() if key in stable and row["kind"] == "audit" and (row["tenant_key"], row["initiator"]) == ours and row["created_at"] >= meta["started"]]
    if stage == "first":
        _write(run / "mine.json", mine)
        result |= {"own_audit_listed": len(mine) == 1}
    else:
        earlier = _read(run, "mine") or []
        page = {item["id"] for item in json.loads(_read(run, "after-page")["running"]["body"])["items"]}
        result |= {"own_audit_gone": len(earlier) == 1 and earlier[0] not in seen and earlier[0] not in page, "points_since_start": _read(run, "after-after")["points_since"]}
    print(json.dumps({"stage": stage, **result}))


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
            command.add_argument("--stage", required=True, choices=("first", "config", "after"))
    sub.add_parser("snippet").add_argument("--page", required=True, choices=("list", "config"))
    args = parser.parse_args()
    if args.command == "init":
        init(args.run, args.commit)
    elif args.command == "ref":
        ref(args.run, args.name)
    elif args.command == "snippet":
        print(LIST if args.page == "list" else CONFIG)
    elif args.command == "take":
        take(args.run, args.name, args.answer)
    elif args.command == "check":
        check(args.run, args.stage)
    else:
        shutil.rmtree(args.run)
        print("cleaned")


if __name__ == "__main__":
    main()
