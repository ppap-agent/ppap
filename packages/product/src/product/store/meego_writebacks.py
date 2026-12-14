"""Durable Feishu Project writebacks for audit progress, complete results and input changes.

Accepting and finishing an audit each queue a writeback in the same transaction. An attachment or configuration
change queues a check of the latest audit. The API reads Feishu Project before writing and keeps each step's
receipt. It tries the points approver and other verified administrators in order. An administrator with write
access can resume a writeback from the approval plan. The result job keeps the frozen opinion for display and
retries.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from uuid import UUID, uuid5

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from product.identity import Principal

KIND = "meego_writeback"
OPEN = "open"
RESULT = "result"
MATERIALS = "materials"
PHASES = (OPEN, RESULT, MATERIALS)
# Every writer refused: tried again a few times (their rights may change) before the writeback waits for a space
# administrator to open the approval plan.
RETRIES = 4
# Feishu Project not answering, or an outcome not known, says nothing about anyone's rights: tried again, never more
# than this far apart, until it answers. Nobody has to open anything for that.
LONGEST_WAIT = timedelta(hours=1)
MAX_WRITERS = 8
_FOREVER = "infinity"
_TARGET = "w.provider = 'meego' AND w.object_kind = 'work_item'"
_KNOWN_PHASE = f"payload->>'phase' IN ('{OPEN}', '{RESULT}', '{MATERIALS}')"


def work_item_rounds(tenant: str, meego_tenant: str, object_ref: str) -> str:
    """SQL ``FROM ... WHERE``: the rounds ``p`` of one work item, given as SQL expressions. Those of this enterprise, and
    those any enterprise accepted from the same Feishu Project tenant, as when a space's registration moves: a work
    item's rounds are numbered across them, so no number is used twice on the work item."""
    return f"""product.audit_rounds p JOIN product.round_writeback_targets pw ON pw.round_id = p.id
               WHERE pw.provider = 'meego' AND pw.object_kind = 'work_item' AND pw.object_ref = {object_ref}
                 AND (p.tenant_id = {tenant} OR EXISTS (SELECT 1 FROM product.meego_submissions ps WHERE ps.round_id = p.id AND ps.meego_tenant_key = {meego_tenant}))"""


def job_id(round_id: str, phase: str) -> str:
    return str(uuid5(UUID(round_id), f"{KIND}:{phase}"))


def _insert(conn, tenant_id: str, round_id: str, object_ref: str, phase: str) -> None:
    conn.execute(
        """INSERT INTO engine.jobs (id, tenant_id, kind, payload, status, result)
           VALUES (%s, %s, %s, %s, 'queued', '{"state":"queued","reason":null}'::jsonb) ON CONFLICT DO NOTHING""",
        (job_id(round_id, phase), tenant_id, KIND, Jsonb({"round_id": round_id, "object_ref": object_ref, "phase": phase})),
    )


def queue_open(conn, tenant_id: str, round_id: str, object_ref: str) -> None:
    """In the transaction that accepts a submission's round: say on the work item that the round is under way."""
    _insert(conn, tenant_id, round_id, object_ref, OPEN)


def queue_void(conn, tenant_id: str, round_id: str, *, asked: str | None = None) -> None:
    """Check the latest round's input basis before clearing a stale conclusion.

    A digest in ``asked`` deduplicates reads of the same visible inputs. A new event schedules a new check, including
    one that arrives while a check runs. Keep the last cleared basis so an intentional later edit at that basis
    survives a retry.
    """
    target = conn.execute(
        "SELECT w.object_ref FROM product.round_writeback_targets w JOIN product.audit_rounds r ON r.id = w.round_id WHERE w.round_id = %s AND r.tenant_id = %s AND " + _TARGET,
        (round_id, tenant_id),
    ).fetchone()
    if target is None:
        return
    object_ref = target[0]
    job = job_id(round_id, MATERIALS)
    if asked is not None and conn.execute("SELECT 1 FROM engine.jobs WHERE id = %s AND kind = %s AND payload->>'asked' = %s", (job, KIND, asked)).fetchone():
        return
    taken = conn.execute(
        """INSERT INTO engine.jobs (id, tenant_id, kind, payload, status, result)
           VALUES (%s, %s, %s, %s, 'queued', '{"state":"queued","reason":null}'::jsonb)
           ON CONFLICT (id) DO UPDATE SET status = 'queued', result = EXCLUDED.result, attempt = 0, lease_owner = NULL, lease_until = NULL, updated_at = now(),
                  payload = EXCLUDED.payload || jsonb_strip_nulls(jsonb_build_object('cleared', engine.jobs.payload->'cleared'))
           WHERE engine.jobs.status <> 'leased' OR engine.jobs.lease_until < now()
           RETURNING 1""",
        (job, tenant_id, KIND, Jsonb({"round_id": round_id, "object_ref": object_ref, "phase": MATERIALS, **({"asked": asked} if asked else {})})),
    ).fetchone()
    if taken is None:
        # Being carried out now. ON CONFLICT locked its row until this transaction ends, so it cannot end unmarked.
        conn.execute(f"""UPDATE engine.jobs SET payload = payload || %s WHERE id = %s AND kind = '{KIND}'""", (Jsonb({"again": True, **({"asked": asked} if asked else {})}), job))


def _event_rounds(store, plugin_id: str, event_key: str, space, work_item_ids: list[str], only: str, params: tuple = ()) -> int:
    """Check the latest round of each work item an event names when it matches ``only``
    (SQL over its accepted submission ``s``). An event already taken (by the plugin that received it and its own key)
    is not taken again. How many checks were queued is returned."""
    from product.identity import PROVIDER_FEISHU

    queued = 0
    with store._conn() as conn, conn.transaction():
        conn.execute("DELETE FROM product.meego_events WHERE received_at < now() - interval '3 days'")
        if not conn.execute("INSERT INTO product.meego_events (plugin_id, idempotent_key) VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING 1", (plugin_id, event_key)).fetchone():
            return 0
        for number in work_item_ids:
            row = conn.execute(
                f"""SELECT r.id, r.tenant_id, ({only}) FROM product.meego_submissions s
                   JOIN product.audit_rounds r ON r.id = s.round_id
                   JOIN product.tenants t ON t.id = s.tenant_id AND t.provider = %s AND t.external_key = %s
                   WHERE s.state = 'accepted' AND s.contract IS NOT NULL AND s.plugin_id = %s AND s.meego_tenant_key = %s
                     AND split_part(s.object_ref, '/', 1) = %s AND split_part(s.object_ref, '/', 3) = %s
                   ORDER BY r.created_at DESC, r.id DESC LIMIT 1""",
                (*params, PROVIDER_FEISHU, space.ppap_tenant_key, plugin_id, space.meego_tenant_key, space.project_key, number),
            ).fetchone()
            if row is not None and row[2]:
                queue_void(conn, str(row[1]), str(row[0]))
                queued += 1
    return queued


def materials_changed(store, plugin_id: str, event_key: str, space, work_item_ids: list[str], field_keys: list[str] | None) -> int:
    """Check a change to an original or currently bound attachment field, including reference fields."""
    if field_keys is None:
        return _event_rounds(store, plugin_id, event_key, space, work_item_ids, "TRUE")
    kept = "jsonb_array_elements(s.materials) m"
    affected = f"""(EXISTS (SELECT 1 FROM {kept} WHERE m->>'field_key' = ANY(%s))
                    OR (s.contract #> '{{outputs,handoff,basis_fields}}') ?| %s::text[]
                    OR EXISTS (SELECT 1 FROM product.meego_type_fields f
                               WHERE f.tenant_id = s.tenant_id AND f.plugin_id = s.plugin_id AND f.meego_tenant_key = s.meego_tenant_key
                                 AND f.project_key = split_part(s.object_ref, '/', 1) AND f.work_item_type_key = split_part(s.object_ref, '/', 2)
                                 AND f.template_id = COALESCE(s.contract #>> '{{scope,template_id}}', '')
                                 AND f.field_key = ANY(%s)))"""
    return _event_rounds(store, plugin_id, event_key, space, work_item_ids, affected, (field_keys, field_keys, field_keys))


def queue_settings_changed(conn, space, type_key: str, template_id: str, confirmation: dict | None = None) -> None:
    """Check the latest round of each affected work item in the settings save transaction."""
    rows = conn.execute(
        """SELECT latest.id, latest.contract FROM (
                SELECT DISTINCT ON (s.object_ref) r.id, s.contract, s.voided_at
                FROM product.meego_submissions s JOIN product.audit_rounds r ON r.id = s.round_id
                WHERE s.tenant_id = %s AND s.plugin_id = %s AND s.meego_tenant_key = %s AND s.state = 'accepted'
                  AND split_part(s.object_ref, '/', 1) = %s AND split_part(s.object_ref, '/', 2) = %s
                ORDER BY s.object_ref, r.created_at DESC, r.id DESC
            ) latest
            WHERE latest.voided_at IS NULL AND latest.contract IS NOT NULL AND COALESCE(latest.contract #>> '{scope,template_id}', '') = %s""",
        (*space.key, type_key, template_id),
    ).fetchall()
    for round_id, contract in rows:
        queue_void(conn, space.tenant_id, str(round_id))
        # A restored binding can resume the frozen delivery, never the paid audit.
        conn.execute(
            """UPDATE engine.jobs SET status = 'queued', lease_until = NULL, attempt = 0, updated_at = now()
               WHERE id = ANY(%s::uuid[]) AND status = 'failed' AND result->>'reason' = 'writeback_outputs_changed'""",
            ([job_id(str(round_id), phase) for phase in (OPEN, RESULT)],),
        )
        if confirmation:
            # An in-flight audit has no frozen sheet and cannot be redirected by a later save.
            conn.execute(
                """UPDATE engine.jobs SET
                       status = CASE WHEN status = 'leased' THEN status ELSE 'queued' END,
                       lease_until = CASE WHEN status = 'leased' THEN lease_until END,
                       payload = payload || %s || CASE WHEN status = 'leased' THEN '{"again":true}'::jsonb ELSE '{}'::jsonb END,
                       updated_at = now()
                   WHERE id = %s AND kind = %s AND payload ? 'sheet'
                     AND COALESCE(payload #> '{delivery,outputs}', %s) <> %s""",
                (Jsonb({"pending_delivery": confirmation}), job_id(str(round_id), RESULT), KIND, Jsonb(contract["outputs"]), Jsonb(confirmation["outputs"])),
            )


def queue(conn, round_id: str) -> None:
    """In the transaction that finishes the round: one result writeback per round that came from a work item.

    Whether the server writes in that space at all is the API's to say when it takes the writeback up: it holds the
    installations and their credentials, the Worker that finishes the round does not.
    """
    row = conn.execute(
        "SELECT r.tenant_id, w.object_ref FROM product.round_writeback_targets w JOIN product.audit_rounds r ON r.id = w.round_id WHERE w.round_id = %s AND " + _TARGET,
        (round_id,),
    ).fetchone()
    if row is not None:
        _insert(conn, str(row[0]), round_id, row[1], RESULT)


def claim(store, worker_ident: str) -> dict | None:
    """One due writeback. One whose process was lost is taken again: every step reads the work item before it writes."""
    with store._conn() as conn, conn.transaction():
        conn.execute(
            f"""UPDATE engine.jobs SET status = 'cancelled', lease_owner = NULL, lease_until = NULL, updated_at = now(),
                   result = '{{"state":"suppressed","reason":"retired"}}'::jsonb
               WHERE kind = '{KIND}' AND NOT ({_KNOWN_PHASE})
                 AND (status = 'queued' OR (status = 'leased' AND lease_until < now()))"""
        )
        row = conn.execute(
            f"""SELECT id, tenant_id, payload, attempt FROM engine.jobs WHERE kind = '{KIND}' AND {_KNOWN_PHASE} AND status IN ('queued', 'leased')
               AND (lease_until IS NULL OR lease_until < now()) ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT 1""",
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            """UPDATE engine.jobs SET status = 'leased', attempt = attempt + 1, lease_owner = %s, lease_until = now() + interval '15 minutes',
               result = '{"state":"writing","reason":null}'::jsonb, updated_at = now() WHERE id = %s""",
            (worker_ident, row[0]),
        )
        return {**row[2], "id": str(row[0]), "tenant_id": str(row[1]), "worker": worker_ident, "attempt": row[3] + 1}


def note(store, claimed: dict, patch: dict) -> None:
    """Keep what a step learned or did on the job at once, while this worker holds it: a step done is never sent again."""
    with store._conn() as conn, conn.transaction():
        conn.execute(
            f"UPDATE engine.jobs SET payload = payload || %s, updated_at = now() WHERE id = %s AND kind = '{KIND}' AND lease_owner = %s AND status = 'leased'",
            (Jsonb(patch), claimed["id"], claimed["worker"]),
        )
    claimed.update(patch)


def finish(store, claimed: dict, result: dict) -> None:
    """Record how the writeback ended. What could not be written waits; nothing is sent twice blindly.

    Taken up again later, every step reads the work item before it writes, so what did land is found and not sent again.
    """
    state, attempt = result["state"], claimed["attempt"]
    status = {"written": "succeeded", "not_writable": "cancelled", "failed": "failed"}.get(state, "queued")
    lease: timedelta | str | None = None
    payload: dict = {}
    # Waiting for another writer of the work item is not a failed attempt.
    uncounted = 0
    if state == "retry":
        lease, uncounted = timedelta(seconds=30), 1
    elif state == "waiting_writer" and attempt <= RETRIES:
        lease = timedelta(minutes=2**attempt)
    elif state == "waiting_writer":
        # Every writer is still refused: the next space administrator to open the approval plan sets it off again, as them.
        lease = _FOREVER
        payload = {"preferred": None}
    elif status == "queued":
        lease = min(timedelta(minutes=2 ** min(attempt, 6)), LONGEST_WAIT)
    with store._conn() as conn, conn.transaction():
        ended = conn.execute(
            f"""UPDATE engine.jobs SET status = %s, result = %s, payload = payload || %s, lease_owner = NULL, updated_at = now(), attempt = attempt - %s,
               lease_until = {"'infinity'" if lease == _FOREVER else "now() + %s" if lease else "NULL"}
               WHERE id = %s AND kind = '{KIND}' AND lease_owner = %s AND status = 'leased' RETURNING 1""",
            (status, Jsonb(result), Jsonb(payload), uncounted, *([lease] if lease and lease != _FOREVER else []), claimed["id"], claimed["worker"]),
        ).fetchone()
        if ended is not None:
            # Feishu Project told of a change while this one ran, maybe after it read the work item: it is set off
            # again from the start, as a change told of now would be (``queue_void``).
            conn.execute(
                f"""UPDATE engine.jobs SET status = 'queued', result = '{{"state":"queued","reason":null}}'::jsonb, attempt = 0, lease_until = NULL, updated_at = now(),
                   payload = (CASE WHEN payload->>'phase' = '{MATERIALS}' THEN payload - 'steps' ELSE payload END) - 'again' - 'preferred'
                   WHERE id = %s AND kind = '{KIND}' AND payload ? 'again'""",
                (claimed["id"],),
            )


def _superseded(job: str, round: str) -> str:
    """SQL: what writeback ``job`` of round ``round`` (both SQL aliases) did not write no longer stands for anything on
    its work item: a later round was opened or written there since, or this round's own result was written after it.
    A writeback that only checked whether the conclusion still stands and wrote nothing does not count."""
    phase = "k.payload->>'phase'"
    return f"""EXISTS (SELECT 1 FROM engine.jobs k JOIN product.audit_rounds kr ON kr.id = (k.payload->>'round_id')::uuid
                       WHERE k.kind = '{KIND}' AND k.tenant_id = {job}.tenant_id AND k.status = 'succeeded' AND k.payload->>'object_ref' = {job}.payload->>'object_ref'
                         AND (({phase} IN ('{OPEN}', '{RESULT}') AND (kr.created_at, kr.id) > ({round}.created_at, {round}.id))
                              OR (kr.id = {round}.id AND {phase} = '{RESULT}' AND k.updated_at > {job}.updated_at)))"""


def nudge_space(store, tenant_id: str, plugin_id: str, meego_tenant_key: str, project_key: str, user_key: str) -> int:
    """A space administrator opened the approval plan: what waits to be written in that space is tried now, as them
    first. So is what Feishu Project refused as a request, from the step it stopped at, unless a later writeback of
    the work item stands for it (``_superseded``): what made it refuse (a field, an option) may have been put right."""
    space = f"""j.tenant_id = %s AND j.kind = '{KIND}' AND {_KNOWN_PHASE} AND split_part(j.payload->>'object_ref', '/', 1) = %s
                AND EXISTS (SELECT 1 FROM product.meego_submissions s WHERE s.round_id = (j.payload->>'round_id')::uuid AND s.state = 'accepted'
                            AND s.plugin_id = %s AND s.meego_tenant_key = %s)"""
    with store._conn() as conn, conn.transaction():
        rows = conn.execute(
            f"""UPDATE engine.jobs j SET lease_until = NULL, payload = j.payload || %s, updated_at = now()
               WHERE {space} AND j.status = 'queued' AND j.lease_until IS NOT NULL
               RETURNING j.id""",
            (Jsonb({"preferred": user_key}), tenant_id, project_key, plugin_id, meego_tenant_key),
        ).fetchall()
        # Its result stays as it was until it is taken up, so the plan still says why it stopped.
        rows += conn.execute(
            f"""UPDATE engine.jobs j SET status = 'queued', attempt = 0, lease_until = NULL, payload = j.payload || %s, updated_at = now()
               FROM product.audit_rounds r
               WHERE r.id = (j.payload->>'round_id')::uuid AND {space} AND j.status = 'failed' AND NOT {_superseded("j", "r")}
               RETURNING j.id""",
            (Jsonb({"preferred": user_key}), tenant_id, project_key, plugin_id, meego_tenant_key),
        ).fetchall()
    return len(rows)


def close_open(store, round_id: str) -> dict:
    """The round ended: its open writeback, if still waiting, has nothing left to say. What it did is returned."""
    with store._conn() as conn, conn.transaction():
        conn.execute(
            f"""UPDATE engine.jobs SET status = 'cancelled', lease_until = NULL, updated_at = now(), result = '{{"state":"superseded","reason":"round_finished"}}'::jsonb
               WHERE id = %s AND kind = '{KIND}' AND (status = 'queued' OR status = 'leased' AND lease_until < now())""",
            (job_id(round_id, OPEN),),
        )
        row = conn.execute("SELECT payload FROM engine.jobs WHERE id = %s AND kind = %s", (job_id(round_id, OPEN), KIND)).fetchone()
    return row[0] if row else {}


def stored_opinion(conn, round_id: str) -> dict | None:
    """Work-item projections follow authorized reviews, without modifying the frozen machine opinion."""
    row = conn.execute("SELECT payload->'opinion', payload ? 'review_revision' FROM engine.jobs WHERE id = %s AND kind = %s", (job_id(round_id, RESULT), KIND)).fetchone()
    if row and row[1]:
        from product.store.meego_review import effective_opinion

        return effective_opinion(conn, round_id)
    return row[0] if row and isinstance(row[0], dict) else None


def opinion_answers(conn, round_id: str) -> int:
    """How many of the round's fact answers its opinion was computed from (`round_opinion`), once the result writeback
    froze it; 0 before that, for a failed audit's opinion, and for a round written nowhere."""
    row = conn.execute("SELECT payload->'opinion'->'answers'->'round' FROM engine.jobs WHERE id = %s AND kind = %s", (job_id(round_id, RESULT), KIND)).fetchone()
    return row[0] if row and type(row[0]) is int else 0


def kept_items(conn, round_id: str) -> tuple[dict, int] | None:
    """The effective sheet and the round it belongs to."""
    row = conn.execute(
        "SELECT payload->'sheet', payload->'opinion'->'number',payload ? 'review_revision' FROM engine.jobs WHERE id = %s AND kind = %s AND payload ? 'sheet'",
        (job_id(round_id, RESULT), KIND),
    ).fetchone()
    if row and row[2]:
        from product.store.meego_review import effective_opinion

        opinion = effective_opinion(conn, round_id)
        return (opinion["sheet"], opinion["number"]) if opinion else None
    return (row[0], row[1]) if row and isinstance(row[0], dict) and isinstance(row[1], int) else None


def kept_materials(conn, round_id: str, *, tenant_id: str | None = None, space=None) -> dict | None:
    """The accepted basis and its validity. A former installation cannot provide originals to the current one."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """SELECT s.round_id::text AS round_id, s.customer, s.materials, s.contract, s.voided_at IS NOT NULL AS voided
               FROM product.meego_submissions s
               WHERE s.round_id = %s AND s.state = 'accepted' AND s.contract IS NOT NULL
                 AND (%s::uuid IS NULL OR s.tenant_id = %s)
                 AND (%s::text IS NULL OR (s.plugin_id=%s AND s.meego_tenant_key=%s))
                 AND NOT EXISTS (SELECT 1 FROM product.meego_installations i
                                  WHERE i.plugin_id = s.plugin_id AND i.project_key = split_part(s.object_ref, '/', 1)
                                    AND (i.disabled_at IS NOT NULL OR i.enabled_at > s.created_at))
               LIMIT 1""",
            (round_id, tenant_id, tenant_id, space.plugin_id if space else None, space.plugin_id if space else None, space.meego_tenant_key if space else None),
        )
        return cur.fetchone()


def bound_of(rows: list[dict]) -> dict[str, dict]:
    """Bound fields as ``MeegoClient.work_item_files`` takes them: ``{field_key: {"type_code", "reference"}}``, in the rows' order."""
    return {row["field_key"]: {"type_code": row["type_code"], "reference": bool(row["reference"])} for row in rows}


def jobs_of(conn, round_id: str) -> dict[str, dict | None]:
    """The round's writebacks as they stand, by phase: status, payload (without the kept items) and result, or None when
    there is none."""
    ids = {job_id(round_id, phase): phase for phase in PHASES}
    rows = conn.execute("SELECT id::text, status, payload - 'sheet', result FROM engine.jobs WHERE id = ANY(%s::uuid[]) AND kind = %s", (list(ids), KIND)).fetchall()
    found: dict[str, dict | None] = dict.fromkeys(ids.values())
    for row in rows:
        found[ids[row[0]]] = {"status": row[1], "payload": row[2] or {}, "result": row[3] or {}}
    return found


def _step(job: dict | None, step: str) -> str | None:
    return (((job or {}).get("payload") or {}).get("steps") or {}).get(step, {}).get("state")


def conclusion_standing(conn, round_id: str, finished: bool, basis: str) -> dict:
    """Report which conclusion and checks were delivered, and whether the current basis was already cleared."""
    jobs = jobs_of(conn, round_id)
    opened, result, materials = jobs[OPEN], jobs[RESULT], jobs[MATERIALS]
    established = _step(opened, "clear") in {"written", "unchanged", "kept"} or _step(result, "conclusion") in {"written", "unchanged", "kept", "withheld"}
    read = (((result or {}).get("payload") or {}).get("steps") or {}).get("materials") or {}
    cleared = (materials is not None and materials["payload"].get("cleared") == basis) or (_step(result, "conclusion") == "withheld" and read.get("basis") == basis)
    settled = finished and (stored_opinion(conn, round_id) is not None or (result is not None and result["status"] in {"succeeded", "cancelled", "failed"}))
    payload = (result or {}).get("payload") or {}
    checks = payload.get("steps", {}).get("checks", {})
    return {
        "established": established,
        "cleared_for_current": cleared,
        "settled": settled,
        "checks_written": checks.get("state") in {"written", "unchanged"},
        "checks_notice_field": checks.get("notice_field"),
        "checks_digest": checks.get("digest"),
        "delivery_outputs": payload.get("delivery", {}).get("outputs"),
    }


# A waiting writeback goes first as whoever opens the approval plan; a refused one is tried again then (``nudge_space``).
_REASON_WAITING = "打开过本页的空间管理员都不能修改这个工作项，请有修改权限的空间管理员打开本页。"
_REASON_RETRIED = "，打开本页时会再试一次。"


def unfinished(store, space, limit: int = 50) -> list[dict]:
    """What waits to be written to the space's work items, or stopped because Feishu Project refused the request.

    One that failed is listed until a later writeback of the work item stands for it (``_superseded``), also while it
    is queued to be tried again (``nudge_space``). Newest first."""
    with store._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        rounds = work_item_rounds("r.tenant_id", "s.meego_tenant_key", "w.object_ref")
        cur.execute(
            f"""SELECT j.status, j.result, j.payload->>'object_ref' AS object_ref, s.work_item_name,
                       (SELECT COUNT(*) FROM {rounds} AND (p.created_at, p.id) <= (r.created_at, r.id)) AS number
                FROM engine.jobs j
                JOIN product.audit_rounds r ON r.id = (j.payload->>'round_id')::uuid
                JOIN product.round_writeback_targets w ON w.round_id = r.id AND {_TARGET}
                JOIN product.meego_submissions s ON s.round_id = r.id AND s.state = 'accepted'
                WHERE j.kind = '{KIND}' AND {_KNOWN_PHASE} AND j.tenant_id = %s AND s.plugin_id = %s AND s.meego_tenant_key = %s AND split_part(w.object_ref, '/', 1) = %s
                  AND ((j.status = 'queued' AND j.result->>'state' = 'waiting_writer')
                       OR (j.status IN ('failed', 'queued') AND j.result->>'state' = 'failed' AND NOT {_superseded("j", "r")}))
                ORDER BY j.updated_at DESC, j.id LIMIT %s""",
            (*space.key, limit),
        )
        rows = cur.fetchall()
    from product.store.meego_approvals import work_item_link

    found = []
    for row in rows:
        failed = (row["result"] or {}).get("state") == "failed"
        found.append(
            {
                "work_item": work_item_link(store.settings, row["object_ref"], row["work_item_name"]),
                "round_number": row["number"],
                "state": "failed" if failed else "waiting",
                "reason": str((row["result"] or {}).get("message") or "飞书项目没有收下这次写入").rstrip("。") + _REASON_RETRIED if failed else _REASON_WAITING,
            }
        )
    return found


def round_state(store, tenant_id: str, round_id: str) -> dict | None:
    """The round in its work item's terms: how it stands, which round of the work item it is, and whether a later one exists."""
    with store._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        rounds = work_item_rounds("r.tenant_id", "s.meego_tenant_key", "w.object_ref")
        cur.execute(
            f"""SELECT r.execution, w.object_ref,
                       (SELECT COUNT(*) FROM {rounds} AND (p.created_at, p.id) <= (r.created_at, r.id)) AS number,
                       NOT EXISTS (SELECT 1 FROM {rounds} AND (p.created_at, p.id) > (r.created_at, r.id)) AS latest
                FROM product.audit_rounds r JOIN product.round_writeback_targets w ON w.round_id = r.id AND {_TARGET}
                     LEFT JOIN product.meego_submissions s ON s.round_id = r.id AND s.state = 'accepted'
                WHERE r.id = %s AND r.tenant_id = %s""",
            (round_id, tenant_id),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {**row, "finished": row["execution"] in {"completed", "failed"}}


def plan(store, tenant_id: str, round_id: str, preferred: str | None = None) -> dict | None:
    """The round's submission and parties, and the Feishu Project people the server may write as, in the order to try them.

    None for a round no accepted submission of a registered space stands behind: the server has nobody to write as.
    """
    from product.store.meego_submissions import submitter_of

    with store._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """SELECT s.tenant_id, s.created_at, s.submitted_by, s.plugin_id, s.meego_tenant_key, s.user_key,
                      s.customer, s.materials, s.contract,
                      split_part(s.object_ref, '/', 1) AS project_key, split_part(s.object_ref, '/', 2) AS work_item_type_key,
                      (SELECT d.user_key FROM product.meego_space_admins d
                       WHERE d.tenant_id = s.tenant_id AND d.plugin_id = s.plugin_id AND d.meego_tenant_key = s.meego_tenant_key
                         AND d.project_key = split_part(s.object_ref, '/', 1) AND d.user_id = a.approved_by
                       ORDER BY d.verified_at DESC LIMIT 1) AS approver_key
               FROM product.meego_submissions s LEFT JOIN product.meego_approvals a ON a.id = s.approval_id
               WHERE s.round_id = %s AND s.tenant_id = %s AND s.state = 'accepted' AND s.contract IS NOT NULL""",
            (round_id, tenant_id),
        )
        head = cur.fetchone()
        if head is None:
            return None
        cur.execute(
            """SELECT user_key FROM product.meego_space_admins
               WHERE tenant_id = %s AND plugin_id = %s AND meego_tenant_key = %s AND project_key = %s ORDER BY verified_at DESC, user_key""",
            (tenant_id, head["plugin_id"], head["meego_tenant_key"], head["project_key"]),
        )
        # The approver answers for the round's spending and comes first (as the space administrator Feishu Project
        # confirmed when they approved); whoever opened the approval plan to set a waiting writeback off goes before everyone.
        order = [preferred, head["approver_key"], *(row["user_key"] for row in cur.fetchall())]
        writers = list(dict.fromkeys(key for key in order if key))[:MAX_WRITERS]
        reader = submitter_of(conn, head)
        return {
            "submitted_at": head["created_at"],
            "plugin_id": head["plugin_id"],
            "meego_tenant_key": head["meego_tenant_key"],
            "project_key": head["project_key"],
            "work_item_type_key": head["work_item_type_key"],
            "submitter_key": head["user_key"],
            "contract": head["contract"],
            "reader": reader,
            "writers": writers,
            "materials": head["materials"],
        }


@contextmanager
def delivery_lock(store, round_id: str):
    """Serialize output rebinding with delivery. Different work items can still write in parallel."""
    with store._conn() as conn, conn.transaction():
        row = conn.execute(
            """SELECT s.voided_at IS NOT NULL, j.payload->'delivery' FROM product.meego_submissions s
               LEFT JOIN engine.jobs j ON j.id = %s
               JOIN product.meego_space_settings cfg
                 ON cfg.tenant_id = s.tenant_id AND cfg.plugin_id = s.plugin_id AND cfg.meego_tenant_key = s.meego_tenant_key
                AND cfg.project_key = split_part(s.object_ref, '/', 1) AND cfg.work_item_type_key = split_part(s.object_ref, '/', 2)
                AND cfg.template_id = COALESCE(s.contract #>> '{scope,template_id}', '')
               WHERE s.round_id = %s AND s.state = 'accepted' FOR SHARE OF cfg""",
            (job_id(round_id, RESULT), round_id),
        ).fetchone()
        if row is None:
            raise ValueError("missing_delivery_scope")
        yield row


def delivered(conn, round_id: str, outputs: dict) -> dict:
    """What this round actually delivered. A manual decision is never a withdrawal target."""
    jobs = jobs_of(conn, round_id)
    delivered = {}
    redirected = (jobs[RESULT] or {}).get("payload", {}).get("delivery")
    for phase in (RESULT,) if redirected else (OPEN, RESULT):
        payload = (jobs[phase] or {}).get("payload", {})
        steps = {**payload.get("previous_steps", {}), **payload.get("steps", {})}
        for role in ("opinion", "checks"):
            if steps.get(role, {}).get("digest"):
                delivered[role] = steps[role]
        if phase == RESULT and steps.get("conclusion", {}).get("state") in {"written", "unchanged"}:
            delivered["conclusion"] = outputs["conclusion"]["options"].get(steps["conclusion"].get("code") or payload["opinion"]["conclusion"])
    return delivered


def _bundle(store, reader: Principal, round_id: str, *, machine_only: bool) -> tuple[dict, dict, int] | None:
    """Read one round with all fact answers known when the opinion is frozen."""
    from product.store.fact_answers import answer_count, confirmed_results
    from product.store.task_view import round_file_audits

    round = store.get_round(round_id)
    if round is None or not round.get("source_draft_id"):
        return None
    with store._conn() as conn:
        # Counted first: an answer confirmed meanwhile is left out of both.
        answers = 0 if machine_only else answer_count(conn, round_id)
        round["fact_results"] = confirmed_results(conn, round_id, answers=answers)
    task = store.get_audit_task(reader, round["source_draft_id"])
    audits = round_file_audits(round, {item["file_version_id"] for item in round["inputs"]}, for_report=True)
    return round, {"audits": audits, "files": task["files"], "round_inputs": round["inputs"]}, answers


def labeled_files(files: list[dict], materials: list[dict] | None) -> list[dict]:
    """The task's file rows as the round's opinion names them: an attachment named like another on the work item by the
    label its submission froze (`meego_feedback.identify_originals`). The package report reads them the same way (#385)."""
    labels = {file["file_version_id"]: file["display_name"] for file in materials or () if file.get("file_version_id") and file.get("display_name")}
    return [{**row, "display_name": labels[row["file"]["id"]]} if row["file"]["id"] in labels else row for row in files]


def submitted_materials(conn, tenant_id: str, round_id: str) -> list[dict] | None:
    """The files the round's accepted submission read from its work item (`plan`'s ``materials``); None for a round
    submitted elsewhere."""
    row = conn.execute(
        "SELECT materials FROM product.meego_submissions WHERE round_id = %s AND tenant_id = %s AND state = 'accepted' AND contract IS NOT NULL",
        (round_id, tenant_id),
    ).fetchone()
    return row[0] if row else None


def round_opinion(store, round_id: str, head: dict, number: int):
    """Compute once. Retries use the stored sheet, even if a fact was later answered elsewhere."""
    from product.opinion_sheet import build_opinion

    current = _bundle(store, head["reader"], round_id, machine_only="handoff" in head["contract"]["outputs"])
    if current is None:
        raise ValueError("round_without_task")
    round, bundle, answers = current
    customer = head["contract"]["customer"]
    bundle["files"] = labeled_files(bundle["files"], head["materials"])
    opinion = build_opinion(number=number, customer=customer, execution=round["execution"], **bundle)
    facts = {"number": number, "conclusion": opinion.conclusion, "counts": opinion.counts, "summary": opinion.summary, "answers": {"round": answers}}
    return opinion, facts
