"""Submissions from a Feishu Project space, the space settings they follow, and what a work item shows (#389/#388).

A supplier only asks for a pre-audit. The submission is 'preparing' while the server, as that supplier, reads the
work item's PPAP 资料, prepares the task and confirms it through the space's approvals; it then waits for approval,
is accepted, or is blocked with the reason. A work item has one submission in hand at a time: a new one replaces the
one preparing or waiting, and none is taken while a round of the work item is being audited. The same request is
taken once; asking again returns what became of it.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from product.customers import CUSTOMERS, find, type_code, type_names
from product.identity import PROVIDER_MEEGO, Principal
from product.store.meego_approvals import Space, close_other_drafts, in_flight, lock_space
from product.store.meego_writebacks import RESULT, audited_uids, conclusion_standing, jobs_of, stored_opinion, work_item_rounds

KIND = "meego_submission"
# A submission still preparing after this long is ended: something it waits for is not coming.
PREPARATION_LIMIT = timedelta(hours=6)

# What a person reads when a submission cannot be made or ends without its audit starting: what happened, and what to
# do or whom to ask.
REASONS = {
    "meego_space_not_configured": "空间管理员还没有为这类工作项设置 PPAP 预审，请联系空间管理员。",
    "material_field_missing": "这个工作项没有「PPAP 资料」字段，请联系空间管理员。",
    "materials_empty": "「PPAP 资料」里还没有文件，请先上传应交文件。",
    "work_item_audit_in_progress": "这个工作项正在审核，请等结果出来后再提交。",
    "submission_preparing": "上一次提交正在准备，请稍等片刻。",
    "node_done": "本节点已完成，资料已交给 SQE 审批。",
    "work_item_ended": "工作项已结束，不能再提交预审。",
    "points_insufficient": "企业的 PPAP 点数不足，这次没有开始审核，请联系空间管理员。",
    "attachment_unreadable": "有附件读不到，这次没有开始审核，请检查附件后重新提交预审。",
    "no_auditable_files": "「PPAP 资料」里没有可以审核的文件，请检查文件后重新提交预审。",
    "precheck_blocked": "预检没有通过，请按提示修改文件后重新提交预审。",
    "meego_access_denied": "提交人已不能查看这个工作项，请联系空间管理员。",
    "meego_unavailable": "暂时连不上飞书项目，请稍后重新提交预审。",
    "meego_material_changed": "提交后「PPAP 资料」改过，请重新提交预审。",
    "meego_material_unavailable": "暂时读不到「PPAP 资料」，请稍后重新提交预审。",
    "preparation_timeout": "准备时间过长，请重新提交预审。",
    "recognition_failed": "文件识别没有完成，请稍后重新提交预审。",
}
FALLBACK_REASON = "提交没有完成，请重新提交预审。"


def reason_for(code: str) -> str:
    return REASONS.get(code, FALLBACK_REASON)


# Space settings ----------------------------------------------------------------


def offered_customers() -> list[dict]:
    """The customers a space may choose, each with the document types of its type set."""
    names = type_names()
    return [{"key": customer.id, "name": customer.name, "types": [{"code": code, "name": names.get(code, code)} for code in customer.type_set.types]} for customer in CUSTOMERS if customer.type_set]


def _settings_public(conn, product, row: dict | None) -> dict | None:
    if row is None:
        return None
    return {
        "customer": row["customer"],
        "required_types": list(row["required_types"]),
        "updated_by": product._display_name(conn, str(row["tenant_id"]), str(row["updated_by"])),
        "updated_at": row["updated_at"].isoformat(),
    }


def _settings_row(conn, space: Space, type_key: str) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """SELECT * FROM product.meego_space_settings
               WHERE tenant_id = %s AND plugin_id = %s AND meego_tenant_key = %s AND project_key = %s AND work_item_type_key = %s""",
            (*space.key, type_key),
        )
        return cur.fetchone()


def space_settings(product, space: Space, type_key: str) -> dict | None:
    """What the space chose for one work item type, or None when nothing is chosen yet."""
    with product._conn() as conn:
        return _settings_public(conn, product, _settings_row(conn, space, type_key))


def configured_types(product, space: Space) -> list[str]:
    """The work item types the space chose settings for, the latest chosen first."""
    with product._conn() as conn:
        rows = conn.execute(
            """SELECT work_item_type_key FROM product.meego_space_settings
               WHERE tenant_id = %s AND plugin_id = %s AND meego_tenant_key = %s AND project_key = %s ORDER BY updated_at DESC, work_item_type_key""",
            space.key,
        ).fetchall()
    return [row[0] for row in rows]


def save_space_settings(product, principal: Principal, space: Space, type_key: str, settings: object) -> dict:
    """Save a space administrator's choice: a registered customer and the types of its set a supplier must hand in."""
    if not isinstance(settings, dict) or set(settings) != {"customer", "required_types"}:
        raise ValueError("invalid_settings")
    customer = find(settings["customer"]) if isinstance(settings["customer"], str) else None
    chosen = settings["required_types"]
    if customer is None or customer.type_set is None or not isinstance(chosen, list) or any(not isinstance(code, str) for code in chosen):
        raise ValueError("invalid_settings")
    if not set(chosen) <= set(customer.type_set.types) or len(set(chosen)) != len(chosen):
        raise ValueError("invalid_settings")
    required = [code for code in customer.type_set.types if code in chosen]
    if principal.provider != PROVIDER_MEEGO or principal.tenant_id != space.tenant_id:
        raise KeyError("missing")
    with product._conn() as conn, conn.transaction():
        conn.execute(
            """INSERT INTO product.meego_space_settings
               (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, customer, required_types, updated_by)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key)
               DO UPDATE SET customer = EXCLUDED.customer, required_types = EXCLUDED.required_types, updated_by = EXCLUDED.updated_by, updated_at = now()""",
            (*space.key, type_key, customer.id, required, principal.user_id),
        )
        return _settings_public(conn, product, _settings_row(conn, space, type_key)) or {}


# Submissions -------------------------------------------------------------------


def _job_id(submission_id: str) -> str:
    return str(uuid.uuid5(uuid.UUID(submission_id), KIND))


def public(conn, product, row: dict) -> dict:
    return {
        "request_id": str(row["id"]),
        "state": row["state"],
        "reason_code": row["reason_code"],
        # Only a precheck keeps its own words (which files, what); any other reason reads as it is worded now.
        "reason": (row["reason"] if row["reason_code"] == "precheck_blocked" else None) or (reason_for(row["reason_code"]) if row["reason_code"] else None),
        "submitted_at": row["created_at"].isoformat(),
        "submitted_by": product._display_name(conn, str(row["tenant_id"]), str(row["submitted_by"])) or None,
    }


def _row(conn, submission_id: str, *, lock: bool = False) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM product.meego_submissions WHERE id = %s" + (" FOR UPDATE" if lock else ""), (submission_id,))
        return cur.fetchone()


def submit(product, submitter: Principal, space: Space, user_key: str, object_ref: str, request_id: str, settings: dict, work_item_name: str) -> tuple[dict, bool]:
    """Take one submission of a work item, or return the one this request already made. ``settings`` are the space's."""
    with product._conn() as conn, conn.transaction():
        lock_space(conn, space)
        known = _row(conn, request_id, lock=True)
        if known is not None:
            if (str(known["tenant_id"]), known["object_ref"], str(known["submitted_by"])) != (submitter.tenant_id, object_ref, submitter.user_id):
                raise ValueError("idempotency_conflict")
            return public(conn, product, known), False
        if conn.execute("SELECT 1 FROM engine.jobs WHERE id = %s OR id = %s", (request_id, _job_id(request_id))).fetchone():
            raise ValueError("idempotency_conflict")
        if in_flight(conn, submitter.tenant_id, object_ref):
            raise ValueError("work_item_audit_in_progress")
        # The one preparing or waiting is replaced: never accepted, never charged. So is any task prepared for it.
        conn.execute(
            "UPDATE product.meego_submissions SET state = 'replaced', closed_at = now() WHERE tenant_id = %s AND object_ref = %s AND state IN ('preparing', 'waiting')",
            (submitter.tenant_id, object_ref),
        )
        close_other_drafts(conn, submitter.tenant_id, object_ref, None)
        conn.execute(
            """INSERT INTO product.meego_submissions
               (id, tenant_id, submitted_by, plugin_id, meego_tenant_key, user_key, object_ref, state, work_item_name, customer, required_types)
               VALUES (%s, %s, %s, %s, %s, %s, %s, 'preparing', %s, %s, %s)""",
            (request_id, submitter.tenant_id, submitter.user_id, space.plugin_id, space.meego_tenant_key, user_key, object_ref, work_item_name[:500], settings["customer"], settings["required_types"]),
        )
        conn.execute(
            """INSERT INTO engine.jobs (id, tenant_id, kind, payload, status, result)
               VALUES (%s, %s, %s, %s, 'queued', '{"state":"queued","reason":null}'::jsonb)""",
            (_job_id(request_id), submitter.tenant_id, KIND, Jsonb({"submission_id": request_id})),
        )
        return public(conn, product, _row(conn, request_id) or {}), True


def read(product, tenant_id: str, object_ref: str, request_id: str) -> dict | None:
    """One submission of this work item, as it stands."""
    with product._conn() as conn:
        row = _row(conn, request_id)
        if row is None or str(row["tenant_id"]) != tenant_id or row["object_ref"] != object_ref:
            return None
        return public(conn, product, row)


def latest(conn, product, tenant_id: str, object_ref: str) -> dict | None:
    """The work item's latest submission, whatever became of it."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT * FROM product.meego_submissions WHERE tenant_id = %s AND object_ref = %s ORDER BY created_at DESC, id DESC LIMIT 1",
            (tenant_id, object_ref),
        )
        row = cur.fetchone()
    return public(conn, product, row) if row else None


def load(product, submission_id: str) -> dict | None:
    with product._conn() as conn:
        return _row(conn, submission_id)


def submitter_of(conn, row: dict) -> Principal | None:
    """The person who submitted, acting with their Feishu Project identity in the enterprise."""
    found = conn.execute(
        """SELECT i.app_id, i.tenant_key, i.subject, i.display_name, m.role FROM product.identities i
           JOIN product.memberships m ON m.user_id = i.user_id AND m.tenant_id = %s
           WHERE i.user_id = %s AND i.provider = %s AND i.app_id = %s AND i.subject = %s""",
        (row["tenant_id"], row["submitted_by"], PROVIDER_MEEGO, row["plugin_id"], row["user_key"]),
    ).fetchone()
    if found is None:
        return None
    return Principal(str(row["submitted_by"]), str(row["tenant_id"]), PROVIDER_MEEGO, found[0], found[1], found[2], found[4], found[3] or "")


def record(product, submission_id: str, **values) -> bool:
    """Record what preparing learned (the work item's name, the attachments it read, the task) while the submission is
    still preparing."""
    allowed = {"work_item_name", "material_uids", "draft_id"}
    if not values or not set(values) <= allowed:
        raise ValueError("invalid_submission_update")
    columns = ", ".join(f"{name} = %s" for name in values)
    with product._conn() as conn, conn.transaction():
        return bool(
            conn.execute(
                f"UPDATE product.meego_submissions SET {columns} WHERE id = %s AND state = 'preparing' RETURNING id",
                (*values.values(), submission_id),
            ).fetchone()
        )


def block(product, submission_id: str, code: str, reason: str | None = None, *, states: tuple[str, ...] = ("preparing",)) -> bool:
    """End a submission without accepting it. Its task, if one was prepared, is closed with it."""
    with product._conn() as conn, conn.transaction():
        row = conn.execute(
            """UPDATE product.meego_submissions SET state = 'blocked', reason_code = %s, reason = %s, closed_at = now()
               WHERE id = %s AND state = ANY(%s) RETURNING tenant_id, draft_id""",
            (code, reason[:1000] if reason else None, submission_id, list(states)),
        ).fetchone()
        if row and row[1]:
            close_draft(conn, str(row[0]), str(row[1]))
        return row is not None


def close_draft(conn, tenant_id: str, task_id: str) -> None:
    """Close a task a submission prepared and that was never accepted."""
    conn.execute(
        """UPDATE product.audit_drafts d SET task_completion_reason = 'replaced', updated_at = now()
           WHERE d.id = %s AND d.tenant_id = %s AND d.task_completion_reason IS NULL AND d.status = 'open'
             AND NOT EXISTS (SELECT 1 FROM product.audit_rounds r WHERE r.source_draft_id = d.id)""",
        (task_id, tenant_id),
    )


def overdue(row: dict) -> bool:
    return datetime.now(timezone.utc) - row["created_at"] > PREPARATION_LIMIT


# The preparing job ---------------------------------------------------------------


def claim(product, worker_ident: str) -> dict | None:
    """One due preparation. One whose process was lost is taken again: every step is idempotent."""
    with product._conn() as conn, conn.transaction():
        row = conn.execute(
            f"""SELECT id, tenant_id, payload, attempt FROM engine.jobs WHERE kind = '{KIND}' AND status IN ('queued', 'leased')
               AND (lease_until IS NULL OR lease_until < now()) ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT 1""",
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            """UPDATE engine.jobs SET status = 'leased', attempt = attempt + 1, lease_owner = %s, lease_until = now() + interval '10 minutes',
               result = '{"state":"preparing","reason":null}'::jsonb, updated_at = now() WHERE id = %s""",
            (worker_ident, row[0]),
        )
        return {"id": str(row[0]), "tenant_id": str(row[1]), "worker": worker_ident, "attempt": row[3] + 1, **row[2]}


def release(product, claimed: dict, *, done: bool = False, delay: timedelta = timedelta(seconds=3), payload: dict | None = None) -> None:
    """Put the preparation back to be taken up after ``delay``, or end it."""
    with product._conn() as conn, conn.transaction():
        conn.execute(
            f"""UPDATE engine.jobs SET status = %s, lease_owner = NULL, lease_until = {"NULL" if done else "now() + %s"}, payload = payload || %s,
               result = %s, updated_at = now() WHERE id = %s AND kind = '{KIND}' AND lease_owner = %s AND status = 'leased'""",
            (
                "succeeded" if done else "queued",
                *([] if done else [delay]),
                Jsonb(payload or {}),
                Jsonb({"state": "done" if done else "preparing", "reason": None}),
                claimed["id"],
                claimed["worker"],
            ),
        )


# What a work item shows ---------------------------------------------------------------


def latest_round(conn, tenant_id: str, object_ref: str, *, finished: bool = False) -> dict | None:
    """The work item's latest accepted round and which round of the work item it is."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""SELECT r.id, r.execution, r.created_at,
                       (SELECT COUNT(*) FROM {work_item_rounds("r.tenant_id", "s.meego_tenant_key", "w.object_ref")} AND (p.created_at, p.id) <= (r.created_at, r.id)) AS number
                FROM product.audit_rounds r JOIN product.round_writeback_targets w ON w.round_id = r.id
                     LEFT JOIN product.meego_submissions s ON s.round_id = r.id AND s.state = 'accepted'
                WHERE r.tenant_id = %s AND w.provider = 'meego' AND w.object_kind = 'work_item' AND w.object_ref = %s
                  {"AND r.execution IN ('completed', 'failed')" if finished else ""}
                ORDER BY r.created_at DESC, r.id DESC LIMIT 1""",
            (tenant_id, object_ref),
        )
        return cur.fetchone()


def round_outcome(product, conn, tenant_id: str, round_id: str) -> dict:
    """A finished round in the work item's terms: as its opinion decided once the server computed it for the work item
    (``meego_writebacks``), else from the audit results alone.

    A round that did not run to its end is INCOMPLETE. Otherwise supplier items are the clauses found not met and the
    required types not handed in, and any makes 不符合; else a clause the audit could not decide, does not cover or did
    not finish leaves it 待审核; else 符合.
    """
    history = product._round_histories(conn, [round_id])[0]
    if opinion := stored_opinion(conn, round_id):
        return {"conclusion": opinion["conclusion"], "supplier_items": opinion["counts"]["supplier"], "finished_at": history["updated_at"]}
    counts = history["result_counts"]
    settings = conn.execute(
        "SELECT customer, required_types FROM product.meego_submissions WHERE round_id = %s AND tenant_id = %s AND state = 'accepted' LIMIT 1",
        (round_id, tenant_id),
    ).fetchone()
    missing = 0
    if settings and settings[1]:
        customer = find(settings[0])
        handed = {
            type_code(row[0], customer.key if customer else None)
            for row in conn.execute("SELECT rule_body->>'type' FROM product.round_inputs WHERE round_id = %s AND role = 'target'", (round_id,)).fetchall()
        }
        missing = sum(code not in handed for code in settings[1])
    supplier = counts["NG"] + missing
    undecided = counts["UNABLE"] + history["uncovered_count"] or history["has_execution_error"] or counts["ERR"] > 0
    conclusion = "INCOMPLETE" if history["execution"] == "failed" else "NG" if supplier else "UNKNOWN" if undecided else "PASS"
    return {"conclusion": conclusion, "supplier_items": supplier, "finished_at": history["updated_at"]}


def round_summary(product, conn, tenant_id: str, object_ref: str) -> dict | None:
    """The work item's latest accepted round as its PPAP control reads it. ``outcome``: "incomplete" for a finished round
    that did not run to its end (no conclusion is written for it), "complete" for any other finished one. ``settled``:
    what the round decided is kept, or its result writeback ended; until then a finished round's figures may change.
    The conclusion itself is the field's alone."""
    row = latest_round(conn, tenant_id, object_ref)
    if row is None:
        return None
    state = {"completed": "completed", "failed": "failed"}.get(row["execution"], "running")
    summary = {"id": str(row["id"]), "number": row["number"], "state": state, "outcome": None, "supplier_items": None, "finished_at": None, "settled": False}
    if state != "running":
        outcome = round_outcome(product, conn, tenant_id, str(row["id"]))
        # A round that failed is incomplete also when an earlier version kept another conclusion for it.
        incomplete = outcome["conclusion"] == "INCOMPLETE" or state == "failed"
        summary.update(outcome=("incomplete" if incomplete else "complete"), supplier_items=outcome["supplier_items"], finished_at=outcome["finished_at"])
    return summary


def writeback_state(conn, round: dict | None) -> str | None:
    """Where writing the latest round's result into its work item stands: "done", "pending", or "failed" once Feishu
    Project refused it or nobody it lets write was found (the approval plan lists those, for a space administrator to
    act on); None before the round ends, and for one the server gave up as never writable (no space administrator can
    help with that)."""
    job = jobs_of(conn, round["id"])[RESULT] if round and round["state"] != "running" else None
    if job is None or job["status"] == "cancelled":
        return None
    if job["status"] == "succeeded":
        return "done"
    if job["status"] == "failed" or job["result"].get("state") in {"failed", "waiting_writer"}:
        return "failed"
    return "pending"


def materials_standing(conn, round: dict | None, current_uids: list[str]) -> dict:
    """The work item's 「PPAP 资料」 against its latest accepted round (``round_summary``), which this completes.

    ``changed``: the attachments are not those the round was submitted with (False without a round, or when that is
    not known). ``established`` and ``cleared_for_current``: whether what 「PPAP 审核结论」 holds can be taken for the
    round's and for these attachments (``meego_writebacks.conclusion_standing``).
    """
    if round is None:
        return {"changed": False, "established": True, "cleared_for_current": False}
    audited = audited_uids(conn, round["id"])
    current = frozenset(current_uids)
    standing = conclusion_standing(conn, round["id"], round["state"] != "running", current)
    round["settled"] = standing.pop("settled")
    return {"changed": audited is not None and audited != current, **standing}


def unfixed(conn, round: dict | None, object_ref: str, files: list[dict]) -> dict | None:
    """What the finished round asked the supplier to change that 「PPAP 资料」 (``files``: uid and name) still holds as
    it was: ``names`` of the attachments to change that were not replaced (same uid), and ``missing``, the documents to
    hand in, while nothing was added since. None unless the round ended 不符合 with its result written, or when its
    opinion was kept before it named the files (a later submission audits the whole set again either way)."""
    if round is None or round.get("outcome") != "complete" or writeback_state(conn, round) != "done":
        return None
    opinion = stored_opinion(conn, round["id"])
    if not opinion or opinion.get("conclusion") != "NG" or "fix_files" not in opinion:
        return None
    rows = conn.execute(
        "SELECT object_ref FROM product.file_version_sources WHERE file_version_id = ANY(%s::uuid[]) AND provider = 'meego'",
        (opinion["fix_files"],),
    ).fetchall()
    kept = {ref[len(object_ref) + 1 :] for (ref,) in rows if ref.startswith(object_ref + "/")}
    audited = audited_uids(conn, round["id"])
    added = audited is None or not {file["uid"] for file in files} <= audited
    missing = 0 if added else int(opinion["counts"].get("missing", 0))
    names = [file["name"] for file in files if file["uid"] in kept]
    return {"names": names, "missing": missing} if names or missing else None


def in_hand_changed(conn, tenant_id: str, object_ref: str, current_uids: list[str]) -> bool:
    """The work item's submission preparing or waiting read other attachments than 「PPAP 资料」 holds now: it would be
    refused at acceptance (``api.meego_submit.materials_unchanged``). False when there is none, or it has not read them yet."""
    row = conn.execute(
        "SELECT material_uids FROM product.meego_submissions WHERE tenant_id = %s AND object_ref = %s AND state IN ('preparing', 'waiting')",
        (tenant_id, object_ref),
    ).fetchone()
    return bool(row and row[0] is not None and frozenset(row[0]) != frozenset(current_uids))
