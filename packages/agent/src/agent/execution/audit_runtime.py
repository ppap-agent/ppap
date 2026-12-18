"""One accepted audit, one guest process, explicit frozen clause entrypoints.

This is process/lifecycle isolation, not a hostile-code security sandbox. Object
and tenant authorization belong to the host accepting the ExecutionSnapshot.
"""

from __future__ import annotations

import base64
import contextlib
import importlib
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from audit.checker_core import ExecutionSnapshot, checker_digest, proof_result_fields, proof_text_reader, validate_results
from audit.clauses import Clause, inspect_original, inspection_kind, verify_plan
from audit.contracts import AuditInput, AuditResultItem, EvidenceDiagnostic, ExecutionDiagnostic, GroupContextInput, RuleInput
from audit.engine.runtime import bind_clause_deadline, bind_runtime
from audit.models import Locator, PdfBlock, PdfCell, PdfPage
from audit.proofs import BoundObligation, ClauseProof, RiskScores, UnreadGap

from agent.execution.checker_runtime import CheckerRuntime, verification_runtime
from agent.execution.checkpoints import ReceiptUnknown, Steps
from agent.execution.secure_files import OriginalFiles

MAX_RESULT_BYTES = 16 * 1024 * 1024
_NON_RECOVERABLE_GAPS = frozenset({"model-unavailable", "reference-unavailable", "unsupported-format"})
_MAX_GAP_RECOVERY_SECONDS = 60.0
_MIN_VISUAL_RECOVERY_SECONDS = 30.0
_MIN_TABLE_RECOVERY_SECONDS = 5.0


def _recoverable_unread_points(proof: ClauseProof) -> set[str]:
    return {point.point_id for point in proof.proof_points() if isinstance(point, UnreadGap) and point.point_id not in _NON_RECOVERABLE_GAPS}


def _recover_clause_gaps(
    item: AuditResultItem,
    *,
    check: Clause,
    original: Any,
    group: GroupContextInput,
    audit_at: datetime,
    rule_text: str,
    allow_model_tools: bool,
    remaining_seconds: float,
    target_id: str,
    clause_id: str,
    tracker: Any,
) -> AuditResultItem:
    """Bounded Stage 2 targeted gap recovery for unresolved layout/visual UnreadGaps."""
    from documents.model_access import ModelUnavailable, current_model_access
    from documents.model_calls import model_call_scope

    baseline = item.proof
    if baseline is None or item.status == "ERR":
        return item
    unresolved = _recoverable_unread_points(baseline)
    if not unresolved:
        return item
    plan = check.criteria_at(audit_at, original.path.suffix)
    if isinstance(plan, RiskScores):
        return item
    kind = inspection_kind(plan, baseline, original.path)
    if not kind:
        return item
    has_model = False
    if allow_model_tools:
        try:
            current_model_access("vision" if kind == "visual" else "text")
            has_model = True
        except ModelUnavailable:
            has_model = False
    if kind == "visual" and (not has_model or remaining_seconds < _MIN_VISUAL_RECOVERY_SECONDS):
        return item
    if kind == "table" and remaining_seconds < _MIN_TABLE_RECOVERY_SECONDS:
        return item
    budget = min(_MAX_GAP_RECOVERY_SECONDS, remaining_seconds)
    try:
        with _clause_deadline(budget), model_call_scope(stage="gap_recovery", target=target_id, clause=clause_id):
            recovered = inspect_original(plan, original, group, rule_text, baseline)
    except ClauseTimeout:
        if has_model:
            tracker.record_unreported_usage()
        return item
    except Exception:
        return item
    if recovered is None or recovered.status == "ERR":
        return item
    remaining_gaps = _recoverable_unread_points(recovered)
    more_checked = baseline.scope is not None and recovered.scope is not None and recovered.scope.checked > baseline.scope.checked
    if recovered.status == baseline.status and len(remaining_gaps) >= len(unresolved) and not more_checked:
        return item
    with verification_runtime():
        verified = verify_plan(plan, original, group, rule_text, recovered)
    if verified is None:
        return item
    fields = proof_result_fields(
        verified,
        source_format=original.path.suffix.lower().lstrip("."),
        clause_id=clause_id,
        prepared=item.evidence,
    )
    return AuditResultItem(
        clause_id=clause_id,
        classification=item.classification,
        item=item.item,
        priority=item.priority,
        **fields,
    )


class AuditRunError(RuntimeError):
    """A failed or interrupted run has no publishable partial success."""


class ClauseTimeout(BaseException):
    """Escape legacy catch-all Exception fallbacks without retrying a check."""


@contextlib.contextmanager
def _clause_deadline(seconds: float):
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("invalid_clause_timeout")
    old = signal.getsignal(signal.SIGALRM)

    def expired(_signal, _frame):
        raise ClauseTimeout("checker_clause_timeout")

    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        with bind_clause_deadline(seconds, local_work=True):
            yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def _error(clause_id: str, code: str) -> AuditResultItem:
    return AuditResultItem(
        classification="规则审核",
        item=clause_id,
        priority="P0",
        status="ERR",
        suggestions=code,
        clause_id=clause_id,
        diagnostic_points=(ExecutionDiagnostic(kind="execution_failed", point_id="execution"),),
    )


def _evidence_references(result: AuditResultItem, target_id: str, locator_exists: Callable[[str, Locator], bool] | None = None) -> dict[str, Any]:
    if result.proof is not None:
        # The proof verifier derives all evidence references from the proof.
        return result.model_dump(mode="json")
    versions = {target_id}
    evidence = result.evidence
    if evidence is not None:
        if locator_exists is not None:
            sources = tuple(source for source in evidence.sources if not isinstance(source.locator, (PdfPage, PdfBlock, PdfCell)) or locator_exists(source.file_version_id, source.locator))
            if len(sources) != len(evidence.sources):
                diagnostic = EvidenceDiagnostic(code="unlocated_pdf_observation", stage="structure", severity="error", message="PDF 读取未能定位到原件位置。", blocks_pass=True)
                evidence = evidence.model_copy(update={"sources": sources, "diagnostics": (*evidence.diagnostics, diagnostic)})
                result = result.model_copy(update={"evidence": evidence})
        versions.update(source.file_version_id for source in evidence.sources)
    return {**result.model_dump(mode="json"), "evidence_file_version_ids": sorted(versions)}


def original_group(snapshot: ExecutionSnapshot, paths: Mapping[str, Path], audit_at: datetime) -> GroupContextInput:
    """Give extraction and independent selection the same roles, original names and unavailable references."""
    audits: dict[str, AuditInput] = {}
    # A target's Suite revision replaces the rule its input carried.
    frozen = [(source.file_version_id, source.rule_revision_id, source.to_dict()) for source in snapshot.inputs if source.rules is not None]
    frozen += [(target.file_version_id, target.suite_revision_id, target.to_dict()) for target in snapshot.targets]
    rules = {file_id: RuleInput.of(data["rules"], rule_id=revision_id, appendix=data["appendix"]) for file_id, revision_id, data in frozen}
    for source in snapshot.inputs:
        if (path := paths.get(source.file_version_id)) is None:
            continue
        audits[source.file_version_id] = AuditInput(
            audit_id=source.file_version_id,
            file_url=str(path),
            project_id=source.project_id,
            customer=source.customer,
            model=source.model,
            part=source.part,
            file_metadata={"file_version_id": source.file_version_id, "sha256": source.sha256, "role": source.role, "original_filename": source.filename},
        )
    by_type: dict[str, list[AuditInput]] = {}
    for source in snapshot.inputs:
        if source.document_type and source.file_version_id in audits:
            by_type.setdefault(source.document_type, []).append(audits[source.file_version_id])
    return GroupContextInput(
        audit_at=audit_at,
        task_group_id=snapshot.round_id,
        by_audit_id=audits,
        by_doc_type=by_type,
        rules_by_id=rules,
        unavailable_files={source.file_version_id: source.document_type for source in snapshot.inputs if source.file_version_id not in paths},
    )


def run_audit(
    snapshot: ExecutionSnapshot,
    sources: Mapping[str, bytes],
    programs: Mapping[str, Mapping[str, bytes]],
    *,
    runtime: CheckerRuntime | None = None,
    audit_at: datetime | None = None,
    clause_timeout: float = 120,
    unavailable_sources: frozenset[str] = frozenset(),
    recover_gaps: bool = False,
    on_task: Callable[[int], None] = lambda _index: None,
    on_finished: Callable[[int], None] = lambda _index: None,
    on_clause: Callable[[int, int], None] = lambda _index, _count: None,
    steps: Steps | None = None,
) -> dict[str, Any]:
    """Execute in the caller's guest; never spawn per target or per clause.

    Every target shares the round's context. Each clause owns its local work budget.
    The controller bounds inactivity across completed reads, clauses and targets.
    """
    if not math.isfinite(clause_timeout) or clause_timeout <= 0:
        raise ValueError("invalid_clause_timeout")
    audit_at = audit_at or datetime.now()
    snapshot.validate_sources(sources, unavailable=unavailable_sources)
    expected = {target.binding.checker_digest for target in snapshot.targets}
    if set(programs) != expected or any(checker_digest(files) != digest for digest, files in programs.items()):
        raise AuditRunError("checker_program_digest_mismatch")
    runtime = runtime or CheckerRuntime(allow_model_tools=True)
    installed = _installed_clauses(snapshot, programs)
    findings: list[dict[str, Any]] = []
    coverage: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="ppap-audit-guest-") as work:
        root = Path(work)
        paths: dict[str, Path] = {}
        for index, source in enumerate(snapshot.inputs):
            if source.file_version_id in unavailable_sources:
                continue
            if isinstance(sources, OriginalFiles) and sources.names[source.file_version_id].suffix == Path(source.filename).suffix.lower():
                paths[source.file_version_id] = sources.names[source.file_version_id]
                continue
            # Display names never become writable paths or lookup authority.
            path = root / f"source-{index}{Path(source.filename).suffix.lower()}"
            path.write_bytes(sources[source.file_version_id])
            path.chmod(0o400)
            paths[source.file_version_id] = path
        group = original_group(snapshot, paths, audit_at)
        text_reader = proof_text_reader(paths, group=group)
        try:
            from audit.usage import get_token_tracker, track_model_usage
            from documents.model_access import model_access_scope, model_access_scoped
            from documents.model_calls import model_call_scope

            tracker = get_token_tracker()
            previous_request = tracker.get_current_request_id()
            request_id = tracker.start_request_tracking()
            model_scope = contextlib.nullcontext() if model_access_scoped() else model_access_scope(None)
            with model_scope, bind_runtime(runtime), track_model_usage():
                for index, target in enumerate(snapshot.targets):
                    on_task(index)
                    if target.file_version_id in unavailable_sources:
                        results = [_evidence_references(_error(clause, "checker_input_unavailable"), target.file_version_id) for clause in target.binding.entrypoints]
                        validated = validate_results(results, target=target, inputs=snapshot.inputs, clause_field_criteria={})
                        findings.extend(validated["findings"])
                        coverage.extend(validated["coverage"])
                        on_finished(index)
                        continue
                    if not target.binding.entrypoints:
                        # An unverified starter may contain arbitrary code but
                        # authorizes no execution, including import side effects.
                        validated = validate_results([], target=target, inputs=snapshot.inputs, clause_field_criteria={})
                        coverage.extend(validated["coverage"])
                        on_finished(index)
                        continue
                    entrypoints = installed[target.file_version_id]
                    results = []
                    # Share immutable reads across sibling clauses, but release the document at the target boundary.
                    original = text_reader.original(target.file_version_id)
                    for rule_row in target.rules["rules"]:
                        clause = rule_row["id"]
                        check = entrypoints.get(clause)
                        if check is None:
                            continue
                        slot = f"check:{index}:{len(results)}"
                        try:
                            saved = steps.load(slot) if steps else None
                        except ReceiptUnknown:
                            saved = _evidence_references(_error(clause, "deep_receipt_unknown"), target.file_version_id)
                        if saved is not None:
                            if saved.get("clause_id") != clause:
                                raise AuditRunError("audit_checkpoint_clause_mismatch")
                            results.append(saved)
                            on_clause(index, len(results))
                            continue
                        clause_started = time.monotonic()
                        try:
                            # A model call made here is recorded as serving this file's clause (#360).
                            with _clause_deadline(clause_timeout), model_call_scope(target=target.file_version_id, clause=clause):
                                item = check(original, group, category=rule_row.get("category") or "规则审核", priority=rule_row.get("priority") or "P0")
                            if item is None:
                                item = _error(clause, "checker_missing_result")
                            elif recover_gaps:
                                remaining = max(0.0, clause_timeout - (time.monotonic() - clause_started) - 2.0)
                                item = _recover_clause_gaps(
                                    item,
                                    check=check,
                                    original=original,
                                    group=group,
                                    audit_at=audit_at,
                                    rule_text=rule_row.get("rule_to_check") or "",
                                    allow_model_tools=bool(runtime.allow_model_tools),
                                    remaining_seconds=remaining,
                                    target_id=target.file_version_id,
                                    clause_id=clause,
                                    tracker=tracker,
                                )
                        except ClauseTimeout:
                            item = _error(clause, "checker_clause_timeout_external_usage_unknown")
                        except Exception as exc:
                            # Exception messages may contain originals or credentials.
                            item = _error(clause, f"checker_failure:{type(exc).__name__}")
                        data = _evidence_references(item, target.file_version_id, text_reader.locator_exists)
                        returned_clause = data.get("clause_id")
                        if isinstance(returned_clause, str) and returned_clause != clause and returned_clause in target.binding.entrypoints:
                            # A known clause is still not authority for this call.
                            # Drop the misattributed result, not the other clauses.
                            data = _evidence_references(_error(clause, "checker_result_clause_mismatch"), target.file_version_id)
                        # Unknown clauses/references still reject the whole contract.
                        if steps:
                            steps.save(slot, data)
                        results.append(data)
                        on_clause(index, len(results))
                    field_criteria = {check.identifier: check.criteria_at(audit_at, original.path.suffix) for check in entrypoints.values()}
                    validated = validate_results(results, target=target, inputs=snapshot.inputs, text_reader=text_reader, clause_field_criteria=field_criteria)
                    findings.extend(validated["findings"])
                    coverage.extend(validated["coverage"])
                    on_finished(index)
            snapshot.validate_sources(OriginalFiles(paths), unavailable=unavailable_sources)
            usage = tracker.end_request_tracking(request_id).to_dict()
            return {
                "input_digest": snapshot.input_digest,
                "findings": findings,
                "coverage": coverage,
                "diagnostics": diagnostics,
                "process_id": os.getpid(),
                "usage": usage,
                "unavailable_sources": sorted(unavailable_sources),
            }
        finally:
            if "request_id" in locals():
                tracker.cleanup_request(request_id)
                tracker.set_current_request_id(previous_request)
            runtime.close()


def _installed_clauses(snapshot: ExecutionSnapshot, programs: Mapping[str, Mapping[str, bytes]]) -> dict[str, dict[str, Clause]]:
    """Resolve frozen bindings to installed declarations. Submitted bytes are never imported."""
    from audit.standard_suites import predefined_directory_suites

    suites = {suite.suite_key: suite for suite in predefined_directory_suites()}
    criteria: dict[str, dict[str, Clause]] = {}
    for target in snapshot.targets:
        binding = target.binding
        suite = suites.get(binding.suite_key)
        if not binding.entrypoints and suite is None:
            criteria[target.file_version_id] = {}
            continue
        if suite is None or suite.entrypoints != binding.entrypoints:
            raise AuditRunError("checker_clause_binding_mismatch")
        if json.loads(suite.files["rules.json"]) != target.to_dict()["rules"]:
            raise AuditRunError("checker_rule_revision_mismatch")
        if suite.program_files != programs[binding.checker_digest]:
            raise AuditRunError("checker_declaration_revision_mismatch")
        module = importlib.import_module(f"audit.checkers.{suite.source_path.replace('/', '.')}.checker")
        fields = {}
        for clause, name in binding.entrypoints.items():
            check = getattr(module, name.split(":")[1], None)
            if type(check) is not Clause or check.identifier != clause:
                raise AuditRunError("checker_invalid_entrypoint")
            fields[clause] = check
        criteria[target.file_version_id] = fields
    return criteria


def _host_criteria(snapshot: ExecutionSnapshot, programs: Mapping[str, Mapping[str, bytes]], audit_at: datetime) -> dict[str, dict[str, BoundObligation]]:
    suffixes = {item.file_version_id: Path(item.filename).suffix for item in snapshot.inputs}
    return {version: {identifier: check.criteria_at(audit_at, suffixes[version]) for identifier, check in entries.items()} for version, entries in _installed_clauses(snapshot, programs).items()}


def _validate_output(
    snapshot: ExecutionSnapshot,
    result: dict[str, Any],
    *,
    reader: Callable[[str, Locator], str | None],
    criteria: Mapping[str, Mapping[str, BoundObligation]],
    unavailable_sources: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    if result.get("input_digest") != snapshot.input_digest:
        raise AuditRunError("audit_output_identity_mismatch")
    if result.get("unavailable_sources", []) != sorted(unavailable_sources):
        raise AuditRunError("audit_output_availability_mismatch")
    known = {target.file_version_id for target in snapshot.targets}
    if any(item.get("file_version_id") not in known for item in result.get("findings", ())):
        raise AuditRunError("audit_output_target_mismatch")
    findings, coverage = [], []
    for target in snapshot.targets:
        target_items = [item for item in result["findings"] if item["file_version_id"] == target.file_version_id]
        if target.file_version_id not in unavailable_sources and any(
            isinstance(item.get("evidence_file_version_ids"), (list, tuple)) and set(item["evidence_file_version_ids"]) & unavailable_sources for item in target_items
        ):
            raise AuditRunError("audit_output_unavailable_source")
        checked = validate_results(target_items, target=target, inputs=snapshot.inputs, text_reader=reader, clause_field_criteria=criteria[target.file_version_id])
        if target.file_version_id in unavailable_sources and any(row["status"] != "ERR" or row["suggestions"] != "checker_input_unavailable" or row.get("evidence") for row in checked["findings"]):
            raise AuditRunError("audit_output_unavailable_source")
        if target.file_version_id not in unavailable_sources and any(set(row["evidence_file_version_ids"]) & unavailable_sources for row in checked["findings"]):
            raise AuditRunError("audit_output_unavailable_source")
        findings.extend(checked["findings"])
        coverage.extend(checked["coverage"])
    if result.get("coverage") != coverage:
        raise AuditRunError("audit_output_coverage_mismatch")
    return {**result, "findings": findings}


def run_audit_process(
    snapshot: ExecutionSnapshot,
    sources: Mapping[str, bytes],
    programs: Mapping[str, Mapping[str, bytes]],
    *,
    timeout: float = 600,
    clause_timeout: float = 120,
    cancelled: Callable[[], bool] = lambda: False,
    model_grant: dict[str, str] | None = None,
    allow_model_tools: bool = True,
    unavailable_sources: frozenset[str] = frozenset(),
    recover_gaps: bool = False,
) -> dict[str, Any]:
    """Local test harness only; production must use the existing ContainerRuntime.

    This helper is not a deployment or security boundary. Never retry an
    interrupted/non-idempotent guest.
    """
    if not math.isfinite(timeout) or not math.isfinite(clause_timeout) or timeout <= 0 or clause_timeout <= 0:
        raise ValueError("invalid_audit_timeout")
    snapshot.validate_sources(sources, unavailable=unavailable_sources)
    if cancelled():
        raise AuditRunError("audit_cancelled")
    if model_grant is not None:
        from agent.execution.guest_model import ModelGrant

        if not ModelGrant.model_validate(model_grant).matches(snapshot.model_identity):
            raise AuditRunError("audit_model_identity_mismatch")
    with tempfile.TemporaryDirectory(prefix="ppap-audit-run-") as work, verification_runtime():
        root = Path(work)
        audit_at = datetime.now()
        payload = {
            "audit_at": audit_at.isoformat(),
            "snapshot": snapshot.to_dict(),
            "sources": {key: base64.b64encode(value).decode() for key, value in sources.items()},
            "programs": {key: {name: base64.b64encode(data).decode() for name, data in files.items()} for key, files in programs.items()},
            "clause_timeout": clause_timeout,
            "allow_model_tools": allow_model_tools,
            "unavailable_sources": sorted(unavailable_sources),
            "recover_gaps": recover_gaps,
        }
        request = root / "input.json"
        request.write_text(json.dumps(payload), encoding="utf-8")
        request.chmod(0o400)
        grant = root / "grant.json"
        grant.write_text(json.dumps(model_grant), encoding="utf-8")
        grant.chmod(0o400)
        output = root / "output.json"
        env = {key: value for key, value in os.environ.items() if key in {"PATH", "LANG", "LC_ALL", "VIRTUAL_ENV"}}
        env.update(HOME=work, TMPDIR=work, PYTHONDONTWRITEBYTECODE="1")
        process = subprocess.Popen(
            [sys.executable, "-m", "agent.execution.audit_runtime", str(request), str(output), str(grant)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        deadline = time.monotonic() + timeout
        try:
            while process.poll() is None:
                if cancelled():
                    raise AuditRunError("audit_cancelled_external_usage_unknown")
                if time.monotonic() >= deadline:
                    raise AuditRunError("audit_timeout_external_usage_unknown")
                time.sleep(0.02)
            if process.returncode != 0 or not output.is_file():
                raise AuditRunError("audit_guest_failed_external_usage_unknown")
            if output.stat().st_size > MAX_RESULT_BYTES:
                raise AuditRunError("audit_result_too_large")
            if cancelled():
                raise AuditRunError("audit_cancelled")
            from agent.deep_review import OriginalReader

            return _validate_output(
                snapshot,
                json.loads(output.read_bytes()),
                reader=OriginalReader(snapshot, sources, root, audit_at=audit_at),
                criteria=_host_criteria(snapshot, programs, audit_at),
                unavailable_sources=unavailable_sources,
            )
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def _main() -> None:
    request, output, credentials = map(Path, sys.argv[1:])
    payload = json.loads(request.read_bytes())
    grant = json.loads(credentials.read_bytes())
    # A missing grant must not use environment or deployment credentials.
    # Provider keys are never accepted by this entry.
    from documents.model_access import model_access_scope

    from agent.execution.guest_model import ModelGrant

    snapshot = ExecutionSnapshot.from_dict(payload["snapshot"])
    scope = model_access_scope(None)
    if grant is not None:
        from urllib.parse import urlsplit

        selected = ModelGrant.model_validate(grant)
        endpoint = urlsplit(selected.base_url)
        if endpoint.hostname not in {"127.0.0.1", "localhost", "::1"} or endpoint.scheme != "http":
            raise AuditRunError("invalid_execution_grant_endpoint")
        if not selected.matches(snapshot.model_identity):
            raise AuditRunError("audit_model_identity_mismatch")
        scope = selected.access_scope()
    with scope:
        result = run_audit(
            snapshot,
            {key: base64.b64decode(value, validate=True) for key, value in payload["sources"].items()},
            {key: {name: base64.b64decode(data, validate=True) for name, data in files.items()} for key, files in payload["programs"].items()},
            audit_at=datetime.fromisoformat(payload["audit_at"]),
            clause_timeout=payload["clause_timeout"],
            runtime=CheckerRuntime(allow_model_tools=payload.get("allow_model_tools", True)),
            unavailable_sources=frozenset(payload.get("unavailable_sources", ())),
            recover_gaps=bool(payload.get("recover_gaps", False)),
        )
    output.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    _main()
