"""Real acceptance transactions freeze deployed checkers, evidence and fencing."""

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from time import monotonic, sleep

import pytest
from openpyxl import Workbook
from product.seed_standard_suites import install_official_sources
from product.settings import Settings
from product.store.model_credentials import TenantModelStore, platform_selection
from product.store.suites import SuiteStore, repository_leaves

KEY = "理想:L08"


def workbook(text):
    book = Workbook()
    book.active["A1"] = text
    stream = BytesIO()
    book.save(stream)
    book.close()
    return stream.getvalue()


class Admission:
    def __init__(self, store, audit_round):
        self.store = store
        self.audit_round = audit_round
        self.alice = store.upsert_feishu_identity("checker-admission", "alice", "Alice")
        self.bob = store.upsert_feishu_identity("checker-admission", "bob", "Bob")
        self.suites = SuiteStore(store.settings, store.objects, role="migrator")
        self.release_leaf = repository_leaves()[KEY]
        self.official = self.seed(self.release_leaf)
        self.rule_id = next(rule["id"] for rule in store.audit_rule_choices(self.alice.tenant_id) if rule["customers"] == ["理想"] and rule["type"] == self.release_leaf.document_type)
        self.target = self.upload("cp.xlsx", workbook("frozen target"))
        self.reference = self.upload("特殊特性清单.xlsx", workbook("frozen reference"))
        self.files = {self.target.id: self.rule_id, self.reference.id: None}

    def seed(self, leaf):
        (row,) = install_official_sources(self.suites, [leaf])
        return self.suites.get_revision(row["revision_id"], self.alice.tenant_id)

    def upload(self, filename, body):
        version = self.store.create_staging(self.alice, filename, "application/octet-stream", len(body))
        return self.store.finalize_version(self.store.put_blob(version, body))

    def accept(self):
        return self.audit_round(self.store, self.alice, self.files)

    def checkpoints(self, job):
        from agent.mapping import spec_from_work
        from audit.audits import DEEP_PROTOCOL_REVISION
        from worker.audit_checkpoints import AuditCheckpoints

        payload = job.payload
        work = self.store.round_work(job.round_id)
        spec = spec_from_work(work, payload["executor"], payload["executor_revision"], DEEP_PROTOCOL_REVISION, checker_snapshot_digest=payload["checker_snapshot_digest"])
        spec = spec.model_copy(update={"attempt": job.attempt, "job_id": job.id, "model_identity": payload["model_identity"]})
        return AuditCheckpoints(self.store.settings, spec)

    def confirm(self, task_id, request_id=None):
        """Confirm the task again: a new confirmation, or a replay of `request_id`."""
        task = self.store.get_audit_task(self.alice, task_id)
        if request_id is None:
            return self.store.confirm_audit_task(self.alice, task_id, str(uuid.uuid4()), 0, expected_confirmation_basis_digest=task["confirmation_basis_digest"], require_confirmation_basis=True)
        return self.store.confirm_audit_task(self.alice, task_id, request_id, 0)

    def recognized(self):
        """A task recognized and waiting for its confirmation."""
        return self.audit_round(self.store, self.alice, self.files, confirm=False)["id"]

    def snapshot(self, round_id):
        return self.suites.read_snapshot(round_id, self.alice.tenant_id)

    def counts(self):
        with self.store._conn() as conn:
            return tuple(
                conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in (
                    "product.audit_rounds",
                    "product.checker_execution_snapshots",
                    "engine.jobs WHERE kind = 'audit'",
                    "product.usage_events",
                )
            )


@pytest.fixture
def admission(auth_store_factory, audit_round):
    return Admission(auth_store_factory(Settings(feishu_app_id="checker-admission-tests", usage_charge_enabled=False, git_sha="a" * 40)), audit_round)


def test_rounds_freeze_the_deployed_release_and_replays_keep_their_round(admission):
    a = admission
    first = a.accept()
    original = a.snapshot(first["id"])
    second = a.accept()
    again = a.snapshot(second["id"])
    assert [snapshot.targets[0].suite_revision_id for snapshot in (original, again)] == [a.official.id] * 2
    assert [snapshot.targets[0].verification for snapshot in (original, again)] == ["unverified"] * 2
    assert again.targets[0].rules == original.targets[0].rules
    assert a.snapshot(first["id"]).to_dict() == original.to_dict()
    assert original.model_identity == platform_selection().identity
    assert original.initiating_user_id == a.alice.user_id
    assert {(item.file_version_id, item.role, item.sha256) for item in original.inputs} == {
        (a.target.id, "target", a.target.sha256),
        (a.reference.id, "reference", a.reference.sha256),
    }
    # Replaying a prior confirmation returns the round it accepted.
    with a.store._conn() as conn:
        request_id = str(conn.execute("SELECT idempotency_key FROM product.audit_rounds WHERE id=%s", (first["id"],)).fetchone()[0])
    assert a.confirm(first["source_draft_id"], request_id)["round_id"] == first["id"]
    assert a.counts()[:3] == (2, 2, 2)
    with a.store._conn() as conn:
        payload = conn.execute("SELECT payload FROM engine.jobs WHERE audit_round_id=%s", (first["id"],)).fetchone()[0]
    assert payload["checker_snapshot_digest"] == original.input_digest
    assert payload["executor_revision"] == original.runtime_revision


@pytest.mark.parametrize("source", ["tenant", "platform"])
def test_acceptance_freezes_and_the_gateway_binds_an_enterprises_identity(admission, monkeypatch, source):
    from agent.execution.gateway import Grants
    from cryptography.fernet import Fernet
    from documents.model_access import ModelUnavailable
    from pydantic import SecretStr

    for purpose in ("TEXT", "VISION", "CODING"):
        monkeypatch.setenv(f"PPAP_MODEL_{purpose}_BASE_URL", "https://platform.example.test/v1")
        monkeypatch.setenv(f"PPAP_MODEL_{purpose}_MODEL", f"platform-{purpose.lower()}")
        monkeypatch.setenv(f"PPAP_MODEL_{purpose}_API_KEY", "platform-key")

    store = admission.store
    tenant = admission.alice.tenant_id
    if source == "tenant":
        endpoint = "https://models.example.test/v1"
        store.settings.model_credential_encryption_key = SecretStr(Fernet.generate_key().decode())
        store.settings.tenant_model_allowed_base_urls = endpoint
        models = TenantModelStore(store)
        candidate = models.candidate(tenant, SecretStr("tenant-key"), base_url=endpoint, text_model="tenant-text", efforts={"coding": "high"})
        models.save(tenant, candidate, base_revision=None, author=("operator", "ops", "tester"))

    selection = store.model_selection(tenant)
    frozen = admission.snapshot(admission.accept()["id"])
    assert frozen.model_identity == selection.identity
    assert frozen.model_identity["source"] == source
    if source == "tenant":
        assert frozen.model_identity["coding_effort"] == "high"
    else:
        assert frozen.model_identity == platform_selection().identity

    grants = Grants("inert-default", require_binding=True)
    execution = uuid.uuid4()
    with grants.bind(execution, dict(frozen.model_identity), selection.access):
        assert grants.current(grants.issue(execution)).identity == selection.identity

    invalid = selection.identity | {"api_key": "x"}
    with pytest.raises(ValueError, match="invalid_model_identity"):
        replace(frozen, model_identity=invalid)
    with pytest.raises(ModelUnavailable), grants.bind(uuid.uuid4(), invalid, selection.access):
        pass


def test_missing_release_is_atomic_until_the_release_is_installed(admission, monkeypatch):
    a = admission
    shipped = repository_leaves()
    rebuilt = replace(a.release_leaf, files={**a.release_leaf.files, "checker.py": a.release_leaf.files["checker.py"] + b"\n# new build\n"})
    monkeypatch.setattr("product.store.suites.repository_leaves", lambda: {**shipped, KEY: rebuilt})
    draft = a.recognized()
    before = a.counts()
    task = a.store.get_audit_task(a.alice, draft)
    assert task["confirmation_basis_digest"] is None
    assert {gap for row in task["files"] for gap in row["match"]["gaps"]} == {"checker_suite_unavailable"}
    with pytest.raises(ValueError, match="invalid_task_confirmation"):
        a.confirm(draft)
    assert a.counts() == before
    assert a.store.get_draft(draft)["status"] == "open"
    current = a.seed(rebuilt)
    accepted = a.store.get_round(a.confirm(draft)["round_id"])
    frozen = a.snapshot(accepted["id"]).targets[0]
    assert frozen.suite_revision_id == current.id and frozen.verification == "unverified"


@pytest.mark.parametrize("fault", ["object_bytes", "file_not_ready"])
def test_admission_integrity_failures_never_queue_a_round(admission, fault):
    a = admission
    draft = a.recognized()
    if fault == "object_bytes":
        digest = a.official.overrides["checker.py"]
        a.store.objects.data[f"suites/official/objects/{digest}"] = b"changed outside the immutable artifact"
    else:
        with a.store._conn() as conn:
            conn.execute("UPDATE product.file_versions SET status='failed' WHERE id=%s", (a.reference.id,))
    before = a.counts()
    with pytest.raises((KeyError, ValueError)):
        a.confirm(draft)
    assert a.counts() == before
    assert a.store.get_draft(draft)["status"] == "open"


def test_standard_round_freezes_only_the_appendix_in_the_deployed_release(admission, monkeypatch):
    a = admission
    appendix = [{"id": "confirmed", "kind": "interpretation", "content": "确认后的编号解释", "scope": {"document_ids": [a.target.id], "rule_ids": ["R1"]}, "confirmation_source": "synthetic"}]
    original = a.snapshot(a.accept()["id"])
    assert not original.targets[0].appendix
    shipped = repository_leaves()
    new_leaf = replace(a.release_leaf, files={**a.release_leaf.files, "appendix.json": json.dumps(appendix, ensure_ascii=False).encode()})
    installed = a.seed(new_leaf)
    monkeypatch.setattr("product.store.suites.repository_leaves", lambda: {**shipped, KEY: new_leaf})
    frozen = a.snapshot(a.accept()["id"])
    assert frozen.targets[0].suite_revision_id == installed.id
    assert frozen.targets[0].verification == "unverified"
    assert frozen.to_dict()["targets"][0]["appendix"] == appendix


@pytest.mark.parametrize("boundary", ["expired", "null"])
def test_all_audits_reject_expired_renewal_progress_and_completion(admission, boundary):
    a = admission
    source = a.accept()
    first = a.store.claim_job("old-worker")
    assert first.round_id == source["id"]
    with a.store._conn() as conn:
        expiry = "clock_timestamp() - interval '1 second'" if boundary == "expired" else "NULL"
        conn.execute(f"UPDATE engine.jobs SET lease_until={expiry} WHERE id=%s", (first.id,))
    assert a.store.renew_job_lease(first, "old-worker") is False
    assert a.store.audit_progress(first, "old-worker", {"step": "too late"}) is False
    assert a.store.complete_job(first, "old-worker", {"findings": [], "coverage": {}}, "failed") is False
    with a.store._conn() as conn:
        assert conn.execute("SELECT result_attempt FROM product.audit_rounds WHERE id=%s", (source["id"],)).fetchone()[0] is None
        assert conn.execute("SELECT finished_at FROM engine.attempts WHERE job_id=%s", (first.id,)).fetchone()[0] is None
        if boundary == "null":
            conn.execute("UPDATE engine.jobs SET lease_until=clock_timestamp()-interval '1 second' WHERE id=%s", (first.id,))
    second = a.store.claim_job("new-worker")
    assert second.id == first.id and second.attempt == first.attempt + 1
    assert a.store.complete_job(first, "old-worker", {"findings": [], "coverage": {}}, "failed") is False
    assert a.store.complete_job(second, "new-worker", {"findings": [], "coverage": {}}, "failed") is True
    assert a.store.get_round(source["id"])["result_attempt"] == second.attempt


def _wait_for_lock(holder, observer):
    deadline = monotonic() + 3
    while not observer.execute("SELECT 1 FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))", (holder.info.backend_pid,)).fetchone():
        assert monotonic() < deadline, "audit did not reach the held row lock"
        sleep(0.01)


@pytest.mark.parametrize("operation", ["claim", "renew"])
def test_audit_lease_starts_after_lock_wait(admission, operation):
    store = admission.store
    audit = admission.accept()
    with ThreadPoolExecutor(max_workers=1) as pool, store._conn() as holder, store._conn() as observer:
        holder.autocommit = False
        if operation == "claim":
            holder.execute("SELECT id FROM product.audit_rounds WHERE id=%s FOR UPDATE", (audit["id"],))
            future = pool.submit(store.claim_job, "waiting-worker")
        else:
            claimed = store.claim_job("waiting-worker")
            holder.execute("SELECT id FROM engine.jobs WHERE id=%s FOR SHARE", (claimed.id,))
            future = pool.submit(store.renew_job_lease, claimed, "waiting-worker")
        _wait_for_lock(holder, observer)
        earliest = holder.execute("SELECT clock_timestamp() + interval '30 seconds'").fetchone()[0]
        holder.commit()
        assert future.result(timeout=3)
        lease_until = observer.execute("SELECT lease_until FROM engine.jobs WHERE kind='audit' AND audit_round_id=%s", (audit["id"],)).fetchone()[0]
        assert lease_until >= earliest


@pytest.mark.parametrize("operation", ["renew", "complete", "checkpoint", "reserve", "progress"])
def test_waiting_audit_cannot_use_old_transaction_time_to_revive_lease(admission, operation):
    a = admission
    a.accept()
    claimed = a.store.claim_job("waiting-worker")
    checkpoints = a.checkpoints(claimed)
    if operation == "reserve":
        checkpoints.begin(uuid.uuid4())
        request_id = str(uuid.uuid4())
        checkpoints.reserve("retry", request_id)
        checkpoints.settle(request_id, {"not_sent": True})
    with ThreadPoolExecutor(max_workers=1) as pool, a.store._conn() as holder, a.store._conn() as observer:
        holder.autocommit = False
        holder.execute("UPDATE engine.jobs SET lease_until=clock_timestamp()+interval '1 second' WHERE id=%s", (claimed.id,))
        # A conflicting lock need not write a newer row version.
        holder.commit()
        if operation == "checkpoint":
            holder.execute("SELECT id FROM engine.jobs WHERE id=%s FOR NO KEY UPDATE", (claimed.id,))
            future = pool.submit(checkpoints.check_active)
        elif operation == "reserve":
            holder.execute("SELECT slot FROM engine.audit_checkpoints WHERE job_id=%s AND slot='model:retry' FOR SHARE", (claimed.id,))
            future = pool.submit(checkpoints.reserve, "retry", str(uuid.uuid4()))
        elif operation == "progress":
            holder.execute("SELECT id FROM engine.attempts WHERE job_id=%s FOR SHARE", (claimed.id,))
            future = pool.submit(a.store.audit_progress, claimed, "waiting-worker", {"step": "too late"})
        else:
            holder.execute("SELECT id FROM engine.jobs WHERE id=%s FOR SHARE", (claimed.id,))
            if operation == "renew":
                future = pool.submit(a.store.renew_job_lease, claimed, "waiting-worker")
            else:
                future = pool.submit(a.store.complete_job, claimed, "waiting-worker", {"findings": [], "coverage": {}}, "failed")
        _wait_for_lock(holder, observer)
        # The blocked transaction has started before its lease expires. Its
        # statement must compare wall-clock time again after it gets the lock.
        holder.execute("SELECT pg_sleep(1.05)")
        holder.commit()
        if operation in {"checkpoint", "reserve"}:
            with pytest.raises(ValueError, match="audit_execution_not_current"):
                future.result(timeout=3)
            if operation == "reserve":
                assert observer.execute("SELECT state FROM engine.audit_checkpoints WHERE job_id=%s AND slot='model:retry'", (claimed.id,)).fetchone() == ("not_sent",)
        else:
            assert future.result(timeout=3) is False


def test_related_releases_are_frozen_with_the_target(auth_store_factory, audit_round):
    from audit.standard_suites import predefined_directory_suites
    from product import build_product_store

    store = auth_store_factory(Settings(feishu_app_id="related-release", usage_charge_enabled=False, git_sha="a" * 40))
    principal = store.upsert_feishu_identity("related-release", "owner")
    suites = SuiteStore(store.settings, store.objects, role="migrator")
    ordered = ("UAES:U12", "UAES:U16", "UAES:U07", "UAES:U08")
    baselines = {suite.suite_key: suite for suite in predefined_directory_suites() if suite.suite_key in ordered}
    revisions = {row["suite_key"]: suites.get_revision(row["revision_id"], principal.tenant_id) for row in install_official_sources(suites, baselines.values())}
    api = build_product_store(store.settings, objects=store.objects, role="api")
    rule_id = next(rule["id"] for rule in api.audit_rule_choices(principal.tenant_id) if rule["customers"] == ["UAES"] and rule["type"] == "控制计划")
    raw = workbook("frozen original for admission")
    staged = store.create_staging(principal, "control-plan.xlsx", "application/octet-stream", len(raw))
    original = store.finalize_version(store.put_blob(staged, raw))
    accepted = audit_round(api, principal, {original.id: rule_id}, customer="UAES")
    frozen = suites.read_snapshot(accepted["id"], principal.tenant_id)
    assert frozen.targets[0].suite_revision_id == revisions["UAES:U08"].id
    assert frozen.targets[0].verification == "unverified"
    assert frozen.targets[0].related_suite_digests == {key: revisions[key].resolved_digest for key in ("UAES:U07", "UAES:U16")}
    with store._conn() as conn:
        request_id = str(conn.execute("SELECT idempotency_key FROM product.audit_rounds WHERE id=%s", (accepted["id"],)).fetchone()[0])
    assert api.confirm_audit_task(principal, accepted["source_draft_id"], request_id, 0)["round_id"] == accepted["id"]
    assert suites.read_snapshot(accepted["id"], principal.tenant_id).to_dict() == frozen.to_dict()


@pytest.mark.parametrize("finalized", [True, False], ids=["sealed-bundle", "interrupted-review"])
def test_audit_resume_between_replicas_fences_steps_and_late_receipts(admission, finalized):
    from agent.client import DeepError
    from agent.core_program import AuditJobSpec
    from agent.execution.checkpoints import ReceiptUnknown

    store = admission.store
    audit = admission.accept()
    execution_id = AuditJobSpec.from_snapshot(admission.snapshot(audit["id"])).execution_id

    def replica(worker):
        job = store.claim_job(worker)
        return job, admission.checkpoints(job)

    first, old = replica("replica-one")
    audit_at = old.begin(execution_id)
    with pytest.raises(ValueError):
        old.begin(execution_id)
    saved = {"clause_id": "R1", "outcome": "fixture"}
    old.save("check:0:0", saved)
    request = str(uuid.uuid4())
    assert old.reserve("pending", request) is None
    with store._conn() as conn:
        conn.execute("UPDATE engine.jobs SET lease_until=clock_timestamp()-interval '1 second' WHERE id=%s", (first.id,))
    second, current = replica("replica-two")
    assert second.id == first.id and second.attempt == first.attempt + 1
    with pytest.raises(DeepError, match="deep_receipt_unknown"):
        current.begin(execution_id)
    receipt = {"status": 200, "usage": {"input_tokens": 15, "output_tokens": 12}}
    old.settle(request, receipt)
    old.settle(request, {"status": 500})
    with pytest.raises(ValueError):
        current.begin(uuid.uuid4())
    assert current.begin(execution_id) == audit_at
    assert current.load("check:0:0") == saved and current.load("review:0") is None
    with pytest.raises(ValueError):
        old.save("review:0", saved)
    with pytest.raises(ValueError):
        old.reserve("late-dispatch", str(uuid.uuid4()))
    assert current.reserve("pending", str(uuid.uuid4())) == receipt
    assert current.usage() == {"usage_known": True, "completed_requests": 1, "input_tokens": 15, "output_tokens": 12}
    # A failed optional review can leave usage unknown before or after sealing.
    for i in range(1, 5):
        current.save(f"check:0:{i}", {"clause_id": f"R{i + 1}"})
    assert current.reserve("pending-final", str(uuid.uuid4())) is None
    if finalized:
        current.save("final", {"round": audit["id"]})
    with store._conn() as conn:
        conn.execute("UPDATE engine.jobs SET lease_until=clock_timestamp()-interval '1 second' WHERE id=%s", (second.id,))
    third, commit = replica("replica-three")
    assert commit.begin(execution_id) == audit_at
    if finalized:
        assert commit.load("final") == {"round": audit["id"]}
    else:
        assert commit.load("final") is None
        assert [commit.load(f"check:0:{i}")["clause_id"] for i in range(5)] == [f"R{i}" for i in range(1, 6)]
        with pytest.raises(ReceiptUnknown):
            commit.load("review:0")
        with pytest.raises(ReceiptUnknown):
            commit.save("review:0", {"state": "completed"})
    assert not commit.usage()["usage_known"]
    for key in ("pending-final", "new-call"):
        with pytest.raises(ValueError):
            commit.reserve(key, str(uuid.uuid4()))
    assert store.complete_job(third, "replica-three", {"findings": [], "coverage": {}}, "failed")
    with store._conn() as conn:
        assert not conn.execute("SELECT 1 FROM engine.audit_checkpoints WHERE job_id = %s AND payload IS NOT NULL", (first.id,)).fetchone()
