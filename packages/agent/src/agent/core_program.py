"""Whole-round manifest for the existing low-privilege ContainerRuntime guest; each file is a task within it.

No command, host path, provider credential, or unsigned program comes from RPC.
The controller resolves the immutable Suite and stages a bounded flat directory.
"""

from __future__ import annotations

import contextlib
import json
import tempfile
import threading
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from audit.checker_core import ExecutionSnapshot, checker_digest
from audit.policy import DEEP_REVIEW_CONCURRENCY_RANGE, DEEP_REVIEW_SECONDS_RANGE
from audit.protocol import ControllerFault
from pydantic import BaseModel, ConfigDict, Field

from agent.client import DeepError
from agent.execution.budget import DEEP_TOTAL_SECONDS, MAX_INPUT_FILES, MAX_ORIGINAL_BYTES, MAX_STAGED_FILES, REVIEW_CONCURRENCY, TASK_SECONDS
from agent.execution.checkpoints import Checkpoints, GuestSteps
from agent.execution.secure_files import OriginalFiles, read_json, read_regular
from agent.run import ExecutionContext

MAX_MANIFEST = 4 * 1024 * 1024
MAX_BUNDLE = 16 * 1024 * 1024
AnalysisMode = Literal["standard", "deep"]
FAULTS = {
    "INPUT_INTEGRITY_ERROR": "deep_integrity_mismatch",
    "PARSER_LIMIT": "deep_parser_limit",
    "MODEL_TIMEOUT": "deep_timeout",
    "MODEL_PROTOCOL_ERROR": "deep_model_protocol",
    "OUTPUT_VALIDATION_ERROR": "deep_output_invalid",
    "EVIDENCE_VALIDATION_ERROR": "deep_output_invalid",
    "RESOURCE_LIMIT": "deep_budget_exhausted",
    "CANCELLED": "deep_cancelled",
    "ISOLATION_UNAVAILABLE": "deep_runtime_unavailable",
    "CONTROLLER_UNAVAILABLE": "deep_runtime_unavailable",
}


class AuditJobSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["execute-audit"] = "execute-audit"
    execution_id: UUID
    input_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    executor_revision: str = Field(min_length=1)
    analysis_mode: AnalysisMode = "standard"
    allow_model_calls: bool = True
    unavailable_sources: tuple[str, ...] = ()
    # Tasks in the round: each file checked, and in deep mode each file reviewed. The host renews time for at most these.
    tasks: int = Field(default=1, ge=1, le=1024)
    clauses: dict[str, int] = Field(default_factory=dict)
    # One file's deep review time, from the host's configuration; the guest has no configuration of its own.
    review_seconds: int = Field(default=DEEP_TOTAL_SECONDS, ge=DEEP_REVIEW_SECONDS_RANGE[0], le=DEEP_REVIEW_SECONDS_RANGE[1])
    # How many files it reviews side by side, from the host's configuration as well.
    review_concurrency: int = Field(default=REVIEW_CONCURRENCY, ge=DEEP_REVIEW_CONCURRENCY_RANGE[0], le=DEEP_REVIEW_CONCURRENCY_RANGE[1])

    @classmethod
    def from_snapshot(
        cls,
        snapshot: ExecutionSnapshot,
        allow_model_calls: bool = True,
        unavailable_sources: frozenset[str] = frozenset(),
        analysis_mode: AnalysisMode = "standard",
        review_seconds: int = DEEP_TOTAL_SECONDS,
        review_concurrency: int = REVIEW_CONCURRENCY,
    ) -> AuditJobSpec:
        unavailable = tuple(sorted(unavailable_sources))
        # A restored object cannot replay the outcome of an unavailable attempt.
        availability = ":" + json.dumps(unavailable, separators=(",", ":")) if unavailable else ""
        # The mode is part of the identity; standard ids are unchanged from before deep mode returned.
        return cls(
            execution_id=uuid5(NAMESPACE_URL, "ppap-audit:" + analysis_mode + ":" + str(allow_model_calls) + ":" + snapshot.input_digest + availability),
            input_digest=snapshot.input_digest,
            executor_revision=snapshot.runtime_revision,
            analysis_mode=analysis_mode,
            allow_model_calls=allow_model_calls,
            unavailable_sources=unavailable,
            tasks=len(snapshot.targets) * (2 if analysis_mode == "deep" else 1),
            clauses={target.file_version_id: len(target.binding.entrypoints) for target in snapshot.targets},
            review_seconds=review_seconds,
            review_concurrency=review_concurrency,
        )


def write_audit_manifest(
    inputs: Path,
    snapshot: ExecutionSnapshot,
    sources: Mapping[str, bytes],
    programs: dict[str, dict[str, bytes]],
    *,
    audit_at: datetime | None = None,
    analysis_mode: AnalysisMode = "standard",
    allow_model_calls: bool = True,
    unavailable_sources: frozenset[str] = frozenset(),
) -> AuditJobSpec:
    snapshot.validate_sources(sources, unavailable=unavailable_sources)
    expected = {target.binding.checker_digest for target in snapshot.targets}
    if set(programs) != expected or any(checker_digest(files) != digest for digest, files in programs.items()):
        raise ValueError("checker_program_digest_mismatch")
    if len(sources) > MAX_INPUT_FILES or 1 + len(sources) + sum(len(files) for files in programs.values()) > MAX_STAGED_FILES:
        raise ValueError("audit_input_limit")
    staged = sources.names if isinstance(sources, OriginalFiles) and sources.staging == inputs else None
    if staged is None:
        inputs.mkdir()
    source_paths: dict[str, str] = {}
    program_paths: dict[str, dict[str, str]] = {}

    def stage(name: str, body: bytes) -> None:
        if len(body) > MAX_ORIGINAL_BYTES:
            raise ValueError("audit_input_limit")
        (inputs / name).write_bytes(body)

    for index, identity in enumerate(sorted(sources)):
        if staged is not None:
            source_paths[identity] = staged[identity].name
            continue
        name = f"source-{index}.bin"
        stage(name, sources[identity])
        source_paths[identity] = name
    for index, (digest, files) in enumerate(sorted(programs.items())):
        if set(files) != {"checker.py"}:
            raise ValueError("invalid_checker_program_files")
        program_paths[digest] = {}
        for name, body in sorted(files.items()):
            program_name = f"program-{index}-{name}"
            stage(program_name, body)
            program_paths[digest][name] = program_name
    from agent.execution import budget

    job = AuditJobSpec.from_snapshot(snapshot, allow_model_calls, unavailable_sources, analysis_mode, review_concurrency=budget.REVIEW_CONCURRENCY)
    raw = json.dumps(
        {
            "operation": "execute-audit",
            "audit_at": (audit_at or datetime.now()).isoformat(),
            "spec": job.model_dump(mode="json"),
            "snapshot": snapshot.to_dict(),
            "source_paths": source_paths,
            "program_paths": program_paths,
        },
        ensure_ascii=False,
    ).encode()
    if len(raw) > MAX_MANIFEST:
        raise ValueError("audit_manifest_limit")
    stage("manifest.json", raw)
    return job


def _read_staged(inputs: Path, name: object, remaining: int) -> bytes:
    if not isinstance(name, str) or "/" in name or "\\" in name or name in {"", ".", ".."}:
        raise ValueError("audit_manifest_path_invalid")
    return read_regular(inputs, (name,), remaining)


def run_audit_manifest(inputs: Path, work: Path, credentials: Path) -> None:
    """Called only by the existing guest entrypoint, after UID/capability drop."""
    from documents.model_access import model_access_scope

    from agent.execution.audit_runtime import run_audit
    from agent.execution.checker_runtime import CheckerRuntime
    from agent.execution.guest_model import ModelGrant

    manifest = read_json(inputs, ("manifest.json",), MAX_MANIFEST)
    if set(manifest) != {"operation", "audit_at", "spec", "snapshot", "source_paths", "program_paths"} or manifest["operation"] != "execute-audit":
        raise ValueError("audit_manifest_invalid")
    snapshot = ExecutionSnapshot.from_dict(manifest["snapshot"])
    job = AuditJobSpec.model_validate(manifest["spec"])
    unavailable = frozenset(job.unavailable_sources)
    if job != AuditJobSpec.from_snapshot(snapshot, job.allow_model_calls, unavailable, job.analysis_mode, job.review_seconds, job.review_concurrency):
        raise ValueError("audit_manifest_identity_mismatch")
    if len(manifest["source_paths"]) > MAX_INPUT_FILES:
        raise ValueError("audit_input_limit")
    names = {}
    for key, name in manifest["source_paths"].items():
        if not isinstance(name, str) or Path(name).name != name or name in {"", ".", ".."}:
            raise ValueError("audit_manifest_path_invalid")
        names[key] = inputs / name
    sources = OriginalFiles(names, staging=inputs)
    programs = {key: {name: _read_staged(inputs, path, MAX_ORIGINAL_BYTES) for name, path in paths.items()} for key, paths in manifest["program_paths"].items()}
    grant = None
    if job.allow_model_calls:
        grant = ModelGrant.model_validate(read_json(credentials, ("model.json",), 16384))
        # A temporary local capability is the only model credential the guest sees.
        from urllib.parse import urlsplit

        endpoint = urlsplit(grant.base_url)
        if endpoint.scheme != "http" or endpoint.hostname not in {"127.0.0.1", "localhost", "::1"} or endpoint.username or endpoint.password or not grant.matches(snapshot.model_identity):
            raise ValueError("audit_model_grant_mismatch")
    snapshot.validate_sources(sources, unavailable=unavailable)
    # Each file is a task, checked and then (in deep mode) reviewed; the round's context is shared by all of them.
    from agent.execution.isolation.progress import Progress

    tasks = job.tasks
    done = 0
    progress_lock = threading.Lock()
    steps = GuestSteps(grant.base_url, grant.token) if grant is not None and grant.checkpoints else None

    def report(stage: Literal["check", "review"], index: int, *, ended: bool = False, clauses: int | None = None) -> None:
        nonlocal done
        with progress_lock:
            if ended:
                done += 1
            target = snapshot.targets[index].file_version_id
            _write_progress(work, Progress(phase="checking", completed_count=done, total_count=tasks, stage=stage, target=target, ended=ended, completed_clauses=clauses))

    with grant.access_scope() if grant is not None else model_access_scope(None), grant.record_calls() if grant is not None else contextlib.nullcontext():
        # The validated Suite programs always run first; deep review only reads their results.
        result = run_audit(
            snapshot,
            sources,
            programs,
            audit_at=datetime.fromisoformat(manifest["audit_at"]),
            runtime=CheckerRuntime(
                allow_model_tools=job.allow_model_calls,
                inference_slots=job.review_concurrency,
                on_read_estimate=lambda seconds: _write_progress(work, Progress(phase="checking", read_seconds_left=seconds)),
            ),
            unavailable_sources=unavailable,
            recover_gaps=job.analysis_mode == "standard" and job.allow_model_calls and grant is not None,
            on_task=lambda index: report("check", index),
            on_finished=lambda index: report("check", index, ended=True),
            on_clause=lambda index, count: report("check", index, clauses=count),
            steps=steps,
        )
    deep = None
    if job.analysis_mode == "deep" and grant is None:
        # Without a model no file can be reviewed; each keeps its program result.
        deep = {target.file_version_id: {"state": "degraded", "reason": "deep_review_failed"} for target in snapshot.targets}
    elif job.analysis_mode == "deep":
        assert grant is not None
        from agent.deep_review import review_targets
        from agent.execution.activity import ACTIVITY_FILE, shown_names
        from agent.execution.guest_model import PiRunner

        originals = shown_names(item.filename for item in snapshot.inputs)

        def runner_for(target: str) -> PiRunner:
            runner = PiRunner(grant.model_dump(mode="json"))
            # Live steps for viewers, each naming its file; the Controller forwards them and nothing stores them.
            runner.activity, runner.activity_target, runner.activity_originals = work / ACTIVITY_FILE, target, originals
            return runner

        deep = review_targets(
            snapshot,
            sources,
            programs,
            result["findings"],
            runner_for=runner_for,
            audit_at=datetime.fromisoformat(manifest["audit_at"]),
            work=work / "deep-review",
            unavailable=unavailable,
            review_seconds=job.review_seconds,
            concurrency=job.review_concurrency,
            on_task=lambda index: report("review", index),
            on_finished=lambda index: report("review", index, ended=True),
            steps=steps,
        )
    _write_progress(work, Progress(phase="validating", completed_count=tasks, total_count=tasks))
    payload = {
        **result,
        "operation": "execute-audit",
        "execution_id": str(job.execution_id),
        "executor_revision": snapshot.runtime_revision,
        "accepted_input_digest": snapshot.input_digest,
    }
    if deep is not None:
        payload["deep_reviews"] = deep
    encoded = json.dumps(payload, ensure_ascii=False).encode()
    if len(encoded) > MAX_BUNDLE:
        raise ValueError("audit_output_limit")
    (work / "result").mkdir(parents=True, exist_ok=True)
    (work / "result" / "bundle.json").write_bytes(encoded)


def _write_progress(work: Path, progress: Any) -> None:
    """The guest's only liveness signal: the host gives every new task its own time. Appended, never rewritten."""
    from agent.execution.isolation.progress import PROGRESS_FILE

    work.mkdir(parents=True, exist_ok=True)
    with (work / PROGRESS_FILE).open("a", encoding="utf-8") as stream:
        stream.write(progress.model_dump_json(exclude_none=True) + "\n")


class CoreRuntime:
    """Trusted host adapter: resolve immutable content, then run one audit guest for the round."""

    def __init__(self, runtime: Any, snapshot_for_request, suite_for_revision, *, objects=None, checkpoints: Checkpoints | None = None) -> None:
        self.runtime, self.snapshot_for_request, self.suite_for_revision = runtime, snapshot_for_request, suite_for_revision
        self.objects = objects
        self.checkpoints = checkpoints

    def ready(self, operation: str = "audit") -> bool:
        return self.runtime.ready(operation)

    def execute_snapshot(
        self,
        snapshot: ExecutionSnapshot,
        sources: Mapping[str, bytes],
        programs: dict[str, dict[str, bytes]],
        context: ExecutionContext,
        *,
        analysis_mode: AnalysisMode = "standard",
        allow_model_calls: bool = True,
    ) -> tuple[dict, dict[str, dict[str, str]] | None, dict[tuple[str, str], dict]]:
        """One guest run. Returns the validated (and, in deep mode, reviewed) result, per-target deep states and clause review records."""
        from agent.deep_review import OriginalReader, merge_reviews
        from agent.execution.audit_runtime import _host_criteria, _validate_output
        from agent.execution.checker_runtime import verification_runtime

        context.raise_if_cancelled()
        with tempfile.TemporaryDirectory(prefix="ppap-core-host-") as root_name, verification_runtime():
            root = Path(root_name)
            work, inputs = root / "work", root / "inputs"
            if isinstance(sources, OriginalFiles) and sources.staging:
                inputs = sources.staging
            work.mkdir()
            identity = AuditJobSpec.from_snapshot(snapshot, allow_model_calls, context.unavailable_sources, analysis_mode)
            audit_at = self.checkpoints.begin(identity.execution_id) if self.checkpoints else datetime.now()
            criteria = _host_criteria(snapshot, programs, audit_at)
            job = write_audit_manifest(
                inputs, snapshot, sources, programs, audit_at=audit_at, analysis_mode=analysis_mode, allow_model_calls=allow_model_calls, unavailable_sources=context.unavailable_sources
            )
            # Each task the guest reports is forwarded, so the Worker sees the round moving.
            live: dict[str, Any] = {
                "on_progress": lambda progress: context.progress(progress.model_dump(include={"phase", "completed_count", "total_count", "stage", "target", "ended"}, exclude_none=True))
            }
            if analysis_mode == "deep":
                # Only a deep review has live steps to show.
                live["on_activity"] = context.activity
            try:
                # The runtime gives the first task, and each task the guest reports after it, TASK_SECONDS.
                self.runtime.run(job, inputs, work, time.monotonic() + TASK_SECONDS, context.cancelled, **live)
                result = read_json(work, ("result", "bundle.json"), MAX_BUNDLE)
            except ControllerFault as exc:
                # A failed paid operation is not automatically repeated: the
                # existing runtime journal and attempt marker own reconciliation.
                raise DeepError(FAULTS.get(exc.code, "deep_execution_failed")) from exc
            if result.get("execution_id") != str(job.execution_id) or result.get("executor_revision") != snapshot.runtime_revision or result.get("operation") != "execute-audit":
                raise DeepError("deep_output_identity_mismatch")
            context.raise_if_cancelled()
            if result.get("accepted_input_digest") != snapshot.input_digest:
                raise DeepError("deep_output_identity_mismatch")
            raw_deep = result.pop("deep_reviews", None)
            if (analysis_mode == "standard") != (raw_deep is None):
                raise DeepError("deep_output_invalid")
            # The program result is validated exactly as in a standard audit, then checked corrections apply.
            reader = OriginalReader(snapshot, sources, root, audit_at=audit_at)
            validated = _validate_output(snapshot, result, reader=reader, criteria=criteria, unavailable_sources=context.unavailable_sources)
            if raw_deep is None:
                return validated, None, {}
            try:
                return merge_reviews(snapshot, validated, raw_deep, reader, criteria=criteria)
            except ValueError as exc:
                raise DeepError("deep_output_invalid") from exc

    def execute(self, spec, files: Mapping[str, bytes], *, context: ExecutionContext):
        from agent.core_result import core_response

        snapshot = self.snapshot_for_request(spec)
        if (
            snapshot is None
            or snapshot.input_digest != spec.checker_snapshot_digest
            or snapshot.tenant_id != spec.tenant_id
            or snapshot.round_id != spec.round_id
            or snapshot.runtime_revision != spec.executor_revision
            or snapshot.initiating_user_id != spec.initiating_user_id
            or snapshot.model_identity != spec.model_identity
        ):
            raise DeepError("deep_input_unauthorized")
        programs: dict[str, dict[str, bytes]] = {}
        for target in snapshot.targets:
            suite = self.suite_for_revision(target.suite_revision_id, snapshot.tenant_id)
            if suite.revision.resolved_digest != target.suite_digest:
                raise DeepError("deep_integrity_mismatch")
            code = {name: body for name, body in suite.files.items() if name == "checker.py"}
            if checker_digest(code) != target.binding.checker_digest:
                raise DeepError("deep_integrity_mismatch")
            programs[target.binding.checker_digest] = code
        context.progress({"phase": "checking"})
        analysis_mode: AnalysisMode = "deep" if spec.analysis_mode == "deep" else "standard"
        result, deep, reviews = self.execute_snapshot(snapshot, files, programs, context, analysis_mode=analysis_mode)
        context.progress({"phase": "validating"})
        return core_response(spec, snapshot, result, deep=deep, reviews=reviews)
