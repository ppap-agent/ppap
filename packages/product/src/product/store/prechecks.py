"""One durable, free precheck per authorized task input and installed checker set."""

from __future__ import annotations

from datetime import date
from functools import cache
from uuid import UUID, uuid5

from audit.standard_suites import library_revision, predefined_directory_suites
from psycopg.types.json import Jsonb

from product.standard_policy import config_digest
from product.store.upload_preparation import PENDING_UPLOAD_KEY

KIND = "precheck"
MAX_ATTEMPTS = 3


@cache
def _programs() -> str:
    # library_revision excludes the checker leaves. Their digests include the compiled clauses.
    return config_digest((library_revision(), {suite.suite_key: suite.revision_digest for suite in predefined_directory_suites()}))


def runtime(store) -> str:
    return config_digest((store.settings.git_sha, _programs(), date.today().isoformat()))


def _input(row: dict) -> dict:
    """Only file-level gates, bound rule identity and facts actually read by the precheck."""
    if row["selection"] != "selected":
        return {"selection": row["selection"]}
    file = row["file"]
    match = row.get("match") or {}
    rule = match.get("rule")
    selected: dict = {key: row.get(key) for key in ("selection", "validation", "validation_scope", "reference_only", "replacement_of_file_version_id")}
    selected["file"] = {key: file[key] for key in ("file_id", "id", "sha256", "original_filename")}
    selected["match"] = {key: match.get(key) for key in ("state", "metadata", "document_type", "gaps")}
    if rule:
        body = rule.get("body") or {}
        selected["match"]["rule"] = {"id": rule["id"], "body": {key: body.get(key) for key in ("customers", "preset_key", "suite_key")}}
    return selected


def _job(store, principal, task: dict) -> tuple[UUID, dict]:
    # The caller just authorized the task and all its files. Neither user-specific display
    # fields nor a confirmation quote identify the work shared by the task's readers.
    frozen = {
        "input_revision": task["input_revision"],
        "customer_preference": task["customer_preference"],
        "state": "matching" if task["state"] == "matching" else "pending_confirm",
        "files": [_input(row) for row in task["files"]],
    }
    payload = {"task_id": task["id"], "runtime": runtime(store), "task": frozen}
    return uuid5(UUID(principal.tenant_id), KIND + ":" + config_digest(payload)), payload


def ready_precheck(conn, store, principal, task: dict) -> dict | None:
    """Freeze only a completed precheck of the exact input being accepted. Never enqueue during acceptance."""
    job, _ = _job(store, principal, task)
    row = conn.execute(
        "SELECT result FROM engine.jobs WHERE tenant_id = %s AND id = %s AND kind = 'precheck' AND status = 'succeeded'",
        (principal.tenant_id, job),
    ).fetchone()
    return row[0] if row else None


def _lookup(conn, tenant: str, job: UUID):
    return conn.execute(
        """SELECT j.status, j.attempt, j.result, a.diagnostic->'progress', j.lease_until < now()
           FROM engine.jobs j LEFT JOIN engine.attempts a ON a.job_id = j.id AND a.attempt = j.attempt
           WHERE j.tenant_id = %s AND j.id = %s AND j.kind = 'precheck'""",
        (tenant, job),
    ).fetchone()


def active_progress(store, principal, task_id: str, job: UUID, revision: int | None) -> dict | None:
    """Poll counts only. Reauthorize every read, and fully resolve rules before returning any result."""
    with store.task_snapshot() as conn:
        draft = store._task_draft(conn, principal, task_id, modify=False)
        if (revision is not None and draft["input_revision"] != revision) or PENDING_UPLOAD_KEY in (draft["case_context"] or {}):
            return None
        row = conn.execute(
            """SELECT j.status, j.attempt, j.payload->'total', a.diagnostic->'progress', j.lease_until < now()
               FROM engine.jobs j LEFT JOIN engine.attempts a ON a.job_id = j.id AND a.attempt = j.attempt
               WHERE j.id = %s AND j.tenant_id = %s AND j.kind = 'precheck' AND j.status IN ('leased','queued')
                 AND j.payload->>'task_id' = %s AND j.payload->>'runtime' = %s
                 AND j.payload->'task'->>'input_revision' = %s AND j.payload->'task'->>'state' = 'pending_confirm'
                 AND NOT EXISTS (SELECT 1 FROM product.audit_rounds WHERE source_draft_id = %s AND precheck IS NOT NULL)""",
            (job, principal.tenant_id, str(draft["id"]), runtime(store), str(draft["input_revision"]), draft["id"]),
        ).fetchone()
        if not row:
            return None
        versions = conn.execute("SELECT file_version_id FROM product.draft_items WHERE draft_id = %s", (draft["id"],)).fetchall()
        store._prepared_items(conn, principal, [{"file_version_id": str(vid), "role": "reference"} for (vid,) in versions])
        status, attempt, total, progress, expired = row
        return _progress(job, status, attempt, total, progress, expired)


def _progress(job, status, attempt, total, progress, expired) -> dict:
    running = status == "leased" and not expired
    return {"job_id": str(job), "attempt": attempt, "total": total, "state": "running" if running else "queued", "completed": (progress or {}).get("completed", 0) if running else 0}


def request_precheck(store, principal, task: dict, *, retry_attempt: int | None = None) -> dict:
    """An ordinary read joins the job. Only a retry of the observed failed attempt may requeue it."""
    from product.precheck import content_inputs

    job, payload = _job(store, principal, task)
    tenant = principal.tenant_id
    total = sum(item.entry_key is not None for _, item in content_inputs(payload["task"]))
    with store._conn() as conn, conn.transaction():
        row = _lookup(conn, tenant, job)
        if not row:
            # Keep jobs out of the generic queue on older releases during a rollout.
            # Only a worker with a matching precheck runtime may take them.
            conn.execute(
                """INSERT INTO engine.jobs (id, tenant_id, kind, payload, status, lease_until)
                   VALUES (%s, %s, 'precheck', %s, 'queued', 'infinity') ON CONFLICT (id) DO NOTHING""",
                (job, tenant, Jsonb({**payload, "total": total})),
            )
            conn.execute(
                """UPDATE engine.jobs SET status = 'cancelled', updated_at = now()
                   WHERE kind = 'precheck' AND tenant_id = %s AND status = 'queued' AND payload->>'task_id' = %s
                     AND (payload->'task'->>'input_revision')::int < %s""",
                (tenant, task["id"], task["input_revision"]),
            )
            row = _lookup(conn, tenant, job)
        if row and (row[0] == "cancelled" or (row[0] == "failed" and retry_attempt == row[1])):
            # A deployment rollback may make a retired, unstarted job runnable again.
            conn.execute(
                """UPDATE engine.jobs SET status = 'queued', result = NULL, lease_owner = NULL, lease_until = 'infinity', updated_at = now(),
                       payload = payload || jsonb_build_object('retry_after', attempt)
                   WHERE tenant_id = %s AND id = %s AND kind = 'precheck' AND status = %s AND attempt = %s""",
                (tenant, job, row[0], row[1]),
            )
            row = _lookup(conn, tenant, job)
        if not row:
            raise KeyError("missing")
        status, attempt, result, progress, expired = row
    view = {"attempt": attempt, "completed": 0, "total": total}
    if status == "succeeded":
        return {**view, "state": "ready", "completed": total, "snapshot": result}
    if status in {"queued", "leased"}:
        return _progress(job, status, attempt, total, progress, expired)
    view["completed"] = (progress or {}).get("completed", 0)
    return {**view, "state": "failed", "error": (result or {}).get("error", "worker_lost")}


def claimable_runtime(conn, store) -> str | None:
    # Acquire before checking the slot, in a separate statement so READ COMMITTED sees the
    # previous claimant's lease. Other replicas stay free to take unrelated jobs.
    if not conn.execute("SELECT pg_try_advisory_xact_lock(hashtextextended('worker:precheck', 0))").fetchone()[0]:
        return None
    active = conn.execute(
        """SELECT status, lease_until < now() FROM engine.jobs
           WHERE kind = 'precheck' AND status IN ('queued','leased') ORDER BY status = 'leased' DESC LIMIT 1"""
    ).fetchone()
    if not active or (active[0] == "leased" and not active[1]):
        return None
    if active[0] == "leased":
        _expire_lease(conn)
    revision = runtime(store)
    # Let compatible replicas drain during a rollout. Retire jobs of a previous
    # release or calendar day once it is unlikely that such replicas remain.
    conn.execute(
        """UPDATE engine.jobs SET status = 'cancelled', lease_until = NULL, updated_at = now()
           WHERE kind = 'precheck' AND status = 'queued' AND payload->>'runtime' IS DISTINCT FROM %s
           AND updated_at < now() - interval '15 minutes'""",
        (revision,),
    )
    return revision


def _expire_lease(conn) -> None:
    conn.execute(
        """WITH expired AS (
               UPDATE engine.jobs SET updated_at = now(), lease_owner = NULL,
                   status = CASE WHEN attempt >= COALESCE((payload->>'retry_after')::int, 0) + %s THEN 'failed' ELSE 'queued' END,
                   lease_until = lease_until + interval '5 seconds' * (attempt - COALESCE((payload->>'retry_after')::int, 0)),
                   result = '{"error":"worker_lost"}'::jsonb
               WHERE kind = 'precheck' AND status = 'leased' AND lease_until < now()
               RETURNING id, attempt
           )
           UPDATE engine.attempts a SET finished_at = now(), outcome = 'failed', diagnostic = diagnostic || '{"note":"worker_lost"}'::jsonb
           FROM expired e WHERE a.job_id = e.id AND a.attempt = e.attempt""",
        (MAX_ATTEMPTS,),
    )
