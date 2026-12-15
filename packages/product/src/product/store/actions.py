"""What people did: one row per write request a known person made, through any channel (#362).

A row is started before the request takes effect and finished with its result. Who, when, through what and with which
parameters are recorded here and nowhere else; business tables keep ownership, content and state.
"""

from __future__ import annotations

import hashlib
import json
import uuid

from psycopg.types.json import Jsonb

from product.store.usage import task_charges

MAX_PARAMS = 64 * 1024
# Request fields that carry secrets (the back office's model keys and configuration secrets): kept as fingerprints.
SECRET_FIELDS = frozenset({"api_key", "secret", "event_token"})
SECRET_MAPS = frozenset({"secrets"})
# The person's no to a proposal (#348): an action like any other, with the reason as its parameter.
DECLINE_ROUTE = "/intents/{intent_id}/decline"


def parameters(body: bytes, content_type: str) -> dict:
    """The request as a person's action: its JSON, or what was uploaded (never the bytes)."""
    if not body:
        return {}
    if content_type.startswith("application/json"):
        if len(body) > MAX_PARAMS:
            return {"too_large": len(body)}
        try:
            value = json.loads(body)
        except ValueError:
            return {"unreadable": len(body)}
        return _without_secrets(value) if isinstance(value, dict) else {"value": value}
    return {"content_type": content_type.split(";")[0], "bytes": len(body)}


def _fingerprint(value):
    return {"fingerprint": hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]} if isinstance(value, str) and value.strip() else value


def _without_secrets(value: dict) -> dict:
    """The request with each secret replaced by its fingerprint, so the record says which key was sent but never the key."""
    kept = dict(value)
    for name in SECRET_FIELDS & kept.keys():
        kept[name] = _fingerprint(kept[name])
    for name in SECRET_MAPS & kept.keys():
        if isinstance(kept[name], dict):
            kept[name] = {key: _fingerprint(item) for key, item in kept[name].items()}
        else:
            kept[name] = None
    return kept


def start(store, principal, *, channel: str, grant_id: str | None, intent_id: str | None, method: str, route: str, path: str, params: dict) -> str:
    ident = str(uuid.uuid4())
    with store._conn() as conn:
        conn.execute(
            """INSERT INTO product.actions (id, tenant_id, user_id, channel, grant_id, intent_id, method, route, path, params)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (ident, principal.tenant_id, principal.user_id, channel, grant_id, intent_id, method, route[:300], path[:2000], Jsonb(params)),
        )
    return ident


def finish(store, ident: str, status_code: int, error: str | None = None) -> None:
    outcome = "succeeded" if status_code < 400 else "failed" if status_code < 500 else "unknown"
    with store._conn() as conn:
        conn.execute(
            "UPDATE product.actions SET outcome=%s, status_code=%s, error=%s, finished_at=now() WHERE id=%s AND outcome='pending'",
            (outcome, status_code, (error or None) and error[:200], ident),
        )


# ---- receipts (#361) -----------------------------------------------------------------------------------
# A receipt is a signing action as its person sees it: no table of its own, only the action row shown. Every signing
# route (`api.signing`) has a label here; the contract test checks that none is missing. The rule clarification routes
# were signing until 2026-12-04 and keep their labels, so the receipts already given for them stay readable.
LABELS = {
    ("POST", "/audit-tasks/{task_id}/confirm"): "开始审核",
    ("POST", "/audit-tasks/{task_id}/reports/{report_id}/regenerations"): "重新生成报告",
    ("POST", "/integrations/feishu/rounds/{round_id}/report"): "在飞书生成报告文档",
    ("POST", "/integrations/feishu/rounds/{round_id}/writeback"): "写回飞书原文件",
    ("POST", "/audit-report-shares"): "分享报告",
    ("PUT", "/ops/config"): "修改线上配置",
    ("POST", "/ops/config/plugins"): "修改飞书项目插件配置",
    ("POST", "/ops/config/revert"): "恢复线上配置",
    ("PUT", "/ops/tenant-models/{tenant_key}"): "设置企业自带模型",
    ("DELETE", "/ops/tenant-models/{tenant_key}"): "删除企业自带模型",
    ("POST", "/ops/meego-spaces"): "登记飞书项目空间",
    ("POST", "/ops/meego-spaces/disable"): "停用飞书项目空间",
    ("POST", "/rulebooks/{customer_id}/revisions"): "确认规则修订",
    ("POST", "/rulebooks/{customer_id}/{version}/{revision}/clarified"): "标记规则已澄清",
    ("PUT", "/rulebooks/{customer_id}/{version}/{revision}/readings"): "发布条款解读",
    ("POST", "/rule-questionnaires/cards"): "发问题卡片给客户",
    ("POST", "/rulebooks/{customer_id}/plan"): "确认规则澄清的这一轮",
    ("POST", "/rounds/{round_id}/signoff"): "签发审核结论",
    ("POST", "/rounds/{round_id}/signoff/withdraw"): "撤回签发",
    # The enterprise's approval of what its Feishu Project space may spend on audits (#388).
    ("POST", "/integrations/meego/spaces/{project_key}/approvals"): "批准审核",
    ("DELETE", "/integrations/meego/spaces/{project_key}/approvals/{approval_id}"): "撤回审核批准",
}
REPORT_ROUTE = "/integrations/feishu/rounds/{round_id}/report"
# Where the person did it (#356): only places a person signs. A proposal's tool is not named; an old `mcp` row, signed
# before signing moved to the Web, has no such place and shows NO_PLACE, as the Web table and the PDF show any empty value.
CHANNELS = {"web": "网页", "docs": "飞书云文档插件", "meego": "飞书项目插件", "feishu_card": "飞书卡片"}
NO_PLACE = "—"
# `readings` stays for receipts signed before readings were removed.
STEPS = {"revision": "冻结修订", "withdraw": "结掉卡片", "cards": "发问题卡片给客户", "clarified": "标记已澄清", "readings": "发布解读"}
OUTCOMES = {"succeeded": "已完成", "failed": "没有完成", "unknown": "结果未知", "pending": "结果未知"}


def receipts(store, principal, *, ident: str | None = None, intent: str | None = None, limit: int = 20, offset: int = 0) -> list[dict]:
    """The person's own signing actions, newest first. Number ops separately so previously issued receipts keep their numbers."""
    keys = [f"{method} {route}" for method, route in LABELS]
    with store._conn() as conn:
        rows = conn.execute(
            """SELECT * FROM (
                   SELECT a.id, a.user_id, a.at, a.channel, a.grant_id, a.intent_id, a.method, a.route, a.path, a.params, a.outcome, a.error,
                          (a.at AT TIME ZONE 'Asia/Shanghai')::date AS day,
                          row_number() OVER (PARTITION BY (a.at AT TIME ZONE 'Asia/Shanghai')::date, starts_with(a.route, '/ops/') ORDER BY a.at, a.id) AS seq
                   FROM product.actions a WHERE a.tenant_id=%s AND a.method || ' ' || a.route = ANY(%s)) r
               WHERE r.user_id=%s AND (%s::uuid IS NULL OR r.id=%s::uuid) AND (%s::uuid IS NULL OR r.intent_id=%s::uuid)
               ORDER BY r.at DESC, r.id DESC LIMIT %s OFFSET %s""",
            (principal.tenant_id, keys, principal.user_id, ident, ident, intent, intent, limit, offset),
        ).fetchall()
        tasks = [row[8].split("/")[2] for row in rows if row[8].startswith("/audit-tasks/")]
        rounds = [row[8].split("/")[4] for row in rows if row[8].startswith("/integrations/feishu/rounds/")]
        rounds += [row[8].split("/")[2] for row in rows if row[8].startswith("/rounds/")]
        numbers = {
            str(task): f"PPAP-{day:%Y%m%d}-{sequence:03d}"
            for task, day, sequence in conn.execute(
                "SELECT id, task_day, task_sequence FROM product.audit_drafts WHERE tenant_id=%s AND id::text = ANY(%s) AND task_day IS NOT NULL",
                (principal.tenant_id, tasks),
            ).fetchall()
        }
        by_round = dict(
            conn.execute(
                "SELECT r.id::text, d.id::text FROM product.audit_rounds r JOIN product.audit_drafts d ON d.id=r.source_draft_id WHERE r.tenant_id=%s AND r.id::text = ANY(%s)",
                (principal.tenant_id, rounds),
            ).fetchall()
        )
        numbers |= {
            str(task): f"PPAP-{day:%Y%m%d}-{sequence:03d}"
            for task, day, sequence in conn.execute(
                "SELECT id, task_day, task_sequence FROM product.audit_drafts WHERE tenant_id=%s AND id::text = ANY(%s) AND task_day IS NOT NULL",
                (principal.tenant_id, list(by_round.values())),
            ).fetchall()
        }
        # The report document an action delivered, as it stands (#359): its link, read-only or not, the PDFs attached.
        deliveries = {
            str(action): rest
            for action, *rest in conn.execute(
                "SELECT action_id, document_id, read_only, attachments FROM product.report_exports WHERE tenant_id=%s AND created_by=%s AND action_id = ANY(%s::uuid[]) AND attachments IS NOT NULL",
                (principal.tenant_id, principal.user_id, [str(row[0]) for row in rows if row[7] == REPORT_ROUTE]),
            ).fetchall()
        }
    # What starting an audit charged: the usage of the round it accepted, settled as the usage page settles it (#361).
    started = [row[8].split("/")[2] for row in rows if row[7] == "/audit-tasks/{task_id}/confirm" and row[10] == "succeeded"]
    charged = task_charges(store, principal.tenant_id, started) if started else {}
    return [_receipt(row, numbers, by_round, charged, deliveries) for row in rows]


def delivery_details(document_id: str | None, read_only: str | None, attachments: list[dict]) -> list[str]:
    """A delivered report document in a receipt's words: where it is, whether it was set read-only, each PDF it attaches."""
    if not document_id:
        return []
    lines = ["文档：https://feishu.cn/docx/" + document_id]
    lines.append("已设为只读：企业内的人凭链接可以阅读，不能编辑，不对外分享" if read_only == "set" else "未能设为只读")
    for item in attachments:
        lines.append(f"报告 PDF：{item['filename']} · 指纹 {item['fingerprint']} · " + ("已附上" if item.get("state") == "attached" else "未能附上"))
    return lines


def _receipt(row, numbers: dict, by_round: dict, charged: dict, deliveries: dict | None = None) -> dict:
    ident, _user, at, channel, _grant, _intent, method, route, path, params, outcome, error, day, seq = row
    params = params or {}
    parts = path.strip("/").split("/")
    task = (
        parts[1]
        if route.startswith("/audit-tasks/")
        else by_round.get(parts[3])
        if route.startswith("/integrations/feishu/rounds/")
        else by_round.get(parts[1])
        if route.startswith("/rounds/")
        else None
    )
    series = ""
    if task:
        subject = numbers.get(task, "审核任务")
    elif route.startswith("/ops/"):
        subject = "运营后台"
        series = "OP"
    elif route.startswith("/rulebooks/"):
        subject = f"{parts[1]} 规则库" + (f" {parts[2]} 修订 {parts[3]}" if len(parts) >= 4 and parts[2].startswith("v") else "")
    elif route == "/rule-questionnaires/cards":
        rulebook = params.get("rulebook") or {}
        subject = f"{params.get('customer_id', '')} 规则库 {rulebook.get('version', '')} 修订 {rulebook.get('revision', '')}"
    elif route.startswith("/integrations/meego/spaces/"):
        subject = "飞书项目空间 " + parts[3]
    else:
        subject = "报告"
    via = CHANNELS.get(channel, NO_PLACE)
    details = []
    if route == "/rulebooks/{customer_id}/plan":
        details.append("执行：" + "、".join(STEPS.get(step.get("step"), str(step.get("step"))) for step in params.get("steps") or []))
        if params.get("unselected"):
            details.append("没有勾选：" + "、".join(STEPS.get(step, step) for step in params["unselected"]) + (f"（原因：{params['reason']}）" if params.get("reason") else ""))
    if route == "/rounds/{round_id}/signoff/withdraw" and params.get("reason"):
        details.append(f"原因：{params['reason']}")
    if route == REPORT_ROUTE and str(ident) in (deliveries or {}):
        details.extend(delivery_details(*(deliveries or {})[str(ident)]))
    points = None
    if route == "/audit-tasks/{task_id}/confirm" and outcome == "succeeded":
        points = charged.get(task or "", {"points": 0, "state": "none"})
    return {
        "id": str(ident),
        "number": f"R-{day:%Y%m%d}-{series}{seq:04d}",
        "at": at.isoformat(),
        "action": LABELS[(method, route)],
        "subject": subject,
        "task_id": task,
        "via": via,
        # The reason code stays beside the words; only the PDF, a record for support, prints it.
        "outcome": {"state": outcome, "text": OUTCOMES.get(outcome, outcome), "error": error},
        "details": details,
        "points": points,
    }
