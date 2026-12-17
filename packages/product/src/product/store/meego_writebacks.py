"""Durable Feishu Project writebacks for audit progress, complete results and input changes.

Accepting and finishing an audit each queue a writeback in the same transaction. An attachment or configuration
change queues a check of the latest audit. The API reads Feishu Project before writing and keeps each step's
receipt. It retries temporary failures with backoff and uses administrators verified by the space configuration.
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
# Retry missing write access as well as transient failures, even when no plugin page is open.
LONGEST_WAIT = timedelta(hours=1)
MAX_WRITERS = 8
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
    """Check the latest round in each scope of each work item an event names when it matches ``only``
    (SQL over its accepted submission ``s``). An event already taken (by the plugin that received it and its own key)
    is not taken again. How many checks were queued is returned."""
    from product.identity import PROVIDER_FEISHU

    queued = 0
    with store._conn() as conn, conn.transaction():
        conn.execute("DELETE FROM product.meego_events WHERE received_at < now() - interval '3 days'")
        if not conn.execute("INSERT INTO product.meego_events (plugin_id, idempotent_key) VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING 1", (plugin_id, event_key)).fetchone():
            return 0
        for number in work_item_ids:
            rows = conn.execute(
                f"""SELECT DISTINCT ON (s.object_ref, s.contract->'scope') r.id, r.tenant_id, ({only}) FROM product.meego_submissions s
                   JOIN product.audit_rounds r ON r.id = s.round_id
                   JOIN product.tenants t ON t.id = s.tenant_id AND t.provider = %s AND t.external_key = %s
                   WHERE s.state = 'accepted' AND s.contract IS NOT NULL AND s.plugin_id = %s AND s.meego_tenant_key = %s
                     AND split_part(s.object_ref, '/', 1) = %s AND split_part(s.object_ref, '/', 3) = %s
                   ORDER BY s.object_ref, s.contract->'scope', r.created_at DESC, r.id DESC""",
                (*params, PROVIDER_FEISHU, space.ppap_tenant_key, plugin_id, space.meego_tenant_key, space.project_key, number),
            ).fetchall()
            for round_id, tenant_id, affected in rows:
                if affected:
                    queue_void(conn, str(tenant_id), str(round_id))
                    queued += 1
    return queued


def materials_changed(store, plugin_id: str, event_key: str, space, work_item_ids: list[str], field_keys: list[str] | None) -> int:
    """Check a change to an original or currently bound attachment field, including reference fields."""
    if field_keys is None:
        return _event_rounds(store, plugin_id, event_key, space, work_item_ids, "TRUE")
    kept = "jsonb_array_elements(s.materials) m"
    affected = f"""(EXISTS (SELECT 1 FROM {kept} WHERE m->>'field_key' = ANY(%s))
                    OR EXISTS (SELECT 1 FROM product.meego_type_fields f
                               WHERE f.tenant_id = s.tenant_id AND f.plugin_id = s.plugin_id AND f.meego_tenant_key = s.meego_tenant_key
                                 AND f.project_key = split_part(s.object_ref, '/', 1) AND f.work_item_type_key = split_part(s.object_ref, '/', 2)
                                 AND f.template_id = COALESCE(s.contract #>> '{{scope,template_id}}', '')
                                 AND f.node_id = COALESCE(s.contract #>> '{{scope,node_id}}', '')
                                 AND f.field_key = ANY(%s)))"""
    return _event_rounds(store, plugin_id, event_key, space, work_item_ids, affected, (field_keys, field_keys))


def queue_settings_changed(conn, space, type_key: str, template_id: str, confirmation: dict | None = None, *, node_id: str | None = None) -> None:
    """Check the latest round of each affected work item in the settings save transaction."""
    rows = conn.execute(
        """SELECT latest.id, latest.contract FROM (
                SELECT DISTINCT ON (s.object_ref) r.id, s.contract, s.voided_at
                FROM product.meego_submissions s JOIN product.audit_rounds r ON r.id = s.round_id
                WHERE s.tenant_id = %s AND s.plugin_id = %s AND s.meego_tenant_key = %s AND s.state = 'accepted'
                  AND split_part(s.object_ref, '/', 1) = %s AND split_part(s.object_ref, '/', 2) = %s
                  AND s.contract IS NOT NULL AND COALESCE(s.contract #>> '{scope,template_id}', '') = %s
                  AND COALESCE(s.contract #>> '{scope,node_id}', '') = %s
                ORDER BY s.object_ref, r.created_at DESC, r.id DESC
            ) latest
            WHERE latest.voided_at IS NULL""",
        (*space.key, type_key, template_id, node_id or ""),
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
        conclusion = patch.get("steps", {}).get("conclusion", {})
        if conclusion.get("state") in {"written", "unchanged"} and "delivered_at" not in conclusion:
            # A confirmed redelivery can assign a field to an older round. Retrying a job must not renew this receipt.
            conclusion["delivered_at"] = conn.execute("SELECT clock_timestamp()::text").fetchone()[0]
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
    lease = None
    # Waiting for another writer of the work item is not a failed attempt.
    uncounted = 0
    if state == "retry":
        lease, uncounted = timedelta(seconds=30), 1
    elif status == "queued":
        lease = min(timedelta(minutes=2 ** min(attempt, 6)), LONGEST_WAIT)
    with store._conn() as conn, conn.transaction():
        ended = conn.execute(
            f"""UPDATE engine.jobs SET status = %s, result = %s, lease_owner = NULL, updated_at = now(), attempt = attempt - %s,
               lease_until = now() + %s::interval
               WHERE id = %s AND kind = '{KIND}' AND lease_owner = %s AND status = 'leased' RETURNING 1""",
            (status, Jsonb(result), uncounted, lease, claimed["id"], claimed["worker"]),
        ).fetchone()
        if ended is not None:
            # Feishu Project told of a change while this one ran, maybe after it read the work item: it is set off
            # again from the start, as a change told of now would be (``queue_void``).
            conn.execute(
                f"""UPDATE engine.jobs SET status = 'queued', result = '{{"state":"queued","reason":null}}'::jsonb, attempt = 0, lease_until = NULL, updated_at = now(),
                   payload = (CASE WHEN payload->>'phase' = '{MATERIALS}' THEN payload - 'steps' ELSE payload END) - 'again'
                   WHERE id = %s AND kind = '{KIND}' AND payload ? 'again'""",
                (claimed["id"],),
            )


def _superseded(job: str, round: str, submission: str) -> str:
    """A later round was opened or written to the same scope, or this round's own result was written after it.
    A writeback that only checked whether the conclusion still stands and wrote nothing does not count."""
    phase = "k.payload->>'phase'"
    return f"""EXISTS (SELECT 1 FROM engine.jobs k JOIN product.audit_rounds kr ON kr.id = (k.payload->>'round_id')::uuid
                       JOIN product.meego_submissions ks ON ks.round_id = kr.id AND ks.contract->'scope' = {submission}.contract->'scope'
                       WHERE k.kind = '{KIND}' AND k.tenant_id = {job}.tenant_id AND k.status = 'succeeded' AND k.payload->>'object_ref' = {job}.payload->>'object_ref'
                         AND (({phase} IN ('{OPEN}', '{RESULT}') AND (kr.created_at, kr.id) > ({round}.created_at, {round}.id))
                              OR (kr.id = {round}.id AND {phase} = '{RESULT}' AND k.updated_at > {job}.updated_at)))"""


def record_admin(store, space, user_id: str, user_key: str) -> None:
    """Refresh a writer verified by Feishu and resume recoverable deliveries for this installation only."""
    with store._conn() as conn, conn.transaction():
        conn.execute(
            """INSERT INTO product.meego_space_admins (tenant_id, plugin_id, meego_tenant_key, project_key, user_key, user_id)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (tenant_id, plugin_id, meego_tenant_key, project_key, user_key)
               DO UPDATE SET user_id = EXCLUDED.user_id, verified_at = now()""",
            (*space.key, user_key, user_id),
        )
        conn.execute(
            f"""UPDATE engine.jobs j SET status='queued', lease_until=NULL, updated_at=now()
                FROM product.meego_submissions s JOIN product.audit_rounds r ON r.id=s.round_id
                WHERE j.tenant_id=s.tenant_id AND j.kind='{KIND}' AND s.state='accepted'
                  AND j.payload->>'round_id'=s.round_id::text AND j.payload->>'phase' IN ('{OPEN}', '{RESULT}', '{MATERIALS}')
                  AND s.tenant_id=%s AND s.plugin_id=%s AND s.meego_tenant_key=%s AND split_part(s.object_ref,'/',1)=%s
                  AND ((j.status='queued' AND j.result->>'state'='waiting_writer' AND j.lease_until IS NOT NULL)
                    OR (j.status='failed' AND NOT {_superseded("j", "r", "s")}))""",
            space.key,
        )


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


def kept_materials(conn, round_id: str, *, tenant_id: str | None = None, space=None) -> dict | None:
    """The accepted basis and its validity. A former installation cannot provide originals to the current one."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """SELECT s.round_id::text AS round_id, s.customer, s.materials, s.contract, s.voided_at IS NOT NULL AS voided
               FROM product.meego_submissions s
               WHERE s.round_id = %s AND s.state = 'accepted' AND s.contract IS NOT NULL
                 AND (%s::uuid IS NULL OR s.tenant_id = %s)
                 AND (%s::text IS NULL OR (s.plugin_id=%s AND s.meego_tenant_key=%s))
                 AND NOT EXISTS (SELECT 1 FROM product.meego_spaces i
                                  WHERE i.plugin_id = s.plugin_id AND i.project_key = split_part(s.object_ref, '/', 1)
                                    AND (i.disabled_at IS NOT NULL OR i.enabled_at > s.created_at))
               LIMIT 1""",
            (round_id, tenant_id, tenant_id, space.plugin_id if space else None, space.plugin_id if space else None, space.meego_tenant_key if space else None),
        )
        return cur.fetchone()


def bound_of(rows: list[dict]) -> dict[str, dict]:
    """Bound fields as ``MeegoClient.work_item_files`` takes them: ``{field_key: {"type_code", "reference"}}``, in the rows' order."""
    return {row["field_key"]: {"type_code": row["type_code"], "reference": bool(row["reference"])} for row in rows}


def jobs_of(conn, round_id: str, *, phases: tuple[str, ...] = (RESULT,), with_sheet: bool = False) -> dict[str, dict | None]:
    """Read the delivery receipt and, only for detail requests, the sheet from that same result."""
    ids = {job_id(round_id, phase): phase for phase in phases}
    rows = conn.execute(
        """SELECT id::text, status, CASE WHEN %s THEN payload ELSE payload - 'sheet' END, result, payload ? 'sheet'
           FROM engine.jobs WHERE id = ANY(%s::uuid[]) AND kind = %s""",
        (with_sheet, list(ids), KIND),
    ).fetchall()
    found: dict[str, dict | None] = dict.fromkeys(ids.values())
    for row in rows:
        found[ids[row[0]]] = {"status": row[1], "payload": row[2] or {}, "result": row[3] or {}, "has_sheet": row[4]}
    return found


def checks_receipt(payload: dict, accepted: dict | None, number: int) -> dict | None:
    """A confirmed redelivery changes the destination; editing settings alone does not."""
    checks = payload.get("steps", {}).get("checks", {})
    if not accepted or payload.get("round_id") != accepted["round_id"] or payload.get("opinion", {}).get("number") != number:
        return None
    if checks.get("state") not in {"written", "unchanged"} or not checks.get("digest"):
        return None
    outputs = payload.get("delivery", {}).get("outputs") or accepted["contract"]["outputs"]
    return {"field": outputs["checks"], "digest": checks["digest"]}


def round_state(store, tenant_id: str, round_id: str) -> dict | None:
    """Round numbers span the work item. Only a later round in the same scope supersedes delivery."""
    with store._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        rounds = work_item_rounds("r.tenant_id", "s.meego_tenant_key", "w.object_ref")
        cur.execute(
            f"""SELECT r.execution, w.object_ref,
                       (SELECT COUNT(*) FROM {rounds} AND (p.created_at, p.id) <= (r.created_at, r.id)) AS number,
                       NOT EXISTS (SELECT 1 FROM {rounds} AND (p.created_at, p.id) > (r.created_at, r.id)
                                   AND EXISTS (SELECT 1 FROM product.meego_submissions later
                                               WHERE later.round_id = p.id AND later.contract->'scope' = s.contract->'scope')) AS latest
                FROM product.audit_rounds r JOIN product.round_writeback_targets w ON w.round_id = r.id AND {_TARGET}
                     LEFT JOIN product.meego_submissions s ON s.round_id = r.id AND s.state = 'accepted'
                WHERE r.id = %s AND r.tenant_id = %s""",
            (round_id, tenant_id),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {**row, "finished": row["execution"] in {"completed", "failed"}}


def plan(store, tenant_id: str, round_id: str) -> dict | None:
    """The round's submission and parties, and the Feishu Project people the server may write as, in the order to try them.

    None for a round no accepted submission of a registered space stands behind: the server has nobody to write as.
    """
    from product.store.meego_submissions import submitter_of

    with store._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """SELECT s.tenant_id, s.created_at, s.submitted_by, s.plugin_id, s.meego_tenant_key, s.user_key,
                      s.customer, s.materials, s.contract,
                      split_part(s.object_ref, '/', 1) AS project_key, split_part(s.object_ref, '/', 2) AS work_item_type_key
               FROM product.meego_submissions s
               WHERE s.round_id = %s AND s.tenant_id = %s AND s.state = 'accepted' AND s.contract IS NOT NULL""",
            (round_id, tenant_id),
        )
        head = cur.fetchone()
        if head is None:
            return None
        cur.execute(
            """SELECT user_key FROM product.meego_space_admins
               WHERE tenant_id = %s AND plugin_id = %s AND meego_tenant_key = %s AND project_key = %s ORDER BY verified_at DESC, user_key LIMIT %s""",
            (tenant_id, head["plugin_id"], head["meego_tenant_key"], head["project_key"], MAX_WRITERS),
        )
        writers = [row["user_key"] for row in cur.fetchall()]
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
            """SELECT s.voided_at IS NOT NULL, j.payload->'delivery', cfg.enabled FROM product.meego_submissions s
               LEFT JOIN engine.jobs j ON j.id = %s
               JOIN product.meego_space_settings cfg
                 ON cfg.tenant_id = s.tenant_id AND cfg.plugin_id = s.plugin_id AND cfg.meego_tenant_key = s.meego_tenant_key
                AND cfg.project_key = split_part(s.object_ref, '/', 1) AND cfg.work_item_type_key = split_part(s.object_ref, '/', 2)
                AND cfg.template_id = COALESCE(s.contract #>> '{scope,template_id}', '')
                AND cfg.node_id = COALESCE(s.contract #>> '{scope,node_id}', '')
               WHERE s.round_id = %s AND s.state = 'accepted' FOR SHARE OF cfg""",
            (job_id(round_id, RESULT), round_id),
        ).fetchone()
        if row is None:
            raise ValueError("missing_delivery_scope")
        yield row


def _last_conclusion(conn, round_id: str, key: str) -> tuple[str, str] | None:
    """A select option has no round number. Its most recent delivery identifies the round and option."""
    return conn.execute(
        """SELECT s.round_id::text, COALESCE(j.payload #> '{delivery,outputs,conclusion,options}', s.contract #> '{outputs,conclusion,options}')
                                      ->> (j.payload #>> '{opinion,conclusion}')
           FROM product.meego_submissions original
           JOIN product.meego_submissions s ON s.object_ref = original.object_ref AND s.meego_tenant_key = original.meego_tenant_key
           JOIN engine.jobs j ON j.tenant_id = s.tenant_id AND j.payload->>'object_ref' = s.object_ref AND j.payload->>'round_id' = s.round_id::text
           WHERE original.round_id = %s AND s.state = 'accepted' AND j.kind = 'meego_writeback' AND j.payload->>'phase' = 'result'
             AND j.payload #>> '{steps,conclusion,state}' IN ('written', 'unchanged')
             AND COALESCE(j.payload #>> '{delivery,outputs,conclusion,field_key}', s.contract #>> '{outputs,conclusion,field_key}') = %s
           ORDER BY COALESCE((j.payload #>> '{steps,conclusion,delivered_at}')::timestamptz, s.created_at) DESC LIMIT 1""",
        (round_id, key),
    ).fetchone()


def rebind_baseline(conn, round_id: str, key: str) -> str | None:
    """A reassigned field may still hold another node's result while its withdrawal waits."""
    prior = _last_conclusion(conn, round_id, key)
    if not prior or prior[0] == round_id:
        return None
    withdrawal = jobs_of(conn, prior[0], phases=(MATERIALS,))[MATERIALS]
    if withdrawal and ("cleared" in withdrawal["payload"] or "clear_conclusion" in withdrawal["payload"].get("steps", {})):
        return None
    return prior[1]


def delivered(conn, round_id: str, outputs: dict) -> dict:
    """What this round actually delivered. A manual decision is never a withdrawal target."""
    jobs = jobs_of(conn, round_id, phases=(OPEN, RESULT))
    delivered = {}
    redirected = (jobs[RESULT] or {}).get("payload", {}).get("delivery")
    for phase in (RESULT,) if redirected else (OPEN, RESULT):
        payload = (jobs[phase] or {}).get("payload", {})
        steps = payload.get("steps", {})
        for role in ("opinion", "checks"):
            if steps.get(role, {}).get("digest"):
                delivered[role] = steps[role]
        if phase == RESULT and steps.get("conclusion", {}).get("state") in {"written", "unchanged"}:
            owner = _last_conclusion(conn, round_id, outputs["conclusion"]["field_key"])
            if owner and owner[0] == round_id:
                delivered["conclusion"] = owner[1]
    return delivered


def _bundle(store, reader: Principal, round_id: str) -> tuple[dict, dict] | None:
    """Use the audit as completed, without answers collected through other entry points."""
    from product.store.task_view import round_file_audits

    round = store.get_round(round_id)
    if round is None or not round.get("source_draft_id"):
        return None
    task = store.get_audit_task(reader, round["source_draft_id"])
    audits = round_file_audits(round, {item["file_version_id"] for item in round["inputs"]}, for_report=True)
    return round, {"audits": audits, "files": task["files"], "round_inputs": round["inputs"]}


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
    from product.meego_feedback import file_counts, file_results
    from product.opinion_sheet import build_opinion
    from product.package_report import target_figures

    current = _bundle(store, head["reader"], round_id)
    if current is None:
        raise ValueError("round_without_task")
    round, bundle = current
    customer = head["contract"]["customer"]
    bundle["files"] = labeled_files(bundle["files"], head["materials"])
    opinion = build_opinion(number=number, customer=customer, execution=round["execution"], **bundle)
    facts = {"number": number, "conclusion": opinion.conclusion, "counts": opinion.counts}
    if opinion.sheet is not None:
        results = file_results({**item, **target_figures(bundle["audits"].get(item["file_version_id"]), incomplete=False)} for item in round["inputs"] if item["role"] == "target")
        facts["file_counts"] = file_counts(results)
        facts["missing_items"] = sum(group.count for group in opinion.sheet.groups if group.kind == "missing")
    return opinion, facts
