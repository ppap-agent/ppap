"""Core composition, trusted input binding, and one whole-audit guest protocol.

The runner here is controlled in-process. ContainerRuntime's separate security
suite owns UID/capability/process testing; this does not claim OS isolation.
"""

import hashlib
import json
import uuid
from types import SimpleNamespace

import pytest
from agent.client import DeepError
from agent.core_program import AuditJobSpec, CoreRuntime, run_audit_manifest, write_audit_manifest
from agent.protocol import ExecuteRequest, FrozenFile
from agent.run import Controller, ExecutionContext
from audit.checker_core import ExecutionSnapshot, FrozenInput, FrozenTarget, RuleBinding, checker_digest

pytestmark = pytest.mark.usefixtures("controlled_host")

CODE = b"unread"


def setup(unbound=False):
    programs = {"checker.py": CODE}
    digest = checker_digest(programs)
    sources = {"file-a": b"a", "file-b": b"b", "reference": b"reference"}
    inputs = tuple(FrozenInput(key, hashlib.sha256(raw).hexdigest(), "reference" if key == "reference" else "target", key + ".txt") for key, raw in sources.items())
    rules = {"type": "控制计划", "rules": [{"id": "A", "rule_to_check": "A"}, {"id": "B", "rule_to_check": "B"}]}
    targets = tuple(
        FrozenTarget(row.file_version_id, "revision", "UAES:U08", "a" * 64, rules, RuleBinding("UAES:U08", digest, {"A": "checker:check_a", **({} if unbound else {"B": "checker:check_b"})}))
        for row in inputs
        if row.role == "target"
    )
    snapshot = ExecutionSnapshot("tenant", "initiator", inputs, targets, "runtime", "library", {"provider": "responses-compatible", "model": "test-model"}, round_id="round")
    spec = ExecuteRequest(
        protocol_revision="protocol",
        executor="ppap-checker-core",
        executor_revision="runtime",
        round_id="round",
        tenant_id="tenant",
        initiating_user_id="initiator",
        job_id="job",
        checker_snapshot_digest=snapshot.input_digest,
        model_identity=dict(snapshot.model_identity),
        files=[FrozenFile(file_version_id=row.file_version_id, role=row.role, filename=row.filename, sha256=row.sha256, rule_body=rules if row.role == "target" else None) for row in inputs],
    )
    suite = SimpleNamespace(revision=SimpleNamespace(resolved_digest="a" * 64), files=programs)
    return snapshot, sources, {digest: programs}, spec, suite


class ControlledGuest:
    def __init__(self, tmp_path, *, checkpoints=False):
        self.root = tmp_path
        self.calls = 0
        self.checkpoints = checkpoints

    def ready(self, operation="audit"):
        return True

    def run(self, job, inputs, work, deadline, cancelled, on_progress=None, on_activity=None):
        self.calls += 1
        grant = self.root / f"grant-{self.calls}"
        grant.mkdir()
        info = {"base_url": "http://127.0.0.1:1/v1", "token": "local-short-lived-capability-1234567890", "model": "test-model", "wall_seconds": 100, "checkpoints": self.checkpoints}
        (grant / "model.json").write_text(json.dumps(info))
        run_audit_manifest(inputs, work, grant)


@pytest.mark.parametrize("partial", [False, True])
def test_restore_preserves_each_bound_check_when_the_review_has_no_receipt(tmp_path, monkeypatch, partial):
    from datetime import datetime

    from agent.execution.audit_runtime import run_audit
    from agent.execution.checkpoints import ReceiptUnknown

    snapshot, sources, programs, *_ = setup(unbound=True)
    audit_at = datetime.now()
    saved = {}
    steps = SimpleNamespace(load=saved.get, save=saved.__setitem__)
    original = run_audit(snapshot, sources, programs, audit_at=audit_at, steps=steps)

    if partial:
        del saved["check:0:0"]

    def restore(slot):
        if slot not in saved:
            raise ReceiptUnknown
        return saved[slot]

    monkeypatch.setattr("agent.core_program.GuestSteps", lambda *_: SimpleNamespace(load=restore))
    host = CoreRuntime(ControlledGuest(tmp_path, checkpoints=True), None, None, checkpoints=SimpleNamespace(begin=lambda _: audit_at))
    restored, states, _ = host.execute_snapshot(snapshot, sources, programs, ExecutionContext(), analysis_mode="deep")
    first, second = restored["findings"]
    assert second == original["findings"][1]
    if partial:
        assert first["status"] == "ERR" and first["suggestions"] == "deep_receipt_unknown"
    else:
        assert first == original["findings"][0]
    assert states == {target.file_version_id: {"state": "degraded", "reason": "deep_review_failed"} for target in snapshot.targets}


def test_standard_whole_audit_once_without_provider_and_explicit_unsupported(tmp_path):
    snapshot, sources, _, spec, suite = setup(unbound=True)
    runner = ControlledGuest(tmp_path)
    runtime = CoreRuntime(runner, lambda _spec: snapshot, lambda *_: suite)
    controller = Controller(runtime, lambda identity, limit: sources[identity], executor_revision="runtime", protocol_revision="protocol")
    result = controller.handle(spec)
    assert runner.calls == 1
    assert [row.status for row in result.findings] == ["UNABLE", "UNABLE"]
    assert len([row for row in result.coverage.rule_items if row["coverage"] == "unsupported"]) == 2
    assert result.coverage.checker_execution["input_digest"] == snapshot.input_digest
    assert all(row.locator["verification_status"] == "unverified" for row in result.findings)
    assert "checker.py" not in result.model_dump_json()
    assert "local-short-lived" not in result.model_dump_json()


@pytest.mark.parametrize("changed", ["tenant_id", "round_id", "initiating_user_id", "checker_snapshot_digest", "executor_revision"])
def test_runtime_rejects_authority_mismatch_before_execution(tmp_path, changed):
    snapshot, sources, _, spec, suite = setup()
    runtime = CoreRuntime(ControlledGuest(tmp_path), lambda _spec: snapshot, lambda *_: suite)
    forged = spec.model_copy(update={changed: "different"})
    with pytest.raises(DeepError, match="deep_input_unauthorized"):
        runtime.execute(forged, sources, context=ExecutionContext())
    assert runtime.runtime.calls == 0


def test_host_refuses_changed_suite_bytes(tmp_path):
    snapshot, sources, _, spec, suite = setup()
    suite.files = {"checker.py": CODE + b"# changed"}
    runtime = CoreRuntime(ControlledGuest(tmp_path), lambda _spec: snapshot, lambda *_: suite)
    with pytest.raises(DeepError, match="deep_integrity_mismatch"):
        runtime.execute(spec, sources, context=ExecutionContext())
    assert runtime.runtime.calls == 0


def test_manifest_rejects_paths_and_hash_changes(tmp_path):
    snapshot, sources, programs, *_ = setup()
    inputs = tmp_path / "inputs"
    write_audit_manifest(inputs, snapshot, sources, programs)
    manifest = json.loads((inputs / "manifest.json").read_text())
    manifest["source_paths"]["file-a"] = "../secret"
    (inputs / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="audit_manifest_path_invalid"):
        run_audit_manifest(inputs, tmp_path / "work", tmp_path / "grant")
    with pytest.raises(ValueError, match="snapshot_source_digest_mismatch"):
        write_audit_manifest(tmp_path / "other", snapshot, {**sources, "file-a": b"tampered"}, programs)


def test_execution_id_derivation_is_unchanged_for_existing_executions():
    snapshot, *_ = setup()
    assert AuditJobSpec.from_snapshot(snapshot).execution_id == uuid.uuid5(uuid.NAMESPACE_URL, f"ppap-audit:standard:True:{snapshot.input_digest}")
    assert AuditJobSpec.from_snapshot(snapshot, analysis_mode="deep").execution_id == uuid.uuid5(uuid.NAMESPACE_URL, f"ppap-audit:deep:True:{snapshot.input_digest}")
    missing = uuid.uuid5(uuid.NAMESPACE_URL, f'ppap-audit:standard:True:{snapshot.input_digest}:["file-a"]')
    assert AuditJobSpec.from_snapshot(snapshot, unavailable_sources=frozenset({"file-a"})).execution_id == missing


def test_model_job_reads_visual_facts_through_its_grant(stage_reads, tmp_path, monkeypatch):
    from dataclasses import replace

    from audit.engine import runtime

    calls = []
    now = 0
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: now))

    def ocr(**kwargs):
        nonlocal now
        now += 65
        calls.append(kwargs["prompt"])
        return {}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", ocr)
    from audit.clauses import PreparedProof
    from audit.contracts import AuditEvidence, EvidenceSource
    from audit.engine.runtime import clause_seconds_left, get_runtime
    from audit.models import FileSpan
    from audit.proofs import ClauseProof, Met

    def proof(doc, reason, *, kind="structure"):
        source = EvidenceSource(file_version_id=doc.file_version_id, kind=kind, locator=FileSpan())
        fmt = doc.path.suffix[1:]
        return PreparedProof(
            ClauseProof(outcomes=(Met(witnesses=(source,), summary=reason),)),
            evidence=AuditEvidence(required=kind, used=kind, source_format=fmt, prepared_format=fmt, sources=(source,)),
        )

    def check(doc, batch, requirement):
        # Six observations over two clauses take 390 seconds per document.
        for region in range(3):
            get_runtime().read_ocr_visual_facts(images=[b"original"], prompt=f"{doc.file_version_id}/{requirement}/{region}", response_schema={})
            assert clause_seconds_left() > 0
        return proof(doc, "Controlled visual observation", kind="visual")

    code = stage_reads(check)
    snapshot, sources, *_ = setup()
    digest = checker_digest({"checker.py": code})
    snapshot = replace(snapshot, targets=tuple(replace(target, binding=replace(target.binding, checker_digest=digest)) for target in snapshot.targets))
    job = write_audit_manifest(tmp_path / "inputs", snapshot, sources, {digest: {"checker.py": code}})
    ControlledGuest(tmp_path).run(job, tmp_path / "inputs", tmp_path / "work", None, None)
    result = json.loads((tmp_path / "work" / "result" / "bundle.json").read_text())
    assert len(result["findings"]) == 4
    assert {row["status"] for row in result["findings"]} == {"PASS"}
    assert len(set(calls)) == 12


def test_standard_missing_target_never_imports_its_program_and_keeps_other_results(tmp_path):
    from dataclasses import replace

    from audit.storage_errors import ObjectMissing

    snapshot, sources, _, spec, suite = setup(unbound=True)
    broken_code = {"checker.py": b"unread"}
    missing = snapshot.targets[0]
    snapshot = replace(snapshot, targets=(replace(missing, suite_revision_id="missing-revision", binding=replace(missing.binding, checker_digest=checker_digest(broken_code))), snapshot.targets[1]))
    spec = spec.model_copy(update={"checker_snapshot_digest": snapshot.input_digest})
    broken_suite = SimpleNamespace(revision=SimpleNamespace(resolved_digest="a" * 64), files=broken_code)
    reads, authorization = [], []

    def source(identity, limit):
        assert authorization == [spec]
        reads.append(identity)
        if identity == "file-a":
            raise ObjectMissing("private storage details")
        return sources[identity]

    guest = ControlledGuest(tmp_path)
    runtime = CoreRuntime(guest, lambda _: snapshot, lambda revision, _: broken_suite if revision == "missing-revision" else suite)
    controller = Controller(runtime, source, executor_revision="runtime", protocol_revision="protocol", authorize=authorization.append)
    context = ExecutionContext()
    result = controller.handle(spec, context)
    assert reads == ["file-a", "file-b", "reference"] and guest.calls == 1
    assert [(item.locator["file_version_id"], item.status) for item in result.findings] == [("file-a", "ERR"), ("file-b", "UNABLE")]
    assert len([row for row in result.coverage.rule_items if row["coverage"] == "unsupported"]) == 2
    assert result.coverage.checker_execution["input_digest"] == snapshot.input_digest
    assert result.coverage.checker_execution["unavailable_file_version_ids"] == ["file-a"]
    assert context.unavailable_sources == frozenset()
    assert "private storage" not in result.model_dump_json()


@pytest.mark.parametrize("kind", ["reference-kind", None])
def test_missing_reference_blocks_dependent_clause_but_not_independent_clause(stage_reads, tmp_path, kind):
    from dataclasses import replace

    snapshot, sources, _, spec, _ = setup()
    from audit.clauses import PreparedProof
    from audit.contracts import AuditEvidence, EvidenceSource
    from audit.models import FileSpan
    from audit.proofs import ClauseProof, Met

    def proof(doc, reason, *, kind="structure"):
        source = EvidenceSource(file_version_id=doc.file_version_id, kind=kind, locator=FileSpan())
        fmt = doc.path.suffix[1:]
        return PreparedProof(
            ClauseProof(outcomes=(Met(witnesses=(source,), summary=reason),)),
            evidence=AuditEvidence(required=kind, used=kind, source_format=fmt, prepared_format=fmt, sources=(source,)),
        )

    def check(doc, batch, requirement):
        assert "reference" not in batch.by_audit_id
        assert "reference" in batch.unavailable_files
        assert doc.path.read_bytes() in {b"a", b"b"}
        return proof(doc, "Independent native check")

    def check_a(doc, batch, requirement):
        batch.get_files_by_type("reference-kind")
        return check(doc, batch, requirement)

    code = stage_reads(check_a, check)
    digest = checker_digest({"checker.py": code})
    snapshot = replace(
        snapshot,
        inputs=tuple(replace(row, document_type=kind) if row.role == "reference" else row for row in snapshot.inputs),
        targets=tuple(replace(row, binding=replace(row.binding, checker_digest=digest)) for row in snapshot.targets),
    )
    spec = spec.model_copy(update={"checker_snapshot_digest": snapshot.input_digest})
    suite = SimpleNamespace(revision=SimpleNamespace(resolved_digest="a" * 64), files={"checker.py": code})

    def source(identity, limit):
        if identity == "reference":
            raise DeepError("deep_input_missing")
        return sources[identity]

    guest = ControlledGuest(tmp_path)
    runtime = CoreRuntime(guest, lambda _: snapshot, lambda *_: suite)
    result = Controller(runtime, source, executor_revision="runtime", protocol_revision="protocol").handle(spec)
    assert [item.status for item in result.findings] == ["UNABLE", "PASS", "UNABLE", "PASS"]
    assert guest.calls == 1
    assert result.coverage.checker_execution["unavailable_file_version_ids"] == ["reference"]


@pytest.mark.parametrize("failure", ["deep_input_unauthorized", "deep_integrity_mismatch", "deep_budget_exhausted", "permission", "tampered", "unknown"])
def test_missing_input_tolerance_never_downgrades_other_failures(tmp_path, failure):
    snapshot, sources, _, spec, suite = setup()
    guest = ControlledGuest(tmp_path)
    runtime = CoreRuntime(guest, lambda _: snapshot, lambda *_: suite)

    def source(identity, limit):
        if identity == "file-a":
            raise DeepError("deep_input_missing")
        if failure == "permission":
            raise PermissionError("storage permission denied")
        if failure == "unknown":
            raise RuntimeError("unknown source failure")
        if failure == "tampered":
            return b"tampered"
        raise DeepError(failure)

    with pytest.raises(DeepError):
        Controller(runtime, source, executor_revision="runtime", protocol_revision="protocol").handle(spec)
    assert guest.calls == 0


def test_authorization_fails_before_reading_or_guest(tmp_path):
    snapshot, _, _, spec, suite = setup()
    guest = ControlledGuest(tmp_path)
    runtime = CoreRuntime(guest, lambda _: snapshot, lambda *_: suite)
    reads = []

    def deny(_):
        raise DeepError("deep_input_unauthorized")

    controller = Controller(runtime, lambda *args: reads.append(args), executor_revision="runtime", protocol_revision="protocol", authorize=deny)
    with pytest.raises(DeepError, match="deep_input_unauthorized"):
        controller.handle(spec)
    assert not reads
    assert guest.calls == 0


def test_unavailable_sources_are_explicit_disjoint_and_change_attempt_identity(tmp_path):
    snapshot, sources, programs, *_ = setup()
    missing = frozenset({"file-a"})
    reduced = {key: value for key, value in sources.items() if key not in missing}
    snapshot.validate_sources(reduced, unavailable=missing)
    complete = AuditJobSpec.from_snapshot(snapshot)
    incomplete = write_audit_manifest(tmp_path / "inputs", snapshot, reduced, programs, unavailable_sources=missing)
    assert incomplete.input_digest == complete.input_digest == snapshot.input_digest
    assert incomplete.execution_id != complete.execution_id
    for data, unavailable in [(reduced, frozenset()), (sources, missing), (reduced, frozenset({"foreign"}))]:
        with pytest.raises(ValueError, match="snapshot_sources_mismatch"):
            snapshot.validate_sources(data, unavailable=unavailable)
    with pytest.raises(ValueError, match="snapshot_source_digest_mismatch"):
        snapshot.validate_sources({**reduced, "file-b": b"changed"}, unavailable=missing)


def test_stalled_clause_does_not_skip_other_clauses_or_files_in_the_shared_round(
    stage_reads,
):
    from dataclasses import replace

    from agent.execution.audit_runtime import run_audit

    snapshot, sources, *_ = setup()
    import time

    from audit.clauses import PreparedProof
    from audit.contracts import AuditEvidence, EvidenceSource
    from audit.engine.runtime import get_runtime
    from audit.models import FileSpan
    from audit.proofs import ClauseProof, Met

    def proof(doc, reason, *, kind="structure"):
        source = EvidenceSource(file_version_id=doc.file_version_id, kind=kind, locator=FileSpan())
        fmt = doc.path.suffix[1:]
        return PreparedProof(
            ClauseProof(outcomes=(Met(witnesses=(source,), summary=reason),)),
            evidence=AuditEvidence(required=kind, used=kind, source_format=fmt, prepared_format=fmt, sources=(source,)),
        )

    def check(doc, batch, requirement, *, wait=False):
        seen = get_runtime()._cache.setdefault("files", [])
        if doc.file_version_id not in seen:
            seen.append(doc.file_version_id)
        if doc.file_version_id == "file-a" and wait:
            time.sleep(2)
        return proof(doc, ",".join(seen))

    def check_a(doc, batch, requirement):
        return check(doc, batch, requirement, wait=True)

    code = stage_reads(check_a, check)
    digest = checker_digest({"checker.py": code})
    snapshot = replace(snapshot, targets=tuple(replace(target, binding=replace(target.binding, checker_digest=digest)) for target in snapshot.targets))
    started = []
    result = run_audit(snapshot, sources, {digest: {"checker.py": code}}, clause_timeout=0.5, on_task=started.append)
    found = {(row["file_version_id"], row["clause_id"]): row for row in result["findings"]}
    assert started == [0, 1]
    assert [found[("file-a", clause)]["status"] for clause in "AB"] == ["ERR", "PASS"]
    # file-b still had all of its own time, and saw what file-a left in the round's context.
    assert [found[("file-b", clause)]["status"] for clause in "AB"] == ["PASS", "PASS"]
    assert found[("file-b", "A")]["suggestions"].rstrip("。") == "file-a,file-b"
