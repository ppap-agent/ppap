"""One accepted audit, one guest process, explicit frozen clause entrypoints.

This is process/lifecycle isolation, not a hostile-code security sandbox. Object
and tenant authorization belong to the host accepting the ExecutionSnapshot.
"""

from __future__ import annotations

import base64
import contextlib
import importlib.util
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Any
from uuid import uuid4

from audit.checker_core import ExecutionSnapshot, FrozenTarget, checker_digest, clause_ids, validate_results
from audit.clauses import Clause
from audit.contracts import AuditInput, AuditResultItem, EvidenceDiagnostic, EvidenceSource, ExecutionDiagnostic, GroupContextInput, RuleInput, UnavailableSourceError, proof_result_fields
from audit.engine.rule_engine.context import ReadAbort
from audit.engine.runtime import bind_clause_deadline, bind_runtime
from audit.evidence import resolve
from audit.models import ExcelCell, ExcelRange, FileSpan, Locator, PdfBlock, PdfCell, PdfPage
from audit.proofs import ClauseProof, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated
from documents.original import Original
from documents.table.address import col_number

from agent.execution.checker_runtime import CheckerRuntime

MAX_RESULT_BYTES = 16 * 1024 * 1024


class AuditRunError(RuntimeError):
    """A failed or interrupted run has no publishable partial success."""


class ClauseTimeout(BaseException):
    """Escape legacy catch-all Exception fallbacks without retrying a check."""


@dataclass
class CheckerContext:
    snapshot: ExecutionSnapshot
    target: FrozenTarget
    clause_id: str
    audit_file: AuditInput
    rule: RuleInput
    group_context: GroupContextInput
    sources: Mapping[str, bytes]
    paths: Mapping[str, Path]
    runtime: CheckerRuntime
    cache: dict[Any, Any]
    on_close: Callable[[Any], None]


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
        # The same limit, readable by the clause: a model read sized to what is left, or not started.
        with bind_clause_deadline(seconds):
            yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def _load_program(files: Mapping[str, bytes], directory: Path) -> tuple[dict[str, ModuleType], dict[str, ModuleType | None]]:
    if set(files) != {"checker.py"}:
        raise AuditRunError("invalid_checker_program_files")
    directory.mkdir()
    (directory / "checker.py").write_bytes(files["checker.py"])
    modules: dict[str, ModuleType] = {}
    saved: dict[str, ModuleType | None] = {stem: sys.modules.pop(stem, None) for stem in ("resources", "checker")}
    try:
        spec = importlib.util.spec_from_file_location(f"ppap_suite_{uuid4().hex}", directory / "checker.py")
        assert spec is not None
        module = importlib.util.module_from_spec(spec)
        saved[spec.name] = sys.modules.get(spec.name)
        sys.modules[spec.name] = module
        sys.modules["checker"] = module
        exec(compile(files["checker.py"], str(directory / "checker.py"), "exec"), module.__dict__)
        modules["checker"] = module
        return modules, saved
    except BaseException:
        _restore_modules(saved)
        raise


def _restore_modules(saved: Mapping[str, ModuleType | None]) -> None:
    for name, module in saved.items():
        if module is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = module


def _activate_modules(modules: Mapping[str, ModuleType]) -> dict[str, ModuleType | None]:
    saved = {stem: sys.modules.pop(stem, None) for stem in ("resources", "checker")}
    for stem, module in modules.items():
        saved[module.__name__] = sys.modules.get(module.__name__)
        sys.modules[stem] = sys.modules[module.__name__] = module
    return saved


def _error(clause_id: str, status: str, code: str) -> AuditResultItem:
    return AuditResultItem(
        classification="规则审核",
        item=clause_id,
        priority="P0",
        status=status,
        suggestions=code,
        clause_id=clause_id,
        diagnostic_points=(ExecutionDiagnostic(kind="execution_failed", point_id="execution"),) if status == "ERR" else (),
    )


def _unable_item(clause_id: str, source_format: str, point_id: str, scope_label: str, reason: str) -> AuditResultItem:
    proof = ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id=point_id, scope_label=scope_label, reason=reason)),))
    return AuditResultItem.model_validate(
        {"classification": "规则审核", "item": clause_id, "priority": "P0", "clause_id": clause_id, **proof_result_fields(proof, source_format=source_format, clause_id=clause_id)}
    )


def _ng_file_item(clause_id: str, file_version_id: str, source_format: str, rule_quote: str, message: str) -> AuditResultItem:
    file_source = EvidenceSource(file_version_id=file_version_id, kind="structure", locator=FileSpan(), excerpt="")
    defect = ScopeDefect(
        point_id="missing-structure",
        scope=ReadScope(total=1, checked=1),
        requirement="原件须包含条款要求的结构与字段",
        observation=message,
        rule_quote=rule_quote,
        sources=(file_source,),
    )
    proof = ClauseProof(outcomes=(Violated(defect=defect),))
    return AuditResultItem.model_validate(
        {"classification": "规则审核", "item": clause_id, "priority": "P0", "clause_id": clause_id, **proof_result_fields(proof, source_format=source_format, clause_id=clause_id)}
    )


def _page_locator(source: EvidenceSource, paths: Mapping[str, Path], pages: dict[str, list[tuple[float, float]]]) -> bool:
    """Verify a cited PDF page and any explicit bounds against the frozen file."""
    import fitz

    locator = source.locator
    if not isinstance(locator, (PdfPage, PdfBlock, PdfCell)):
        return True
    version = source.file_version_id
    path = paths.get(version)
    if path is None or path.suffix.lower() != ".pdf":
        return False
    if version not in pages:
        sizes: list[tuple[float, float]] = []
        try:
            with fitz.open(path) as document:
                for each in document:
                    each.set_rotation(0)
                    sizes.append((each.rect.width, each.rect.height))
        except Exception:
            sizes = []
        pages[version] = sizes
    if not 1 <= locator.page <= len(pages[version]):
        return False
    if not isinstance(locator, PdfPage) or locator.region is None:
        return True
    width, height = pages[version][locator.page - 1]
    left, top, right, bottom = locator.region
    return 0 <= (0 if left is None else left) < (width if right is None else right) <= width and 0 <= (0 if top is None else top) < (height if bottom is None else bottom) <= height


def _proof_text_reader(paths: Mapping[str, Path]) -> Callable[[str, Locator], str | None]:
    import fitz

    @cache
    def structure(version: str) -> dict[str, Any] | None:
        path = paths.get(version)
        if path is not None:
            try:
                return Original(version, path).snapshot
            except Exception:
                # An unavailable original cannot verify a structural citation.
                return None
        return None

    def _coord(address: str) -> tuple[int, int]:
        letters = "".join(ch for ch in address if ch.isalpha())
        digits = address[len(letters) :]
        return int(digits), col_number(letters)

    def read(version: str, locator: Locator) -> str | None:
        original = structure(version)
        if original is None:
            return None
        if isinstance(locator, PdfPage):
            pages = original.get("pages", [])
            if locator.page > len(pages):
                return None
            if locator.region is None:
                return pages[locator.page - 1]["text"]
            with fitz.open(paths[version]) as document:
                page = document[locator.page - 1]
                page.set_rotation(0)
                left, top, right, bottom = locator.region
                rect = fitz.Rect(0 if left is None else left, 0 if top is None else top, page.rect.width if right is None else right, page.rect.height if bottom is None else bottom)
                if rect.is_empty or not page.rect.contains(rect):
                    return None
                return page.get_text(clip=rect)
        if isinstance(locator, (ExcelCell, ExcelRange)) and original["source"]["format"] in {".xlsx", ".xlsm", ".xls"}:
            tables = [table for table in original.get("tables", []) if table["id"] == locator.sheet]
            if len(tables) != 1:
                return None
            table = tables[0]
            max_rows, max_cols = max(1, int(table["rows"])), max(1, int(table["cols"]))
            if isinstance(locator, ExcelCell):
                row, col = _coord(locator.cell)
                if (row > table["rows"] or col > table["cols"]) and row <= max_rows + 1 and col <= max_cols + 1:
                    if any(visual.get("placement") == "sheet" for visual in table.get("visual_evidence", ())):
                        return None
                    return ""
            else:
                r1, c1 = _coord(locator.start)
                r2, c2 = _coord(locator.end)
                if r1 <= r2 <= max_rows and c1 <= c2 <= max_cols and (r2 - r1 + 1) * (c2 - c1 + 1) > 4096:
                    return "\0"
        observed = resolve(original, locator)
        return "\n".join(observed.values) if observed.known else None

    return read


def _evidence_references(result: AuditResultItem, target_id: str, paths: Mapping[str, Path] | None = None, pages: dict[str, list[tuple[float, float]]] | None = None) -> dict[str, Any]:
    if result.proof is not None:
        # The proof verifier derives all evidence references from the proof.
        return result.model_dump(mode="json")
    versions = {target_id}
    for point in result.diagnostic_points:
        versions.update(getattr(point, "checked_versions", ()))
    evidence = result.evidence
    if evidence is not None:
        if paths is not None:
            page_sizes = pages if pages is not None else {}
            sources = tuple(source for source in evidence.sources if _page_locator(source, paths, page_sizes))
            if len(sources) != len(evidence.sources):
                diagnostic = EvidenceDiagnostic(code="unlocated_pdf_observation", stage="structure", severity="error", message="PDF 读取未能定位到原件位置。", blocks_pass=True)
                evidence = evidence.model_copy(update={"sources": sources, "diagnostics": (*evidence.diagnostics, diagnostic)})
                result = result.model_copy(update={"evidence": evidence})
                if result.status == "PASS":
                    result = result.model_copy(update={"status": "UNABLE", "suggestions": diagnostic.message})
        versions.update(source.file_version_id for source in evidence.sources)
    return {**result.model_dump(mode="json"), "evidence_file_version_ids": sorted(versions)}


def run_audit(
    snapshot: ExecutionSnapshot,
    sources: Mapping[str, bytes],
    programs: Mapping[str, Mapping[str, bytes]],
    *,
    runtime: CheckerRuntime | None = None,
    clause_timeout: float = 120,
    unavailable_sources: frozenset[str] = frozenset(),
    target_seconds: float | None = None,
    on_task: Callable[[int], None] = lambda _index: None,
) -> dict[str, Any]:
    """Execute in the caller's guest; never spawn per target or per clause.

    Every target shares the round's context (parsed originals, model observations). ``target_seconds``
    bounds each target on its own: a clause it cannot start in time is a technical error, never a verdict.
    ``on_task(index)`` reports each target as it starts.
    """
    if not math.isfinite(clause_timeout) or clause_timeout <= 0:
        raise ValueError("invalid_clause_timeout")
    snapshot.validate_sources(sources, unavailable=unavailable_sources)
    expected = {target.binding.checker_digest for target in snapshot.targets}
    if set(programs) != expected or any(checker_digest(files) != digest for digest, files in programs.items()):
        raise AuditRunError("checker_program_digest_mismatch")
    runtime = runtime or CheckerRuntime(allow_model_tools=True)
    cache: dict[Any, Any] = {}
    loaded_programs: dict[str, dict[str, ModuleType]] = {}
    closeables: list[Any] = []
    page_sizes: dict[str, list[tuple[float, float]]] = {}
    findings: list[dict[str, Any]] = []
    coverage: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="ppap-audit-guest-") as work:
        root = Path(work)
        paths: dict[str, Path] = {}
        audits: dict[str, AuditInput] = {}
        # A target's Suite revision replaces the rule its input carried.
        frozen = [(source.file_version_id, source.rule_revision_id, source.to_dict()) for source in snapshot.inputs if source.rules is not None]
        frozen += [(target.file_version_id, target.suite_revision_id, target.to_dict()) for target in snapshot.targets]
        rules = {file_id: RuleInput.of(data["rules"], rule_id=revision_id, appendix=data["appendix"]) for file_id, revision_id, data in frozen}
        for index, source in enumerate(snapshot.inputs):
            if source.file_version_id in unavailable_sources:
                continue
            # Display names never become writable paths or lookup authority.
            path = root / f"source-{index}{Path(source.filename).suffix.lower()}"
            path.write_bytes(sources[source.file_version_id])
            path.chmod(0o400)
            paths[source.file_version_id] = path
            audits[source.file_version_id] = AuditInput(
                audit_id=source.file_version_id,
                file_url=str(path),
                project_id=source.project_id,
                customer=source.customer,
                model=source.model,
                part=source.part,
                file_metadata={"file_version_id": source.file_version_id, "sha256": source.sha256, "role": source.role, "original_filename": source.filename},
            )
        text_reader = _proof_text_reader(paths)
        by_type: dict[str, list[AuditInput]] = {}
        for source in snapshot.inputs:
            if source.document_type and source.file_version_id in audits:
                by_type.setdefault(source.document_type, []).append(audits[source.file_version_id])
        group = GroupContextInput(
            task_group_id=snapshot.round_id,
            by_audit_id=audits,
            by_doc_type=by_type,
            rules_by_id=rules,
            unavailable_files={source.file_version_id: source.document_type for source in snapshot.inputs if source.file_version_id in unavailable_sources},
        )
        try:
            from audit.usage import get_token_tracker, track_model_usage
            from documents.model_access import ModelUnavailable, model_access_scope, model_access_scoped
            from documents.model_calls import model_call_scope

            tracker = get_token_tracker()
            previous_request = tracker.get_current_request_id()
            request_id = tracker.start_request_tracking()
            model_scope = contextlib.nullcontext() if model_access_scoped() else model_access_scope(None)
            with model_scope, bind_runtime(runtime), track_model_usage():
                for index, target in enumerate(snapshot.targets):
                    on_task(index)
                    target_deadline = time.monotonic() + target_seconds if target_seconds is not None else math.inf
                    # Readable copies of scanned pages are prepared once per round, outside any file's time.
                    paused = runtime.paused_seconds
                    if target.file_version_id in unavailable_sources:
                        results = [_evidence_references(_error(clause, "ERR", "checker_input_unavailable"), target.file_version_id) for clause in target.binding.entrypoints]
                        validated = validate_results(results, target=target, inputs=snapshot.inputs)
                        findings.extend(validated["findings"])
                        coverage.extend(validated["coverage"])
                        continue
                    if not target.binding.entrypoints:
                        # An unverified starter may contain arbitrary code but
                        # authorizes no execution, including import side effects.
                        validated = validate_results([], target=target, inputs=snapshot.inputs)
                        coverage.extend(validated["coverage"])
                        continue
                    digest = target.binding.checker_digest
                    if digest in loaded_programs:
                        modules = loaded_programs[digest]
                        saved = _activate_modules(modules)
                    else:
                        modules, saved = _load_program(programs[digest], root / f"program-{index}")
                        loaded_programs[digest] = modules
                    try:
                        entrypoints = {}
                        for entrypoint in set(target.binding.entrypoints.values()):
                            name, function = entrypoint.split(":", 1)
                            resolved = getattr(modules.get(name), function, None)
                            if not callable(resolved):
                                raise AuditRunError("checker_entrypoint_missing")
                            if not isinstance(resolved, Clause):
                                raise AuditRunError("checker_invalid_entrypoint")
                            entrypoints[entrypoint] = resolved
                        results = []
                        # Share immutable reads across sibling clauses, but release the document at the target boundary.
                        original = Original(target.file_version_id, paths[target.file_version_id])
                        source_format = paths[target.file_version_id].suffix.lower().lstrip(".")
                        for clause in clause_ids(target.rules):
                            selected_entrypoint = target.binding.entrypoints.get(clause)
                            if selected_entrypoint is None:
                                continue
                            context = CheckerContext(
                                snapshot,
                                target,
                                clause,
                                audits[target.file_version_id],
                                rules[target.file_version_id],
                                group,
                                MappingProxyType(dict(sources)),
                                MappingProxyType(paths),
                                runtime,
                                cache,
                                closeables.append,
                            )
                            remaining = target_deadline + runtime.paused_seconds - paused - time.monotonic()
                            if remaining <= 0:
                                results.append(_evidence_references(_error(clause, "ERR", "checker_target_timeout_external_usage_unknown"), target.file_version_id))
                                continue
                            try:
                                # A model call made here is recorded as serving this file's clause (#360).
                                with _clause_deadline(min(clause_timeout, remaining)), model_call_scope(target=target.file_version_id, clause=clause):
                                    check = entrypoints[selected_entrypoint]
                                    if check.identifier != clause:
                                        raise AuditRunError("checker_clause_binding_mismatch")
                                    rule_row = next(row for row in context.rule.rules if row["id"] == clause)
                                    item = check(original, group, category=rule_row.get("category") or "规则审核", priority=rule_row.get("priority") or "P0")
                                if item is None:
                                    item = _error(clause, "ERR", "checker_missing_result")
                            except ClauseTimeout:
                                item = _error(clause, "ERR", "checker_clause_timeout_external_usage_unknown")
                            except ModelUnavailable:
                                item = _unable_item(clause, source_format, "model-unavailable", "模型服务", "model_unavailable")
                            except UnavailableSourceError:
                                item = _unable_item(clause, source_format, "reference-unavailable", "关联原件", "checker_reference_unavailable")
                            except ReadAbort as exc:
                                if exc.status == "UNABLE":
                                    item = _unable_item(clause, source_format, "read-abort", "原件读取", exc.message)
                                elif exc.status == "NG":
                                    rule_row = next(row for row in context.rule.rules if row["id"] == clause)
                                    quote = str(rule_row.get("rule_to_check") or "").strip() or "条款要求"
                                    item = _ng_file_item(clause, target.file_version_id, source_format, quote, exc.message)
                                else:
                                    item = _error(clause, "ERR", exc.message)
                            except Exception as exc:
                                # Exception messages may contain originals or credentials.
                                item = _error(clause, "ERR", f"checker_failure:{type(exc).__name__}")
                            data = _evidence_references(item, target.file_version_id, paths, page_sizes)
                            returned_clause = data.get("clause_id")
                            if isinstance(returned_clause, str) and returned_clause != clause and returned_clause in target.binding.entrypoints:
                                # A known clause is still not authority for this call.
                                # Drop the misattributed result, not the other clauses.
                                data = _evidence_references(_error(clause, "ERR", "checker_result_clause_mismatch"), target.file_version_id)
                            # Unknown clauses/references still reject the whole contract.
                            results.append(data)
                        validated = validate_results(results, target=target, inputs=snapshot.inputs, text_reader=text_reader)
                        findings.extend(validated["findings"])
                        coverage.extend(validated["coverage"])
                    finally:
                        _restore_modules(saved)
            snapshot.validate_sources({identity: path.read_bytes() for identity, path in paths.items()}, unavailable=unavailable_sources)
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
            for item in reversed(closeables):
                close = getattr(item, "close", None)
                if callable(close):
                    with contextlib.suppress(Exception):
                        close()
            runtime.close()


def _validate_output(snapshot: ExecutionSnapshot, result: dict[str, Any], *, unavailable_sources: frozenset[str] = frozenset()) -> dict[str, Any]:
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
        checked = validate_results(target_items, target=target, inputs=snapshot.inputs)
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
    with tempfile.TemporaryDirectory(prefix="ppap-audit-run-") as work:
        root = Path(work)
        payload = {
            "snapshot": snapshot.to_dict(),
            "sources": {key: base64.b64encode(value).decode() for key, value in sources.items()},
            "programs": {key: {name: base64.b64encode(data).decode() for name, data in files.items()} for key, files in programs.items()},
            "clause_timeout": clause_timeout,
            "allow_model_tools": allow_model_tools,
            "unavailable_sources": sorted(unavailable_sources),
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
            return _validate_output(snapshot, json.loads(output.read_bytes()), unavailable_sources=unavailable_sources)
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
            clause_timeout=payload["clause_timeout"],
            runtime=CheckerRuntime(allow_model_tools=payload.get("allow_model_tools", True)),
            unavailable_sources=frozenset(payload.get("unavailable_sources", ())),
        )
    output.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    _main()
