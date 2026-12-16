"""Submit or read the free precheck without running a checker in the API."""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response
from product.files import attachment_content_disposition
from product.store import AuthStore
from product.store.prechecks import active_progress, request_precheck

PrecheckLevel = Literal["ok", "warn", "block", "unmatched", "reference", "pending"]


class PrecheckFinding(TypedDict):
    number: str
    code: str
    title: str
    level: Literal["block", "warn"]
    file_version_id: str
    filename: str
    location: str
    evidence: str
    problem: str
    action: str
    responsibility: str
    scope: Literal["file", "content"]
    action_kind: NotRequired[Literal["complete_field", "verify", "supply"]]
    mismatch_file_version_id: NotRequired[str]


class PrecheckSourceMismatch(TypedDict):
    """S07: the linked peer arrived but names another part; `value` is the audited file's, `found_value` the peer's."""

    document: str
    document_type: str
    identity: str
    value: str
    found_value: str
    found_file_version_id: str
    found_filename: str


class PrecheckStatus(TypedDict):
    code: str
    scope: NotRequired[str]
    file_version_id: str
    filename: str
    note: str
    source_mismatch: NotRequired[PrecheckSourceMismatch]


class PrecheckCriterion(TypedDict):
    unread: NotRequired[bool]
    criterion_id: str
    criterion: str
    result: str
    code: str | None
    location: str
    evidence: str
    reason: str
    source: str


class PrecheckFile(TypedDict):
    file_version_id: str
    filename: str
    level: PrecheckLevel
    document_type: str | None
    customer: str | None
    entry_key: NotRequired[str | None]
    criteria: NotRequired[list[PrecheckCriterion]]


class PrecheckCounts(TypedDict):
    ok: int
    warn: int
    block: int
    unmatched: int
    reference: int
    pending: int


class AuditTaskPrecheck(TypedDict):
    outline_version: str
    conclusion: Literal["pass", "fail", "not_run"]
    no_target_reason: NotRequired[str]
    files: list[PrecheckFile]
    blocks: list[PrecheckFinding]
    warnings: list[PrecheckFinding]
    statuses: list[PrecheckStatus]
    # Number of clauses deferred to formal audit.
    unreviewed: int
    counts: PrecheckCounts
    # When this precheck was made: the acceptance freeze once accepted, else now (IXD §3.17 P11 生成时间).
    generated_at: str


class PrecheckProgress(TypedDict):
    job_id: NotRequired[str]
    state: Literal["queued", "running", "failed"]
    attempt: int
    completed: int
    total: int
    error: NotRequired[Literal["resource_exhausted", "timeout", "checker_failed", "source_unavailable", "worker_lost"]]


HEADERS = {"Cache-Control": "private, no-store"}
PROGRESS: dict[int | str, dict[str, Any]] = {202: {"model": PrecheckProgress}}


def register_precheck_routes(app: FastAPI, store: AuthStore, principal_of) -> None:
    def read(request: Request, task_id: str, revision: int | None, basis: str | None, *, progress: bool, job_id: UUID | None = None, retry: int | None = None):
        principal = principal_of(request)
        if not principal:
            return None, JSONResponse({"error": "unauthenticated"}, status_code=401)
        try:
            if progress and job_id and (pending := active_progress(store, principal, task_id, job_id, revision)):
                return None, JSONResponse(pending, status_code=202, headers=HEADERS)
            task = store.get_audit_task(principal, task_id)
        except (KeyError, ValueError):
            return None, JSONResponse({"error": "access_denied"}, status_code=403)
        if task.get("pending_upload_revision") or (revision is not None and task["input_revision"] != revision) or (basis is not None and task.get("confirmation_basis_digest") != basis):
            return None, JSONResponse({"error": "task_revision_conflict"}, status_code=409, headers=HEADERS)
        # A historical round may predate frozen prechecks. Never overwrite its acceptance.
        frozen = store.round_precheck(principal, task["round_id"]) if task.get("round_id") else None
        if frozen:
            return {"task": task, **frozen}, None
        job = request_precheck(store, principal, task, retry_attempt=retry)
        if job["state"] != "ready":
            # Tabs opened before the rollout assume every 2xx is a complete report or PDF.
            if not progress:
                return None, JSONResponse({"error": "precheck_not_ready"}, status_code=503, headers={**HEADERS, "Retry-After": "3"})
            return None, JSONResponse(job, status_code=202, headers=HEADERS)
        return {"task": task, **job["snapshot"]}, None

    def result(source, response) -> JSONResponse:
        if response:
            return response
        return JSONResponse({**source["precheck"], "generated_at": source["generated_at"]}, headers=HEADERS)

    @app.get("/audit-tasks/{task_id}/precheck", response_model=AuditTaskPrecheck, responses=PROGRESS)
    def audit_task_precheck(
        task_id: str, request: Request, progress: bool = False, job_id: UUID | None = None, input_revision: int | None = None, confirmation_basis_digest: str | None = None
    ) -> JSONResponse:
        return result(*read(request, task_id, input_revision, confirmation_basis_digest, progress=progress, job_id=job_id))

    @app.post("/audit-tasks/{task_id}/precheck/retry", response_model=AuditTaskPrecheck, responses=PROGRESS)
    def retry_precheck(task_id: str, request: Request, attempt: int = Query(ge=1), input_revision: int | None = None, confirmation_basis_digest: str | None = None) -> JSONResponse:
        return result(*read(request, task_id, input_revision, confirmation_basis_digest, progress=True, retry=attempt))

    @app.get("/audit-tasks/{task_id}/precheck/report", response_class=Response, responses={**PROGRESS, 200: {"content": {"application/pdf": {"schema": {"type": "string", "format": "binary"}}}}})
    def audit_task_precheck_report(task_id: str, request: Request, progress: bool = False, input_revision: int | None = None, confirmation_basis_digest: str | None = None) -> Response:
        source, response = read(request, task_id, input_revision, confirmation_basis_digest, progress=progress)
        if response:
            return response
        from documents.precheck_pdf import render_precheck_pdf
        from product.customers import type_names

        task = source["task"]
        report = {"task_number": task.get("number"), "generated_at": source["generated_at"], "recognition": source["recognition"], "precheck": source["precheck"]}
        content = render_precheck_pdf({**report, "type_names": type_names()})
        # The task number is what users see; the internal task id never names a delivered file.
        filename = f"{task['number']}-预检报告.pdf" if task.get("number") else "预检报告.pdf"
        return Response(content, media_type="application/pdf", headers={"Content-Disposition": attachment_content_disposition(filename), **HEADERS})
