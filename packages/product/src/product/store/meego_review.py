"""Work-item SQE confirmations reuse the audit kernel, but never inherit ordinary enterprise answers."""

from __future__ import annotations

from documents.location import location_label
from psycopg.types.json import Jsonb

from product.opinion_sheet import build_opinion, sheet_json
from product.store import meego_writebacks as writes
from product.store.fact_answers import answer_question, fact_request, fact_view
from product.store.package_reports import frozen_files, frozen_round
from product.store.task_view import round_file_audits


def effective_opinion(conn, round_id: str) -> dict | None:
    """The latest recomputation for this submission. The original report and machine findings never change."""
    row = conn.execute(
        """SELECT a.opinion FROM product.meego_sqe_answers a
           JOIN product.meego_submissions s ON s.id = a.submission_id AND s.round_id = a.round_id
           JOIN product.audit_rounds r ON r.id = a.round_id
           WHERE a.round_id = %s AND s.state = 'accepted' AND s.voided_at IS NULL
             AND r.execution = 'completed' AND a.receipt #>> '{answer,result_attempt}' = r.result_attempt::text
           ORDER BY a.revision DESC LIMIT 1""",
        (round_id,),
    ).fetchone()
    return row[0] if row else None


def _request(round_id, body):
    if not isinstance(body, dict) or body.get("round_id") != round_id:
        raise ValueError("submission_changed")
    rationale = body.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip() or len(rationale) > 2000 or "\0" in rationale:
        raise ValueError("invalid_review_rationale")
    request = fact_request({k: v for k, v in body.items() if k not in {"round_id", "rationale"}})
    if type(request["value"]) not in {str, bool} or "\0" in str(request["value"]):
        raise ValueError("invalid_fact_answer_request")
    return {**request, "rationale": rationale.strip()}


def _replay(conn, request, principal, round_id):
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("meego-sqe:" + request["operation_id"],))
    old = conn.execute("SELECT request, reviewed_by, round_id FROM product.meego_sqe_answers WHERE operation_id = %s", (request["operation_id"],)).fetchone()
    if old and (old[0] != request or str(old[1]) != principal.user_id or str(old[2]) != round_id):
        raise ValueError("idempotency_conflict")
    return bool(old)


def _save(conn, request, submission_id, receipt, opinion):
    answer, revision, round_id = receipt["answer"], receipt["revision"], receipt["round_id"]
    conn.execute(
        """INSERT INTO product.meego_sqe_answers(operation_id, submission_id, round_id, file_version_id, field, revision, request, receipt, opinion, reviewed_by)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (request["operation_id"], submission_id, round_id, answer["file_version_id"], answer["field"], revision, Jsonb(request), Jsonb(receipt), Jsonb(opinion), answer["answered_by"]),
    )
    # Reuse the result delivery, never the paid audit. A leased writer must come back for the new revision.
    if not conn.execute(
        """UPDATE engine.jobs SET
                status = CASE WHEN status = 'leased' THEN status ELSE 'queued' END,
                lease_until = CASE WHEN status = 'leased' THEN lease_until END,
                attempt = CASE WHEN status = 'leased' THEN attempt ELSE 0 END,
                result = CASE WHEN status = 'leased' THEN result ELSE '{"state":"queued","reason":null}'::jsonb END,
                payload = payload || %s || CASE WHEN status = 'leased' THEN '{"again":true}'::jsonb ELSE '{}'::jsonb END,
                updated_at = now()
           WHERE id = %s AND kind = %s AND payload ? 'sheet' RETURNING 1""",
        (Jsonb({"review_revision": revision}), writes.job_id(round_id, writes.RESULT), writes.KIND),
    ).fetchone():
        raise ValueError("review_not_delivered")


def _project(round, files, versions, view, customer, number):
    round["fact_results"] = {result["item_key"]: result for result in view["results"]}
    opinion = build_opinion(number=number, customer=customer, audits=round_file_audits(round, versions, for_report=True), files=files, round_inputs=round["inputs"])
    if opinion.sheet is None:
        raise ValueError("review_unavailable")
    return {"number": number, "revision": view["revision"], "conclusion": opinion.conclusion, "counts": opinion.counts, "summary": opinion.summary, "sheet": sheet_json(opinion.sheet)}


def _public(view, names, opinion, *, signed):
    counts = opinion["counts"]
    pending = counts["customer"] + counts["technical"]
    questions = [
        {"file_name": names[q["file_version_id"]], **{k: q[k] for k in ("file_version_id", "field", "prompt", "answer_type", "label", "clause_ids", "fingerprint")}}
        for q in view["questions"]
        if not q["answered"] and pending and not signed
    ]
    records = [
        {
            "file_name": names[a["file_version_id"]],
            "label": location_label(a["locator"]),
            "reviewed_at": a["answered_at"],
            **{k: a[k] for k in ("operation_id", "field", "prompt", "value", "rationale", "reviewer")},
        }
        for a in view["answers"]
    ]
    return {"round_id": view["round_id"], "revision": view["revision"], "conclusion": opinion["conclusion"], "pending": pending, "questions": questions, "records": records}


def review(store, conn, principal, space, object_ref, round_id, customer, number, body):
    """For a currently authorized SQE on the locked work item, read or answer one explicit pending fact."""
    row = conn.execute(
        """SELECT s.id, r.result_attempt, r.coverage, r.signed_at, d.id, d.input_revision FROM product.meego_submissions s
           JOIN product.audit_rounds r ON r.id = s.round_id AND r.tenant_id = s.tenant_id
           JOIN product.audit_drafts d ON d.id = r.source_draft_id
           WHERE s.tenant_id = %s AND s.plugin_id = %s AND s.meego_tenant_key = %s AND s.object_ref = %s
             AND s.round_id = %s AND s.state = 'accepted' AND s.voided_at IS NULL AND r.execution = 'completed'
             AND r.result_attempt IS NOT NULL"""
        + (" FOR UPDATE OF r, s" if body is not None else ""),
        (principal.tenant_id, space.plugin_id, space.meego_tenant_key, object_ref, round_id),
    ).fetchone()
    if not row:
        raise ValueError("submission_changed")
    submission_id, attempt, coverage, signed, draft_id, revision = row
    records = [row[0] for row in conn.execute("SELECT receipt FROM product.meego_sqe_answers WHERE round_id = %s ORDER BY revision", (round_id,)).fetchall()]
    if any(record["answer"]["result_attempt"] != attempt for record in records):
        raise ValueError("submission_changed")
    round, _ = frozen_round(conn, round_id, "completed", attempt, coverage)
    versions = {item["file_version_id"] for item in round["inputs"]}
    analysis = store._frozen_analysis(conn, str(draft_id), revision)
    files = frozen_files(conn, principal.tenant_id, round_id, str(draft_id), analysis)
    names = {row["file"]["id"]: row.get("display_name") or row["file"]["original_filename"] for row in files}
    view = fact_view(round_id, round["findings"], versions, records)
    opinion = writes.stored_opinion(conn, round_id)
    if not opinion:
        raise ValueError("review_unavailable")
    request = _request(round_id, body) if body is not None else None
    if request and not _replay(conn, request, principal, round_id):
        if signed:
            raise ValueError("round_signed")
        if not (opinion["counts"]["customer"] or opinion["counts"]["technical"]):
            raise ValueError("fact_question_expired")
        if writes.jobs_of(conn, round_id)[writes.RESULT]["status"] != "succeeded":
            raise ValueError("review_not_delivered")
        receipt = answer_question(view, request, result_attempt=attempt, principal=principal, findings=round["findings"], versions=versions)
        receipt["answer"].update(reviewer=principal.display_name or "SQE", rationale=request["rationale"], object_ref=object_ref)
        view = fact_view(round_id, round["findings"], versions, [*records, receipt])
        opinion = _project(round, files, versions, view, customer, number)
        _save(conn, request, submission_id, receipt, opinion)
    return _public(view, names, opinion, signed=signed)
