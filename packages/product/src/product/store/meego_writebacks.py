"""The server's writebacks to Feishu Project work items, as durable jobs (#389/#388).

Nobody has to open the work item. Accepting a round queues its "open" writeback in the same transaction; the Worker
that finishes the round queues its "result" writeback in the transaction that finishes it; Feishu Project telling
PPAP that a work item's 「PPAP 资料」 changed queues a "materials" writeback of its latest round, which reads the
attachments and, when they are no longer those the round audited, clears the conclusion. The API process, which holds
the plugin's credentials, carries them out (``product.meego_writeback``) and records each step's receipt on the job,
so a step that landed is never sent again.

Feishu Project accepts a write only in a person's name: first the approver of the approval the round was accepted
under, then the other administrators of the space PPAP has seen (``product.meego_space_admins``), most recently seen
first. Only Feishu Project identities are used. When Feishu Project refuses all of them, the job waits until a space
administrator opens the approval plan, and is then tried as them first; when Feishu Project does not answer, it is
simply tried again later.

The result writeback also computes the round's opinion once and keeps its conclusion and counts on the job: what the
work item's PPAP control shows for a finished round is read from there.

A writeback Feishu Project refused as a request (not for want of rights) stops as failed, with the reason in plain
words; it and those waiting for someone who may write are listed in the approval plan (``unfinished``), and it is
tried again, from the step it stopped at, when a space administrator opens the plan (``nudge_space``).
"""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID, uuid5

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from product.identity import Principal

KIND = "meego_writeback"
OPEN = "open"
RESULT = "result"
MATERIALS = "materials"
# Every writer refused: tried again a few times (their rights may change) before the writeback waits for a space
# administrator to open the approval plan.
RETRIES = 4
# Feishu Project not answering, or an outcome not known, says nothing about anyone's rights: tried again, never more
# than this far apart, until it answers. Nobody has to open anything for that.
LONGEST_WAIT = timedelta(hours=1)
MAX_WRITERS = 8
_FOREVER = "infinity"
_TARGET = "w.provider = 'meego' AND w.object_kind = 'work_item'"


def work_item_rounds(tenant: str, meego_tenant: str, object_ref: str) -> str:
    """SQL ``FROM ... WHERE``: the rounds ``p`` of one work item, given as SQL expressions. Those of this enterprise, and
    those any enterprise accepted from the same Feishu Project tenant, as when a space's registration moves: a work
    item's rounds are numbered across them, so no number is used twice on the work item."""
    return f"""product.audit_rounds p JOIN product.round_writeback_targets pw ON pw.round_id = p.id
               WHERE pw.provider = 'meego' AND pw.object_kind = 'work_item' AND pw.object_ref = {object_ref}
                 AND (p.tenant_id = {tenant} OR EXISTS (SELECT 1 FROM product.meego_submissions ps WHERE ps.round_id = p.id AND ps.meego_tenant_key = {meego_tenant}))"""


def job_id(round_id: str, phase: str) -> str:
    # The result writeback keeps the id rounds were written back under before there was an open one.
    return str(uuid5(UUID(round_id), KIND if phase == RESULT else f"{KIND}:{phase}"))


def _insert(conn, tenant_id: str, round_id: str, object_ref: str, phase: str) -> None:
    conn.execute(
        """INSERT INTO engine.jobs (id, tenant_id, kind, payload, status, result)
           VALUES (%s, %s, %s, %s, 'queued', '{"state":"queued","reason":null}'::jsonb) ON CONFLICT DO NOTHING""",
        (job_id(round_id, phase), tenant_id, KIND, Jsonb({"round_id": round_id, "object_ref": object_ref, "phase": phase})),
    )


def queue_open(conn, tenant_id: str, round_id: str, object_ref: str) -> None:
    """In the transaction that accepts a submission's round: say on the work item that the round is under way."""
    _insert(conn, tenant_id, round_id, object_ref, OPEN)


def queue_materials(conn, tenant_id: str, round_id: str, object_ref: str) -> None:
    """Feishu Project says the work item's 「PPAP 资料」 changed: read them, and clear what no longer speaks for them.

    One such writeback per round. A later change sets it off again from the start. One being carried out now may have
    read the attachments before this change: it is marked, and set off again from the start once it ends (``finish``).
    Which attachments it last cleared the conclusion for is kept: for those it is not cleared again, so what a person
    set since stands.
    """
    materials = job_id(round_id, MATERIALS)
    taken = conn.execute(
        """INSERT INTO engine.jobs (id, tenant_id, kind, payload, status, result)
           VALUES (%s, %s, %s, %s, 'queued', '{"state":"queued","reason":null}'::jsonb)
           ON CONFLICT (id) DO UPDATE SET status = 'queued', result = EXCLUDED.result, attempt = 0, lease_owner = NULL, lease_until = NULL, updated_at = now(),
                  payload = EXCLUDED.payload || jsonb_strip_nulls(jsonb_build_object('cleared', engine.jobs.payload->'cleared'))
           WHERE engine.jobs.status <> 'leased' OR engine.jobs.lease_until < now()
           RETURNING 1""",
        (materials, tenant_id, KIND, Jsonb({"round_id": round_id, "object_ref": object_ref, "phase": MATERIALS})),
    ).fetchone()
    if taken is None:
        # Being carried out now. ON CONFLICT locked its row until this transaction ends, so it cannot end unmarked.
        conn.execute(f"""UPDATE engine.jobs SET payload = payload || '{{"again": true}}'::jsonb WHERE id = %s AND kind = '{KIND}'""", (materials,))


def materials_changed(store, plugin_id: str, event_key: str, space, work_item_ids: list[str]) -> int:
    """A Feishu Project event says these work items' attachments changed: check each one's latest round (``queue_materials``).

    ``space`` is the registered space they are in (``MeegoConfigurationInstallation``): its Feishu Project tenant and
    the enterprise it belongs to. An event already taken (by the plugin that received it and its own key) is not taken
    again. How many checks were queued is returned.
    """
    from product.identity import PROVIDER_FEISHU

    queued = 0
    with store._conn() as conn, conn.transaction():
        conn.execute("DELETE FROM product.meego_events WHERE received_at < now() - interval '3 days'")
        if not conn.execute("INSERT INTO product.meego_events (plugin_id, idempotent_key) VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING 1", (plugin_id, event_key)).fetchone():
            return 0
        for number in work_item_ids:
            row = conn.execute(
                """SELECT r.id, r.tenant_id, s.object_ref FROM product.meego_submissions s
                   JOIN product.audit_rounds r ON r.id = s.round_id
                   JOIN product.tenants t ON t.id = s.tenant_id AND t.provider = %s AND t.external_key = %s
                   WHERE s.state = 'accepted' AND s.plugin_id = %s AND s.meego_tenant_key = %s
                     AND split_part(s.object_ref, '/', 1) = %s AND split_part(s.object_ref, '/', 3) = %s
                   ORDER BY r.created_at DESC, r.id DESC LIMIT 1""",
                (PROVIDER_FEISHU, space.ppap_tenant_key, plugin_id, space.meego_tenant_key, space.project_key, number),
            ).fetchone()
            if row is not None:
                queue_materials(conn, str(row[1]), str(row[0]), row[2])
                queued += 1
    return queued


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
        row = conn.execute(
            f"""SELECT id, tenant_id, payload, attempt FROM engine.jobs WHERE kind = '{KIND}' AND status IN ('queued', 'leased')
               AND (lease_until IS NULL OR lease_until < now()) ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT 1""",
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            """UPDATE engine.jobs SET status = 'leased', attempt = attempt + 1, lease_owner = %s, lease_until = now() + interval '15 minutes',
               result = '{"state":"writing","reason":null}'::jsonb, updated_at = now() WHERE id = %s""",
            (worker_ident, row[0]),
        )
        # Rounds queued before open writebacks existed are results.
        return {"phase": RESULT, **row[2], "id": str(row[0]), "tenant_id": str(row[1]), "worker": worker_ident, "attempt": row[3] + 1}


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
            # Feishu Project told of a change while this one ran, maybe after it read the attachments: it is set off
            # again from the start, as a change told of now would be (``queue_materials``).
            conn.execute(
                f"""UPDATE engine.jobs SET status = 'queued', result = '{{"state":"queued","reason":null}}'::jsonb, attempt = 0, lease_until = NULL, updated_at = now(),
                   payload = payload - 'again' - 'steps' - 'preferred' WHERE id = %s AND kind = '{KIND}' AND payload ? 'again'""",
                (claimed["id"],),
            )


def _superseded(job: str, round: str) -> str:
    """SQL: what writeback ``job`` of round ``round`` (both SQL aliases) did not write no longer stands for anything on
    its work item: a later round was opened or written there since, or this round's own result was written after it.
    A writeback that only read the materials and wrote nothing does not count."""
    phase = f"COALESCE(k.payload->>'phase', '{RESULT}')"
    return f"""EXISTS (SELECT 1 FROM engine.jobs k JOIN product.audit_rounds kr ON kr.id = (k.payload->>'round_id')::uuid
                       WHERE k.kind = '{KIND}' AND k.tenant_id = {job}.tenant_id AND k.status = 'succeeded' AND k.payload->>'object_ref' = {job}.payload->>'object_ref'
                         AND (({phase} IN ('{OPEN}', '{RESULT}') AND (kr.created_at, kr.id) > ({round}.created_at, {round}.id))
                              OR (kr.id = {round}.id AND {phase} = '{RESULT}' AND k.updated_at > {job}.updated_at)))"""


def nudge_space(store, tenant_id: str, plugin_id: str, meego_tenant_key: str, project_key: str, user_key: str) -> int:
    """A space administrator opened the approval plan: what waits to be written in that space is tried now, as them
    first. So is what Feishu Project refused as a request, from the step it stopped at, unless a later writeback of
    the work item stands for it (``_superseded``): what made it refuse (a field, an option) may have been put right."""
    space = f"""j.tenant_id = %s AND j.kind = '{KIND}' AND split_part(j.payload->>'object_ref', '/', 1) = %s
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
    """The finished round's conclusion and counts as its opinion decided them, once the result writeback computed it."""
    row = conn.execute("SELECT payload->'opinion' FROM engine.jobs WHERE id = %s AND kind = %s", (job_id(round_id, RESULT), KIND)).fetchone()
    return row[0] if row and isinstance(row[0], dict) else None


def audited_uids(conn, round_id: str) -> frozenset[str] | None:
    """The attachments of 「PPAP 资料」, by uid, that the round was submitted with, as preparing read them. None when
    that is not known (rounds submitted before it was kept): the files such a round audited are often only part of what
    the field held then, so they say nothing about whether it changed since."""
    row = conn.execute("SELECT material_uids FROM product.meego_submissions WHERE round_id = %s AND state = 'accepted' LIMIT 1", (round_id,)).fetchone()
    return frozenset(row[0]) if row and row[0] is not None else None


def jobs_of(conn, round_id: str) -> dict[str, dict | None]:
    """The round's writebacks as they stand, by phase: status, payload and result, or None when there is none."""
    ids = {job_id(round_id, phase): phase for phase in (OPEN, RESULT, MATERIALS)}
    rows = conn.execute("SELECT id::text, status, payload, result FROM engine.jobs WHERE id = ANY(%s::uuid[]) AND kind = %s", (list(ids), KIND)).fetchall()
    found: dict[str, dict | None] = dict.fromkeys(ids.values())
    for row in rows:
        found[ids[row[0]]] = {"status": row[1], "payload": row[2] or {}, "result": row[3] or {}}
    return found


def _step(job: dict | None, step: str) -> str | None:
    return (((job or {}).get("payload") or {}).get("steps") or {}).get(step, {}).get("state")


def conclusion_standing(conn, round_id: str, finished: bool, current_uids: frozenset[str]) -> dict:
    """Whether what 「PPAP 审核结论」 holds can be taken for the round's: ``established`` once the round cleared it as it
    began, or wrote (or knowingly left) its own; ``cleared_for_current`` once it was cleared for the attachments as
    they are now, so anything set since is a person's. ``settled``: the round's conclusion and counts are kept, or its
    result writeback ended."""
    jobs = jobs_of(conn, round_id)
    opened, result, materials = jobs[OPEN], jobs[RESULT], jobs[MATERIALS]
    established = (
        _step(opened, "clear") in {"written", "unchanged", "kept"}
        or _step(result, "conclusion") in {"written", "unchanged", "kept", "withheld"}
        # Rounds accepted before rounds were opened on the work item were written by their result alone.
        or (opened is None and finished and (result is None or result["status"] == "succeeded"))
    )
    read = (((result or {}).get("payload") or {}).get("steps") or {}).get("materials") or {}
    cleared = (materials is not None and isinstance(materials["payload"].get("cleared"), list) and frozenset(materials["payload"]["cleared"]) == current_uids) or (
        # The result itself found these files changed and wrote no conclusion for them.
        _step(result, "conclusion") == "withheld" and frozenset(read.get("uids") or ()) == current_uids
    )
    settled = finished and (stored_opinion(conn, round_id) is not None or result is None or result["status"] in {"succeeded", "cancelled", "failed"})
    return {"established": established, "cleared_for_current": cleared, "settled": settled}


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
                WHERE j.kind = '{KIND}' AND j.tenant_id = %s AND s.plugin_id = %s AND s.meego_tenant_key = %s AND split_part(w.object_ref, '/', 1) = %s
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
            """SELECT s.*, a.approved_by, split_part(s.object_ref, '/', 1) AS project_key, split_part(s.object_ref, '/', 2) AS work_item_type_key,
                      (SELECT d.user_key FROM product.meego_space_admins d
                       WHERE d.tenant_id = s.tenant_id AND d.plugin_id = s.plugin_id AND d.meego_tenant_key = s.meego_tenant_key
                         AND d.project_key = split_part(s.object_ref, '/', 1) AND d.user_id = a.approved_by
                       ORDER BY d.verified_at DESC LIMIT 1) AS approver_key
               FROM product.meego_submissions s LEFT JOIN product.meego_approvals a ON a.id = s.approval_id
               WHERE s.round_id = %s AND s.tenant_id = %s AND s.state = 'accepted'""",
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
        audited = audited_uids(conn, round_id)
        return {
            "task_id": str(head["draft_id"]),
            "plugin_id": head["plugin_id"],
            "meego_tenant_key": head["meego_tenant_key"],
            "project_key": head["project_key"],
            "work_item_type_key": head["work_item_type_key"],
            "submitter_key": head["user_key"],
            # Mentioned in the round's comment.
            "submitter": store._display_name(conn, tenant_id, str(head["submitted_by"])),
            # The space settings the round was submitted under; None for submissions made before they were kept.
            "customer": head["customer"],
            "required_types": list(head["required_types"] or []),
            "reader": reader,
            "writers": writers,
            # What the round audited, by attachment: its conclusion speaks for these files only.
            "audited": audited,
        }


def _bundle(store, reader: Principal, round_id: str, answers: int | None) -> tuple[dict, dict, int] | None:
    """One round's frozen result as the opinion reads it, with the fact answers it counted: the first ``answers``
    of them, or all it has now when None."""
    from product.store.fact_answers import answer_count, confirmed_results
    from product.store.task_view import round_file_audits

    round = store.get_round(round_id)
    if round is None or not round.get("source_draft_id"):
        return None
    with store._conn() as conn:
        # Counted first: an answer confirmed meanwhile is left out of both.
        answers = answer_count(conn, round_id) if answers is None else answers
        round["fact_results"] = confirmed_results(conn, round_id, answers=answers)
    task = store.get_audit_task(reader, round["source_draft_id"])
    audits = round_file_audits(round, {item["file_version_id"] for item in round["inputs"]}, for_report=True)
    return round, {"audits": audits, "files": task["files"], "round_inputs": round["inputs"]}, answers


def _frozen_settings(store, round_id: str) -> tuple[str | None, list[str]] | None:
    with store._conn() as conn:
        row = conn.execute("SELECT customer, required_types FROM product.meego_submissions WHERE round_id = %s AND state = 'accepted' LIMIT 1", (round_id,)).fetchone()
    return (row[0], list(row[1] or [])) if row and row[0] is not None else None


def round_opinion(store, tenant_id: str, round_id: str, head: dict, number: int, kept: dict | None = None):
    """The round's opinion (``product.opinion_sheet``) and the facts kept about it.

    The document types the supplier had to hand in are those of the space settings the round was submitted under; a
    submission made before those were kept uses the space's settings as they are now, and the facts say which. Once
    kept, the same facts are used again, so the same round always gives the same opinion: the fact answers it counted
    are those it had when first computed, and an answer confirmed later (on the web) does not change it. Its conclusion
    is INCOMPLETE for a round that did not run to its end.
    """
    from product.opinion_sheet import build_opinion
    from product.store.meego_approvals import Space
    from product.store.meego_submissions import space_settings

    counted = (kept or {}).get("answers") or {}
    current = _bundle(store, head["reader"], round_id, counted.get("round"))
    if current is None:
        raise ValueError("round_without_task")
    round, bundle, answers = current
    previous_answers = None
    customer = head["customer"] or store.round_customer(round_id)
    if kept:
        required, source = list(kept["required_types"]), kept["required_from"]
    elif head["customer"] is not None:
        required, source = head["required_types"], "submission"
    else:
        space = Space(tenant_id, head["plugin_id"], head["meego_tenant_key"], head["project_key"])
        settings = space_settings(store, space, head["work_item_type_key"])
        required, source = (list(settings["required_types"]), "space_settings") if settings else ([], "none")
    previous = None
    # The previous round as its own opinion showed it: the answers it counted and the types it required. A round that
    # listed nothing (it did not run to its end) is no previous round for the supplier: nothing compares with it.
    predecessor = round.get("predecessor_id")
    with store._conn() as conn:
        shown = (stored_opinion(conn, predecessor) or {}) if predecessor else {}
    listed = shown.get("conclusion") != "INCOMPLETE"
    if predecessor and listed and (before := _bundle(store, head["reader"], predecessor, counted.get("previous", (shown.get("answers") or {}).get("round")))):
        frozen = _frozen_settings(store, predecessor)
        earlier = shown.get("required_types")
        required_then = list(earlier) if earlier is not None else frozen[1] if frozen else required
        previous = {**before[1], "required_types": required_then, "execution": before[0]["execution"]}
        previous_answers = before[2]
    opinion = build_opinion(number=number, customer=customer, required_types=required, previous=previous, execution=round["execution"], **bundle)
    facts = {
        "number": number,
        "conclusion": opinion.conclusion,
        "counts": opinion.counts,
        "summary": opinion.summary,
        # The files to change, so the control can tell which of them 「PPAP 资料」 still holds as they were.
        "fix_files": list(opinion.fix_files),
        "required_types": required,
        "required_from": source,
        "answers": {"round": answers, "previous": previous_answers},
    }
    return opinion, facts
