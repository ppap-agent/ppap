"""The round's whole-package report (#385), frozen like a file's report.

Its content (`package_input`) is built once from the round's frozen rows (inputs, machine findings, coverage, the task's
files and recognition, the precheck snapshot, its files' report jobs and whether it came from a Feishu Project work
item), read as the Feishu Project opinion reads them, never from reviews or display corrections, and kept in its
`package_report_pdf` job's payload; the Worker only renders it. Original facts
count as far as the round's opinion counted them once frozen, and not at all before: the same snapshot as the opinion
on the work item, or else as the files' reports frozen at completion. The completion transaction (Worker role) and the backfill of a round that ended before package
reports (API) build it with the same function. A backfill is marked like a regeneration: it never reopens the task or
sends a late completion notice. Content that cannot be built still leaves a failed job, which the task's creator
regenerates.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from psycopg.types.json import Jsonb

from product.checker_verification import frozen_checker_verification
from product.customers import type_code
from product.identity import Principal
from product.logs import emit
from product.store.meego_writebacks import labeled_files, opinion_answers, submitted_materials, work_item_rounds

KIND = "package_report_pdf"
# A round's frozen report PDFs: each file's and the package's.
REPORT_KINDS = ("report_pdf", KIND)
ENDED = ("completed", "failed")
REFERENCE_KEYS = frozenset({"task_id", "round_id", "result_attempt", "report_id", "scope"})
FILE_REFERENCE_KEYS = frozenset({"task_id", "round_id", "file_version_id", "result_attempt", "report_id"})
_FINDING_COLUMNS = ("item_key", "classification", "item", "priority", "status", "suggestions", "locator")


def task_number(day, sequence) -> str:
    return f"PPAP-{day:%Y%m%d}-{sequence:03d}"


def is_package(reference: object) -> bool:
    return isinstance(reference, dict) and reference.get("scope") == "package"


def valid_reference(reference: object) -> bool:
    """A file's report reference (its five keys, as stored ZIP and share requests keep them) or the package report's."""
    if not isinstance(reference, dict):
        return False
    keys = set(reference)
    if keys == REFERENCE_KEYS and reference["scope"] == "package":
        ids: tuple[str, ...] = ("task_id", "round_id", "report_id")
    elif keys == FILE_REFERENCE_KEYS:
        ids = ("task_id", "round_id", "file_version_id", "report_id")
    else:
        return False
    return all(isinstance(reference[key], str) and _uuid(reference[key]) == reference[key] for key in ids) and type(reference["result_attempt"]) is int and reference["result_attempt"] >= 1


def reference(task_id: str, round_id: str, result_attempt: int, report_id: str) -> dict:
    return {"task_id": task_id, "round_id": round_id, "result_attempt": result_attempt, "report_id": report_id, "scope": "package"}


def _uuid(value: str) -> str | None:
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None


def round_number(conn, tenant_id: str, round_id: str) -> int:
    """The number the round's items carry: its work item's round number, as the Feishu Project opinion numbers them, or
    else its place in the task's re-audit chain (the first round is 1)."""
    rounds = work_item_rounds("r.tenant_id", "s.meego_tenant_key", "w.object_ref")
    row = conn.execute(
        f"""SELECT (SELECT COUNT(*) FROM {rounds} AND (p.created_at, p.id) <= (r.created_at, r.id))
            FROM product.audit_rounds r
            JOIN product.round_writeback_targets w ON w.round_id = r.id AND w.provider = 'meego' AND w.object_kind = 'work_item'
            LEFT JOIN product.meego_submissions s ON s.round_id = r.id AND s.state = 'accepted'
            WHERE r.id = %s AND r.tenant_id = %s""",
        (round_id, tenant_id),
    ).fetchone()
    if row:
        return int(row[0])
    chain = conn.execute(
        """WITH RECURSIVE chain (round_id, depth) AS (
               SELECT %s::uuid, 1
               UNION ALL
               SELECT d.predecessor_id, c.depth + 1 FROM chain c
               JOIN product.audit_rounds r ON r.id = c.round_id AND r.tenant_id = %s
               JOIN product.audit_drafts d ON d.id = r.source_draft_id
               WHERE d.predecessor_id IS NOT NULL AND c.depth < 1000)
           SELECT max(depth) FROM chain""",
        (round_id, tenant_id),
    ).fetchone()
    return int(chain[0] or 1)


def frozen_round(conn, round_id: str, execution: str, attempt: int, coverage: dict | None) -> tuple[dict, str | None]:
    """The round as its completion froze it (machine findings only, no reviews), why its execution failed, as the task
    page says it, and when it ended."""
    from product.store.store import _executor_public

    job = conn.execute(
        """SELECT j.id, j.payload, a.finished_at, a.diagnostic FROM engine.jobs j
           LEFT JOIN engine.attempts a ON a.job_id = j.id AND a.attempt = %s
           WHERE j.audit_round_id = %s AND j.kind = 'audit' ORDER BY j.created_at LIMIT 1""",
        (attempt, round_id),
    ).fetchone()
    rows = conn.execute(
        """SELECT i.file_version_id, i.role, i.rule_version_id, i.rule_title, i.rule_body, i.rule_execution
           FROM product.round_inputs i JOIN product.file_versions v ON v.id = i.file_version_id
           WHERE i.round_id = %s ORDER BY i.role, v.original_filename, i.file_version_id""",
        (round_id,),
    ).fetchall()
    inputs = [
        {
            "file_version_id": str(row[0]),
            "role": row[1],
            "rule": {"id": str(row[2]), "title": row[3], "body": row[4]} if row[2] else None,
            "checker_verification": frozen_checker_verification(row[5]),
        }
        for row in rows
    ]
    findings = [
        dict(zip(_FINDING_COLUMNS, row, strict=True))
        for row in conn.execute(f"SELECT {', '.join(_FINDING_COLUMNS)} FROM product.findings WHERE round_id = %s ORDER BY item_key", (round_id,)).fetchall()
    ]
    # In clause order, as the round's page and the Feishu Project opinion read them.
    clauses = [(item["file_version_id"], str(clause["id"])) for item in inputs for clause in ((item["rule"] or {}).get("body") or {}).get("rules", [])]
    order = {identity: position for position, identity in enumerate(clauses)}
    findings.sort(key=lambda finding: (order.get(((finding["locator"] or {}).get("file_version_id"), str((finding["locator"] or {}).get("rule_item_id", ""))), len(order)), finding["item_key"]))
    round = {
        "id": round_id,
        "execution": execution,
        "result_attempt": attempt,
        "result_job_id": str(job[0]) if job else None,
        "inputs": inputs,
        "coverage": coverage or {},
        "findings": findings,
        # As `get_round` reads it: what a failed execution says about itself.
        "failure": ((job[3] if job else None) or {}).get("failure"),
        **_executor_public(job[1] if job else {}),
    }
    return round, (job[2].isoformat() if job and job[2] else None)


def _ended(conn, tenant_id: str, round_id: str) -> tuple[str, int] | None:
    """The task and current result attempt of a round that has ended; None for one still running or accepted without a
    task."""
    row = conn.execute(
        """SELECT r.source_draft_id, r.result_attempt FROM product.audit_rounds r
           JOIN product.audit_drafts d ON d.id = r.source_draft_id AND d.task_fingerprint IS NOT NULL
           WHERE r.id = %s AND r.tenant_id = %s AND r.execution = ANY(%s) AND r.result_attempt IS NOT NULL""",
        (round_id, tenant_id, list(ENDED)),
    ).fetchone()
    return (str(row[0]), row[1]) if row else None


def _file_reports(conn, round_id: str, attempt: int) -> dict[str, dict]:
    """Each audited file that has a report for the round's result attempt, with the figures that report's chapter one
    gives (`file_summary`), from the content it was frozen with: a round that ended under earlier rules made reports
    for fewer files and counted some differently, and its package report names and compares the ones it has. A new
    round's file reports are created in the transaction that freezes its package report, before it."""
    from documents.audit_pdf import file_summary

    rows = conn.execute(
        """SELECT payload->>'source_file_version_id', payload->'report_input' FROM engine.jobs
           WHERE audit_round_id = %s AND kind = 'report_pdf' AND payload->>'result_attempt' = %s ORDER BY created_at""",
        (round_id, str(attempt)),
    ).fetchall()
    return {version: file_summary(frozen) for version, frozen in rows}


def _stored(conn, round_id: str, attempt: int) -> dict | None:
    """The payload of the round's package report job for this result attempt, if it has one."""
    row = conn.execute("SELECT payload FROM engine.jobs WHERE audit_round_id = %s AND kind = %s AND payload->>'result_attempt' = %s", (round_id, KIND, str(attempt))).fetchone()
    return row[0] if row else None


def _previous(store, conn, tenant_id: str, round_id: str) -> dict | None:
    """What a re-audit says of the round it re-audits: that round's own package report, as it was frozen (#385). A round
    that has none yet gets it here, as a backfill, so the report the re-audit names exists and says the same numbers;
    one whose content could not be frozen is not named."""
    from product.package_report import package_summary

    ended = _ended(conn, tenant_id, round_id)
    if ended is None:
        return None
    attempt = ended[1]
    stored = _stored(conn, round_id, attempt)
    if stored is None:
        queue(store, conn, tenant_id, round_id, backfill=True)
        stored = _stored(conn, round_id, attempt)
    content = (stored or {}).get("package_input")
    return package_summary(content) if content else None


def frozen_files(conn, tenant_id: str, round_id: str, task_id: str, analysis: dict) -> list[dict]:
    # The task's files as the opinion reads them (`meego_writebacks.round_opinion`): each one's recognized type, and on
    # a Feishu Project round the label its submission gave an attachment named like another.
    return labeled_files(
        [
            {
                "file": {"id": str(version), "original_filename": name},
                "match": {"document_type": (analysis.get(str(version)) or {}).get("document_type")} if selection == "selected" else None,
            }
            for version, selection, name in conn.execute(
                """SELECT i.file_version_id, i.selection, v.original_filename FROM product.draft_items i
                   JOIN product.file_versions v ON v.id = i.file_version_id WHERE i.draft_id = %s ORDER BY i.position""",
                (task_id,),
            ).fetchall()
        ],
        submitted_materials(conn, tenant_id, round_id),
    )


def package_input(store, conn, tenant_id: str, round_id: str, *, backfilled: bool) -> dict:
    """The package report's frozen content for the round's current result. The round has ended and has a task. Reads
    only what both the Worker and the API may read; raises when the content cannot be built. `backfilled`: built after
    the round's completion transaction, which froze its file reports."""
    from product.package_report import build_package_input
    from product.store.fact_answers import confirmed_results

    head = conn.execute(
        """SELECT r.source_draft_id, r.precheck, r.case_context, r.execution, r.result_attempt, r.coverage, r.created_at,
                  d.task_day, d.task_sequence, d.predecessor_id, d.customer_preference, d.input_revision
           FROM product.audit_rounds r JOIN product.audit_drafts d ON d.id = r.source_draft_id
           WHERE r.id = %s AND r.tenant_id = %s""",
        (round_id, tenant_id),
    ).fetchone()
    task_id, precheck, context, execution, attempt, coverage, created_at, day, sequence, predecessor, customer, revision = head
    task_id = str(task_id)
    round, ended_at = frozen_round(conn, round_id, execution, attempt, coverage)
    # The original facts the round's Feishu Project opinion was frozen with (`meego_writebacks._bundle`), so both give
    # the same items the same numbers; none for a round without one, as its files' reports froze it at completion.
    round["fact_results"] = confirmed_results(conn, round_id, answers=opinion_answers(conn, round_id))
    analysis = store._frozen_analysis(conn, task_id, revision)
    files = frozen_files(conn, tenant_id, round_id, task_id, analysis)
    # A file audited against a rule is of that rule's type; a comparison document is of the type recognition gave it,
    # as the task page shows it.
    type_codes = {
        item["file_version_id"]: type_code(
            (((item["rule"] or {}).get("body") or {}).get("type")) if item["role"] == "target" else (analysis.get(item["file_version_id"]) or {}).get("document_type"),
            customer,
        )
        for item in round["inputs"]
    }
    meego = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM product.round_writeback_targets WHERE round_id = %s AND provider = 'meego' AND object_kind = 'work_item')",
        (round_id,),
    ).fetchone()[0]
    return build_package_input(
        round=round,
        files=files,
        file_reports=_file_reports(conn, round_id, attempt),
        meego=meego,
        backfilled=backfilled,
        customer=customer or "",
        task_number=task_number(day, sequence),
        round_number=round_number(conn, tenant_id, round_id),
        audited_at=ended_at or created_at.isoformat(),
        excluded_files=(context or {}).get("excluded_files", []),
        recognition={version: dict(values["recognition"]) for version, values in analysis.items()},
        precheck=precheck,
        type_codes=type_codes,
        previous=_previous(store, conn, tenant_id, str(predecessor)) if predecessor else None,
    )


def queue(store, conn, tenant_id: str, round_id: str, *, backfill: bool = False) -> bool:
    """Create the round's package report job for its current result, once; False when the round has none to make. In the
    round's completion transaction (whether it succeeded or failed), or as a backfill. Content that cannot be built
    never costs the round its result: the job is kept as failed, with nothing to render, for the task's creator to
    regenerate."""
    ended = _ended(conn, tenant_id, round_id)
    if ended is None:
        return False
    task_id, attempt = ended
    payload: dict = {"task_id": task_id, "source_round_id": round_id, "result_attempt": attempt}
    if backfill:
        payload["backfill_request_id"] = str(uuid.uuid5(uuid.UUID(round_id), f"{KIND}:backfill:{attempt}"))
    status, result = "queued", None
    try:
        with conn.transaction():
            payload["package_input"] = package_input(store, conn, tenant_id, round_id, backfilled=backfill)
    except Exception as error:  # noqa: BLE001 - the audit result stands regardless; the failed job says so
        emit("package_report_not_frozen", round_id=round_id, error_type=type(error).__name__)
        status, result = "failed", {"error": "package_report_not_frozen"}
    # After the round's file reports, which the same transaction created at its start time.
    conn.execute(
        """INSERT INTO engine.jobs (id, tenant_id, audit_round_id, kind, payload, status, result, created_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, clock_timestamp()) ON CONFLICT DO NOTHING""",
        (uuid.uuid4(), tenant_id, round_id, KIND, Jsonb(payload), status, Jsonb(result) if result else None),
    )
    return True


def frozen_content(store, conn, tenant_id: str, round_id: str) -> dict:
    """The content a package report job left without any (it could not be built when frozen) is built with when its
    creator regenerates it; raises `report_recovery_unavailable` when it still cannot be."""
    try:
        with conn.transaction():
            return package_input(store, conn, tenant_id, round_id, backfilled=True)
    except Exception as error:
        emit("package_report_not_frozen", round_id=round_id, error_type=type(error).__name__)
        raise ValueError("report_recovery_unavailable") from error


def view(store, conn, tenant_id: str, task_id: str, round: dict, *, mine: bool) -> tuple[dict, datetime | None]:
    """The package report of the round's current result as the task shows it, and when its job last changed: never for
    a backfill, which someone opening the report page started and which changes nothing of the task."""
    attempt = round.get("result_attempt")
    absent = {"state": "not_eligible", "report_id": None, "reference": None, "conclusion": None, "result_attempt": attempt, "backfill_allowed": False}
    if round["execution"] not in ENDED or attempt is None:
        return {**absent, "reason": "审核尚未完成"}, None
    row = conn.execute(
        """SELECT id, payload, status, result, updated_at FROM engine.jobs
           WHERE tenant_id = %s AND audit_round_id = %s AND kind = %s AND payload->>'task_id' = %s AND payload->>'result_attempt' = %s""",
        (tenant_id, round["id"], KIND, task_id, str(attempt)),
    ).fetchone()
    if row is None:
        # A round that ended before package reports: anyone reading it may have it made once (`backfill`), unless it
        # was accepted before tasks were fingerprinted and has no frozen task to build it from.
        fingerprinted = conn.execute("SELECT task_fingerprint IS NOT NULL FROM product.audit_drafts WHERE id = %s", (task_id,)).fetchone()
        if not (fingerprinted and fingerprinted[0]):
            return {**absent, "reason": "这一轮没有整包审核报告。"}, None
        return {**absent, "reason": "整包审核报告尚未生成。", "backfill_allowed": True}, None
    report_id, payload, status, result, updated_at = row
    report = store._frozen_report_view(str(report_id), payload, status, result, mine=mine)
    if payload.get("backfill_request_id") and "generation_request" not in report:
        report["generation_request"] = {"request_id": payload["backfill_request_id"], "state": "accepted", "reason": None}
    return {
        **report,
        "reference": reference(task_id, round["id"], attempt, str(report_id)),
        "conclusion": (payload.get("package_input") or {}).get("conclusion"),
        "result_attempt": attempt,
        "backfill_allowed": False,
    }, None if payload.get("backfill_request_id") else updated_at


def backfill(store, principal: Principal, task_id: str, body: object) -> dict:
    """Make the package report of a round that ended before package reports, once per round and result attempt. Anyone
    who reads the task may; nothing is charged, and the round's results, the task's state and its notices stay as they
    were. A round that already has one gets it back unchanged, a failed one too; so does one whose content cannot be
    built, as failed. Refused (`package_report_unavailable`) only while the round runs or for another result attempt."""
    round_id, attempt = (body.get("round_id"), body.get("result_attempt")) if isinstance(body, dict) else (None, None)
    if not isinstance(body, dict) or set(body) != {"round_id", "result_attempt"} or not isinstance(round_id, str) or _uuid(round_id) != round_id or type(attempt) is not int or attempt < 1:
        raise ValueError("invalid_package_report_request")
    with store._conn() as conn, conn.transaction():
        draft = store._task_draft(conn, principal, task_id, modify=False)
        current = conn.execute(
            "SELECT id, result_attempt, execution FROM product.audit_rounds WHERE source_draft_id = %s AND tenant_id = %s ORDER BY created_at LIMIT 1",
            (draft["id"], principal.tenant_id),
        ).fetchone()
        if current is None or str(current[0]) != round_id:
            raise KeyError("missing")
        if current[1] != attempt or current[2] not in ENDED:
            raise ValueError("package_report_unavailable")
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"{KIND}:{round_id}:{attempt}",))
        exists = conn.execute(
            "SELECT 1 FROM engine.jobs WHERE audit_round_id = %s AND kind = %s AND payload->>'result_attempt' = %s",
            (round_id, KIND, str(attempt)),
        ).fetchone()
        if not exists:
            queue(store, conn, principal.tenant_id, round_id, backfill=True)
        return store._recognition_public(conn, principal, str(draft["id"]))["package_report"]
