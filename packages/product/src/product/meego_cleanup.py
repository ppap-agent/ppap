"""Remove a closed, unaccepted submission's private preparation data. No Feishu writes."""

from __future__ import annotations

import argparse
import json
from uuid import UUID

from psycopg.errors import ForeignKeyViolation

from product.db import connect
from product.files import version_object_key
from product.runtime_config import load_for_job
from product.settings import Settings
from product.storage import S3Objects, s3_client
from product.store.meego_submissions import part_id


def _prepare(conn, tenant: UUID, request: UUID):
    row = conn.execute(
        """SELECT draft_id, object_ref, materials, submitted_by FROM product.meego_submissions
           WHERE tenant_id=%s AND id=%s AND state IN ('blocked','replaced') AND closed_at IS NOT NULL
             AND round_id IS NULL AND approval_id IS NULL AND annual_contract_id IS NULL FOR UPDATE""",
        (tenant, request),
    ).fetchone()
    if not row:
        raise ValueError("not_closed_unaccepted")
    draft, ref, materials, owner = row
    # Replacement may race the import or the recording of the prepared draft.
    task = draft or UUID(part_id(str(request), "task"))
    found = conn.execute(
        """SELECT tenant_id=%s AND created_by=%s AND status='open' AND task_completion_reason='replaced'
                  AND task_day < (now() AT TIME ZONE 'UTC')::date
           FROM product.audit_drafts WHERE id=%s FOR UPDATE""",
        (tenant, owner, task),
    ).fetchone()
    if found and not found[0]:
        raise ValueError("draft_in_use_or_number_still_current")
    draft = task if found else None
    expected = {UUID(part_id(str(request), "import", f["uid"])): f["uid"] for f in materials or []}
    versions = conn.execute(
        """SELECT v.id, v.file_id, v.object_key, v.upload_request->'source', s.provider, s.object_kind, s.object_ref, v.status
           FROM product.file_versions v JOIN product.files f ON f.id=v.file_id
           LEFT JOIN product.file_version_sources s ON s.file_version_id=v.id
           WHERE (v.id=ANY(%s::uuid[]) OR v.id IN (SELECT file_version_id FROM product.draft_items WHERE draft_id=%s))
             AND v.tenant_id=%s AND f.tenant_id=%s AND f.created_by=%s ORDER BY v.id FOR UPDATE OF v,f""",
        (list(expected), draft, tenant, tenant, owner),
    ).fetchall()
    keys = {}
    for vid, fid, key, source, provider, kind, origin, status in versions:
        uid = (source or {}).get("uid")
        if not uid or source != {"provider": "meego", "work_item": ref, "uid": uid} or key != version_object_key(str(tenant), str(fid), str(vid)):
            raise ValueError("foreign_file")
        if (provider, kind, origin) != ("meego", "work_item_file", f"{ref}/{uid}") and (provider or status == "ready" or expected.get(vid) != uid):
            raise ValueError("unconfirmed_origin")
        for prefix in ("meego-import:", "upload:"):
            if not conn.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0))", (prefix + str(vid),)).fetchone()[0]:
                raise ValueError("import_running")
        keys[vid] = key
    ids = list(keys)
    if conn.execute(
        """SELECT 1 FROM product.draft_items WHERE draft_id=%s AND NOT (file_version_id=ANY(%s::uuid[]))
           UNION ALL SELECT 1 FROM product.meego_sqe_answers WHERE submission_id=%s OR file_version_id=ANY(%s::uuid[])
           UNION ALL SELECT 1 FROM product.original_fact_answers WHERE file_version_id=ANY(%s::uuid[])
           UNION ALL SELECT 1 FROM product.usage_events WHERE file_version_id=ANY(%s::uuid[])
           UNION ALL SELECT 1 FROM product.audit_display_requests WHERE task_id=%s OR file_version_id=ANY(%s::uuid[])
           UNION ALL SELECT 1 FROM product.suite_objects WHERE object_key=ANY(%s::text[])""",
        (draft, ids, request, ids, ids, ids, draft, ids, list(keys.values())),
    ).fetchone():
        raise ValueError("referenced_input")
    jobs = conn.execute(
        """SELECT j.id, j.audit_round_id IS NULL AND j.status IN ('succeeded','failed','cancelled')
                   AND (j.kind IN ('file_analysis','file_validation','meego_submission')
                        OR (j.kind='feishu_notification' AND j.status='cancelled'))
                   AND NOT EXISTS (SELECT 1 FROM engine.audit_checkpoints c WHERE c.job_id=j.id)
           FROM engine.jobs j WHERE j.tenant_id=%s AND
             (j.payload->>'submission_id'=%s OR j.payload->>'task_id'=%s OR j.payload->>'source_file_version_id'=ANY(%s::text[]))
           ORDER BY j.id FOR UPDATE""",
        (tenant, str(request), str(draft) if draft else None, list(map(str, ids))),
    ).fetchall()
    if not all(ok for _, ok in jobs):
        raise ValueError("job_in_use")
    return draft, keys, [v[1] for v in versions], [jid for jid, _ in jobs]


def _remove(conn, request, draft, keys, files, jobs):
    # A blocked receipt may still be the latest. Check visibility before disclosing a named reason.
    conn.execute(
        """UPDATE product.meego_submissions SET draft_id=NULL, input_revision=NULL, confirmation_basis_digest=NULL,
             customer=NULL, contract=CASE WHEN state='blocked' THEN contract END,
             intended_contract_id=NULL, target_count=CASE WHEN direct_points AND reason_code='points_insufficient' THEN target_count END,
             materials=CASE WHEN reason_code IS NOT NULL THEN
                 (SELECT jsonb_agg(jsonb_build_object('field_key',m->'field_key','uid',m->'uid')) FROM jsonb_array_elements(materials) m) END
           WHERE id=%s""",
        (request,),
    )
    conn.execute("DELETE FROM product.draft_items WHERE draft_id=%s", (draft,))
    conn.execute("DELETE FROM product.draft_writeback_targets WHERE draft_id=%s", (draft,))
    conn.execute("DELETE FROM product.audit_drafts WHERE id=%s", (draft,))
    conn.execute("DELETE FROM engine.attempts WHERE job_id=ANY(%s::uuid[])", (jobs,))
    conn.execute("DELETE FROM engine.jobs WHERE id=ANY(%s::uuid[])", (jobs,))
    conn.execute("DELETE FROM product.file_version_sources WHERE file_version_id=ANY(%s::uuid[])", (list(keys),))
    conn.execute("DELETE FROM product.file_versions WHERE id=ANY(%s::uuid[])", (list(keys),))
    conn.execute("DELETE FROM product.files WHERE id=ANY(%s::uuid[])", (files,))
    conn.execute("DELETE FROM product.resources WHERE id=%s OR id=ANY(%s::uuid[])", (draft, files))


def cleanup(conn, objects, tenant: UUID, request: UUID, *, apply: bool = False) -> dict:
    if not conn.autocommit or conn.info.transaction_status:
        raise ValueError("requires_idle_autocommit_connection")
    with conn.transaction():
        plan = _prepare(conn, tenant, request)
        draft, keys, _, jobs = plan
        # Exercise the actual foreign keys (including shared files and frozen inputs) before touching storage.
        try:
            with conn.transaction(force_rollback=True):
                _remove(conn, request, *plan)
        except ForeignKeyViolation:
            raise ValueError("referenced_input") from None
        counts = {"drafts": int(draft is not None), "files": len(keys), "jobs": len(jobs)}
        if not apply:
            return counts
        # A failed or interrupted deletion must leave recoverable keys, never readable versions without bytes.
        conn.execute("UPDATE product.file_versions SET status='failed' WHERE id=ANY(%s::uuid[])", (list(keys),))
    with conn.transaction():
        if _prepare(conn, tenant, request) != plan:
            raise RuntimeError("scope_changed")
        _remove(conn, request, *plan)
        # Hold the foreign-key locks until storage confirms removal. A lost reply rolls back to the retryable keys.
        for key in keys.values():
            if key in objects.list(key):
                objects.delete(key)
                if key in objects.list(key):
                    raise RuntimeError("object_not_removed")
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", type=UUID, required=True)
    parser.add_argument("--request", type=UUID, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    load_for_job("migrator")
    settings = Settings()
    if args.apply and s3_client(settings).get_bucket_versioning(Bucket=settings.s3_bucket).get("Status"):
        raise RuntimeError("versioned_bucket")
    with connect(settings, "migrator") as conn:
        print(json.dumps(cleanup(conn, S3Objects(settings), args.tenant, args.request, apply=args.apply)))


if __name__ == "__main__":
    main()
