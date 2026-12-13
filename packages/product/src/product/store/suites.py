"""Suite persistence in the existing PostgreSQL and object-storage boundary."""

from __future__ import annotations

import json
import uuid
from contextlib import nullcontext
from functools import lru_cache

from audit.checker_core import ExecutionSnapshot, FrozenInput, FrozenTarget, RuleBinding, checker_digest, runtime_revision
from audit.standard_suites import StandardSuite, predefined_directory_suites
from psycopg.types.json import Jsonb

from product.db import connect
from product.files import ObjectExists, ObjectMissing
from product.runtime_config import ensure_intake_open
from product.storage import S3Objects
from product.suites import MAX_OBJECT_BYTES, ResolvedSuite, SuiteRevision, content_digest, resolve_suite, resolved_digest, validate_content

# Official revisions have no tenant; any tenant id that cannot exist reads only them.
OFFICIAL_LOOKUP = "00000000-0000-0000-0000-000000000000"


class SuiteStore:
    def __init__(self, settings, objects=None, role: str = "api") -> None:
        self.settings, self.objects, self.role = settings, objects or S3Objects(settings), role

    def _conn(self):
        return connect(self.settings, self.role)

    def get_revision(self, revision_id: str, tenant_id: str, *, conn=None) -> SuiteRevision | None:
        with nullcontext(conn) if conn is not None else self._conn() as db:
            row = db.execute(
                """SELECT id, tenant_id, suite_key, related_suite_keys, base_revision_id, overrides, resolved_digest, created_by, revision_number
                   FROM product.suite_revisions WHERE id = %s AND (tenant_id IS NULL OR tenant_id = %s)""",
                (revision_id, tenant_id),
            ).fetchone()
        if row is None:
            return None
        return SuiteRevision(str(row[0]), str(row[1]) if row[1] else None, row[2], tuple(row[3]), str(row[4]) if row[4] else None, row[5], row[6], str(row[7]) if row[7] else None, row[8])

    def resolve_suite(self, revision_id: str, tenant_id: str, *, conn=None) -> ResolvedSuite:
        with nullcontext(conn) if conn is not None else self._conn() as db:

            def load_object(owner: str | None, digest: str) -> bytes:
                row = db.execute("SELECT object_key FROM product.suite_objects WHERE owner_scope = %s AND digest = %s", (owner or "official", digest)).fetchone()
                if row is None:
                    raise ValueError("suite_artifact_missing")
                try:
                    body = self.objects.get(row[0])
                except ObjectMissing:
                    raise ValueError("suite_artifact_missing") from None
                if len(body) > MAX_OBJECT_BYTES:
                    raise ValueError("suite_object_too_large")
                return body

            return resolve_suite(revision_id, tenant_id, load_revision=lambda identifier: self.get_revision(identifier, tenant_id, conn=db), load_object=load_object)

    def create_revision(
        self,
        *,
        suite_key: str,
        files: dict[str, bytes],
        source_path: str,
        related_suite_keys: tuple[str, ...] = (),
        conn=None,
    ) -> SuiteRevision:
        """Store one repository leaf as an immutable official revision. Only the platform migrator writes."""
        if self.role != "migrator":
            raise PermissionError("official_suite_write_forbidden")
        if not isinstance(source_path, str) or not source_path or source_path.strip() != source_path or "\x00" in source_path or len(source_path) > 512:
            raise ValueError("invalid_suite_source_path")
        with nullcontext(conn) if conn is not None else self._conn() as db, db.transaction():
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("suite-revision:official:" + suite_key,))
            number = db.execute("SELECT coalesce(max(revision_number), 0)+1 FROM product.suite_revisions WHERE tenant_id IS NULL AND suite_key=%s", (suite_key,)).fetchone()[0]
            validate_content(files, official=True)
            digests = {path: content_digest(body) for path, body in files.items()}
            revision = SuiteRevision(str(uuid.uuid4()), None, suite_key, tuple(related_suite_keys), None, digests, resolved_digest(suite_key, tuple(related_suite_keys), digests), None, number)
            for path, digest in digests.items():
                key = f"suites/official/objects/{digest}"
                try:
                    self.objects.put_exclusive(key, files[path], "application/octet-stream")
                except ObjectExists:
                    if self.objects.get(key) != files[path]:
                        raise ValueError("suite_object_digest_mismatch") from None
                db.execute("INSERT INTO product.suite_objects (owner_scope, digest, object_key) VALUES ('official', %s, %s) ON CONFLICT DO NOTHING", (digest, key))
            db.execute(
                """INSERT INTO product.suite_revisions
                   (id,tenant_id,suite_key,related_suite_keys,base_revision_id,overrides,resolved_digest,created_by,revision_number,source_path)
                   VALUES (%s,NULL,%s,%s,NULL,%s,%s,NULL,%s,%s)""",
                (revision.id, suite_key, list(revision.related_suite_keys), Jsonb(digests), revision.resolved_digest, number, source_path),
            )
            # The same bounded resolver used by execution reads the stored artifact back.
            self.resolve_suite(revision.id, OFFICIAL_LOOKUP, conn=db)
            return revision

    def save_snapshot(self, conn, *, snapshot: ExecutionSnapshot) -> None:
        """Called inside acceptance, after audit_rounds exists and before its job is queued."""
        if not snapshot.round_id:
            raise ValueError("snapshot_round_required")
        conn.execute(
            """INSERT INTO product.checker_execution_snapshots (round_id,tenant_id,input_digest,body)
               SELECT id,tenant_id,%s,%s FROM product.audit_rounds WHERE id=%s AND tenant_id=%s""",
            (snapshot.input_digest, Jsonb(snapshot.to_dict()), snapshot.round_id, snapshot.tenant_id),
        )
        row = conn.execute("SELECT input_digest FROM product.checker_execution_snapshots WHERE round_id=%s AND tenant_id=%s", (snapshot.round_id, snapshot.tenant_id)).fetchone()
        if row is None or row[0] != snapshot.input_digest:
            raise ValueError("snapshot_round_mismatch")

    def read_snapshot(self, round_id: str, tenant_id: str, *, conn=None) -> ExecutionSnapshot | None:
        with nullcontext(conn) if conn is not None else self._conn() as db:
            row = db.execute("SELECT input_digest,body FROM product.checker_execution_snapshots WHERE round_id=%s AND tenant_id=%s", (round_id, tenant_id)).fetchone()
        if row is None:
            return None
        snapshot = ExecutionSnapshot.from_dict(row[1])
        if snapshot.input_digest != row[0] or snapshot.tenant_id != tenant_id or snapshot.round_id != round_id:
            raise ValueError("snapshot_digest_mismatch")
        return snapshot


def freeze_execution(*, suite: ResolvedSuite, file_version_id: str, binding: RuleBinding, related_suite_digests: dict[str, str]) -> FrozenTarget:
    """Freeze one target after object authorization; aggregate targets into ExecutionSnapshot.

    The release is checked in the repository's CI, so no per-round corpus receipt is frozen.
    """
    revision = suite.revision
    rules = json.loads(suite.files["rules.json"])
    appendix = tuple(json.loads(suite.files.get("appendix.json", b"[]")))
    code_digest = checker_digest({path: body for path, body in suite.files.items() if path in {"checker.py", "resources.py"}})
    if binding.suite_key != revision.suite_key or binding.checker_digest != code_digest:
        raise ValueError("binding_suite_mismatch")
    if set(related_suite_digests) != set(revision.related_suite_keys):
        raise ValueError("related_suite_missing")
    return FrozenTarget(file_version_id, revision.id, revision.suite_key, revision.resolved_digest, rules, binding, appendix, "unverified", related_suite_digests, False)


def freeze_authorized_inputs(conn, principal, prepared: list[dict]) -> tuple[FrozenInput, ...]:
    """Consume only file rows already authorized by AuthStore._prepared_items."""
    inputs = []
    for item in prepared:
        row = conn.execute(
            "SELECT sha256,original_filename,file_id FROM product.file_versions WHERE id=%s AND tenant_id=%s AND status='ready'", (item["file_version_id"], principal.tenant_id)
        ).fetchone()
        if row is None or str(row[2]) != item["file_id"]:
            raise KeyError("snapshot_file_missing")
        # The document's own facts; the chosen rule group is not the company a file names.
        metadata = item.get("frozen_metadata") or {}
        inputs.append(
            FrozenInput(
                item["file_version_id"],
                row[0],
                item["role"],
                row[1],
                item.get("document_type") or (item.get("rule_body") or {}).get("type"),
                item["file_id"],
                metadata.get("customer"),
                metadata.get("model"),
                metadata.get("part"),
            )
        )
    return tuple(inputs)


@lru_cache(maxsize=1)
def repository_leaves() -> dict[str, StandardSuite]:
    """The rule/program pairs baked into this API and seed job's release image."""
    leaves = predefined_directory_suites()
    by_key = {leaf.suite_key: leaf for leaf in leaves}
    if len(leaves) != len(by_key):
        raise ValueError("duplicate_repository_checker")
    return by_key


def repository_rule_key(body: dict) -> str:
    customers = body.get("customers")
    if body.get("rule_profile") != "v4" or not isinstance(customers, list) or len(customers) != 1 or not body.get("preset_key"):
        raise ValueError("checker_suite_required")
    return f"{customers[0]}:{body['preset_key']}"


def resolve_repository_leaf(conn, suites: SuiteStore, leaf: StandardSuite) -> ResolvedSuite:
    """Read the exact immutable artifact this image shipped, not a mutable head."""
    row = conn.execute(
        """SELECT id FROM product.suite_revisions
           WHERE tenant_id IS NULL AND suite_key=%s AND source_path=%s AND resolved_digest=%s
           ORDER BY revision_number, id LIMIT 1""",
        (leaf.suite_key, leaf.source_path, leaf.revision_digest),
    ).fetchone()
    if row is None:
        raise ValueError("repository_checker_not_installed")
    return suites.resolve_suite(str(row[0]), OFFICIAL_LOOKUP, conn=conn)


def freeze_selected_targets(store, conn, prepared: list[dict]) -> tuple[FrozenTarget, ...]:
    """Use one release for preparation, admission and all related checkers."""
    suites = SuiteStore(store.settings, store.objects, store.role)
    leaves = repository_leaves()
    resolved: dict[str, ResolvedSuite] = {}

    def shipped(key: str) -> ResolvedSuite:
        if key not in resolved:
            resolved[key] = resolve_repository_leaf(conn, suites, leaves[key])
        return resolved[key]

    targets = []
    for item in prepared:
        if item["role"] != "target":
            continue
        key = repository_rule_key(item.get("rule_body") or {})
        suite = shipped(key)
        rules = json.loads(suite.files["rules.json"])
        appendix = json.loads(suite.files.get("appendix.json", b"[]"))
        related = {dependency: shipped(dependency).revision.resolved_digest for dependency in suite.revision.related_suite_keys}
        binding = RuleBinding(key, checker_digest(leaves[key].program_files), rules["checker_binding"])
        target = freeze_execution(
            suite=suite,
            file_version_id=item["file_version_id"],
            binding=binding,
            related_suite_digests=related,
        )
        targets.append(target)
        item["rule_body"] = {**rules, "suite_key": key, "appendix": appendix}
        item["rule_execution"] = {
            "mode": "checker_core",
            "suite_revision_id": suite.revision.id,
            "suite_revision_number": suite.revision.revision_number,
            "binding": target.binding.to_dict(),
            "verification": target.verification,
            "samples_not_rerun": target.samples_not_rerun,
        }
    return tuple(targets)


def freeze_round_execution(store, conn, principal, *, round_id: str, prepared: list[dict]) -> ExecutionSnapshot:
    """Freeze this release's immutable rule and checker artifacts for the Round."""
    from audit.standard_suites import library_revision

    library = library_revision()
    ensure_intake_open(conn)
    identity = store.model_identity(principal.tenant_id, conn=conn)
    policy = store.settings.deep_execution_policy(identity)
    targets = freeze_selected_targets(store, conn, prepared)
    return ExecutionSnapshot(
        tenant_id=principal.tenant_id,
        initiating_user_id=principal.user_id,
        inputs=freeze_authorized_inputs(conn, principal, prepared),
        targets=tuple(targets),
        runtime_revision=runtime_revision(policy.engine_revision(), library),
        library_revision=library,
        model_identity=identity,
        round_id=round_id,
    )
