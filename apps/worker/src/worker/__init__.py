from __future__ import annotations

import logging
import os
import signal
import socket
import threading
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone

from product import build_product_store
from product.db import connect
from product.logs import bind, emit, reset
from product.logs import configure as configure_logs
from product.rules import FILE_PREPARATION_KINDS
from product.runtime_config import service_runtime
from product.settings import get_settings
from product.store import AuthStore

from worker.intake import analyze_file, validate_file

logger = logging.getLogger(__name__)

STOP = False


def _stop(_signum, _frame) -> None:
    global STOP
    STOP = True


def worker_id(explicit: str) -> str:
    return explicit or f"{socket.gethostname()}-{os.getpid()}"


def process_file_job(store, claimed, ident, ai=None) -> dict:
    from product.files import READY
    from product.rules import RuleParseError

    stopped = threading.Event()

    def renew():
        while not stopped.wait(10):
            try:
                if not store.renew_job_lease(claimed, ident):
                    return
            except Exception:
                emit("file_job_lease_unknown", job_id=claimed.id, attempt=claimed.attempt)
                return

    renewal = threading.Thread(target=renew, daemon=True)
    renewal.start()
    try:
        try:
            payload = claimed.payload
            if claimed.kind == "file_analysis":
                # A job must still belong to this draft or task and its current input.
                if not (isinstance(payload.get("task_id"), str) and type(payload.get("task_revision")) is int and isinstance(payload.get("candidate_rules"), list)):
                    raise RuleParseError("recognition_task_required")
                if not store.recognition_job_current(claimed):
                    obsolete = {"error": "recognition_superseded"}
                    accepted = store.complete_job(claimed, ident, obsolete, "failed")
                    emit("job_completed" if accepted else "job_result_discarded", outcome="failed", note="recognition_superseded")
                    return obsolete
            version = store.get_version(payload["source_file_id"], payload["source_file_version_id"])
            if version is None or version.tenant_id != claimed.tenant_id or version.status != READY:
                raise RuleParseError("file_not_ready")
            if claimed.kind == "file_validation":
                scope = payload.get("scope")
                data = store.version_bytes(version)
                result = validate_file(version.original_filename, data, scope=scope)
                purpose = "photo" if (scope or {}).get("preset_key") == "U13" else "document"
                emit("validation_result", purpose=purpose, state=result["state"], byte_size=len(data))
            else:
                result = (
                    dict(payload["confirmed_match"])
                    if payload.get("confirmed_match")
                    else analyze_file(
                        version.original_filename,
                        store.version_bytes(version),
                        payload["candidate_rules"],
                        ai=ai,
                        customer_preference=payload["customer_preference"],
                        reference_only=bool(payload.get("reference_only")),
                        validation_scope=payload.get("validation_scope"),
                        declared_type=payload.get("declared_type"),
                        preferred_rule_version_id=payload.get("preferred_rule_version_id"),
                    )
                )
                result["source_file_version_id"] = version.id
                emit(
                    "recognition_result",
                    confirmed=bool(payload.get("preferred_rule_version_id") or payload.get("declared_type")),
                    matching=result["matching_status"],
                    notices=result.get("notices", []),
                )
            outcome = "succeeded"
        except RuleParseError as exc:
            result, outcome = {"error": str(exc)}, "failed"
        except Exception:
            result, outcome = {"error": f"{claimed.kind}_failed"}, "failed"
        accepted = store.complete_job(claimed, ident, result, outcome)
        emit("job_completed" if accepted else "job_result_discarded", outcome=outcome, note=claimed.kind)
        return result
    finally:
        stopped.set()
        renewal.join(timeout=1)


def process_claimed(store: AuthStore, claimed, ident: str, *, rule_ai=None) -> dict:
    from product.model_access import tenant_model_scope

    # A job without a frozen identity resolves the tenant's current selection; one with an
    # identity runs only while the selection is unchanged.
    payload = claimed.payload if isinstance(claimed.payload, dict) else {}
    with tenant_model_scope(store, tenant_id=claimed.tenant_id or "", expected_identity=payload.get("model_identity")):
        return _process_claimed(store, claimed, ident, rule_ai=rule_ai)


def _process_claimed(store: AuthStore, claimed, ident: str, *, rule_ai=None) -> dict:
    tokens = bind(
        job_id=claimed.id,
        attempt=claimed.attempt,
        round_id=claimed.round_id,
        tenant_id=claimed.tenant_id,
    )
    emit("job_claimed", kind=claimed.kind)
    try:
        if claimed.kind == "precheck":
            from worker.precheck import execute

            with audit_lease(store, claimed, ident) as cancelled:
                try:
                    result = execute(store, claimed, ident, cancelled)
                except MemoryError:
                    result = {"error": "resource_exhausted"}
                except Exception:
                    result = {"error": "checker_failed"}
                outcome = "failed" if result.get("error") else "succeeded"
                accepted = not cancelled.is_set() and store.complete_job(claimed, ident, result, outcome)
            emit("job_completed" if accepted else "job_result_discarded", outcome=outcome, note=result.get("error") or "precheck")
            return result
        if claimed.kind in {"report_pdf", "package_report_pdf", "report_zip"}:
            return process_report_job(store, claimed, ident)
        if claimed.kind in FILE_PREPARATION_KINDS:
            return process_file_job(store, claimed, ident, rule_ai)
        if claimed.kind != "audit" or not claimed.round_id:
            # An unknown kind, or an audit without a frozen round, fails; nothing runs.
            error = "unsupported_job_kind" if claimed.kind != "audit" else "checker_snapshot_required"
            result = {"error": error, "note": error}
            accepted = store.complete_job(claimed, ident, result, "failed")
            emit("job_completed" if accepted else "job_result_discarded", outcome="failed", note=error)
            return result
        with audit_lease(store, claimed, ident) as cancelled:
            work = store.round_work(claimed.round_id)
            if work is None:
                result, outcome = {"note": "missing_round", "findings": [], "coverage": {}}, "failed"
            else:
                if work.tenant_id:
                    tokens.extend(bind(tenant_id=work.tenant_id))
                result, outcome = run_core_round(store, claimed, work, ident, cancellation=cancelled)
                # The response may have been lost during a controller restart. Let
                # the queue's lease pass to a new attempt on this same job. Reuse
                # the persisted attempt counter, including after worker restarts.
                retryable = {"deep_runtime_unavailable", "deep_timeout", "deep_staging_unavailable", "deep_receipt_unknown"}
                if outcome == "failed" and result.get("note") in retryable and claimed.attempt < MAX_AUDIT_ATTEMPTS:
                    cancelled.set()
            # A stopped or displaced worker leaves the attempt for recovery, never a false terminal failure.
            accepted = not cancelled.is_set() and store.complete_job(claimed, ident, result, outcome)
        emit("job_completed" if accepted else "job_result_discarded", outcome=outcome, note=result.get("note") or "checker_core_audit")
        return result
    finally:
        reset(tokens)


def process_report_job(store, claimed, ident) -> dict:
    from documents.audit_pdf import render_audit_pdf

    try:
        generated_at = datetime.now(timezone.utc).isoformat()
        with audit_lease(store, claimed, ident) as cancelled:
            if claimed.kind == "report_zip":
                result = store.build_report_package(claimed, generated_at, cancelled)
            else:
                if claimed.kind == "package_report_pdf":
                    from documents.package_pdf import render_package_report_pdf

                    # Rendered from the content its round's completion froze (#385); nothing is read or decided here.
                    body = render_package_report_pdf({**claimed.payload["package_input"], "generated_at": generated_at})
                else:
                    body = render_audit_pdf({**claimed.payload["report_input"], "generated_at": generated_at})
                if cancelled.is_set():
                    raise ValueError("report_lease_unknown")
                result = store.write_audit_report(claimed, body, generated_at)
        outcome = "failed" if result.get("error") else "succeeded"
    except Exception:
        result, outcome = {"error": claimed.kind + "_failed"}, "failed"
        if claimed.kind == "report_zip":
            result["outcomes"] = [{"reference": source["reference"], "state": "failed", "reason": "ZIP 工作失败；原报告保留。"} for source in claimed.payload["sources"]]
    accepted = store.complete_job(claimed, ident, result, outcome)
    emit("job_completed" if accepted else "job_result_discarded", outcome=outcome, note=claimed.kind)
    return result


# First execution plus two controller handoffs, including retries after process death.
MAX_AUDIT_ATTEMPTS = 3


@contextmanager
def audit_lease(store, claimed, ident):
    """Keep ownership throughout model work; uncertainty stops paid work."""
    stopped, cancelled = threading.Event(), threading.Event()

    def renew():
        due = time.monotonic() + 10
        while not stopped.wait(0.5):
            if STOP:
                cancelled.set()
                return
            if time.monotonic() < due:
                continue
            try:
                if not store.renew_job_lease(claimed, ident):
                    cancelled.set()
                    return
            except Exception:
                cancelled.set()
                emit("audit_lease_unknown", job_id=claimed.id, attempt=claimed.attempt)
                return
            due = time.monotonic() + 10

    renewal = threading.Thread(target=renew, daemon=True)
    renewal.start()
    try:
        yield cancelled
    finally:
        stopped.set()
        renewal.join(timeout=1)


def run_core_round(store: AuthStore, claimed, work, ident: str = "", *, cancellation: threading.Event | None = None) -> tuple[dict, str]:
    """All admitted audits share the frozen Core and existing leased UDS boundary."""
    from agent.client import DeepClient, DeepError
    from agent.failures import failure_result
    from agent.mapping import product_result, spec_from_work
    from agent.protocol import DeepProgress
    from audit.audits import DEEP_PROTOCOL_REVISION
    from audit.checker_core import runtime_revision
    from audit.standard_suites import library_revision

    settings = store.settings
    payload = claimed.payload if isinstance(claimed.payload, dict) else {}
    executor = payload.get("executor")
    revision = payload.get("executor_revision")
    try:
        expected_revision = runtime_revision(settings.deep_execution_revision(payload.get("model_identity")), library_revision())
    except (ValueError, AttributeError, KeyError, TypeError):
        return failure_result("executor_revision_mismatch"), "failed"
    if executor != "ppap-checker-core" or not payload.get("checker_snapshot_digest"):
        return failure_result("checker_snapshot_required"), "failed"
    if revision != expected_revision:
        return failure_result("executor_revision_mismatch"), "failed"
    socket_path = settings.deep_controller_socket.strip()
    if not socket_path:
        return failure_result("deep_runtime_unavailable"), "failed"
    if claimed.attempt > MAX_AUDIT_ATTEMPTS:
        return failure_result("deep_recovery_exhausted"), "failed"
    try:
        spec = spec_from_work(work, executor, revision, DEEP_PROTOCOL_REVISION, checker_snapshot_digest=payload["checker_snapshot_digest"])
        spec = spec.model_copy(update={"job_id": claimed.id, "attempt": claimed.attempt, "model_identity": payload.get("model_identity", {})})
        with nullcontext(cancellation) if cancellation is not None else audit_lease(store, claimed, ident) as cancelled:
            if cancelled.is_set():
                raise DeepError("deep_lease_lost")
            finished: list[str] = []
            active: list[str] = []
            current_stage = None

            def progress(state):
                nonlocal current_stage
                safe = DeepProgress.model_validate(state).model_dump(exclude_none=True)
                stage, target = safe.get("stage"), safe.get("target")
                if stage and target:
                    if current_stage != stage:
                        finished.clear()
                        active.clear()
                        current_stage = stage
                    if safe.get("ended"):
                        if target in active:
                            active.remove(target)
                        if target not in finished:
                            finished.append(target)
                    elif target not in active and target not in finished:
                        active.append(target)
                    safe["active"] = list(active)
                    safe["finished"] = list(finished)
                if not store.audit_progress(claimed, ident, safe):
                    cancelled.set()
                    raise DeepError("deep_lease_lost")

            def activity(step):
                # Live steps are a broadcast: a lost one never affects the audit.
                try:
                    store.broadcast_activity(claimed, step)
                except Exception:  # noqa: BLE001
                    logger.debug("deep_activity_broadcast_failed", exc_info=True)

            response = DeepClient(socket_path).execute(
                spec,
                cancelled=cancelled,
                on_progress=progress,
                on_activity=activity,
            )
            if cancelled.is_set():
                raise DeepError("deep_lease_lost")
        result = product_result(response, work)
        result["note"] = result.get("note") or "checker_core_audit"
        return result, "succeeded"
    except DeepError as exc:
        return failure_result(exc.code), "failed"
    except Exception:
        return failure_result("deep_execution_failed"), "failed"


def run() -> None:
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    # Engine/OCR clients read this same process-lifetime settings object. The back office's configuration is loaded
    # before it is built and refreshed in place while jobs run (#390); a job already running keeps going.
    config_runtime = service_runtime()
    settings = get_settings()
    if config_runtime is not None:
        config_runtime.attach(settings)
        config_runtime.start(threading.Event())
    configure_logs(settings)
    ident = worker_id(settings.worker_id)
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    store = build_product_store(settings, role="worker")
    while not STOP:
        try:
            with connect(settings, "worker") as conn:
                conn.execute(
                    """
                    INSERT INTO engine.worker_heartbeats (worker_id, started_at, last_seen_at, git_sha)
                    VALUES (%s, %s::timestamptz, now(), %s)
                    ON CONFLICT (worker_id) DO UPDATE
                      SET last_seen_at = now(), git_sha = EXCLUDED.git_sha
                    """,
                    (ident, started, settings.git_sha),
                )
            claimed = store.claim_job(ident)
        except Exception:
            time.sleep(2)
            continue
        if claimed:
            process_claimed(store, claimed, ident)
            continue
        time.sleep(1)


if __name__ == "__main__":
    run()
