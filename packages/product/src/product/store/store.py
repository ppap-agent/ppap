from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from typing import Any, cast

import psycopg
from audit.audits import (
    DRAFT_ACCEPTED,
    DRAFT_OPEN,
    EXEC_COMPLETED,
    EXEC_FAILED,
    EXEC_QUEUED,
    EXEC_RUNNING,
    ClaimedJob,
    RoundInput,
    RoundWork,
    normalize_review,
    normalize_role,
    request_fingerprint,
    require_targets,
)
from audit.checker_core import freeze_published_finding
from audit.policy import MAX_INPUT_FILES
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from product.checker_verification import frozen_checker_verification
from product.customers import by_key, type_code
from product.db import connect
from product.feishu import UserTokens
from product.feishu_notifications import task_notification_card
from product.feishu_personal_upload import PersonalDriveClient, UploadRejected, UploadUnknown
from product.feishu_usage import (
    FeishuUsageError,
    PartnerAiItem,
    audit_usage_points,
    new_trace_id,
    remaining_trial_points,
    split_trial_and_partner,
)
from product.files import (
    FAILED,
    MAX_UPLOAD_BYTES,
    READY,
    STAGING,
    FileVersion,
    ImportedFile,
    ObjectExists,
    ObjectMissing,
    original_filename,
    safe_content_type,
    sha256_bytes,
    version_object_key,
)
from product.fixtures import (
    APP_ID,
    SUBJECTS,
    TENANT_A,
    TENANT_B,
    USER_ALICE,
    USER_BOB,
    USER_CAROL,
)
from product.identity import (
    DOCS_TOKEN_PREFIX,
    PROVIDER_FEISHU,
    PROVIDER_MEEGO,
    Principal,
    Resource,
    Session,
    can_modify,
    can_read,
    can_review,
    identity_key,
    new_token,
    token_hash,
)
from product.logs import emit
from product.rules import (
    FILE_PREPARATION_KINDS,
    customer_scope,
)
from product.runtime_config import ensure_intake_open
from product.settings import Settings
from product.storage import S3Objects
from product.store.meego_approvals import ApprovalRequired, close_other_drafts, in_flight
from product.store.meego_submissions import KIND as MEEGO_SUBMISSION
from product.store.meego_writebacks import KIND as MEEGO_WRITEBACK
from product.store.meego_writebacks import queue as queue_meego_writeback
from product.store.package_reports import KIND as PACKAGE_REPORT
from product.store.package_reports import REPORT_KINDS
from product.store.package_reports import frozen_content as package_report_content
from product.store.package_reports import is_package as is_package_reference
from product.store.package_reports import queue as queue_package_report
from product.store.package_reports import valid_reference as valid_report_reference
from product.store.package_reports import view as package_report_view
from product.store.provider_auth import ProviderAuthStore, create_authorization
from product.store.task_view import file_round_audit, has_execution_error, report_eligible, round_file_audits, round_read_view, task_round_view
from product.store.upload_preparation import (
    EXTRA_EXCLUSIONS_KEY,
    PENDING_UPLOAD_KEY,
    PREPARATION_KEY,
    PRIVATE_UPLOAD_KEYS,
    check_transfers,
    normalize_preparation,
    preparation_inputs,
    transfer_exclusions,
    validate_preparation_update,
)
from product.writeback_targets import MeegoFirstTaskExists, normalize_external_ref, public_target

# Display corrections cover these recognized fields. Receipts saved before
# `project` existed keep their four keys; their project reads back as None.
DISPLAY_FIELDS = ("customer", "model", "project", "part_number", "part")


def _display_values(values: dict) -> dict:
    return {key: values.get(key) for key in DISPLAY_FIELDS}


def _preset_customers(body: dict) -> set[str]:
    """Use adopted Suite identity; legacy recognition retains preset provenance."""
    from audit.presets import customer_presets

    customers = {preset.customer for preset in customer_presets() if body.get("suite_key") == f"{preset.customer}:{preset.entry_id}"}
    if body.get("rule_profile") == "v4":
        customers.update(body.get("customers") or [])
    return customers


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _file_job_view(job_id: str, payload: dict, status: str, result, expired: bool, *, resume_attempt: int | None = None) -> dict:
    unknown = status == "leased" and expired
    job = {"id": job_id, **payload, "status": "unknown" if unknown else status, "result": result}
    if unknown and resume_attempt and _declared_scope(payload.get("scope")) is None:
        job["resume_attempt"] = resume_attempt
    return job


def _declared_scope(scope: object) -> str | None:
    """The type a file was checked as when the task's caller declares what the file is; None for any other scope."""
    value = scope.get("declared_type") if isinstance(scope, dict) and set(scope) == {"declared_type"} else None
    return value if isinstance(value, str) and value and value == value.strip() and len(value) <= 100 else None


def _as_uuid(value: str) -> str | None:
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _review_public(judgment, rationale, next_step, version, citations, severity) -> dict:
    """One version of a human review as readers see it; severity only when the reviewer changed it."""
    return {"judgment": judgment, "rationale": rationale, "next_step": next_step, "version": version, "citations": citations or [], **({"severity": severity} if severity else {})}


def _deep_reviews(coverage: dict) -> dict[str, dict]:
    """Each target's committed deep review state; absent until a result is committed."""
    execution = coverage.get("checker_execution") or {}
    if execution.get("analysis_mode") != "deep":
        return {}
    return {str(target["file_version_id"]): dict(target["deep_review"]) for target in execution.get("targets") or [] if isinstance(target.get("deep_review"), dict)}


def _executor_public(payload) -> dict:
    if not isinstance(payload, dict):
        return {}
    extra = {}
    if payload.get("executor"):
        extra["executor"] = payload["executor"]
    if payload.get("executor_revision"):
        extra["executor_revision"] = payload["executor_revision"]
    if payload.get("execution_policy"):
        extra["execution_policy"] = payload["execution_policy"]
    return extra


def _attempt_diagnostic(claimed: ClaimedJob, result: dict, findings: list) -> dict:
    diagnostic = {
        "note": result.get("note") or "round_audit",
        "finding_count": len(findings),
    }
    payload = claimed.payload if isinstance(claimed.payload, dict) else {}
    if payload.get("executor"):
        diagnostic["executor"] = payload["executor"]
        diagnostic["executor_revision"] = payload.get("executor_revision")
        if payload.get("execution_policy"):
            diagnostic["execution_policy"] = payload["execution_policy"]
    for key in ("failure", "usage"):
        if key in result:
            diagnostic[key] = result[key]
    if result.get("usage_source") in {"provider", "controlled", "unknown"}:
        diagnostic["usage_source"] = result["usage_source"]
    return diagnostic


# How many times a report job may outlive its lease before it is failed instead of taken again.
MAX_REPORT_ATTEMPTS = 3


def report_fingerprint(sha256: object) -> str | None:
    """A report PDF as people compare it (#359): the first 12 hex characters of its SHA-256, shown on its PPAP report
    page and at the top of the Feishu report document that attaches it."""
    return sha256[:12] if isinstance(sha256, str) and re.fullmatch(r"[0-9a-f]{64}", sha256) else None


# A Feishu report document's delivery (#359): who is finishing it holds it this long, renewed at every step.
REPORT_LEASE = "interval '2 minutes'"
REPORT_COLUMNS = "id, status, document_id, error_code, read_only, read_only_error, attachments, lease_until IS NOT NULL AND lease_until > now(), confirmed_blocks"
# The person never granted what the step needs (Feishu 99991679): signing in again for the report asks for it.
REAUTHORIZE_CODES = ("99991679",)


def _report_public(row) -> dict:
    """A report document's delivery as its deliverer sees it: the document, whether it was set read-only for others and
    which report PDFs it attaches with their fingerprints, and which of those steps they can retry now."""
    ident, status, document_id, error_code, read_only, read_only_error, attachments, busy, confirmed = row
    if not busy and status in ("creating", "writing"):
        # A dead process may already have written to Feishu. Preserve the claim for reconciliation.
        status = "unknown"
    report: dict = {"id": str(ident), "status": status, "document_id": document_id, "error_code": error_code}
    if attachments is None:
        # Delivered before #359: no read-only step and nothing attached.
        return report
    if document_id:
        report["read_only"] = {"state": read_only or ("working" if busy else "unknown"), "error_code": read_only_error}

    def shown(item: dict) -> str:
        if item["state"] in ("pending", "writing") and busy:
            return "working"
        return {"pending": "failed", "writing": "unknown"}.get(item["state"], item["state"])

    report["attachments"] = [
        {
            "filename": item["filename"],
            "fingerprint": item["fingerprint"],
            "state": shown(item),
            "error_code": "feishu_report_upload_unknown" if item.get("upload_pending") and not busy else item.get("error_code"),
        }
        for item in attachments
    ]
    retry = []
    if document_id and status == "unknown" and not busy and confirmed is not None:
        retry.append("body")
    if document_id and status in ("ready", "unknown") and not busy and read_only != "set":
        retry.append("read_only")
    if status == "ready" and not busy and any(item["state"] != "attached" for item in attachments) and not any(item.get("upload_pending") for item in attachments):
        retry.append("attachments")
    report["retry"] = retry
    codes = [error_code, read_only_error, *(item.get("error_code") for item in attachments)]
    report["reauthorize"] = any(isinstance(code, str) and code.rsplit(":", 1)[-1] in REAUTHORIZE_CODES for code in codes)
    return report


class _TenantClosed(Exception):
    """A notice for an enterprise that is not admitted: suppressed under a reason of its own."""


class AuthStore:
    def __init__(
        self,
        settings: Settings,
        objects=None,
        role: str = "api",
    ) -> None:
        self.settings = settings
        self.objects = objects or S3Objects(settings)
        self.role = role

    def _conn(self) -> psycopg.Connection:
        return connect(self.settings, self.role)

    def model_selection(self, tenant_id: str, *, conn=None):
        """The tenant's own model key if it has one, otherwise the platform models."""
        from product.store.model_credentials import TenantModelStore

        return TenantModelStore(self).selection(tenant_id, conn=conn)

    def model_identity(self, tenant_id: str, *, conn=None) -> dict[str, str]:
        return self.model_selection(tenant_id, conn=conn).identity

    def save_state(self, raw_state: str, return_to: str, ttl_seconds: int = 600) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO product.oauth_states (state_hash, return_to, expires_at)
                VALUES (%s, %s, %s)
                """,
                (token_hash(raw_state), return_to, _now() + timedelta(seconds=ttl_seconds)),
            )

    def consume_state(self, raw_state: str) -> str | None:
        with self._conn() as conn:
            row = conn.execute(
                """
                UPDATE product.oauth_states
                SET consumed_at = now()
                WHERE state_hash = %s AND consumed_at IS NULL AND expires_at > now()
                RETURNING return_to
                """,
                (token_hash(raw_state),),
            ).fetchone()
        return row[0] if row else None

    def save_app_ticket(self, app_id: str, ticket: str, *, issued_at: Decimal | None = None) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                """
                INSERT INTO product.app_tickets (provider, app_id, ticket, provider_event_ts)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (provider, app_id) DO UPDATE
                  SET ticket = EXCLUDED.ticket, received_at = clock_timestamp(),
                      provider_event_ts = EXCLUDED.provider_event_ts
                WHERE app_tickets.provider_event_ts IS NULL
                   OR EXCLUDED.provider_event_ts > app_tickets.provider_event_ts
                RETURNING 1
                """,
                (PROVIDER_FEISHU, app_id, ticket, issued_at),
            ).fetchone()
        return row is not None

    def app_ticket_status(self, app_id: str) -> dict[str, str]:
        with self._conn() as conn:
            row = conn.execute("SELECT received_at, provider_event_ts FROM product.app_tickets WHERE provider = %s AND app_id = %s", (PROVIDER_FEISHU, app_id)).fetchone()
        return {
            "app_ticket": "received" if row else "missing",
            "app_ticket_received_at": row[0].isoformat() if row else "",
            "app_ticket_event_timestamp": str(row[1]) if row and row[1] is not None else "",
        }

    def app_ticket(self, app_id: str) -> str | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT ticket FROM product.app_tickets WHERE provider = %s AND app_id = %s",
                (PROVIDER_FEISHU, app_id),
            ).fetchone()
        return str(row[0]) if row and row[0] else None

    def upsert_feishu_identity(self, tenant_key: str, subject: str, display_name: str = "") -> Principal:
        provider, app_id, tenant_key, subject = identity_key(PROVIDER_FEISHU, self.settings.feishu_app_id, tenant_key, subject)
        for _ in range(3):
            try:
                return self._upsert_identity_once(provider, app_id, tenant_key, subject, display_name)
            except UniqueViolation:
                continue
        raise RuntimeError("identity_upsert_conflict")

    def upsert_meego_member(self, enterprise_key: str, plugin_id: str, user_key: str, display_name: str = "") -> Principal:
        """The member of a registered Feishu Project installation, in the enterprise the registration names (#388).

        The identity is the plugin and the Feishu Project user key; ``tenant_key`` stays the enterprise's
        own key, as it is for every member of that enterprise.
        """
        provider, app_id, tenant_key, subject = identity_key(PROVIDER_MEEGO, plugin_id, enterprise_key, user_key)
        for _ in range(3):
            try:
                return self._upsert_identity_once(provider, app_id, tenant_key, subject, display_name)
            except UniqueViolation:
                continue
        raise RuntimeError("identity_upsert_conflict")

    def _upsert_identity_once(self, provider: str, app_id: str, tenant_key: str, subject: str, display_name: str) -> Principal:
        with self._conn() as conn:
            with conn.transaction():
                existing = conn.execute(
                    """
                    SELECT i.user_id, m.tenant_id, m.role, i.display_name
                    FROM product.identities i
                    JOIN product.memberships m ON m.user_id = i.user_id
                    JOIN product.tenants t ON t.id = m.tenant_id
                        AND t.provider = %s AND t.external_key = i.tenant_key
                    WHERE i.provider = %s AND i.app_id = %s AND i.tenant_key = %s AND i.subject = %s
                    """,
                    (PROVIDER_FEISHU, provider, app_id, tenant_key, subject),
                ).fetchone()
                if existing:
                    user_id, tenant_id, role, name = existing
                    if provider == PROVIDER_MEEGO and display_name and display_name != name:
                        # Feishu Project is where this person's name is kept; a Feishu identity is named at sign-in.
                        conn.execute(
                            "UPDATE product.identities SET display_name = %s WHERE provider = %s AND app_id = %s AND tenant_key = %s AND subject = %s",
                            (display_name, provider, app_id, tenant_key, subject),
                        )
                        name = display_name
                    from product.rules import install_customer_presets

                    install_customer_presets(conn, str(tenant_id))
                    self._install_rulebooks(conn, str(tenant_id))
                    return Principal(str(user_id), str(tenant_id), provider, app_id, tenant_key, subject, role, name)
                tenant_id = cast(
                    tuple[Any, ...],
                    conn.execute(
                        """
                    INSERT INTO product.tenants (id, provider, external_key, display_name)
                    VALUES (gen_random_uuid(), %s, %s, %s)
                    ON CONFLICT (provider, external_key) DO UPDATE SET display_name = EXCLUDED.display_name
                    RETURNING id
                    """,
                        (PROVIDER_FEISHU, tenant_key, "feishu:" + tenant_key),
                    ).fetchone(),
                )[0]
                user_id = cast(tuple[Any, ...], conn.execute("INSERT INTO product.users (id) VALUES (gen_random_uuid()) RETURNING id").fetchone())[0]
                conn.execute(
                    """
                    INSERT INTO product.identities (id, user_id, provider, app_id, tenant_key, subject, display_name)
                    VALUES (gen_random_uuid(), %s, %s, %s, %s, %s, %s)
                    """,
                    (user_id, provider, app_id, tenant_key, subject, display_name),
                )
                conn.execute(
                    """
                    INSERT INTO product.memberships (user_id, tenant_id, role)
                    VALUES (%s, %s, 'member')
                    ON CONFLICT (user_id, tenant_id) DO NOTHING
                    """,
                    (user_id, tenant_id),
                )
                from product.rules import install_customer_presets

                install_customer_presets(conn, str(tenant_id))
                self._install_rulebooks(conn, str(tenant_id))
                return Principal(str(user_id), str(tenant_id), provider, app_id, tenant_key, subject, "member", display_name)

    def _install_rulebooks(self, conn, tenant_id: str) -> None:
        """The rulebook revisions shipped with the product, copied in when a member of the enterprise signs in."""
        from product.store.rulebook_revisions import ensure_shipped
        from product.template_library import template_root

        ensure_shipped(conn, tenant_id, template_root(self.settings))

    def create_session(self, principal: Principal, tokens: UserTokens | None = None, ttl_seconds: int = 43200, channel: str = "web") -> str:
        # A Docs add-on token names its channel, so a request never has to look it up in two places.
        raw = (DOCS_TOKEN_PREFIX if channel == "docs" else "") + new_token()
        now = _now()
        expires_at = now + timedelta(seconds=ttl_seconds)
        if tokens is not None:
            bound = tokens.refresh_expires_at if tokens.refresh_token else tokens.access_expires_at
            if bound < expires_at:
                expires_at = bound
        with self._conn() as conn, conn.transaction():
            authorization_id = create_authorization(conn, principal, tokens)
            conn.execute(
                """
                INSERT INTO product.sessions (
                    token_hash, user_id, tenant_id, expires_at, provider_authorization_id, channel
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    token_hash(raw),
                    principal.user_id,
                    principal.tenant_id,
                    expires_at,
                    authorization_id,
                    channel,
                ),
            )
        return raw

    def load_session(self, raw: str, channel: str = "web") -> Session | None:
        with self._conn() as conn:
            conn.row_factory = cast(Any, dict_row)
            session_row = cast(
                dict[str, Any] | None,
                conn.execute(
                    """
                SELECT s.user_id, s.tenant_id, s.expires_at, a.access_token, a.refresh_token,
                       a.access_expires_at, a.refresh_expires_at, s.provider_authorization_id,
                       i.provider, i.app_id, i.tenant_key, i.subject, m.role, i.display_name, s.created_at
                FROM product.sessions s
                JOIN product.tenants t ON t.id = s.tenant_id
                JOIN product.provider_authorizations a ON a.id=s.provider_authorization_id
                    AND a.user_id=s.user_id AND a.tenant_id=s.tenant_id
                JOIN product.identities i ON i.user_id = s.user_id
                    AND i.provider = t.provider AND i.tenant_key = t.external_key
                    AND i.provider=a.provider AND i.app_id=a.app_id AND i.subject=a.subject
                JOIN product.memberships m ON m.user_id = s.user_id AND m.tenant_id = s.tenant_id
                WHERE s.token_hash = %s AND s.channel = %s AND s.revoked_at IS NULL AND s.expires_at > now()
                LIMIT 1
                """,
                    (token_hash(raw), channel),
                ).fetchone(),
            )
        if not session_row:
            return None
        principal = Principal(
            str(session_row["user_id"]),
            str(session_row["tenant_id"]),
            session_row["provider"],
            session_row["app_id"],
            session_row["tenant_key"],
            session_row["subject"],
            session_row["role"],
            session_row["display_name"],
        )
        return Session(
            principal,
            session_row["expires_at"],
            session_row["access_token"] or "",
            session_row["refresh_token"] or "",
            session_row["access_expires_at"],
            session_row["refresh_expires_at"],
            str(session_row["provider_authorization_id"]),
            signed_in_at=session_row["created_at"],
        )

    def fresh_provider_session(self, session: Session, refresh) -> Session:
        return ProviderAuthStore(self).fresh(session, refresh)

    def revoke_session(self, raw: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE product.sessions SET revoked_at = now() WHERE token_hash = %s AND revoked_at IS NULL",
                (token_hash(raw),),
            )

    def record_access_denial(self, tenant_key: str) -> None:
        """A Feishu sign-in refused because the enterprise is not admitted: counted by enterprise, never who."""
        key = tenant_key.strip()[:128]
        if not key:
            return
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO product.tenant_access_denials (tenant_key) VALUES (%s)
                   ON CONFLICT (tenant_key) DO UPDATE SET attempts = product.tenant_access_denials.attempts + 1, last_at = clock_timestamp()""",
                (key,),
            )

    def resource(self, resource_id: str) -> Resource | None:
        if not _as_uuid(resource_id):
            return None
        with self._conn() as conn:
            return self._resource(conn, resource_id)

    def round_from_work_item(self, round_id: str) -> bool:
        with self._conn() as conn:
            return self._round_from_work_item(conn, round_id)

    @staticmethod
    def _round_from_work_item(conn, round_id: str) -> bool:
        """A round started from a Feishu Project work item: it follows the work item and the enterprise, not its creator (#388)."""
        return bool(
            _as_uuid(str(round_id))
            and conn.execute("SELECT 1 FROM product.round_writeback_targets WHERE round_id = %s AND provider = 'meego' AND object_kind = 'work_item'", (str(round_id),)).fetchone()
        )

    def _may_review(self, conn, principal: Principal, round_id: str, created_by) -> bool:
        """Whether this person reviews the round and confirms its original facts, said once for every page."""
        return can_review(principal, Resource(str(round_id), principal.tenant_id, "audit_round", str(created_by)), from_work_item=self._round_from_work_item(conn, round_id))

    @staticmethod
    def _resource(conn, resource_id: str) -> Resource | None:
        parsed = _as_uuid(resource_id)
        if not parsed:
            return None
        # The creator is recorded once, on the draft, round or file itself.
        row = conn.execute(
            """SELECT r.id, r.tenant_id, r.kind, COALESCE(d.created_by, a.created_by, f.created_by)
                FROM product.resources r
                LEFT JOIN product.audit_drafts d ON d.id = r.id
                LEFT JOIN product.audit_rounds a ON a.id = r.id
                LEFT JOIN product.files f ON f.id = r.id
                WHERE r.id = %s""",
            (parsed,),
        ).fetchone()
        if not row:
            return None
        return Resource(str(row[0]), str(row[1]), row[2], str(row[3]) if row[3] else None)

    def seed_isolated_dev(self) -> None:
        with self._conn() as conn:
            with conn.transaction():
                conn.execute(
                    """
                    INSERT INTO product.tenants (id, provider, external_key, display_name)
                    VALUES (%s, %s, %s, %s), (%s, %s, %s, %s)
                    ON CONFLICT (id) DO NOTHING
                    """,
                    (TENANT_A, PROVIDER_FEISHU, "isolated-dev-a", "isolated-dev-a", TENANT_B, PROVIDER_FEISHU, "isolated-dev-b", "isolated-dev-b"),
                )
                for user_id in (USER_ALICE, USER_BOB, USER_CAROL):
                    conn.execute(
                        "INSERT INTO product.users (id) VALUES (%s) ON CONFLICT (id) DO NOTHING",
                        (user_id,),
                    )
                for name, spec in SUBJECTS.items():
                    conn.execute(
                        """
                        INSERT INTO product.identities (id, user_id, provider, app_id, tenant_key, subject, display_name)
                        VALUES (gen_random_uuid(), %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (provider, app_id, tenant_key, subject)
                        DO UPDATE SET display_name = EXCLUDED.display_name
                        """,
                        (spec["user_id"], PROVIDER_FEISHU, APP_ID, spec["tenant_key"], spec["subject"], name),
                    )
                    conn.execute(
                        """
                        INSERT INTO product.memberships (user_id, tenant_id, role)
                        VALUES (%s, %s, 'member')
                        ON CONFLICT (user_id, tenant_id) DO NOTHING
                        """,
                        (spec["user_id"], spec["tenant_id"]),
                    )

    def principal_for_fixture(self, name: str) -> Principal:
        spec = SUBJECTS[name]
        return Principal(
            spec["user_id"],
            spec["tenant_id"],
            PROVIDER_FEISHU,
            APP_ID,
            spec["tenant_key"],
            spec["subject"],
            "member",
            name,
        )

    def _version_from_row(self, row) -> FileVersion:
        return FileVersion(
            str(row[0]),
            str(row[1]),
            str(row[2]),
            row[3],
            row[4],
            int(row[5]),
            row[7],
            row[8],
            row[6],
        )

    def create_staging(
        self,
        principal: Principal,
        filename: str,
        content_type: str,
        declared_size: int,
        file_id: str | None = None,
        request_id: str | None = None,
        expected_sha256: str | None = None,
        feishu_folder_token: str | None = None,
    ) -> FileVersion:
        name = original_filename(filename)
        declared = int(declared_size)
        if declared < 0 or declared > MAX_UPLOAD_BYTES:
            raise ValueError("invalid_size")
        ctype = safe_content_type(content_type)
        if feishu_folder_token is not None and (not request_id or not isinstance(feishu_folder_token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", feishu_folder_token) or declared == 0):
            raise ValueError("invalid_drive_upload")
        if request_id is not None:
            return self._create_requested_upload(principal, name, ctype, declared, file_id, request_id, expected_sha256, feishu_folder_token=feishu_folder_token)
        if file_id:
            parsed = _as_uuid(file_id)
            if not parsed:
                raise KeyError("missing")
            resource = self.resource(parsed)
            if resource is None or resource.kind != "file":
                raise KeyError("missing")
            fid = parsed
            version_id = str(uuid.uuid4())
            key = version_object_key(principal.tenant_id, fid, version_id)
            with self._conn() as conn:
                with conn.transaction():
                    owner = conn.execute(
                        "SELECT tenant_id FROM product.files WHERE id = %s",
                        (fid,),
                    ).fetchone()
                    if not owner or str(owner[0]) != principal.tenant_id:
                        raise KeyError("missing")
                    conn.execute(
                        """
                        INSERT INTO product.file_versions
                            (id, file_id, tenant_id, original_filename, content_type, byte_size, object_key, status)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (version_id, fid, principal.tenant_id, name, ctype, declared, key, STAGING),
                    )
            return FileVersion(version_id, fid, principal.tenant_id, name, ctype, declared, key, STAGING)
        fid = str(uuid.uuid4())
        version_id = str(uuid.uuid4())
        key = version_object_key(principal.tenant_id, fid, version_id)
        with self._conn() as conn:
            with conn.transaction():
                conn.execute(
                    "INSERT INTO product.resources (id, tenant_id, kind) VALUES (%s, %s, 'file')",
                    (fid, principal.tenant_id),
                )
                conn.execute(
                    """
                    INSERT INTO product.files (id, tenant_id, created_by, original_filename)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (fid, principal.tenant_id, principal.user_id, name),
                )
                conn.execute(
                    """
                    INSERT INTO product.file_versions
                        (id, file_id, tenant_id, original_filename, content_type, byte_size, object_key, status)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (version_id, fid, principal.tenant_id, name, ctype, declared, key, STAGING),
                )
        return FileVersion(version_id, fid, principal.tenant_id, name, ctype, declared, key, STAGING)

    def _create_requested_upload(self, principal, name, ctype, declared, file_id, request_id, expected_sha256, source=None, feishu_folder_token=None) -> FileVersion:
        version_id = _as_uuid(request_id)
        fid = _as_uuid(file_id) if file_id else None
        valid_digest = isinstance(expected_sha256, str) and len(expected_sha256) == 64 and all(char in "0123456789abcdef" for char in expected_sha256)
        if not version_id or file_id and not fid or not source and not valid_digest:
            raise ValueError("invalid_upload_request")
        inputs = {"user_id": principal.user_id, "file_id": fid, "original_filename": name, "content_type": ctype, "byte_size": declared, "sha256": expected_sha256}
        if source:
            inputs["source"] = source
        if feishu_folder_token:
            inputs["feishu_folder_token"] = feishu_folder_token
        with self._conn() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("upload:" + version_id,))
            row = conn.execute(
                """SELECT id, file_id, tenant_id, original_filename, content_type, byte_size, sha256, object_key, status, upload_request
                FROM product.file_versions WHERE id = %s""",
                (version_id,),
            ).fetchone()
            if row:
                if str(row[2]) != principal.tenant_id or not row[9] or row[9].get("user_id") != principal.user_id:
                    raise KeyError("missing")
                resource = self.resource(str(row[1]))
                if resource is None or not can_read(principal, resource):
                    raise KeyError("missing")
                fixed_inputs = {key: value for key, value in row[9].items() if key != "cloud_upload"}
                if source and row[9].get("source") != source or not source and fixed_inputs != inputs:
                    raise ValueError("upload_request_conflict")
                return self._version_from_row(row)
            if fid:
                resource = self.resource(fid)
                # A new version changes the file: only its creator adds one.
                if resource is None or resource.kind != "file" or not can_modify(principal, resource):
                    raise KeyError("missing")
            else:
                fid = str(uuid.uuid4())
                conn.execute("INSERT INTO product.resources (id, tenant_id, kind) VALUES (%s, %s, 'file')", (fid, principal.tenant_id))
                conn.execute("INSERT INTO product.files (id, tenant_id, created_by, original_filename) VALUES (%s, %s, %s, %s)", (fid, principal.tenant_id, principal.user_id, name))
            key = version_object_key(principal.tenant_id, fid, version_id)
            conn.execute(
                """INSERT INTO product.file_versions (id, file_id, tenant_id, original_filename, content_type, byte_size, object_key, status, upload_request)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (version_id, fid, principal.tenant_id, name, ctype, declared, key, STAGING, Jsonb(inputs)),
            )
            return FileVersion(version_id, fid, principal.tenant_id, name, ctype, declared, key, STAGING)

    def receive_drive_upload(self, principal, request_id, file_token, doc_type, load) -> FileVersion:
        def captured():
            imported = load()
            if imported.file_token != file_token or doc_type and imported.doc_type != doc_type:
                raise ValueError("upload_request_conflict")
            origin = {"provider": "feishu", "object_kind": imported.doc_type, "object_ref": file_token}
            return ImportedFile(imported.data, imported.filename, imported.content_type, origin)

        return self._receive_import_upload(principal, request_id, {"provider": "feishu", "file_token": file_token, "doc_type": doc_type}, captured)

    def receive_meego_upload(self, principal, request_id, object_ref: str, uid: str, name: str, load) -> FileVersion:
        """Import one Meego work-item attachment; the source is bound before any bytes are read."""

        def captured():
            data, content_type = load()
            return ImportedFile(data, name, content_type, {"provider": "meego", "object_kind": "work_item_file", "object_ref": f"{object_ref}/{uid}"})

        return self._receive_import_upload(principal, request_id, {"provider": "meego", "work_item": object_ref, "uid": uid}, captured)

    def _receive_import_upload(self, principal, request_id, source, load) -> FileVersion:
        version_id = _as_uuid(request_id) if isinstance(request_id, str) else None
        if not version_id:
            raise ValueError("invalid_upload_request")
        version = self._create_requested_upload(principal, "文件导入中", "application/octet-stream", 0, None, version_id, None, source)
        # This lock spans provider I/O, but no database transaction does. A second
        # handler observes the original request instead of exporting again.
        with self._conn() as guard:
            key = {"feishu": "drive-import:", "meego": "meego-import:"}[source["provider"]] + version_id
            lock_row = guard.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", (key,)).fetchone()
            locked = bool(lock_row and lock_row[0])
            if not locked:
                return self.get_version(version.file_id, version_id) or version
            try:
                version = self.get_version(version.file_id, version_id) or version
                if version.status != STAGING:
                    return version
                inputs = self._upload_request(version)
                if inputs and inputs.get("sha256"):
                    try:
                        return self.finalize_version(version)
                    except ValueError as exc:
                        if str(exc) != "missing_object":
                            raise
                started = time.monotonic()
                try:
                    imported = load()
                except Exception as error:
                    emit("upload_import", upload_id=version_id, stage="download", elapsed_ms=int((time.monotonic() - started) * 1000), error_type=type(error).__name__, received_bytes=None)
                    raise
                size = len(imported.data)
                emit(
                    "upload_import", upload_id=version_id, stage="download", elapsed_ms=int((time.monotonic() - started) * 1000), received_bytes=size, outcome="received" if size else "empty_response"
                )
                if not size and source["provider"] == "feishu":
                    guard.execute(
                        "UPDATE product.file_versions SET status = %s, upload_request = upload_request || %s WHERE id = %s AND status = %s",
                        (FAILED, Jsonb({"failure": "empty_response"}), version_id, STAGING),
                    )
                    raise ValueError("empty_response")
                if len(imported.data) > MAX_UPLOAD_BYTES:
                    raise ValueError("too_large")
                captured = {
                    "original_filename": original_filename(imported.filename),
                    "content_type": safe_content_type(imported.content_type),
                    "byte_size": len(imported.data),
                    "sha256": sha256_bytes(imported.data),
                }
                conflict = False
                # A dead lock session cannot continue this transaction on a new
                # connection. Re-read under a row lock; never trust pre-I/O input.
                with guard.transaction():
                    row = guard.execute("SELECT upload_request, status FROM product.file_versions WHERE id = %s FOR UPDATE", (version_id,)).fetchone()
                    if not row or row[0].get("source") != source:
                        raise ValueError("upload_request_conflict")
                    if row[1] != STAGING:
                        return self.get_version(version.file_id, version_id) or version
                    inputs = row[0]
                    conflict = bool(inputs.get("sha256") and any(inputs.get(key) != value for key, value in captured.items()))
                    if conflict:
                        guard.execute("UPDATE product.file_versions SET status = %s WHERE id = %s AND status = %s", (FAILED, version_id, STAGING))
                    else:
                        updated = guard.execute(
                            """UPDATE product.file_versions SET original_filename = %s, content_type = %s, byte_size = %s, upload_request = %s
                           WHERE id = %s AND status = %s AND upload_request = %s""",
                            (captured["original_filename"], captured["content_type"], captured["byte_size"], Jsonb({**inputs, **captured}), version_id, STAGING, Jsonb(inputs)),
                        )
                        if updated.rowcount != 1:
                            raise ValueError("upload_request_conflict")
                        guard.execute("UPDATE product.files SET original_filename = %s WHERE id = %s", (captured["original_filename"], version.file_id))
                        if imported.origin:
                            guard.execute(
                                """INSERT INTO product.file_version_sources (file_version_id, provider, object_kind, object_ref)
                               VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                                (version_id, imported.origin["provider"], imported.origin["object_kind"], imported.origin["object_ref"]),
                            )
                if conflict:
                    raise ValueError("upload_content_conflict")
                current = self.get_version(version.file_id, version_id)
                if current is None:
                    raise KeyError("missing")
                return self.put_blob(current, imported.data)
            finally:
                if not guard.closed:
                    guard.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (key,))

    def _upload_request(self, version: FileVersion) -> dict | None:
        with self._conn() as conn:
            row = conn.execute("SELECT upload_request FROM product.file_versions WHERE id = %s AND file_id = %s AND tenant_id = %s", (version.id, version.file_id, version.tenant_id)).fetchone()
            return row[0] if row else None

    def upload_to_personal_drive(self, principal: Principal, request_id: str, drive: PersonalDriveClient) -> dict:
        receipt = self.get_upload_request(principal, request_id)
        if not receipt["resume_allowed"] or not receipt["file"] or receipt["file"]["status"] != READY:
            return receipt
        version = self.get_version(receipt["file"]["file_id"], receipt["file"]["id"])
        if version is None:
            raise KeyError("missing")
        with self._conn() as guard:
            key = "personal-drive:" + version.id
            locked = guard.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", (key,)).fetchone()
            if not locked or not locked[0]:
                return self.get_upload_request(principal, request_id)
            try:
                inputs = self._upload_request(version) or {}
                folder = inputs.get("feishu_folder_token")
                progress = inputs.get("cloud_upload", {})
                if not folder or progress.get("phase") in {"finishing", "ready"}:
                    return self.get_upload_request(principal, request_id)

                def save(progress):
                    nonlocal inputs
                    updated = {**inputs, "cloud_upload": progress}
                    # Use the lock-owning session after every provider response.
                    # A dead session cannot publish late state on a new connection.
                    with guard.transaction():
                        changed = guard.execute(
                            "UPDATE product.file_versions SET upload_request = %s WHERE id = %s AND upload_request = %s",
                            (Jsonb(updated), version.id, Jsonb(inputs)),
                        )
                        if changed.rowcount != 1:
                            raise ValueError("upload_request_conflict")
                    inputs = updated

                try:
                    body = self.version_bytes(version)
                    plan = progress.get("plan")
                    if not plan:
                        plan = drive.prepare(version.original_filename, len(body), folder)
                        progress = {"phase": "parts", "plan": plan, "next_part": 0}
                        save(progress)
                    for seq in range(progress.get("next_part", 0), plan["block_num"]):
                        drive.part(plan, seq, body[seq * plan["block_size"] : (seq + 1) * plan["block_size"]])
                        progress = {"phase": "parts", "plan": plan, "next_part": seq + 1}
                        save(progress)
                    save({"phase": "finishing", "plan": plan})
                    token = drive.finish(plan)
                    with guard.transaction():
                        changed = guard.execute(
                            "UPDATE product.file_versions SET upload_request = %s WHERE id = %s AND upload_request = %s",
                            (Jsonb({**inputs, "cloud_upload": {"phase": "ready", "file_token": token}}), version.id, Jsonb(inputs)),
                        )
                        if changed.rowcount != 1:
                            raise ValueError("upload_request_conflict")
                        guard.execute(
                            "INSERT INTO product.file_version_sources (file_version_id, provider, object_kind, object_ref) VALUES (%s, 'feishu', 'file', %s)",
                            (version.id, token),
                        )
                except UploadRejected as exc:
                    reason = "飞书文件权限未授权。请重新登录飞书并同意授权，再继续原请求。" if exc.needs_sign_in else "飞书未接收本次上传。请核对目录权限和剩余空间，再继续原请求。"
                    save({**progress, "reason": reason})
                except UploadUnknown:
                    # A published file may exist after finish. Keep the durable
                    # intent for read-back; never repeat that non-idempotent call.
                    if inputs.get("cloud_upload", {}).get("phase") != "finishing":
                        save({**progress, "reason": "飞书上传尚未完成，可以继续原请求。"})
            finally:
                if not guard.closed:
                    guard.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (key,))
        return self.get_upload_request(principal, request_id)

    def get_upload_request(self, principal: Principal, request_id: str) -> dict:
        parsed = _as_uuid(request_id)
        if not parsed:
            raise ValueError("invalid_upload_request")
        receipt: dict[str, Any] = {"request_id": parsed, "state": "unknown", "file": None, "reason": "尚未读到原上传请求，不能确认文件未接收。", "retry_allowed": False, "resume_allowed": False}
        with self._conn() as conn:
            row = conn.execute(
                """SELECT id, file_id, tenant_id, original_filename, content_type, byte_size, sha256, object_key, status, upload_request
                FROM product.file_versions WHERE id = %s""",
                (parsed,),
            ).fetchone()
        if not row:
            return receipt
        version = self._version_from_row(row)
        resource = self.resource(version.file_id)
        if version.tenant_id != principal.tenant_id or not row[9] or row[9].get("user_id") != principal.user_id or resource is None or not can_read(principal, resource):
            raise KeyError("missing")
        state = {STAGING: "uploading", READY: "ready", FAILED: "failed"}[version.status]
        reason = None if version.status == READY else "上传尚未完成，可沿用原请求继续传输。" if version.status == STAGING else "原上传已失败，不能继续写入该版本。"
        receipt.update(state=state, file=version.public(), resume_allowed=version.status == STAGING, reason=reason)
        if row[9].get("failure") == "empty_response" or version.status == READY and not version.byte_size:
            receipt.update(state="failed", file=None, reason="收到 0 字节，无法确认原件内容。请重新获取或排除。", retry_allowed=True, resume_allowed=False)
            return receipt
        if row[9].get("feishu_folder_token") and version.status == READY:
            cloud = row[9].get("cloud_upload", {})
            source = self.file_source(version.id)
            if cloud.get("phase") == "ready" and source and source["provider"] == "feishu" and source["object_kind"] == "file" and source["object_ref"] == cloud.get("file_token"):
                return receipt
            finishing = cloud.get("phase") in {"finishing", "ready"}
            receipt.update(
                state="unknown" if finishing else "uploading",
                resume_allowed=not finishing,
                reason="尚未确认飞书文件的创建结果，请核对原请求，不要重新上传。" if finishing else cloud.get("reason") or "文件已接收，正在存入所选飞书目录。",
            )
        if row[9].get("source") and not row[9].get("sha256"):
            receipt["file"] = None
        return receipt

    def get_version(self, file_id: str, version_id: str) -> FileVersion | None:
        fid, vid = _as_uuid(file_id), _as_uuid(version_id)
        if not fid or not vid:
            return None
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT id, file_id, tenant_id, original_filename, content_type, byte_size, sha256, object_key, status
                FROM product.file_versions
                WHERE file_id = %s AND id = %s
                """,
                (fid, vid),
            ).fetchone()
        return self._version_from_row(row) if row else None

    def readable_version(self, principal: Principal, version_id: str) -> FileVersion:
        vid = _as_uuid(version_id)
        if not vid:
            raise KeyError("missing")
        with self._conn() as conn:
            prepared = self._prepared_items(conn, principal, [{"file_version_id": vid, "role": "reference"}])
            row = conn.execute(
                "SELECT id, file_id, tenant_id, original_filename, content_type, byte_size, sha256, object_key, status FROM product.file_versions WHERE file_id = %s AND id = %s",
                (prepared[0]["file_id"], vid),
            ).fetchone()
        if row is None:
            raise KeyError("missing")
        return self._version_from_row(row)

    def read_file_version(self, principal: Principal, file_id: str, version_id: str, *, round_id: str | None = None) -> FileVersion:
        fid, vid = _as_uuid(file_id), _as_uuid(version_id)
        rid = _as_uuid(round_id) if round_id else fid
        if not fid or not vid or not rid:
            raise KeyError("missing")
        with self._conn() as conn:
            row = conn.execute(
                """SELECT f.id, f.file_id, f.tenant_id, f.original_filename, f.content_type, f.byte_size, f.sha256, f.object_key, f.status,
                    r.id, r.tenant_id, r.kind
                FROM product.file_versions f JOIN product.resources r ON r.id = %s
                WHERE f.file_id = %s AND f.id = %s AND f.tenant_id = %s
                  AND (%s OR EXISTS (SELECT 1 FROM product.round_inputs i WHERE i.round_id = r.id AND i.file_version_id = f.id))""",
                (rid, fid, vid, principal.tenant_id, round_id is None),
            ).fetchone()
        # Read through the round that froze it, or through the file itself; either way within the enterprise.
        if row is None or row[11] != ("audit_round" if round_id else "file"):
            raise KeyError("missing")
        if not can_read(principal, Resource(str(row[9]), str(row[10]), row[11])):
            raise KeyError("missing")
        return self._version_from_row(row[:9])

    def put_blob(self, version: FileVersion, body: bytes) -> FileVersion:
        if len(body) > MAX_UPLOAD_BYTES:
            raise ValueError("invalid_size")
        current = self.get_version(version.file_id, version.id)
        if current is None:
            raise ObjectExists()
        inputs = self._upload_request(current)
        if inputs and (len(body) != inputs["byte_size"] or sha256_bytes(body) != inputs["sha256"]):
            raise ValueError("upload_content_conflict")
        if current.status != STAGING:
            if inputs and current.status == READY and current.sha256 == inputs["sha256"]:
                return current
            raise ObjectExists()
        try:
            self.objects.put_exclusive(current.object_key, body, current.content_type)
        except ObjectExists:
            if not inputs:
                raise
            present = self.objects.get(current.object_key)
            if len(present) != inputs["byte_size"] or sha256_bytes(present) != inputs["sha256"]:
                raise ValueError("upload_content_conflict")
        if inputs:
            return self.finalize_version(current)
        with self._conn() as conn:
            row = conn.execute(
                """
                UPDATE product.file_versions
                SET byte_size = %s
                WHERE id = %s AND file_id = %s AND status = %s
                RETURNING id, file_id, tenant_id, original_filename, content_type, byte_size, sha256, object_key, status
                """,
                (len(body), current.id, current.file_id, STAGING),
            ).fetchone()
        if row is None:
            latest = self.get_version(version.file_id, version.id)
            if latest is None or latest.status != READY:
                try:
                    self.objects.delete(current.object_key)
                except Exception:
                    pass
            raise ObjectExists()
        return self._version_from_row(row)

    def finalize_version(self, version: FileVersion, expected_sha256: str | None = None) -> FileVersion:
        inputs = self._upload_request(version)
        if inputs:
            if expected_sha256 and expected_sha256 != inputs["sha256"]:
                raise ValueError("sha256_conflict")
            expected_sha256 = inputs["sha256"]
        if version.status == READY:
            if expected_sha256 and version.sha256 and expected_sha256 != version.sha256:
                raise ValueError("sha256_conflict")
            return version
        if version.status != STAGING:
            raise ValueError("not_staging")
        try:
            body = self.objects.get(version.object_key)
        except ObjectMissing as exc:
            raise ValueError("missing_object") from exc
        digest = sha256_bytes(body)
        if expected_sha256 and expected_sha256 != digest or inputs and len(body) != inputs["byte_size"]:
            with self._conn() as conn:
                conn.execute(
                    """
                    UPDATE product.file_versions
                    SET status = %s, sha256 = %s, byte_size = %s
                    WHERE id = %s AND status = %s
                    """,
                    (FAILED, digest, len(body), version.id, STAGING),
                )
            raise ValueError("sha256_mismatch")
        with self._conn() as conn:
            row = conn.execute(
                """
                UPDATE product.file_versions
                SET status = %s, sha256 = %s, byte_size = %s, finalized_at = now()
                WHERE id = %s AND status = %s
                RETURNING id, file_id, tenant_id, original_filename, content_type, byte_size, sha256, object_key, status
                """,
                (READY, digest, len(body), version.id, STAGING),
            ).fetchone()
        if row:
            return self._version_from_row(row)
        current = self.get_version(version.file_id, version.id)
        if current and current.status == READY and current.sha256 == digest:
            return current
        raise ValueError("finalize_conflict")

    def version_bytes(self, version: FileVersion) -> bytes:
        if version.status != READY or not version.sha256:
            raise ValueError("not_ready")
        body = self.objects.get(version.object_key)
        if sha256_bytes(body) != version.sha256:
            raise ValueError("object_mutated")
        return body

    def reap_staging(self, max_age_seconds: int) -> int:
        if max_age_seconds < 0:
            raise ValueError("invalid_age")
        with self._conn() as conn:
            rows = conn.execute(
                """
                UPDATE product.file_versions
                SET status = %s
                WHERE status = %s AND created_at < now() - make_interval(secs => %s)
                RETURNING object_key
                """,
                (FAILED, STAGING, max_age_seconds),
            ).fetchall()
        for row in rows:
            try:
                self.objects.delete(row[0])
            except Exception:
                continue
        return len(rows)

    def accept_file_validation(self, principal, request_id, source_file_id, source_file_version_id, scope=None, *, resume_attempt: int | None = None) -> dict:
        kind = "file_validation"
        try:
            job_id, file_id, version_id = (str(uuid.UUID(str(value))) for value in (request_id, source_file_id, source_file_version_id))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("invalid_rule_request") from None
        payload = {"source_file_id": file_id, "source_file_version_id": version_id, "initiating_user_id": principal.user_id}
        if scope is not None:
            # A check under a declared type is only ever used by a task that declares that type for the file.
            if scope != {"customer_preference": "UAES", "preset_key": "U13"} and _declared_scope(scope) is None:
                raise ValueError("invalid_validation_scope")
            payload["scope"] = dict(scope)
        with self._conn() as conn:
            with conn.transaction():
                prepared = self._prepared_items(conn, principal, [{"file_version_id": payload["source_file_version_id"], "role": "reference"}])
                if prepared[0]["file_id"] != payload["source_file_id"]:
                    raise KeyError("missing")
                # Only a new request can enqueue a check with a new identity. A resume must find the original.
                if resume_attempt is None and conn.execute("SELECT 1 FROM engine.jobs WHERE id = %s", (job_id,)).fetchone() is None:
                    ensure_intake_open(conn)
                    initial = {**payload, "model_identity": self.model_identity(principal.tenant_id, conn=conn)}
                    conn.execute(
                        """INSERT INTO engine.jobs (id, tenant_id, kind, payload, status)
                        VALUES (%s, %s, %s, %s, 'queued') ON CONFLICT (id) DO NOTHING""",
                        (job_id, principal.tenant_id, kind, Jsonb(initial)),
                    )
                row = conn.execute(
                    """SELECT payload, status, result, lease_until < now(), attempt FROM engine.jobs
                    WHERE id = %s AND tenant_id = %s AND kind = %s FOR UPDATE""",
                    (job_id, principal.tenant_id, kind),
                ).fetchone()
                if row is None:
                    raise KeyError("missing")
                # An idempotent retry keeps the original accepted provider,
                # even if personal settings changed while the job was queued.
                original, status, result, expired, attempt = row
                if {key: value for key, value in original.items() if key != "model_identity"} != payload:
                    raise ValueError("idempotency_conflict")
                if status == "leased" and expired and resume_attempt == attempt and _declared_scope(scope) is None:
                    # The locked check has no model or external effects. Fence the lost attempt before
                    # releasing it. A late completion and a second resume can only observe the winner.
                    ensure_intake_open(conn)
                    conn.execute(
                        """UPDATE engine.attempts SET finished_at = now(), outcome = 'cancelled'
                        WHERE job_id = %s AND attempt = %s AND finished_at IS NULL""",
                        (job_id, attempt),
                    )
                    conn.execute(
                        """UPDATE engine.jobs SET status = 'queued', lease_owner = NULL, lease_until = NULL, updated_at = now()
                        WHERE id = %s""",
                        (job_id,),
                    )
                    status = "queued"
                return _file_job_view(job_id, original, status, result, bool(expired), resume_attempt=attempt)

    def get_file_validation(self, principal, job_id: str) -> dict:
        return self._get_file_job(principal, job_id, "file_validation")

    def latest_file_validation(self, principal, file_id: str, version_id: str) -> dict | None:
        return self._latest_file_job(principal, file_id, version_id, "file_validation")

    def _latest_file_job(self, principal, file_id: str, version_id: str, kind: str) -> dict | None:
        with self._conn() as conn:
            prepared = self._prepared_items(conn, principal, [{"file_version_id": version_id, "role": "reference"}])
            if prepared[0]["file_id"] != file_id:
                raise KeyError("missing")
            # Task recognition has fixed references; this legacy read is standalone.
            row = conn.execute(
                """SELECT id FROM engine.jobs WHERE tenant_id = %s AND kind = %s
                AND payload->>'source_file_version_id' = %s
                AND NOT (payload ? 'task_id')
                ORDER BY created_at DESC, id DESC LIMIT 1""",
                (principal.tenant_id, kind, version_id),
            ).fetchone()
        return self._get_file_job(principal, str(row[0]), kind) if row else None

    def _get_file_job(self, principal, job_id: str, kind: str) -> dict:
        parsed = _as_uuid(job_id)
        if not parsed:
            raise KeyError("missing")
        with self._conn() as conn:
            return self._file_jobs(conn, principal, [parsed], kind)[parsed]

    def _file_jobs(self, conn, principal: Principal, job_ids: list[str], kind: str) -> dict:
        if any(not _as_uuid(job_id) for job_id in job_ids):
            raise KeyError("missing")
        if not job_ids:
            return {}
        rows = conn.execute(
            """SELECT id, payload, status, result, lease_until < now(), attempt FROM engine.jobs
            WHERE id = ANY(%s::uuid[]) AND tenant_id = %s AND kind = %s""",
            (job_ids, principal.tenant_id, kind),
        ).fetchall()
        if len(rows) != len(set(job_ids)):
            raise KeyError("missing")
        for task_id in {row[1]["task_id"] for row in rows if row[1].get("task_id")}:
            self._task_draft(conn, principal, task_id, modify=False)
        sources = {row[1]["source_file_version_id"] for row in rows}
        self._prepared_items(conn, principal, [{"file_version_id": version_id, "role": "reference"} for version_id in sources])
        return {
            str(row[0]): _file_job_view(
                str(row[0]),
                row[1],
                row[2],
                row[3],
                bool(row[4]),
                resume_attempt=row[5] if kind == "file_validation" and row[1].get("initiating_user_id") == principal.user_id else None,
            )
            for row in rows
        }

    def _reaudit_source(self, conn, principal: Principal, predecessor_id: str) -> dict:
        resource = self._resource(conn, predecessor_id)
        if not resource or resource.kind != "audit_round" or not can_read(principal, resource):
            raise KeyError("missing")
        row = conn.execute(
            """SELECT r.execution, d.customer_preference,
            CASE WHEN d.task_fingerprint IS NOT NULL THEN d.id END
            FROM product.audit_rounds r LEFT JOIN product.audit_drafts d ON d.id = r.source_draft_id WHERE r.id = %s""",
            (predecessor_id,),
        ).fetchone()
        if not row or row[0] not in {"completed", "failed"}:
            raise ValueError("reaudit_source_not_finished")
        if row[2]:
            self._task_draft(conn, principal, str(row[2]), modify=False)
        materials = conn.execute(
            """SELECT i.file_version_id, i.role, i.rule_version_id, i.rule_title, i.rule_body, j.result
            FROM product.round_inputs i JOIN product.audit_rounds r ON r.id = i.round_id
            LEFT JOIN product.draft_items di ON di.draft_id = r.source_draft_id AND di.file_version_id = i.file_version_id
            LEFT JOIN engine.jobs j ON j.id = di.analysis_job_id
            WHERE i.round_id = %s ORDER BY di.position NULLS LAST, i.file_version_id""",
            (predecessor_id,),
        ).fetchall()
        return {
            "customer_preference": row[1],
            "target": self._target_row(conn, "round_writeback_targets", "round_id", predecessor_id),
            "task_id": str(row[2]) if row[2] else None,
            "inputs": {
                str(item[0]): {
                    "role": item[1],
                    "rule_id": str(item[2]) if item[2] else None,
                    "rule": {"id": str(item[2]), "title": item[3], "body": item[4]} if item[2] else None,
                    "recognition": item[5] or {},
                }
                for item in materials
            },
        }

    @staticmethod
    def _repository_audit_rules(conn, tenant_id: str, customer: str, *, require_complete: bool = True) -> list[dict]:
        """Only this image's product presets may match a new audit."""
        from audit.presets import preset_rule_body

        from product.customers import in_type_set
        from product.store.suites import repository_leaves

        expected = {leaf.source_entry: body for leaf in repository_leaves().values() if leaf.customer == customer and in_type_set(body := preset_rule_body(customer, leaf.source_entry))}
        rows = conn.execute(
            """SELECT id, title, body, created_at, predecessor_id FROM product.rule_versions
               WHERE tenant_id=%s AND rulebook_revision_id IS NULL
                 AND case_context->>'origin'='product_preset' AND body->'customers'=to_jsonb(ARRAY[%s::text])
               ORDER BY created_at DESC, id DESC""",
            (tenant_id, customer),
        ).fetchall()
        found = {}
        fields = ("kind", "type", "rule_profile", "customers", "models", "parts")
        for identifier, title, body, created_at, predecessor_id in rows:
            key = body.get("preset_key")
            if expected.get(key) == body and key not in found:
                found[key] = {
                    "id": str(identifier),
                    "title": title,
                    "created_at": created_at.isoformat(),
                    "predecessor_id": str(predecessor_id) if predecessor_id else None,
                    "customer_scope": "restricted",
                    **{field: body[field] for field in fields},
                }
        if require_complete and expected.keys() != found.keys():
            raise ValueError("repository_checker_not_installed")
        return list(found.values())

    def audit_rule_choices(self, tenant_id: str) -> list[dict]:
        from product.customers import CUSTOMERS

        with self._conn() as conn:
            return [rule for customer in CUSTOMERS for rule in self._repository_audit_rules(conn, tenant_id, customer.key, require_complete=False)]

    @staticmethod
    def _original_rule_label(rule: dict | None) -> list[dict]:
        """Display-only ancestry: never an available rule for a new task."""
        return [{"id": rule["id"], "title": rule["title"] + " · 原审核版本"}] if rule else []

    def reaudit_inputs(self, principal: Principal, predecessor_id: str) -> dict:
        """Prepare from frozen inputs; reading creates no Task, audit, usage or review."""
        with self._conn() as conn:
            source = self._reaudit_source(conn, principal, predecessor_id)
            files = []
            for vid, material in source["inputs"].items():
                prepared = self._prepared_items(conn, principal, [{"file_version_id": vid, "role": "reference"}])[0]
                version = self.get_version(prepared["file_id"], vid)
                if version is None:
                    raise KeyError("missing")
                checked = self.latest_file_validation(principal, version.file_id, vid)
                rule = material["rule"]
                options = self._original_rule_label(rule)
                origin = conn.execute("SELECT upload_request->'source' FROM product.file_versions WHERE id=%s AND tenant_id=%s", (vid, principal.tenant_id)).fetchone()
                imported = origin[0] if origin and isinstance(origin[0], dict) and origin[0].get("provider") == "feishu" else None
                source_row = conn.execute("SELECT provider, object_kind FROM product.file_version_sources WHERE file_version_id=%s", (vid,)).fetchone()
                files.append(
                    {
                        # The same file snapshot a task shows, so the recognition receipt for these inputs can be matched to them.
                        "file": version.public() | {"origin": public_target({"provider": source_row[0], "object_kind": source_row[1]} if source_row else None)},
                        "selection": "selected",
                        "removal_reason": None,
                        "validation": checked["result"] if checked and checked["status"] == "succeeded" else {"state": "pending", "reasons": ["文件待检查。"]},
                        **({"validation_id": checked["id"]} if checked else {}),
                        "match": None,
                        **({"rule_options": options} if rule else {"reference_only": True}),
                        **({"feishu_file_token": imported["file_token"]} if imported and imported.get("file_token") else {}),
                    }
                )
            result = {"predecessor_id": predecessor_id, "customer_preference": source["customer_preference"], "files": files}
            if (target := source["target"]) and target["provider"] == "meego" and target["object_kind"] == "work_item":
                result["source"] = {"kind": "meego_work_item"}
            return result

    def create_audit_task(self, principal: Principal, body: dict, *, usage_policy=None, meego_first_target: str | None = None, declared_types: Mapping[str, str] | None = None) -> dict:
        """``declared_types``: what the caller already knows each file to be, by ``file_version_id`` — the type code of
        a file to audit, or the kind of a ``reference_only`` file. Such a file's type is never inferred; only an
        authenticated intake that owns this knowledge (a Feishu Project column bound to one type) passes it."""
        request_id = _as_uuid(str(body.get("request_id") or ""))
        revising = "task_id" in body or "expected_revision" in body
        promoting = "source_draft_id" in body or "expected_draft_revision" in body
        task_id = _as_uuid(str(body.get("task_id") or "")) if revising else _as_uuid(str(body.get("source_draft_id") or "")) if promoting else request_id
        expected = body.get("expected_revision")
        preparation_revision = body.get("expected_draft_revision")
        if promoting and (revising or type(preparation_revision) is not int or preparation_revision < 0):
            raise ValueError("invalid_draft_revision")
        files = body.get("files")
        customer = body.get("customer_preference")
        predecessor = _as_uuid(str(body.get("predecessor_id") or ""))
        if body.get("predecessor_id") and not predecessor:
            raise ValueError("invalid_task_request")
        if not request_id or not task_id or not isinstance(files, list) or not files:
            raise ValueError("invalid_task_request")
        # Every task names the rule set a person chose; nothing is inferred from the files.
        if by_key(customer) is None:
            raise ValueError("customer_required")
        if revising and (type(expected) is not int or expected < 0):
            raise ValueError("invalid_task_revision")
        normalized: list[dict[str, Any]] = []
        for raw in files:
            if not isinstance(raw, dict):
                raise ValueError("invalid_task_request")
            vid, validation_id = _as_uuid(str(raw.get("file_version_id") or "")), _as_uuid(str(raw.get("validation_id") or ""))
            selection, reason = raw.get("selection"), raw.get("removal_reason")
            if (
                not vid
                or not isinstance(selection, str)
                or selection not in {"selected", "unselected", "removed"}
                or (not validation_id and (selection != "removed" or raw.get("validation_id") is not None))
            ):
                raise ValueError("invalid_task_request")
            if selection == "removed":
                if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
                    raise ValueError("invalid_removal_reason")
                reason = reason.strip()
            elif reason is not None:
                raise ValueError("invalid_removal_reason")
            normalized.append({"file_version_id": vid, "validation_id": validation_id, "selection": selection, "removal_reason": reason})
            if raw.get("replacement_of_file_version_id"):
                replacement = _as_uuid(str(raw["replacement_of_file_version_id"]))
                if not replacement or replacement == vid:
                    raise ValueError("invalid_task_request")
                normalized[-1]["replacement_of_file_version_id"] = replacement
            if raw.get("preferred_rule_version_id"):
                preferred = _as_uuid(str(raw["preferred_rule_version_id"]))
                if not preferred:
                    raise ValueError("invalid_task_request")
                normalized[-1]["preferred_rule_version_id"] = preferred
            if raw.get("reference_only") is not None and type(raw["reference_only"]) is not bool:
                raise ValueError("invalid_task_request")
            if raw.get("reference_only"):
                normalized[-1]["reference_only"] = True
        if not any(row["selection"] == "selected" for row in normalized):
            raise ValueError("selected_file_required")
        if declared_types:
            rows = {row["file_version_id"]: row for row in normalized}
            for key, value in declared_types.items():
                row = rows.get(_as_uuid(str(key or "")) or "")
                # A prepared upload carries no declaration, and a rule chosen by hand already names the type.
                if promoting or row is None or row.get("preferred_rule_version_id") or not isinstance(value, str) or not value.strip() or len(value) > 100:
                    raise ValueError("invalid_task_request")
                # On the row, so the request's identity includes it only when something is declared.
                row["declared_type"] = value.strip()
        # The writeback target is fixed with the task's first inputs; revising or promoting keeps the one already saved.
        target = normalize_external_ref(body["writeback_target"]) if body.get("writeback_target") is not None else None
        if meego_first_target is not None:
            if target or revising or predecessor:
                raise ValueError("writeback_target_conflict")
            # Only the authenticated Meego intake route may supply this argument.
            target = {"provider": "meego", "object_kind": "work_item", "object_ref": meego_first_target}
        if target and (revising or (promoting and meego_first_target is None)):
            raise ValueError("writeback_target_conflict")
        inputs: dict[str, Any] = {"files": normalized, "customer_preference": customer}
        if "expected_upload_revision" in body:
            if not revising or type(body["expected_upload_revision"]) is not int or body["expected_upload_revision"] < 1:
                raise ValueError("invalid_draft_revision")
            inputs["expected_upload_revision"] = body["expected_upload_revision"]
        if "added_uploads" in body:
            if not revising:
                raise ValueError("invalid_task_request")
            additions = normalize_preparation({"version": 1, "customer_preference": customer, "uploads": body["added_uploads"], "files": normalized})
            inputs["added_uploads"] = additions["uploads"]
        if target:
            inputs["writeback_target"] = target
        if predecessor:
            inputs["predecessor_id"] = predecessor
        if revising:
            inputs.update(task_id=task_id, expected_revision=expected)
        if promoting:
            inputs.update(source_draft_id=task_id, expected_draft_revision=preparation_revision)
        # The former mode stays in the hash so replays of existing Task requests keep their identity.
        fingerprint = hashlib.sha256(json.dumps({**inputs, "analysis_mode": "standard"}, sort_keys=True).encode()).hexdigest()
        with self._conn() as conn, conn.transaction():
            if meego_first_target is not None:
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"meego-first:{principal.tenant_id}:{meego_first_target}",))
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("recognition-request:" + request_id,))
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("recognition:" + task_id,))
            if revising:
                draft = self._task_draft(conn, principal, task_id, lock=True, modify=True)
                if (str(draft["predecessor_id"]) if draft["predecessor_id"] else None) != predecessor:
                    raise ValueError("task_input_locked")
                receipt = conn.execute("SELECT tenant_id, kind, payload FROM engine.jobs WHERE id = %s", (request_id,)).fetchone()
                if receipt:
                    if str(receipt[0]) != principal.tenant_id:
                        raise KeyError("missing")
                    accepted = receipt[2].get("recognition_request") or {}
                    if receipt[1] != "file_analysis" or receipt[2].get("task_id") != task_id or accepted.get("fingerprint") != fingerprint:
                        raise ValueError("idempotency_conflict")
                    return self._recognition_public(conn, principal, task_id)
                if conn.execute("SELECT 1 FROM product.resources WHERE id = %s", (request_id,)).fetchone():
                    raise ValueError("idempotency_conflict")
                if draft["input_revision"] != expected:
                    raise ValueError("task_revision_conflict")
                if draft["status"] != "open" or draft["task_completion_reason"]:
                    raise ValueError("task_input_locked")
                previous = {str(row[0]) for row in conn.execute("SELECT file_version_id FROM product.draft_items WHERE draft_id = %s", (task_id,)).fetchall()}
                if not previous.issubset({row["file_version_id"] for row in normalized}):
                    raise ValueError("task_file_provenance_required")
                context = dict(draft["case_context"] or {})
                pending = context.pop(PENDING_UPLOAD_KEY, {})
                if pending.get("revision") != inputs.get("expected_upload_revision"):
                    raise ValueError("draft_revision_conflict")
                if pending:
                    # Consume exactly the saved choices under the same lock as recognition.
                    additions = pending["preparation"]
                    if preparation_inputs(additions) != {key: inputs[key] for key in ("files", "customer_preference", "predecessor_id") if key in inputs} or "added_uploads" in inputs:
                        raise ValueError("upload_preparation_input_conflict")
                if pending or "added_uploads" in inputs:
                    if self.draft_writeback(conn, task_id):
                        raise ValueError("task_input_locked")
                    check_transfers(additions, lambda key: self.get_upload_request(principal, key))
                    # The original preparation identifies tasks promoted from a draft.
                    # After a rematch only exclusions need storage outside the recognized inputs.
                    prior_ids = {item["request_id"] for item in context.get(PREPARATION_KEY, {}).get("uploads", []) + context.get(EXTRA_EXCLUSIONS_KEY, [])}
                    if any(item["request_id"] in prior_ids for item in additions["uploads"]):
                        raise ValueError("upload_preparation_identity_conflict")
                    if excluded := transfer_exclusions(additions):
                        context.setdefault(EXTRA_EXCLUSIONS_KEY, []).extend(excluded)
                    conn.execute("UPDATE product.audit_drafts SET case_context=%s WHERE id=%s", (Jsonb(context), task_id))
                revision = expected + 1
                self._recognition_inputs(conn, principal, task_id, normalized, customer, revision, request_id, fingerprint)
                conn.execute(
                    """UPDATE product.audit_drafts SET input_revision = %s, recognition_request_id = %s,
                    customer_preference = %s, updated_at = now() WHERE id = %s""",
                    (revision, request_id, customer, task_id),
                )
                return self._recognition_public(conn, principal, task_id)
            existing = conn.execute("SELECT task_fingerprint FROM product.audit_drafts WHERE id = %s", (task_id,)).fetchone()
            if existing and existing[0] is not None:
                self._task_draft(conn, principal, task_id, modify=True)
                if existing[0] != fingerprint:
                    raise ValueError("idempotency_conflict")
                if promoting:
                    receipt = conn.execute("SELECT kind, payload FROM engine.jobs WHERE id = %s AND tenant_id = %s", (request_id, principal.tenant_id)).fetchone()
                    if not receipt or receipt[0] != "file_analysis" or receipt[1].get("task_id") != task_id or (receipt[1].get("recognition_request") or {}).get("fingerprint") != fingerprint:
                        raise ValueError("idempotency_conflict")
                return self._recognition_public(conn, principal, task_id)
            if meego_first_target is not None:
                item_tasks = self.list_audit_tasks(principal, target=target, projection="item_head", snapshot=conn)
                # What another person prepared and nobody accepted does not hold the work item: this person may prepare
                # their own, and whichever is submitted replaces the other (#388). Anything else is continued or re-audited.
                if item_tasks and not all(row["state"] != "completed" and not row["round_id"] and not row["creator"]["mine"] for row in item_tasks):
                    current = next((row for row in item_tasks if row["state"] != "completed"), item_tasks[0])
                    raise MeegoFirstTaskExists(current["id"])
            if promoting:
                with conn.cursor(row_factory=dict_row) as cur:
                    cur.execute("SELECT * FROM product.audit_drafts WHERE id = %s FOR UPDATE", (task_id,))
                    preparation_draft = cur.fetchone()
                if not preparation_draft or str(preparation_draft["tenant_id"]) != principal.tenant_id or str(preparation_draft["created_by"]) != principal.user_id:
                    raise KeyError("missing")
                self._require_preparation_owner(conn, principal, task_id)
                preparation = (preparation_draft["case_context"] or {}).get(PREPARATION_KEY)
                if preparation_draft["task_fingerprint"] is not None:
                    raise ValueError("idempotency_conflict")
                if not preparation or preparation_draft["status"] != DRAFT_OPEN:
                    raise ValueError("task_input_locked")
                if preparation_draft["input_revision"] != preparation_revision:
                    raise ValueError("draft_revision_conflict")
                intent_fields = {"source_draft_id", "expected_draft_revision"}
                if meego_first_target is not None:
                    old_target = self.draft_writeback(conn, task_id)
                    if old_target and old_target != target:
                        raise ValueError("writeback_target_conflict")
                    # The work-item target was verified on this request, not set by the upload form.
                    intent_fields.add("writeback_target")
                submitted = {key: value for key, value in inputs.items() if key not in intent_fields}
                if preparation_inputs(preparation) != submitted:
                    raise ValueError("upload_preparation_input_conflict")
                check_transfers(preparation, lambda key: self.get_upload_request(principal, key))
                if request_id != task_id and conn.execute("SELECT 1 FROM product.resources WHERE id = %s", (request_id,)).fetchone():
                    raise ValueError("idempotency_conflict")
            elif conn.execute("SELECT 1 FROM product.resources WHERE id = %s", (task_id,)).fetchone():
                raise KeyError("missing")
            # Initial creation and rematching share the endpoint's request identity.
            prior_job = conn.execute("SELECT tenant_id FROM engine.jobs WHERE id = %s", (request_id,)).fetchone()
            if prior_job:
                if str(prior_job[0]) != principal.tenant_id:
                    raise KeyError("missing")
                raise ValueError("idempotency_conflict")
            if principal.provider != PROVIDER_MEEGO:
                # A Feishu Project member only prepares; the enterprise's own eligibility is checked when it approves (#388).
                self._check_usage_policy(conn, principal, usage_policy)
            if predecessor:
                inherited = self._reaudit_source(conn, principal, predecessor)["target"]
                if inherited and inherited["provider"] == "meego" and inherited["object_kind"] == "work_item":
                    existing_target = self.draft_writeback(conn, task_id) if promoting else target
                    if existing_target is not None and existing_target != inherited:
                        raise ValueError("writeback_target_conflict")
                    target = inherited
            day = cast(tuple, conn.execute("SELECT (now() AT TIME ZONE 'UTC')::date").fetchone())[0]
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"task-number:{principal.tenant_id}:{day}",))
            sequence = cast(tuple, conn.execute("SELECT COALESCE(MAX(task_sequence), 0) + 1 FROM product.audit_drafts WHERE tenant_id = %s AND task_day = %s", (principal.tenant_id, day)).fetchone())[
                0
            ]
            if promoting:
                conn.execute(
                    """UPDATE product.audit_drafts SET task_fingerprint = %s, task_day = %s,
                    task_sequence = %s, customer_preference = %s, predecessor_id = %s, input_revision = 0,
                    recognition_request_id = %s, updated_at = now() WHERE id = %s""",
                    (fingerprint, day, sequence, customer, predecessor, request_id, task_id),
                )
            else:
                conn.execute("INSERT INTO product.resources (id, tenant_id, kind) VALUES (%s, %s, 'audit_draft')", (task_id, principal.tenant_id))
                conn.execute(
                    """INSERT INTO product.audit_drafts (id, tenant_id, created_by, status, task_fingerprint, task_day, task_sequence, customer_preference, predecessor_id)
                    VALUES (%s, %s, %s, 'open', %s, %s, %s, %s, %s)""",
                    (task_id, principal.tenant_id, principal.user_id, fingerprint, day, sequence, customer, predecessor),
                )
            self._recognition_inputs(conn, principal, task_id, normalized, customer, 0, request_id if promoting else None, fingerprint if promoting else None)
            if target:
                self.save_draft_writeback(conn, task_id, target)
            return self._recognition_public(conn, principal, task_id)

    def _recognition_rules(self, conn, principal, customer):
        from product.rules import install_customer_presets

        # Existing sessions also get the release's presets when starting a new task.
        try:
            candidates = self._repository_audit_rules(conn, principal.tenant_id, customer)
        except ValueError as exc:
            if str(exc) != "repository_checker_not_installed":
                raise
            install_customer_presets(conn, principal.tenant_id)
            candidates = self._repository_audit_rules(conn, principal.tenant_id, customer)
        return candidates

    @staticmethod
    def _prior_analysis(conn, draft_id):
        return {
            str(vid): (str(job), payload, status, result or {})
            for vid, job, payload, status, result in conn.execute(
                """SELECT i.file_version_id, j.id, j.payload, j.status, j.result FROM product.draft_items i
               JOIN engine.jobs j ON j.id = i.analysis_job_id WHERE i.draft_id = %s AND j.kind = 'file_analysis'""",
                (draft_id,),
            ).fetchall()
        }

    def recognize_draft(self, principal, draft_id: str, revision: int, *, usage_policy=None) -> list[dict]:
        """Start only valid inputs. Saves retain each job until that input changes."""
        if not _as_uuid(draft_id):
            raise KeyError("missing")
        with self._conn() as conn, conn.transaction():
            self._require_preparation_owner(conn, principal, draft_id)
            draft = conn.execute("SELECT case_context, input_revision FROM product.audit_drafts WHERE id=%s AND status='open' AND task_fingerprint IS NULL FOR UPDATE", (draft_id,)).fetchone()
            if not draft or draft[1] != revision:
                raise ValueError("draft_revision_conflict")
            preparation = draft[0][PREPARATION_KEY]
            customer = preparation.get("customer_preference")
            if not customer:
                raise ValueError("customer_required")
            prior = self._prior_analysis(conn, draft_id)
            candidates = None
            for row in preparation["files"]:
                vid = row["file_version_id"]
                if vid in prior or not row["validation_id"] or row["selection"] != "selected":
                    continue
                check = self.get_file_validation(principal, row["validation_id"])
                if check["source_file_version_id"] != vid or check["status"] != "succeeded" or (check.get("result") or {}).get("state") != "valid":
                    continue
                scope = check.get("scope")
                if scope and (customer != "UAES" or scope != {"customer_preference": "UAES", "preset_key": "U13"}):
                    continue
                if row.get("photo") and not scope:
                    continue
                if candidates is None:
                    ensure_intake_open(conn)
                    self._check_usage_policy(conn, principal, usage_policy)
                    candidates = self._recognition_rules(conn, principal, customer)
                    identity = self.model_identity(principal.tenant_id, conn=conn)
                preferred = row.get("preferred_rule_version_id")
                rules = [item for item in candidates if item["id"] == preferred] if preferred else candidates
                if not rules:
                    continue
                job = str(uuid.uuid4())
                payload = {
                    "task_id": draft_id,
                    "task_revision": revision,
                    "preparing": True,
                    "initiating_user_id": principal.user_id,
                    "model_identity": identity,
                    "source_file_id": check["source_file_id"],
                    "source_file_version_id": vid,
                    "document_type": "",
                    "candidate_rules": rules,
                    "customer_preference": customer,
                    "reference_only": row.get("reference_only", False),
                    "validation_scope": scope,
                    **({"preferred_rule_version_id": preferred} if preferred else {}),
                }
                conn.execute("INSERT INTO engine.jobs (id, tenant_id, kind, payload, status) VALUES (%s, %s, 'file_analysis', %s, 'queued')", (job, principal.tenant_id, Jsonb(payload)))
                conn.execute("UPDATE product.draft_items SET analysis_job_id=%s WHERE draft_id=%s AND file_version_id=%s", (job, draft_id, vid))
            return self._draft_matches(conn, draft_id)

    @staticmethod
    def _draft_matches(conn, draft_id):
        rows = conn.execute(
            """SELECT i.file_version_id, j.status, j.result FROM product.draft_items i
            JOIN engine.jobs j ON j.id=i.analysis_job_id WHERE i.draft_id=%s""",
            (draft_id,),
        ).fetchall()
        return [
            {
                "file_version_id": str(vid),
                "state": "matching" if status in {"leased", "queued"} else (result or {}).get("matching_status", "failed"),
                "document_type": (result or {}).get("document_type"),
            }
            for vid, status, result in rows
        ]

    def _recognition_inputs(self, conn, principal, task_id, files, customer, revision, request_id=None, fingerprint=None) -> None:
        prepared = self._prepared_items(conn, principal, [{"file_version_id": row["file_version_id"], "role": "reference"} for row in files])
        validation_scopes = {}
        for row, source in zip(files, prepared):
            if row["selection"] == "removed" and row["validation_id"] is None:
                continue
            validation = self.get_file_validation(principal, row["validation_id"])
            if validation["source_file_version_id"] != row["file_version_id"] or validation["source_file_id"] != source["file_id"]:
                raise ValueError("file_validation_required")
            if row["selection"] != "removed" and (validation["status"] != "succeeded" or (validation.get("result") or {}).get("state") != "valid"):
                raise ValueError("file_validation_required")
            scope = validation.get("scope")
            checked_as = _declared_scope(scope)
            # Recognition is told of the photo scope only; a declared type reaches it as the declaration itself.
            validation_scopes[row["file_version_id"]] = None if checked_as else scope
            if row["selection"] != "removed" and scope:
                # What was let through for a declared type stands for that declaration alone, never for a file whose type is inferred.
                if checked_as != row.get("declared_type") if checked_as else customer != "UAES" or scope != {"customer_preference": "UAES", "preset_key": "U13"}:
                    raise ValueError("validation_scope_mismatch")
        # Two files with the same content would be audited and charged twice for one result.
        selected_ids = [row["file_version_id"] for row in files if row["selection"] == "selected"]
        query = "SELECT sha256 FROM product.file_versions WHERE tenant_id=%s AND id=ANY(%s::uuid[]) AND sha256 IS NOT NULL"
        digests = [row[0] for row in conn.execute(query, (principal.tenant_id, selected_ids)).fetchall()]
        if len(digests) != len(set(digests)):
            raise ValueError("duplicate_file_content")
        candidates = self._recognition_rules(conn, principal, customer)
        prior = self._prior_analysis(conn, task_id)
        draft = self._task_draft(conn, principal, task_id, modify=True)
        predecessor = self._reaudit_source(conn, principal, str(draft["predecessor_id"])) if draft["predecessor_id"] else None
        replacements = [row["replacement_of_file_version_id"] for row in files if row["selection"] == "selected" and row.get("replacement_of_file_version_id")]
        if len(replacements) != len(set(replacements)):
            raise ValueError("invalid_replacement_binding")
        for row in files:
            if row.get("replacement_of_file_version_id") and (not predecessor or row["replacement_of_file_version_id"] not in predecessor["inputs"]):
                raise ValueError("invalid_replacement_binding")
        for replaced in replacements:
            if any(row["file_version_id"] == replaced and row["selection"] == "selected" for row in files):
                raise ValueError("invalid_replacement_binding")
        conn.execute("DELETE FROM product.draft_items WHERE draft_id = %s", (task_id,))
        receipt_id = request_id
        retained_replacements = {row["file_version_id"]: row["replacement_of_file_version_id"] for row in files if row["selection"] != "selected" and row.get("replacement_of_file_version_id")}
        for position, (row, source) in enumerate(zip(files, prepared)):
            preferred = row.get("preferred_rule_version_id")
            replacement = row.get("replacement_of_file_version_id")
            inherited = predecessor["inputs"].get(replacement or row["file_version_id"]) if predecessor else None
            reference_only = row.get("reference_only", False)
            v4_reference = any(rule.get("rule_profile") == "v4" and customer in (rule.get("customers") or []) for rule in candidates)
            if reference_only and (preferred or not (v4_reference or inherited and inherited["role"] == "reference")):
                raise ValueError("invalid_reference_binding")
            chosen = next((rule for rule in candidates if rule["id"] == preferred), None) if preferred else None
            if row["selection"] == "selected" and preferred and chosen is None:
                raise ValueError("rule_candidate_expired")
            declared = row.get("declared_type")
            if row["selection"] == "selected" and declared and not reference_only:
                # The declared code names exactly one of the customer's rules; recognition gets no other candidate.
                typed = [rule for rule in candidates if type_code(rule.get("type"), customer) == declared]
                if len(typed) != 1:
                    raise ValueError("declared_type_unavailable")
                chosen = typed[0]
            analysis_id = (receipt_id or str(uuid.uuid4())) if row["selection"] == "selected" else None
            if analysis_id:
                ensure_intake_open(conn)
                payload = {
                    "task_id": task_id,
                    "initiating_user_id": principal.user_id,
                    "task_revision": revision,
                    "model_identity": self.model_identity(principal.tenant_id, conn=conn),
                    "source_file_id": source["file_id"],
                    "source_file_version_id": row["file_version_id"],
                    "document_type": "",
                    "candidate_rules": [chosen] if chosen else candidates,
                    "customer_preference": customer,
                    "reference_only": reference_only,
                    "validation_scope": validation_scopes.get(row["file_version_id"]),
                }
                if preferred:
                    payload["preferred_rule_version_id"] = preferred
                if declared:
                    payload["declared_type"] = declared
                if replacement:
                    payload["replacement_of_file_version_id"] = replacement
                if retained_replacements:
                    # The existing revision-bound job retains inactive input intent
                    # without scheduling recognition for any excluded file.
                    payload["retained_replacements"] = retained_replacements
                    retained_replacements = {}
                if inherited is not None and not replacement and reference_only and inherited["role"] == "reference":
                    payload["confirmed_match"] = {
                        "matching_status": "reference" if reference_only else "matched",
                        "matched_rule_id": preferred,
                        "document_type": declared or (inherited["rule"] or {}).get("body", {}).get("type") or inherited["recognition"].get("document_type"),
                        "metadata": inherited["recognition"].get("metadata") or {"customer": None, "model": None, "project": None, "part": None, "part_number": None},
                        "notices": [],
                    }
                previous = prior.get(row["file_version_id"])
                if previous and "confirmed_match" not in payload:
                    _, old, status, result = previous
                    keys = (
                        "task_id",
                        "initiating_user_id",
                        "source_file_id",
                        "source_file_version_id",
                        "customer_preference",
                        "candidate_rules",
                        "model_identity",
                        "reference_only",
                        "validation_scope",
                        "preferred_rule_version_id",
                        "declared_type",
                    )
                    if (
                        status == "succeeded"
                        and (result.get("matching_status") in {"matched", "unmatched", "reference"} or (old.get("preparing") and "matching_document_type_required" in result.get("notices", [])))
                        and result.get("source_file_version_id") == row["file_version_id"]
                        and all(old.get(key) == payload.get(key) for key in keys)
                    ):
                        payload["confirmed_match"] = result
                if receipt_id:
                    payload["recognition_request"] = {"request_id": receipt_id, "input_revision": revision, "fingerprint": fingerprint}
                    receipt_id = None
                conn.execute("INSERT INTO engine.jobs (id, tenant_id, kind, payload, status) VALUES (%s, %s, 'file_analysis', %s, 'queued')", (analysis_id, principal.tenant_id, Jsonb(payload)))
            conn.execute(
                """INSERT INTO product.draft_items (draft_id, file_version_id, role, selection, removal_reason, validation_job_id, analysis_job_id, position, rule_version_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (task_id, row["file_version_id"], "reference" if reference_only else "target", row["selection"], row["removal_reason"], row["validation_id"], analysis_id, position, preferred),
            )

    @staticmethod
    def _display_name(conn, tenant_id, user_id) -> str:
        """How a member of the enterprise is named there: by their Feishu identity, or their Feishu Project one (#388)."""
        row = conn.execute(
            """SELECT i.display_name FROM product.identities i JOIN product.tenants t ON t.external_key = i.tenant_key
            WHERE i.user_id = %s AND t.id = %s ORDER BY i.display_name <> '' DESC LIMIT 1""",
            (user_id, tenant_id),
        ).fetchone()
        return row[0] if row else ""

    def _task_draft(self, conn, principal: Principal, task_id: str, *, modify: bool, lock: bool = False) -> dict:
        """A task of the person's enterprise. Everyone there reads it; only its creator changes it."""
        parsed = _as_uuid(task_id)
        if not parsed:
            raise KeyError("missing")
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT d.* FROM product.audit_drafts d JOIN product.resources r ON r.id = d.id
                WHERE d.id = %s AND d.tenant_id = %s AND d.task_fingerprint IS NOT NULL
                AND r.tenant_id = d.tenant_id AND r.kind = 'audit_draft'"""
                + (" AND d.created_by = %s" if modify else "")
                + (" FOR UPDATE OF d" if lock else ""),
                (parsed, principal.tenant_id, *([principal.user_id] if modify else [])),
            )
            draft = cur.fetchone()
        if not draft:
            raise KeyError("missing")
        return draft

    def get_audit_task(self, principal: Principal, task_id: str, request_id: str | None = None) -> dict:
        if request_id is not None and not _as_uuid(request_id):
            raise ValueError("invalid_task_confirmation")
        with self._conn() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            task = self._recognition_public(conn, principal, task_id)
            if request_id and task.get("acceptance", {}).get("request_id") != _as_uuid(request_id):
                queued = self._task_confirmation_receipt(conn, principal, task_id, request_id=_as_uuid(request_id))
                task["acceptance"] = queued or {"request_id": _as_uuid(request_id), "state": "pending", "reason": None}
            return task

    def _notification_preference(self, conn, draft: dict) -> dict:
        row = conn.execute(
            "SELECT status, result, lease_until < now() FROM engine.jobs WHERE tenant_id = %s AND kind = 'feishu_notification' AND payload->>'task_id' = %s AND payload->>'stage' = 'completed'",
            (draft["tenant_id"], str(draft["id"])),
        ).fetchone()
        state, reason = "not_due", None
        if row:
            result = row[1] or {}
            state = result.get("state", "queued")
            reason = result.get("reason")
            if state == "dispatching":
                state = "unknown" if row[2] else "sending"
        available = bool(self.settings.feishu_notifications_enabled and self.settings.feishu_app_id and self.settings.feishu_app_secret)
        if not available and state in {"not_due", "queued", "preparing"}:
            reason = "feishu_notifications_unavailable"
        return {
            "task_id": str(draft["id"]),
            "enabled": draft["notification_enabled"],
            "revision": draft["notification_revision"],
            "can_change": state in {"not_due", "queued", "preparing"},
            "available": available,
            "delivery": {"state": state, "reason": reason},
        }

    def get_task_notification(self, principal: Principal, task_id: str) -> dict:
        with self._conn() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            return self._notification_preference(conn, self._task_draft(conn, principal, task_id, modify=False))

    def save_task_notification(self, principal: Principal, task_id: str, body: dict) -> dict:
        if set(body) != {"enabled", "expected_revision"} or type(body.get("enabled")) is not bool or type(body.get("expected_revision")) is not int or body["expected_revision"] < 0:
            raise ValueError("invalid_notification_preference")
        with self._conn() as conn, conn.transaction():
            draft = self._task_draft(conn, principal, task_id, lock=True, modify=True)
            if draft["notification_revision"] != body["expected_revision"]:
                raise ValueError("notification_revision_conflict")
            if not self._notification_preference(conn, draft)["can_change"]:
                raise ValueError("notification_already_dispatched")
            conn.execute(
                "UPDATE product.audit_drafts SET notification_enabled = %s, notification_revision = notification_revision + 1, updated_at = now() WHERE id = %s",
                (body["enabled"], draft["id"]),
            )
            return self._notification_preference(conn, self._task_draft(conn, principal, task_id, modify=True))

    def _deep_mode_option(self, conn, tenant_id: str) -> dict:
        """Deep mode needs the deep runtime and the tenant's coding model; never a silent fallback."""
        if not (self.settings and self.settings.deep_controller_socket.strip()):
            return {"available": False, "reason": "深度审核运行环境暂不可用。"}
        try:
            identity = self.model_identity(tenant_id, conn=conn)
        except Exception:
            identity = {}
        if identity.get("coding_model", "unavailable") == "unavailable":
            return {"available": False, "reason": "当前企业没有可用于深度审核的模型。"}
        return {"available": True, "reason": None}

    def save_task_deep_mode(self, principal: Principal, task_id: str, body: dict) -> dict:
        """Deep mode is chosen on the confirmation step and frozen at acceptance."""
        if set(body) != {"deep_mode", "expected_revision"} or type(body.get("deep_mode")) is not bool or type(body.get("expected_revision")) is not int or body["expected_revision"] < 0:
            raise ValueError("invalid_deep_mode")
        with self._conn() as conn, conn.transaction():
            draft = self._task_draft(conn, principal, task_id, lock=True, modify=True)
            if draft["input_revision"] != body["expected_revision"]:
                raise ValueError("task_revision_conflict")
            if draft["status"] != DRAFT_OPEN or draft["task_completion_reason"]:
                raise ValueError("task_input_locked")
            if conn.execute("SELECT 1 FROM product.audit_rounds WHERE source_draft_id = %s", (draft["id"],)).fetchone():
                raise ValueError("draft_already_accepted")
            if body["deep_mode"] and not self._deep_mode_option(conn, principal.tenant_id)["available"]:
                raise ValueError("deep_mode_unavailable")
            if draft["deep_mode"] != body["deep_mode"]:
                conn.execute("UPDATE product.audit_drafts SET deep_mode = %s, updated_at = now() WHERE id = %s", (body["deep_mode"], draft["id"]))
            return self._recognition_public(conn, principal, str(draft["id"]))

    def _queue_task_notification(self, conn, task_id: str, stage: str, round_id: str | None = None, *, package_id: str | None = None) -> None:
        owner = conn.execute("SELECT tenant_id FROM product.audit_drafts WHERE id=%s AND task_fingerprint IS NOT NULL", (task_id,)).fetchone()
        if not owner:
            return
        payload = {"stage": stage, "task_id": task_id, **({"package_id": package_id} if package_id else {})}
        conn.execute(
            """INSERT INTO engine.jobs (id, tenant_id, audit_round_id, kind, payload, status, result)
            VALUES (gen_random_uuid(), %s, %s, 'feishu_notification', %s, 'queued', %s)
            ON CONFLICT DO NOTHING""",
            (owner[0], round_id, Jsonb(payload), Jsonb({"state": "queued", "reason": None})),
        )

    def _queue_finished_notification(self, conn, task_id: str, round_id: str) -> None:
        # A round finished by a release that queued its work item's writeback only after its reports: its last report
        # queues it now. Queued once per round, so the round's own completion having queued it changes nothing.
        queue_meego_writeback(conn, round_id)
        if not conn.execute(
            """SELECT 1 FROM engine.jobs WHERE audit_round_id = %s AND kind = ANY(%s)
            AND status IN ('queued', 'leased') AND NOT (payload ? 'regeneration_request_id') AND NOT (payload ? 'backfill_request_id')""",
            (round_id, list(REPORT_KINDS)),
        ).fetchone():
            self._queue_task_notification(conn, task_id, "completed", round_id)

    def claim_task_notification(self, worker_ident: str, *, task_id: str | None = None) -> tuple[ClaimedJob, Principal] | None:
        if task_id is not None and not _as_uuid(task_id):
            raise ValueError("invalid_task_id")
        with self._conn() as conn, conn.transaction():
            conn.execute(
                """UPDATE engine.jobs SET result = result || '{"state":"unknown","reason":"send_receipt_unknown"}'::jsonb,
                lease_until = NULL, updated_at = now() WHERE kind = 'feishu_notification' AND status = 'leased'
                AND result->>'state' = 'dispatching' AND lease_until < now()
                AND (%s::text IS NULL OR payload->>'task_id' = %s)""",
                (task_id, task_id),
            )
            row = conn.execute(
                """SELECT id, tenant_id, audit_round_id, payload FROM engine.jobs WHERE kind = 'feishu_notification'
                AND ((status = 'queued' AND (lease_until IS NULL OR lease_until < now())) OR
                    (status = 'leased' AND result->>'state' = 'preparing' AND lease_until < now()))
                AND (%s::text IS NULL OR payload->>'task_id' = %s)
                ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT 1""",
                (task_id, task_id),
            ).fetchone()
            if not row:
                return None
            attempt = cast(
                tuple,
                conn.execute(
                    """UPDATE engine.jobs SET status = 'leased', attempt = attempt + 1, lease_owner = %s,
                lease_until = now() + interval '90 seconds', result = '{"state":"preparing","reason":null}'::jsonb,
                updated_at = now() WHERE id = %s RETURNING attempt""",
                    (worker_ident, row[0]),
                ).fetchone(),
            )[0]
            conn.execute("INSERT INTO engine.attempts (id, job_id, attempt, worker_id) VALUES (gen_random_uuid(), %s, %s, %s)", (row[0], attempt, worker_ident))
            claimed = ClaimedJob(str(row[0]), "feishu_notification", row[3], attempt, str(row[2]) if row[2] else None, str(row[1]))
            identities = conn.execute(
                """SELECT i.user_id, i.provider, i.app_id, i.tenant_key, i.subject, m.role, i.display_name
                FROM product.audit_drafts d JOIN product.tenants t ON t.id = d.tenant_id
                JOIN product.memberships m ON m.tenant_id = t.id AND m.user_id = d.created_by
                JOIN product.identities i ON i.user_id = d.created_by AND i.provider = t.provider AND i.tenant_key = t.external_key
                WHERE d.id = %s AND d.tenant_id = %s AND i.app_id = %s""",
                (row[3].get("task_id"), row[1], self.settings.feishu_app_id),
            ).fetchall()
            if len(identities) != 1:
                self._finish_task_notification(conn, claimed, worker_ident, {"state": "suppressed", "reason": "recipient_unavailable", "message_id": None}, before_dispatch=True)
                return None
            identity = identities[0]
            principal = Principal(str(identity[0]), str(row[1]), *identity[1:])
            return claimed, principal

    def _finish_task_notification(self, conn, claimed: ClaimedJob, worker_ident: str, result: dict, *, before_dispatch: bool = False) -> bool:
        state = result["state"]
        status = {"sent": "succeeded", "failed": "failed", "unknown": "leased", "suppressed": "cancelled"}[state]
        updated = conn.execute(
            """UPDATE engine.jobs SET status = %s, result = %s, lease_until = NULL, updated_at = now()
            WHERE id = %s AND kind = 'feishu_notification' AND attempt = %s AND lease_owner = %s AND status = 'leased'
            AND result->>'state' = ANY(%s) RETURNING id""",
            (status, Jsonb(result), claimed.id, claimed.attempt, worker_ident, ["preparing"] if before_dispatch else ["dispatching", "unknown"]),
        ).fetchone()
        if not updated:
            return False
        conn.execute(
            "UPDATE engine.attempts SET finished_at = now(), outcome = %s, diagnostic = %s WHERE job_id = %s AND attempt = %s",
            (state, Jsonb({"reason": result.get("reason")}), claimed.id, claimed.attempt),
        )
        return True

    def finish_task_notification(self, claimed: ClaimedJob, worker_ident: str, result: dict) -> bool:
        if result.get("state") not in {"sent", "unknown", "failed"} or result["state"] == "sent" and (not isinstance(result.get("message_id"), str) or not result["message_id"].strip()):
            raise ValueError("invalid_notification_receipt")
        with self._conn() as conn, conn.transaction():
            return self._finish_task_notification(conn, claimed, worker_ident, result)

    def _defer_task_notification(self, conn, claimed: ClaimedJob, worker_ident: str) -> bool:
        row = conn.execute(
            """UPDATE engine.jobs SET status = 'queued', lease_until = now() + interval '60 seconds', updated_at = now(),
                result = '{"state":"queued","reason":"feishu_connection_unavailable"}'::jsonb
                WHERE id = %s AND attempt = %s AND lease_owner = %s AND status = 'leased' AND result->>'state' = 'preparing' RETURNING id""",
            (claimed.id, claimed.attempt, worker_ident),
        ).fetchone()
        if row:
            conn.execute("UPDATE engine.attempts SET finished_at = now(), outcome = 'deferred' WHERE job_id = %s AND attempt = %s", (claimed.id, claimed.attempt))
        return row is not None

    def defer_task_notification(self, claimed: ClaimedJob, worker_ident: str) -> bool:
        with self._conn() as conn, conn.transaction():
            return self._defer_task_notification(conn, claimed, worker_ident)

    def start_task_notification(self, claimed: ClaimedJob, worker_ident: str, principal: Principal) -> dict | None:
        task_id, stage = _as_uuid(str(claimed.payload.get("task_id") or "")), claimed.payload.get("stage")
        package_id = _as_uuid(str(claimed.payload.get("package_id") or "")) if stage == "zip_ready" else None
        if stage not in {"confirmation", "started", "completed", "zip_ready"}:
            raise ValueError("invalid_notification_scope")
        if not task_id or stage == "zip_ready" and not package_id:
            raise ValueError("invalid_notification_scope")
        with self._conn() as conn, conn.transaction():
            reason, report_package = None, None
            try:
                identity = conn.execute(
                    """SELECT 1 FROM product.identities i JOIN product.memberships m ON m.user_id = i.user_id
                    WHERE i.user_id = %s AND i.provider = 'feishu' AND i.app_id = %s AND i.tenant_key = %s
                    AND i.subject = %s AND m.tenant_id = %s""",
                    (principal.user_id, self.settings.feishu_app_id, principal.tenant_key, principal.subject, principal.tenant_id),
                ).fetchone()
                if not identity:
                    raise KeyError("recipient_unavailable")
                # Kept apart from other suppressions: an enterprise closed in the back office gets no notices.
                if not self.settings.tenant_allowed(principal.tenant_key):
                    raise _TenantClosed
                draft = self._task_draft(conn, principal, task_id, lock=True, modify=True)
                task = self._recognition_public(conn, principal, task_id)
                if stage == "confirmation" and task["state"] == "matching":
                    self._defer_task_notification(conn, claimed, worker_ident)
                    return None
                if stage == "confirmation" and task["state"] != "pending_confirm" or stage == "started" and task["round_id"] != claimed.round_id:
                    reason = "task_advanced"
                if stage == "completed" and not draft["notification_enabled"]:
                    reason = "completion_disabled"
                if stage == "completed" and task["state"] != "completed":
                    raise ValueError("notification_task_not_completed")
                if stage == "zip_ready":
                    request = conn.execute(
                        """SELECT id, payload FROM engine.jobs WHERE tenant_id = %s AND kind = 'report_zip_request'
                        AND payload->>'task_id' = %s AND payload->>'package_id' = %s AND payload->>'created_by' = %s
                        ORDER BY created_at, id LIMIT 1""",
                        (principal.tenant_id, task_id, package_id, principal.user_id),
                    ).fetchone()
                    if not request:
                        raise KeyError("missing")
                    report_package = self._report_package_public(conn, principal, task, str(request[0]), request[1])
                    artifact = report_package.get("artifact") or {}
                    if report_package["state"] != "ready" or not artifact.get("artifact_id") or artifact.get("content_type") != "application/zip" or not artifact.get("byte_size", 0) > 0:
                        reason = "zip_not_ready"
            except KeyError:
                reason = "notification_access_revoked"
            except _TenantClosed:
                reason = "notification_tenant_not_admitted"
            if reason:
                self._finish_task_notification(conn, claimed, worker_ident, {"state": "suppressed", "reason": reason, "message_id": None}, before_dispatch=True)
                return None
            # A card may start the audit itself once card callbacks reach PPAP (#355, CR-06). Not while points are charged:
            # reading the AI package needs the person's own Feishu token, which a card click does not carry.
            buttons = bool(self.settings.feishu_verification_token.strip()) and not self.settings.usage_charge_enabled
            card = task_notification_card(task, stage, self.settings.canonical_web_url(), report_package, buttons=buttons)
            dispatch = {"receive_id": principal.subject, "card": card}
            saved = {"dispatch": dispatch}
            row = conn.execute(
                """UPDATE engine.jobs SET result = '{"state":"dispatching","reason":null}'::jsonb,
                payload = payload || %s, updated_at = now(), lease_until = now() + interval '90 seconds'
                WHERE id = %s AND kind = 'feishu_notification' AND attempt = %s AND lease_owner = %s
                AND status = 'leased' AND result->>'state' = 'preparing' AND lease_until > now()
                AND tenant_id = %s AND COALESCE(payload->>'task_id', '') = %s AND payload->>'stage' = %s
                AND COALESCE(payload->>'package_id', '') = %s RETURNING id""",
                (Jsonb(saved), claimed.id, claimed.attempt, worker_ident, principal.tenant_id, task_id or "", stage, package_id or ""),
            ).fetchone()
            return dispatch if row else None

    @staticmethod
    def _task_confirmation_receipt(conn, principal: Principal, task_id: str, *, request_id: str | None = None) -> dict | None:
        row = conn.execute(
            """SELECT j.id, j.result FROM engine.jobs j JOIN product.audit_drafts d ON d.id::text = j.payload->>'task_id'
            WHERE j.kind = 'task_confirmation' AND j.tenant_id = %s AND d.tenant_id = j.tenant_id
            AND d.id = %s AND d.created_by = %s AND j.payload->>'created_by' = %s
            AND (%s::uuid IS NULL AND (j.payload->>'expected_revision')::bigint = d.input_revision OR j.id = %s::uuid)
            ORDER BY j.created_at DESC, j.id DESC LIMIT 1""",
            (principal.tenant_id, task_id, principal.user_id, principal.user_id, request_id, request_id),
        ).fetchone()
        return {"request_id": str(row[0]), "state": (row[1] or {}).get("state", "pending"), "reason": (row[1] or {}).get("reason")} if row else None

    def _archive_rows(self, conn, tenant_id: str) -> list:
        return conn.execute(
            """WITH history AS (SELECT d.id, i.file_version_id, s.object_kind, s.object_ref, a.created_at,
                a.id AS round_id, f.file_id, f.original_filename, matched.metadata,
                matched.document_type, display.display_values,
                GREATEST(a.created_at, display.created_at, (SELECT max(work.updated_at) FROM engine.jobs work WHERE work.audit_round_id = a.id)) AS archive_updated_at,
                row_number() OVER (PARTITION BY s.object_kind, s.object_ref ORDER BY a.created_at, a.id, i.file_version_id) AS sequence
            FROM product.audit_drafts d JOIN product.audit_rounds a ON a.source_draft_id = d.id AND a.tenant_id = d.tenant_id
            JOIN product.round_inputs i ON i.round_id = a.id AND i.role = 'target'
            JOIN product.file_versions f ON f.id = i.file_version_id AND f.tenant_id = d.tenant_id
            JOIN product.file_version_sources s ON s.file_version_id = f.id AND s.provider = 'feishu'
            JOIN product.draft_items di ON di.draft_id = d.id AND di.file_version_id = f.id
            LEFT JOIN engine.jobs j ON j.id = di.analysis_job_id
            LEFT JOIN LATERAL (SELECT j.result->'metadata' AS metadata, j.result->>'document_type' AS document_type
                WHERE j.status IN ('succeeded', 'failed', 'cancelled')
                AND j.payload->>'task_id' = d.id::text
                AND j.payload->>'task_revision' = d.input_revision::text
                AND j.payload->>'source_file_version_id' = i.file_version_id::text
                AND j.result->>'source_file_version_id' = i.file_version_id::text) matched ON true
            LEFT JOIN LATERAL (SELECT display_values, created_at FROM product.audit_display_requests x
                WHERE x.task_id = d.id AND x.round_id = a.id AND x.file_version_id = f.id AND x.state = 'saved'
                ORDER BY expected_revision DESC LIMIT 1) display ON true
            WHERE d.tenant_id = %s AND d.task_fingerprint IS NOT NULL)
            SELECT id, file_version_id, object_kind, object_ref, created_at, sequence,
                original_filename, metadata, document_type, display_values, archive_updated_at, round_id FROM history h
            ORDER BY created_at, round_id, file_version_id""",
            (tenant_id,),
        ).fetchall()

    @staticmethod
    def _archive_document_id(principal: Principal, row) -> str:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([principal.tenant_id, "feishu", row[2], row[3]])))

    def _archive_task_summary(self, conn, principal: Principal, task_id: str, round_id: str) -> dict:
        """Read only archive fields, retaining the full task's ownership/readiness checks."""
        draft = self._task_draft(conn, principal, task_id, modify=False)
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT i.file_version_id, i.selection, i.validation_job_id, f.original_filename,
                    j.status AS analysis_status, j.payload AS analysis_payload, j.result AS analysis_result
                FROM product.draft_items i JOIN product.file_versions f ON f.id = i.file_version_id
                LEFT JOIN engine.jobs j ON j.id = i.analysis_job_id
                WHERE i.draft_id = %s ORDER BY i.position""",
                (task_id,),
            )
            files = cur.fetchall()
        self._prepared_items(conn, principal, [{"file_version_id": str(file["file_version_id"]), "role": "reference"} for file in files])
        self._file_jobs(conn, principal, [str(file["validation_job_id"]) for file in files if file["validation_job_id"]], "file_validation")
        round = self._round_public(conn, round_id)
        if round is None or round["source_draft_id"] != task_id:
            raise KeyError("missing")
        reports, _updated = self._task_file_reports(conn, principal.tenant_id, task_id, round_id, round["result_attempt"], mine=str(draft["created_by"]) == principal.user_id)
        projected = []
        for file in files:
            vid = str(file["file_version_id"])
            frozen = next((item for item in round["inputs"] if item["file_version_id"] == vid and item["role"] == "target"), None)
            if file["selection"] != "selected" or frozen is None:
                continue
            audit = file_round_audit(round, frozen)
            if vid in reports:
                audit["report"] = reports[vid]
            metadata = {"customer": None, "model": None, "project": None, "part": None, "part_number": None}
            result = file["analysis_result"] or {}
            bound = self._analysis_snapshot_bound(file["analysis_payload"] or {}, result, task_id, draft["input_revision"], vid)
            terminal = file["analysis_status"] in {"succeeded", "failed", "cancelled"}
            match: dict[str, Any] = {"metadata": (result.get("metadata") or metadata) if bound and terminal else metadata, "document_type": result.get("document_type") if bound and terminal else None}
            projected.append(
                {
                    "file": {"id": vid, "original_filename": file["original_filename"]},
                    "audit": audit,
                    "match": match,
                    "display_info": {"values": {key: match["metadata"].get(key) for key in DISPLAY_FIELDS}},
                }
            )
        mine = str(draft["created_by"]) == principal.user_id
        return {
            "round_id": round_id,
            "files": projected,
            "creator": {"name": self._display_name(conn, draft["tenant_id"], draft["created_by"]), "mine": mine},
            "can_review": self._may_review(conn, principal, round_id, draft["created_by"]),
        }

    @staticmethod
    def _analysis_snapshot_bound(payload: dict, result: dict, task_id: str, revision: int, version_id: str) -> bool:
        return (
            payload.get("task_id") == task_id
            and payload.get("task_revision") == revision
            and payload.get("source_file_version_id") == version_id
            and result.get("source_file_version_id") == version_id
        )

    def _archive_records(self, conn, principal: Principal, rows: list, *, details: bool = False) -> dict:
        tasks: dict[str, dict] = {}
        records: dict[str, dict] = {}
        for row in rows:
            task_id, version_id, _kind, _source, accepted_at, sequence = row[:6]
            tid, vid = str(task_id), str(version_id)
            if tid not in tasks:
                tasks[tid] = self._recognition_public(conn, principal, tid) if details else self._archive_task_summary(conn, principal, tid, str(row[11]))
            task = tasks[tid]
            file = next((item for item in task["files"] if item["file"]["id"] == vid and item.get("audit")), None)
            if file is None:
                continue
            audit = file["audit"]
            document_id = self._archive_document_id(principal, row)
            record = records.setdefault(document_id, {"entries": [], "details": []})
            entry = {
                "document_id": document_id,
                "reference": {"task_id": tid, "round_id": task["round_id"], "file_version_id": vid, "result_attempt": audit["result_attempt"]},
                "sequence": sequence,
                "audited_at": accepted_at.isoformat(),
                "initiator": task["creator"]["name"],
                "execution": audit["execution"],
                "conclusion": audit["conclusion"],
                "rule_title": (audit.get("rule") or {}).get("title"),
                "source_revision": None,
                "report": audit["report"],
            }
            record["entries"].append(entry)
            record["details"].append((entry, task, file))
            metadata = (file.get("match") or {}).get("metadata") or {"customer": None, "model": None, "part": None}
            metadata = {**metadata, **((file.get("display_info") or {}).get("values") or {})}
            if not details:
                metadata = {**metadata, **(row[9] or {})}
            completed = next((row for row in reversed(record["entries"]) if row["execution"] == "completed" and row["conclusion"] in {"PASS", "NG", "UNKNOWN"}), None)
            record["document"] = {
                "document_id": document_id,
                "provider": "feishu",
                "title": file["file"]["original_filename"],
                "metadata": metadata,
                "document_type": (file.get("match") or {}).get("document_type"),
                "updated_at": max(row[10].isoformat(), record.get("document", {}).get("updated_at", "")),
                "latest_completed": completed,
                "latest_activity": entry,
            }
        return records

    def list_audit_archive(self, principal: Principal, query: dict) -> dict:
        from .archive import archive_matches, archive_page, archive_result_states

        with self._conn() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            rows = self._archive_rows(conn, principal.tenant_id)
            summaries: dict[str, dict] = {}
            for row in rows:
                document_id = self._archive_document_id(principal, row)
                summaries[document_id] = {
                    "document_id": document_id,
                    "title": row[6],
                    "metadata": {**(row[7] or {}), **(row[9] or {})},
                    "document_type": row[8],
                    "updated_at": max(row[10].isoformat(), summaries.get(document_id, {}).get("updated_at", "")),
                    "latest_completed": None,
                    "latest_activity": {"initiator": principal.display_name, "audited_at": row[4].isoformat()},
                }
            results = None
            if query.get("result"):
                # A result comes from the frozen rounds, so only documents passing every other filter are projected before paging.
                candidates = {document_id for document_id, document in summaries.items() if archive_matches(document, query)}
                records = self._archive_records(conn, principal, [row for row in rows if self._archive_document_id(principal, row) in candidates])
                results = {document_id: archive_result_states(record["document"]) for document_id, record in records.items()}
            page = archive_page(list(summaries.values()), query, results)
            if results is None:
                selected = {document["document_id"] for document in page["documents"]}
                records = self._archive_records(conn, principal, [row for row in rows if self._archive_document_id(principal, row) in selected])
            page["documents"] = [records[document["document_id"]]["document"] for document in page["documents"]]
            return page

    def read_audit_history(self, principal: Principal, document_id: str, reference: dict | None = None) -> dict:
        with self._conn() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            rows = [row for row in self._archive_rows(conn, principal.tenant_id) if self._archive_document_id(principal, row) == document_id]
            if reference is not None:
                rows = [row for row in rows if str(row[0]) == reference.get("task_id") and str(row[1]) == reference.get("file_version_id")]
            record = self._archive_records(conn, principal, rows, details=reference is not None).get(document_id)
            if record is None:
                raise KeyError("missing")
            if reference is None:
                completed = record["document"]["latest_completed"]
                return {"document": record["document"], "entries": list(reversed(record["entries"])), "default_reference": completed["reference"] if completed else None}
            selected = next((detail for detail in record["details"] if detail[0]["reference"] == reference), None)
            if selected is None:
                raise KeyError("missing")
            entry, task, file = selected
            inputs = conn.execute(
                """SELECT i.file_version_id, f.file_id, f.tenant_id, f.original_filename, f.content_type, f.byte_size, f.sha256, f.object_key, f.status
                FROM product.round_inputs i JOIN product.file_versions f ON f.id = i.file_version_id
                WHERE i.round_id = %s AND f.tenant_id = %s""",
                (task["round_id"], principal.tenant_id),
            ).fetchall()
            originals = [{"file_version_id": str(row[0]), "file": self._version_from_row(row).public()} for row in inputs]
            return {
                "entry": entry,
                "creator": task["creator"],
                "can_review": task["can_review"],
                "file": file,
                "frozen_file_version_ids": [str(row[0]) for row in inputs],
                "originals": originals,
            }

    def confirm_audit_task(
        self,
        principal: Principal,
        task_id: str,
        request_id: str,
        expected_revision: int,
        *,
        usage_policy=None,
        expected_confirmation_basis_digest: str | None = None,
        require_confirmation_basis: bool = False,
        check_meego_materials: Callable[[str, set[str]], None] | None = None,
        approval=None,
    ) -> dict:
        """A Feishu Project submission requires an applicable contract or a points approval."""
        parsed_task, key = _as_uuid(task_id), _as_uuid(request_id)
        if not parsed_task or not key or type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("invalid_task_confirmation")
        rejection = None
        with self._conn() as conn, conn.transaction():
            if approval is not None:
                # A submission from a work item takes its space's turn before anything else, as submitting and
                # approving there do: neither then waits on what the other holds.
                approval.lock(conn, principal)
            # Lock an existing confirmation before its admission lock, matching
            # the card worker's order. A lost HTTP rejection is read from the
            # same receipt store; no new operation ledger is needed.
            prior = conn.execute("SELECT tenant_id, kind, payload, result FROM engine.jobs WHERE id=%s FOR UPDATE", (key,)).fetchone()
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (principal.tenant_id + ":" + key,))
            self._task_draft(conn, principal, parsed_task, modify=True)
            if prior is None:
                prior = conn.execute("SELECT tenant_id, kind, payload, result FROM engine.jobs WHERE id=%s", (key,)).fetchone()
            accepted = conn.execute(
                "SELECT 1 FROM product.audit_rounds WHERE tenant_id=%s AND idempotency_key=%s AND source_draft_id=%s AND created_by=%s",
                (principal.tenant_id, key, parsed_task, principal.user_id),
            ).fetchone()
            if prior:
                if str(prior[0]) != principal.tenant_id or prior[1] != "task_confirmation" or prior[2].get("task_id") != parsed_task or prior[2].get("created_by") != principal.user_id:
                    raise ValueError("idempotency_conflict")
                if not accepted:
                    if prior[2].get("expected_revision") != expected_revision or prior[2].get("expected_confirmation_basis_digest") != expected_confirmation_basis_digest:
                        raise ValueError("idempotency_conflict")
                    if (prior[3] or {}).get("state") == "rejected":
                        raise ValueError((prior[3] or {}).get("error") or "task_confirmation_changed")
            try:
                with conn.transaction():
                    self._accept_locked(
                        conn,
                        principal,
                        key,
                        parsed_task,
                        expected_revision,
                        usage_policy=usage_policy,
                        expected_confirmation_basis_digest=expected_confirmation_basis_digest,
                        require_confirmation_basis=require_confirmation_basis,
                        check_meego_materials=check_meego_materials,
                        approval=approval,
                    )
            except ApprovalRequired as uncovered:
                if approval is None:
                    raise
                # Everything about the submission was checked as for an acceptance; only the enterprise's approval is missing.
                approval.wait(conn, principal, key, parsed_task, expected_revision, expected_confirmation_basis_digest, uncovered.object_ref, uncovered.target_count)
                return self._recognition_public(conn, principal, parsed_task)
            except ValueError as error:
                reasons = {
                    "task_revision_conflict": "任务资料已更新，本次未受理。请读取当前任务并核对送审范围。",
                    "task_confirmation_changed": "审核依据已更新，本次未受理。请刷新并核对后重新确认。",
                    "duplicate_target_name": "同一零件有多份同名文件，审核没有开始。请只保留一份有效文件，移除其余同名文件后重新确认。",
                    "meego_material_changed": "受理前「PPAP 资料」有变动，本次未受理，请重新提交预审。",
                    "meego_material_unavailable": "受理前读不到「PPAP 资料」，本次未受理，请稍后重新提交预审。",
                    "meego_submit_in_work_item": "这次审核来自飞书项目工作项，本次未受理。请在工作项里点「提交预审」。",
                }
                rejection = str(error)
                reason = reasons.get(rejection)
                if reason is None:
                    raise
                payload = {
                    "task_id": parsed_task,
                    "created_by": principal.user_id,
                    "request_id": key,
                    "expected_revision": expected_revision,
                    "expected_confirmation_basis_digest": expected_confirmation_basis_digest,
                }
                result = {"state": "rejected", "reason": reason, "error": rejection}
                if prior:
                    raise ValueError("idempotency_conflict") from None
                saved = conn.execute(
                    """INSERT INTO engine.jobs (id, tenant_id, kind, payload, status, result)
                       VALUES (%s, %s, 'task_confirmation', %s, 'failed', %s) ON CONFLICT (id) DO NOTHING RETURNING id""",
                    (key, principal.tenant_id, Jsonb(payload), Jsonb(result)),
                ).fetchone()
                if not saved:
                    raise ValueError("idempotency_conflict") from None
            else:
                if require_confirmation_basis and prior is None and not accepted:
                    # The original public intent and its successful result commit
                    # with admission. A competing card enqueue uses the same
                    # operation lock and cannot register different parameters.
                    conn.execute(
                        """INSERT INTO engine.jobs (id, tenant_id, kind, payload, status, result)
                           VALUES (%s, %s, 'task_confirmation', %s, 'succeeded', %s)""",
                        (
                            key,
                            principal.tenant_id,
                            Jsonb(
                                {
                                    "task_id": parsed_task,
                                    "created_by": principal.user_id,
                                    "request_id": key,
                                    "expected_revision": expected_revision,
                                    "expected_confirmation_basis_digest": expected_confirmation_basis_digest,
                                }
                            ),
                            Jsonb({"state": "accepted", "reason": None}),
                        ),
                    )
                return self._recognition_public(conn, principal, parsed_task)
        # Raise only after committing the definite rejection. Lost responses can
        # recover this exact request without accepting a newer basis.
        raise ValueError(rejection)

    @staticmethod
    def _display_receipt(row: dict) -> dict:
        request = {
            "request_id": str(row["request_id"]),
            "reference": {key: str(row[key]) for key in ("task_id", "round_id", "file_version_id")},
            "expected_revision": row["expected_revision"],
            "values": row["display_values"],
        }
        return {
            "request": request,
            "state": row["state"],
            "info": {"revision": row["expected_revision"] + 1, "values": _display_values(row["display_values"])}
            if row["state"] == "saved"
            else {**row["conflict_info"], "values": _display_values(row["conflict_info"]["values"])}
            if row["conflict_info"]
            else None,
            "reason": None if row["state"] == "saved" else "显示信息已有更新，请核对最新版本。" if row["state"] == "conflict" else "显示版本无效，请重新读取任务。",
        }

    def _display_projection(self, conn, principal: Principal, task: dict) -> dict:
        reference = {"task_id": task["id"], "round_id": task["round_id"]}
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT DISTINCT ON (file_version_id) file_version_id, expected_revision, display_values
                FROM product.audit_display_requests WHERE task_id = %s AND round_id = %s AND state = 'saved'
                ORDER BY file_version_id, expected_revision DESC""",
                (reference["task_id"], reference["round_id"]),
            )
            saved = {str(row["file_version_id"]): {"revision": row["expected_revision"] + 1, "values": _display_values(row["display_values"])} for row in cur.fetchall()}
        for file in task["files"]:
            if file["selection"] != "selected" or not file.get("audit"):
                continue
            metadata = (file.get("match") or {}).get("metadata") or {}
            file["display_info"] = saved.get(file["file"]["id"], {"revision": 0, "values": {key: metadata.get(key) for key in DISPLAY_FIELDS}})
        return task

    def save_audit_display(self, principal: Principal, task_id: str, body: dict) -> dict:
        reference, values = body.get("reference"), body.get("values")
        request_id = body.get("request_id")
        if (
            set(body) != {"request_id", "reference", "expected_revision", "values"}
            or not isinstance(request_id, str)
            or _as_uuid(request_id) != request_id
            or not isinstance(reference, dict)
            or set(reference) != {"task_id", "round_id", "file_version_id"}
            or any(not isinstance(value, str) or _as_uuid(value) != value for value in reference.values())
            or reference["task_id"] != task_id
            or type(body.get("expected_revision")) is not int
            or not 0 <= body["expected_revision"] < 9007199254740991
            or not isinstance(values, dict)
            or set(values) not in ({*DISPLAY_FIELDS}, {*DISPLAY_FIELDS} - {"project"})
            or any(value is not None and not isinstance(value, str) for value in values.values())
            or len(json.dumps(body, ensure_ascii=False).encode()) > 262144
        ):
            raise ValueError("invalid_display_request")
        with self._conn() as conn, conn.transaction():
            self._task_draft(conn, principal, task_id, lock=True, modify=True)
            task = self._recognition_public(conn, principal, task_id)
            file = next((file for file in task["files"] if file["file"]["id"] == reference["file_version_id"] and file["selection"] == "selected" and file.get("audit")), None)
            if task["round_id"] != reference["round_id"] or file is None:
                raise KeyError("missing")
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SELECT * FROM product.audit_display_requests WHERE request_id = %s", (body["request_id"],))
                existing = cur.fetchone()
                if existing is None:
                    current = file["display_info"]
                    state = "saved" if current["revision"] == body["expected_revision"] else "conflict" if current["revision"] > body["expected_revision"] else "rejected"
                    cur.execute(
                        """INSERT INTO product.audit_display_requests
                        (request_id, task_id, round_id, file_version_id, created_by, expected_revision, display_values, state, conflict_info)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (request_id) DO NOTHING RETURNING *""",
                        (
                            body["request_id"],
                            task_id,
                            task["round_id"],
                            reference["file_version_id"],
                            principal.user_id,
                            body["expected_revision"],
                            Jsonb(values),
                            state,
                            Jsonb(current) if state == "conflict" else None,
                        ),
                    )
                    existing = cur.fetchone()
                    if existing is None:
                        cur.execute("SELECT * FROM product.audit_display_requests WHERE request_id = %s", (body["request_id"],))
                        existing = cur.fetchone()
                if existing is None:
                    raise RuntimeError("display_receipt_unavailable")
                receipt = self._display_receipt(existing)
                if receipt["request"] != body or str(existing["created_by"]) != principal.user_id:
                    raise ValueError("idempotency_conflict")
                return receipt

    def get_audit_display(self, principal: Principal, task_id: str, request_id: str) -> dict | None:
        if not _as_uuid(request_id):
            raise ValueError("invalid_display_request")
        with self._conn() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            self._recognition_public(conn, principal, task_id)
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SELECT * FROM product.audit_display_requests WHERE request_id = %s AND task_id = %s AND created_by = %s", (request_id, task_id, principal.user_id))
                row = cur.fetchone()
                return self._display_receipt(row) if row else None

    def recognition_job_current(self, claimed: ClaimedJob) -> bool:
        """Skip obsolete queued work; running calls still cannot change Task refs."""
        with self._conn() as conn:
            return (
                conn.execute(
                    """SELECT 1 FROM product.audit_drafts d JOIN product.draft_items i ON i.draft_id = d.id
                WHERE d.id = %s AND d.tenant_id = %s AND d.status = 'open'
                AND d.task_completion_reason IS NULL AND (d.input_revision = %s OR (%s AND d.task_fingerprint IS NULL))
                AND i.analysis_job_id = %s AND i.selection = 'selected'""",
                    (claimed.payload["task_id"], claimed.tenant_id, claimed.payload["task_revision"], bool(claimed.payload.get("preparing")), claimed.id),
                ).fetchone()
                is not None
            )

    def get_audit_task_recognition(self, principal: Principal, task_id: str, request_id: str) -> dict:
        parsed_task, parsed_request = _as_uuid(task_id), _as_uuid(request_id)
        if not parsed_task or not parsed_request:
            raise ValueError("invalid_task_request")
        task_id, request_id = parsed_task, parsed_request
        read: dict[str, Any] = {"request_id": request_id, "task_id": task_id, "state": "unknown", "input_revision": None, "task": None}
        with self._conn() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            if task_id == request_id and not conn.execute("SELECT 1 FROM product.resources WHERE id = %s", (task_id,)).fetchone():
                return read
            preparation = conn.execute("SELECT task_fingerprint, case_context FROM product.audit_drafts WHERE id = %s", (task_id,)).fetchone()
            if preparation and preparation[0] is None and PREPARATION_KEY in (preparation[1] or {}):
                self._require_preparation_owner(conn, principal, task_id)
                return read
            owned = self._task_draft(conn, principal, task_id, modify=True)
            revision = 0 if task_id == request_id and PREPARATION_KEY not in (owned["case_context"] or {}) else None
            if revision is None:
                job = conn.execute("SELECT payload FROM engine.jobs WHERE id = %s AND tenant_id = %s AND kind = 'file_analysis'", (request_id, principal.tenant_id)).fetchone()
                if job and job[0].get("task_id") == task_id:
                    receipt = job[0].get("recognition_request") or {}
                    if receipt.get("request_id") == request_id:
                        revision = receipt.get("input_revision")
            if revision is not None:
                read.update(state="accepted", input_revision=revision, task=self._recognition_public(conn, principal, task_id))
            return read

    def _recognition_public(self, conn, principal: Principal, task_id: str) -> dict:
        draft = self._task_draft(conn, principal, task_id, modify=False)
        task_id = str(draft["id"])
        original_rules = {}
        if draft["predecessor_id"]:
            original_rules = {
                str(row[0]): {"id": str(row[1]), "title": row[2]}
                for row in conn.execute(
                    """SELECT i.file_version_id, i.rule_version_id, i.rule_title FROM product.round_inputs i
                JOIN product.audit_rounds r ON r.id = i.round_id
                WHERE r.id = %s AND r.tenant_id = %s AND i.rule_version_id IS NOT NULL""",
                    (draft["predecessor_id"], principal.tenant_id),
                ).fetchall()
            }
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT i.*, f.file_id, f.tenant_id, f.original_filename, f.content_type, f.byte_size, f.sha256, f.object_key, f.status,
                j.status AS analysis_status, j.result AS analysis_result, j.payload AS analysis_payload,
                j.lease_until < now() AS analysis_expired, j.updated_at AS analysis_updated_at,
                s.provider AS source_provider, s.object_kind AS source_kind
                FROM product.draft_items i JOIN product.file_versions f ON f.id = i.file_version_id
                LEFT JOIN engine.jobs j ON j.id = i.analysis_job_id
                LEFT JOIN product.file_version_sources s ON s.file_version_id = f.id
                WHERE i.draft_id = %s ORDER BY i.position""",
                (task_id,),
            )
            rows = cur.fetchall()
        retained_replacements = {
            file_id: original_id
            for row in rows
            if (row["analysis_payload"] or {}).get("task_id") == task_id and (row["analysis_payload"] or {}).get("task_revision") == draft["input_revision"]
            for file_id, original_id in (row["analysis_payload"] or {}).get("retained_replacements", {}).items()
        }
        self._prepared_items(conn, principal, [{"file_version_id": str(row["file_version_id"]), "role": "reference"} for row in rows])
        validations = self._file_jobs(conn, principal, [str(row["validation_job_id"]) for row in rows if row["validation_job_id"]], "file_validation")
        rule_ids = {
            candidate["id"] for row in rows for candidate in (row["analysis_payload"] or {}).get("candidate_rules", []) if candidate["id"] == (row["analysis_result"] or {}).get("matched_rule_id")
        }
        rules = (
            {
                str(rule[0]): rule
                for rule in conn.execute("SELECT id, title, body FROM product.rule_versions WHERE id = ANY(%s::uuid[]) AND tenant_id = %s", (list(rule_ids), principal.tenant_id)).fetchall()
            }
            if rule_ids
            else {}
        )
        files = []
        updated = draft["updated_at"]
        for row in rows:
            vid = str(row["file_version_id"])
            replacement = (row["analysis_payload"] or {}).get("replacement_of_file_version_id") or retained_replacements.get(vid)
            version = self._version_from_row(
                (row["file_version_id"], *(row[key] for key in ("file_id", "tenant_id", "original_filename", "content_type", "byte_size", "sha256", "object_key", "status")))
            )
            validation = validations[str(row["validation_job_id"])] if row["validation_job_id"] else {}
            checked = validation.get("result")
            if not isinstance(checked, dict) or checked.get("state") not in {"valid", "invalid", "error"}:
                checked = {"state": "checking", "reasons": []}
            checked_as = _declared_scope(validation.get("scope"))
            match: dict[str, Any] | None = None
            if row["selection"] == "selected":
                payload = row["analysis_payload"] or {}
                result = row["analysis_result"] or {}
                status = row["analysis_status"]
                match = {
                    "state": "pending" if status == "queued" else "matching",
                    "metadata": {"customer": None, "model": None, "project": None, "part": None, "part_number": None},
                    "document_type": None,
                    "rule": None,
                    "gaps": [],
                }
                if status in {"succeeded", "failed", "cancelled"}:
                    bound = self._analysis_snapshot_bound(payload, result, task_id, draft["input_revision"], vid)
                    state = result.get("matching_status") if status == "succeeded" and bound else "failed"
                    if not bound:
                        result = {"notices": ["matching_snapshot_invalid"]}
                    match.update(
                        state=state if state in {"matched", "reference", "unmatched", "failed"} else "failed",
                        metadata=result.get("metadata") or match["metadata"],
                        document_type=result.get("document_type"),
                        gaps=result.get("notices") or (["rule_matching_failed"] if state == "failed" else []),
                    )
                    if "ambiguous_available_rules" in match["gaps"]:
                        ids = result.get("candidate_rule_ids") or []
                        match["candidates"] = [{"id": rule["id"], "title": rule["title"]} for rule in payload.get("candidate_rules", []) if rule["id"] in ids]
                    rid = result.get("matched_rule_id")
                    if match["state"] == "matched":
                        allowed = any(candidate["id"] == rid for candidate in payload.get("candidate_rules", []))
                        rule = rules.get(cast(str, rid)) if allowed else None
                        if rule:
                            match["rule"] = {"id": str(rule[0]), "title": rule[1], "body": rule[2]}
                        else:
                            match.update(state="failed", gaps=["matching_snapshot_invalid"])
                elif row["analysis_expired"]:
                    match["gaps"] = ["matching_result_unknown"]
                if checked_as and checked_as != payload.get("declared_type") and match["state"] in {"matched", "reference", "unmatched"}:
                    # Checked again at every read, so nothing is confirmed on a check made for another declaration.
                    match.update(state="failed", rule=None, gaps=[*match["gaps"], "validation_scope_mismatch"])
                if row["analysis_updated_at"]:
                    updated = max(updated, row["analysis_updated_at"])
            files.append(
                {
                    # Where the file came from (a Feishu import, or uploaded here), as the import itself answered it.
                    "file": version.public() | {"origin": public_target({"provider": row["source_provider"], "object_kind": row["source_kind"]} if row["source_provider"] else None)},
                    "selection": row["selection"],
                    "removal_reason": row["removal_reason"],
                    **({"validation_id": str(row["validation_job_id"])} if row["validation_job_id"] else {}),
                    "validation": checked,
                    **({"validation_scope": validation["scope"]} if validation.get("scope") and not checked_as else {}),
                    "match": match,
                    **({"preferred_rule_version_id": str(row["rule_version_id"])} if row["rule_version_id"] else {}),
                    **({"replacement_of_file_version_id": replacement} if replacement else {}),
                    **({"rule_options": self._original_rule_label(original_rules.get(replacement or vid))} if original_rules else {}),
                    **(
                        {"reference_only": True}
                        if row["role"] == "reference" and (row["selection"] != "selected" or draft["predecessor_id"] or (row["analysis_payload"] or {}).get("reference_only"))
                        else {}
                    ),
                }
            )
        selected = [row for row in files if row["selection"] == "selected"]
        matching = any(row["match"]["state"] in {"pending", "matching"} for row in selected)
        task = {
            "id": task_id,
            "number": f"PPAP-{draft['task_day']:%Y%m%d}-{draft['task_sequence']:03d}",
            # Everyone in the enterprise sees the task; the creator is the one who may change it.
            "creator": {"name": self._display_name(conn, draft["tenant_id"], draft["created_by"]), "mine": str(draft["created_by"]) == principal.user_id},
            "state": "completed" if draft["task_completion_reason"] else "matching" if matching else "pending_confirm",
            "created_at": draft["created_at"].isoformat(),
            "updated_at": updated.isoformat(),
            "source_draft_id": task_id,
            "input_revision": draft["input_revision"],
            "recognition_request_id": str(draft["recognition_request_id"] or draft["id"]),
            "round_id": None,
            "customer_preference": draft["customer_preference"],
            "notification_enabled": draft["notification_enabled"],
            "notification_revision": draft["notification_revision"],
            "files": files,
            "completion_reason": draft["task_completion_reason"],
            "confirmation_basis_digest": None,
            "confirmation_scope": None,
            "estimated_points": None if matching or any(row["match"]["state"] == "failed" for row in selected) else audit_usage_points(sum(row["match"]["state"] == "matched" for row in selected)),
            "deep_mode": draft["deep_mode"],
            "deep_mode_option": self._deep_mode_option(conn, principal.tenant_id),
        }
        context = draft["case_context"] or {}
        excluded = transfer_exclusions(context.get(PREPARATION_KEY, {})) + context.get(EXTRA_EXCLUSIONS_KEY, [])
        if excluded:
            task["excluded_transfers"] = excluded
        # Where the task came from, as a way back: a Feishu Project work item opens at its own address.
        target = self.draft_writeback(conn, task_id)
        if target and target["provider"] == "meego" and target["object_kind"] == "work_item":
            from product.meego import WorkItemRef, work_item_url

            try:
                task["source"] = {"kind": "meego_work_item", "url": work_item_url(self.settings, WorkItemRef.parse(target["object_ref"]))}
            except ValueError:
                pass  # A reference that is not a work item address gives no way back; the task itself still reads.
        if draft["predecessor_id"]:
            task["predecessor_id"] = str(draft["predecessor_id"])
            previous = conn.execute(
                """SELECT d.id FROM product.audit_rounds r JOIN product.audit_drafts d ON d.id = r.source_draft_id
                WHERE r.id = %s AND d.tenant_id = %s AND d.task_fingerprint IS NOT NULL""",
                (draft["predecessor_id"], principal.tenant_id),
            ).fetchone()
            if previous:
                task["predecessor_task_id"] = str(previous[0])
        accepted = conn.execute(
            """SELECT a.id, a.idempotency_key, COALESCE(j.updated_at, a.created_at)
            FROM product.audit_rounds a LEFT JOIN engine.jobs j ON j.audit_round_id = a.id AND j.kind = 'audit'
            WHERE a.source_draft_id = %s AND a.tenant_id = %s ORDER BY a.created_at LIMIT 1""",
            (task_id, principal.tenant_id),
        ).fetchone()
        if not accepted:
            confirmation = self._task_confirmation_receipt(conn, principal, task_id)
            if confirmation:
                task["acceptance"] = confirmation
        if accepted:
            task["acceptance"] = {"request_id": accepted[1], "state": "accepted", "reason": None}
            task["updated_at"] = max(updated, accepted[2]).isoformat()
            round = self._round_public(conn, str(accepted[0]), principal=principal)
            if round is None:
                raise KeyError("missing")
            reports, report_updated = self._task_file_reports(conn, principal.tenant_id, task_id, round["id"], round["result_attempt"], mine=task["creator"]["mine"])
            package, package_updated = package_report_view(self, conn, principal.tenant_id, task_id, round, mine=task["creator"]["mine"])
            for changed in (report_updated, package_updated):
                if changed:
                    task["updated_at"] = max(datetime.fromisoformat(task["updated_at"]), changed).isoformat()
            from .fact_answers import confirmed_results

            # Confirmed original facts settle clauses the machine could not decide; the task view states both.
            round["fact_results"] = confirmed_results(conn, round["id"])
            task = self._display_projection(conn, principal, task_round_view(task, round, reports, package))
            task["can_review"] = self._may_review(conn, principal, round["id"], draft["created_by"])
            task["successor_tasks"] = [
                {"id": str(row[0]), "number": f"PPAP-{row[1]:%Y%m%d}-{row[2]:03d}"}
                for row in conn.execute(
                    """SELECT d.id, d.task_day, d.task_sequence FROM product.audit_drafts d
                WHERE d.predecessor_id = %s AND d.tenant_id = %s AND d.task_fingerprint IS NOT NULL
                ORDER BY d.created_at, d.id""",
                    (round["id"], principal.tenant_id),
                ).fetchall()
            ]
            activity = conn.execute(
                """SELECT GREATEST(
                (SELECT max(updated_at) FROM product.reviews WHERE round_id = %s),
                (SELECT max(created_at) FROM product.audit_display_requests WHERE task_id = %s AND state = 'saved'))""",
                (round["id"], task_id),
            ).fetchone()[0]
            if activity:
                task["updated_at"] = max(datetime.fromisoformat(task["updated_at"]), activity).isoformat()
            package = conn.execute(
                """SELECT r.id, r.payload, GREATEST(r.updated_at, p.updated_at) FROM engine.jobs r
                JOIN engine.jobs p ON p.id = (r.payload->>'package_id')::uuid
                WHERE r.kind = 'report_zip_request' AND r.tenant_id = %s AND r.payload->>'task_id' = %s
                  AND r.payload->>'created_by' = %s AND NOT EXISTS (
                    SELECT 1 FROM jsonb_array_elements(r.payload->'reports') reference
                    WHERE reference->>'task_id' <> r.payload->>'task_id')
                ORDER BY r.created_at DESC, r.id DESC LIMIT 1""",
                (principal.tenant_id, task_id, principal.user_id),
            ).fetchone()
            if package:
                task["report_package"] = self._report_package_public(conn, principal, task, str(package[0]), package[1])
                task["updated_at"] = max(datetime.fromisoformat(task["updated_at"]), package[2]).isoformat()
            from product.store.report_sharing import ReportShareStore

            share = ReportShareStore(self).latest_for_task(conn, principal, task)
            if share:
                task["report_share"] = share
            return task
        pending = (draft["case_context"] or {}).get(PENDING_UPLOAD_KEY)
        if pending:
            task["estimated_points"] = None
            task["pending_upload_revision"] = pending["revision"]
            return task
        # Preview the same repository artifact that acceptance will freeze.
        # Already accepted tasks returned above keep their original snapshot.
        from audit.checker_core import FrozenTarget, runtime_revision
        from audit.standard_suites import library_revision

        from product.standard_policy import config_digest
        from product.store.suites import freeze_selected_targets

        targets: list[FrozenTarget] = []
        matched = [file for file in task["files"] if (file.get("match") or {}).get("state") == "matched" and file["match"].get("rule")]
        current_ids = {row["id"] for row in self._repository_audit_rules(conn, principal.tenant_id, draft["customer_preference"], require_complete=False)} if matched else set()
        for file in matched:
            match = file["match"]
            if match["rule"]["id"] not in current_ids:
                match.update(state="failed", rule=None, gaps=[*match.get("gaps", []), "rule_candidate_expired"])
                file.pop("preferred_rule_version_id", None)
                task["estimated_points"] = None
                continue
            prepared = [{"role": "target", "file_version_id": file["file"]["id"], "rule_body": match["rule"]["body"]}]
            try:
                targets.extend(freeze_selected_targets(self, conn, prepared))
            except (ValueError, KeyError):
                match.update(state="failed", rule=None, gaps=[*match.get("gaps", []), "checker_suite_unavailable"])
                task["estimated_points"] = None
            else:
                match["rule"] = {**match["rule"], "body": prepared[0]["rule_body"]}
        ready = task["state"] == "pending_confirm" and all(row["validation"]["state"] == "valid" and row["match"]["state"] in {"matched", "reference", "unmatched"} for row in selected)
        if ready:
            # Keep the original selection identity. This separate view
            # is the server's exact prospective Round, including explicit reasons
            # for sources that will be removed atomically during admission.
            exclusions = [{"file_version_id": row["file"]["id"], "reason": row["removal_reason"]} for row in files if row["selection"] == "removed"]
            exclusions.extend({"file_version_id": row["file"]["id"], "reason": "未匹配到生效规则，未纳入审核"} for row in selected if row["match"]["state"] == "unmatched")
            task["confirmation_scope"] = {
                "target_file_version_ids": sorted(row["file"]["id"] for row in selected if row["match"]["state"] == "matched"),
                "reference_file_version_ids": sorted(row["file"]["id"] for row in selected if row["match"]["state"] == "reference"),
                "excluded_files": sorted(exclusions, key=lambda row: row["file_version_id"]),
            }
            scope = task["confirmation_scope"]
            count = len(scope["target_file_version_ids"]) + len(scope["reference_file_version_ids"])
            if targets and count > MAX_INPUT_FILES:
                scope["capacity_error"] = f"本次送审件和比对件合计 {count} 份，每轮最多 {MAX_INPUT_FILES} 份。请核对送审范围，保留必要的比对件。本次未受理，不扣点。"
            task["estimated_points"] = audit_usage_points(len(scope["target_file_version_ids"]))
        if targets and ready:
            # current_selection holds the publication locks through admission's
            # transaction. Bind source identity, clauses, code, related Suites
            # and verification risk, not merely visible rule text or input_revision.
            library = library_revision()
            model_identity = self.model_identity(principal.tenant_id, conn=conn)
            task["confirmation_basis_digest"] = config_digest(
                {
                    "task_id": task_id,
                    "tenant_id": principal.tenant_id,
                    "created_by": principal.user_id,
                    "input_revision": task["input_revision"],
                    "customer_preference": task["customer_preference"],
                    # Only a deep task names its mode, so standard digests keep their identity.
                    **({"deep_mode": True} if task["deep_mode"] else {}),
                    "estimated_points": task["estimated_points"],
                    "library_revision": library,
                    "runtime_revision": runtime_revision(self.settings.deep_execution_policy(model_identity).engine_revision(), library),
                    "model_identity": model_identity,
                    "confirmation_scope": task["confirmation_scope"],
                    **({"excluded_transfers": excluded} if excluded else {}),
                    "files": [{key: row.get(key) for key in ("file", "selection", "removal_reason", "validation", "validation_scope", "match", "reference_only")} for row in files],
                    "targets": [target.to_dict() for target in targets],
                }
            )
        return task

    @contextmanager
    def task_snapshot(self):
        """Select a task and read its standing against the same accepted files, jobs and reviews."""
        with self._conn() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            yield conn

    def list_audit_tasks(
        self, principal: Principal, limit: int = 20, offset: int = 0, q: str = "", state: str = "", target: dict | None = None, *, projection: str = "list", snapshot=None
    ) -> list[dict]:
        """``target`` narrows the list to tasks started for one external object, such as a Meego work item."""
        if state not in {"", "matching", "pending_confirm", "reviewing", "completed"}:
            raise ValueError("invalid_task_state")
        needle = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        target_filter = [str((target or {}).get(key) or "") for key in ("provider", "provider", "object_kind", "object_ref")]
        # A work item's current task (item_head) uses the same task state and tenant scope
        # as the Web list, but never expands all prior files, reviews or findings.
        api_list = projection == "list"
        order = "ORDER BY created_at DESC, id DESC"
        active = f"SELECT * FROM visible WHERE state IN ('matching', 'pending_confirm', 'reviewing') {order} LIMIT 1"
        latest_result = f"SELECT * FROM visible WHERE round_id IS NOT NULL AND state = 'completed' {order} LIMIT 1"
        # Only the Web list orders by activity. Do not scan jobs and reviews for a work item's candidate rows.
        activity = (
            """GREATEST(d.updated_at, r.created_at,
                    (SELECT max(j.updated_at) FROM product.draft_items i JOIN engine.jobs j ON j.id = i.analysis_job_id WHERE i.draft_id = d.id),
                    (SELECT max(j.updated_at) FROM engine.jobs j WHERE j.audit_round_id = r.id AND j.kind IN ('audit', 'report_pdf', 'package_report_pdf')
                       AND NOT (j.payload ? 'backfill_request_id')),
                    (SELECT max(v.updated_at) FROM product.reviews v WHERE v.round_id = r.id),
                    (SELECT max(x.created_at) FROM product.audit_display_requests x WHERE x.task_id = d.id AND x.state = 'saved'))"""
            if api_list
            else "d.updated_at"
        )
        params: tuple = ()
        if api_list:
            # A task replaced before it was accepted (#388) is kept, closed, and not listed.
            selector = "SELECT * FROM visible WHERE task_completion_reason IS DISTINCT FROM 'replaced' AND (%s = '' OR state = %s) ORDER BY updated_at DESC, id DESC LIMIT %s OFFSET %s"
            params = (state, state, limit, offset)
        elif target and projection == "item_head":
            selector, params = f"SELECT * FROM (({active}) UNION ALL ({latest_result})) candidates {order}", ()
        else:
            raise ValueError("invalid_task_projection")
        with self.task_snapshot() if snapshot is None else nullcontext(snapshot) as conn:
            rows = conn.execute(
                f"""WITH visible AS (SELECT d.id, d.input_revision, d.created_at,
                {activity} AS updated_at,
                d.task_day, d.task_sequence,
                d.task_completion_reason, r.id AS round_id,
                CASE WHEN d.task_completion_reason IS NOT NULL OR (r.execution IN ('completed', 'failed') AND NOT EXISTS (
                    SELECT 1 FROM engine.jobs p WHERE p.audit_round_id = r.id AND p.kind IN ('report_pdf', 'package_report_pdf') AND p.status IN ('queued', 'leased')
                      AND NOT (p.payload ? 'regeneration_request_id') AND NOT (p.payload ? 'backfill_request_id'))) THEN 'completed'
                    WHEN r.id IS NOT NULL THEN 'reviewing'
                    WHEN EXISTS (SELECT 1 FROM product.draft_items i JOIN engine.jobs j ON j.id = i.analysis_job_id WHERE i.draft_id = d.id AND j.status IN ('queued', 'leased')) THEN 'matching'
                    ELSE 'pending_confirm' END AS state,
                COALESCE(r.deep_mode, d.deep_mode) AS deep_mode, d.created_by
                FROM product.audit_drafts d
                JOIN product.resources resource ON resource.id = d.id AND resource.tenant_id = d.tenant_id AND resource.kind = 'audit_draft'
                LEFT JOIN product.audit_rounds r ON r.source_draft_id = d.id AND r.tenant_id = d.tenant_id
                LEFT JOIN product.draft_writeback_targets w ON w.draft_id = d.id
                LEFT JOIN product.round_writeback_targets inherited
                    ON inherited.round_id = COALESCE(r.id, d.predecessor_id) AND inherited.provider = 'meego' AND inherited.object_kind = 'work_item'
                WHERE d.tenant_id = %s AND d.task_fingerprint IS NOT NULL
                AND (%s = '' OR EXISTS (SELECT 1 FROM product.draft_items i JOIN product.file_versions f ON f.id = i.file_version_id WHERE i.draft_id = d.id AND f.original_filename ILIKE %s))
                AND (%s = '' OR (COALESCE(w.provider, inherited.provider), COALESCE(w.object_kind, inherited.object_kind),
                    COALESCE(w.object_ref, inherited.object_ref)) = (%s, %s, %s))
                ) """
                + selector,
                (principal.tenant_id, q, needle, *target_filter, *params),
            ).fetchall()
            if not rows:
                return []
            if not api_list:
                items = conn.execute("SELECT draft_id, file_version_id, selection FROM product.draft_items WHERE draft_id = ANY(%s::uuid[])", ([str(row[0]) for row in rows],)).fetchall()
                self._prepared_items(conn, principal, [{"file_version_id": vid, "role": "reference"} for vid in {str(item[1]) for item in items}])
                return [
                    {
                        "id": str(row[0]),
                        "number": f"PPAP-{row[4]:%Y%m%d}-{row[5]:03d}",
                        "state": row[8],
                        "round_id": str(row[7]) if row[7] else None,
                        "created_at": row[2].isoformat(),
                        **(
                            {
                                "creator": {"name": self._display_name(conn, principal.tenant_id, row[10]), "mine": str(row[10]) == principal.user_id},
                                "selected_count": sum(1 for did, _, selection in items if did == row[0] and selection == "selected"),
                            }
                            if projection == "item_head"
                            else {}
                        ),
                    }
                    for row in rows
                ]
            files = conn.execute(
                """SELECT i.draft_id, i.selection, f.id, f.file_id, f.tenant_id, f.original_filename, f.content_type, f.byte_size, f.sha256, f.object_key, f.status,
                s.provider, s.object_kind
                FROM product.draft_items i JOIN product.file_versions f ON f.id = i.file_version_id
                LEFT JOIN product.file_version_sources s ON s.file_version_id = f.id
                WHERE i.draft_id = ANY(%s::uuid[]) ORDER BY i.draft_id, i.position""",
                ([str(row[0]) for row in rows],),
            ).fetchall()
            self._prepared_items(conn, principal, [{"file_version_id": vid, "role": "reference"} for vid in dict.fromkeys(str(file[2]) for file in files)])
            # The list names a task by its first selected file's recognized customer, model and part; unbound or unfinished recognition names nothing.
            revisions = {str(row[0]): row[1] for row in rows}
            subjects: dict[str, dict] = {}
            for draft_id, version_id, status, payload, result in conn.execute(
                """SELECT i.draft_id, i.file_version_id, j.status, j.payload, j.result
                FROM product.draft_items i JOIN engine.jobs j ON j.id = i.analysis_job_id
                WHERE i.draft_id = ANY(%s::uuid[]) AND i.selection = 'selected' ORDER BY i.draft_id, i.position""",
                (list(revisions),),
            ).fetchall():
                key, result = str(draft_id), result or {}
                if key in subjects or status not in {"succeeded", "failed", "cancelled"} or not self._analysis_snapshot_bound(payload or {}, result, key, revisions[key], str(version_id)):
                    continue
                metadata = result.get("metadata") or {}
                subject = {field: metadata.get(field) or None for field in ("customer", "model", "part")}
                if any(subject.values()):
                    subjects[key] = subject
            grouped: dict[str, list] = {}
            for file in files:
                origin = public_target({"provider": file[11], "object_kind": file[12]} if file[11] else None)
                grouped.setdefault(str(file[0]), []).append({"file": self._version_from_row(file[2:]).public() | {"origin": origin}, "selection": file[1]})
            histories = {row["id"]: row for row in self._round_histories(conn, [str(row[7]) for row in rows if row[7]])}
            names = {str(user): self._display_name(conn, principal.tenant_id, user) for user in {row[10] for row in rows}}
            return [
                {
                    "id": str(row[0]),
                    "input_revision": row[1],
                    "created_at": row[2].isoformat(),
                    "updated_at": row[3].isoformat(),
                    "number": f"PPAP-{row[4]:%Y%m%d}-{row[5]:03d}",
                    "completion_reason": row[6] or ("processed" if row[7] and row[8] == "completed" else None),
                    "round_id": str(row[7]) if row[7] else None,
                    "state": row[8],
                    "deep_mode": bool(row[9]),
                    "creator": {"name": names[str(row[10])], "mine": str(row[10]) == principal.user_id},
                    "files": grouped.get(str(row[0]), []),
                    **({"subject": subjects[str(row[0])]} if str(row[0]) in subjects else {}),
                    **({key: histories[str(row[7])][key] for key in ("execution", "has_execution_error", "result_counts", "reviewed_count", "uncovered_count")} if row[7] else {}),
                }
                for row in rows
            ]

    def end_unmatched_task(
        self, principal: Principal, task_id: str, expected_revision: int, removals: list, unselected_file_version_ids: list | None = None, expected_upload_revision: int | None = None
    ) -> dict:
        with self._conn() as conn, conn.transaction():
            draft = self._task_draft(conn, principal, task_id, lock=True, modify=True)
            if type(expected_revision) is not int or expected_revision < 0:
                raise ValueError("invalid_task_revision")
            pending = (draft["case_context"] or {}).get(PENDING_UPLOAD_KEY)
            if draft["input_revision"] != expected_revision or expected_upload_revision is not None and type(expected_upload_revision) is not int:
                raise ValueError("task_revision_conflict")
            task = self._recognition_public(conn, principal, task_id)
            if not isinstance(removals, list):
                raise ValueError("invalid_removal_reason")
            unselected = set()
            if unselected_file_version_ids is not None and not isinstance(unselected_file_version_ids, list):
                raise ValueError("invalid_task_selection")
            for raw_id in unselected_file_version_ids or []:
                vid = _as_uuid(str(raw_id or ""))
                row = next((row for row in task["files"] if row["file"]["id"] == vid), None)
                if not vid or vid in unselected or not row or row["selection"] not in {"selected", "unselected"}:
                    raise ValueError("invalid_task_selection")
                if task["completion_reason"] and row["selection"] != "unselected":
                    raise ValueError("task_input_locked")
                unselected.add(vid)
            removed: dict[str, str] = {}
            for raw in removals:
                if not isinstance(raw, dict):
                    raise ValueError("invalid_removal_reason")
                vid, reason = _as_uuid(str(raw.get("file_version_id") or "")), raw.get("removal_reason")
                if not vid or vid in removed or vid in unselected or not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
                    raise ValueError("invalid_removal_reason")
                row = next((row for row in task["files"] if row["file"]["id"] == vid), None)
                if task["completion_reason"] and row and row["selection"] != "removed":
                    raise ValueError("task_input_locked")
                if not row or not (row["selection"] == "selected" and (row["match"] or {}).get("state") == "unmatched" or row["selection"] == "removed" and row["removal_reason"] == reason.strip()):
                    raise ValueError("task_not_zero_match")
                removed[vid] = reason.strip()
            if task["completion_reason"] == "no_matching_rules":
                return task
            if (pending or {}).get("revision") != expected_upload_revision:
                raise ValueError("task_revision_conflict")
            if pending:
                # Ending without rematching is safe only for exclusions from the recognized set.
                prepared = pending["preparation"]
                choices = {row["file_version_id"]: row for row in prepared["files"]}
                if prepared["uploads"] or prepared["customer_preference"] != task["customer_preference"] or len(choices) != len(task["files"]):
                    raise ValueError("task_revision_conflict")
                for row in task["files"]:
                    vid = row["file"]["id"]
                    choice = choices.get(vid, {})
                    selection = "unselected" if vid in unselected else "removed" if vid in removed else row["selection"]
                    if (
                        choice.get("selection") != selection
                        or choice.get("removal_reason") != removed.get(vid, row["removal_reason"])
                        or any(choice.get(key) != row.get(key) for key in ("validation_id", "preferred_rule_version_id", "reference_only", "replacement_of_file_version_id"))
                        or bool(choice.get("photo")) != bool(row.get("validation_scope"))
                    ):
                        raise ValueError("task_revision_conflict")
                conn.execute("UPDATE product.audit_drafts SET case_context=case_context - %s::text WHERE id=%s", (PENDING_UPLOAD_KEY, task_id))
            if not task["customer_preference"]:
                raise ValueError("customer_required")
            selected = [row for row in task["files"] if row["selection"] == "selected" and row["file"]["id"] not in unselected]
            if task["state"] != "pending_confirm" or any((row["match"] or {}).get("state") not in {"unmatched", "reference"} for row in selected):
                raise ValueError("task_not_zero_match")
            for vid in unselected:
                conn.execute("UPDATE product.draft_items SET selection = 'unselected', removal_reason = NULL WHERE draft_id = %s AND file_version_id = %s", (task_id, vid))
            for vid, reason in removed.items():
                conn.execute("UPDATE product.draft_items SET selection = 'removed', removal_reason = %s WHERE draft_id = %s AND file_version_id = %s", (reason, task_id, vid))
            conn.execute("UPDATE product.audit_drafts SET task_completion_reason = 'no_matching_rules', updated_at = now() WHERE id = %s", (task_id,))
            self._queue_task_notification(conn, task_id, "completed")
            return self._recognition_public(conn, principal, task_id)

    def customer_default(self, principal: Principal) -> dict:
        """Read a member's tenant preference without changing any task input."""
        with self._conn() as conn:
            row = conn.execute(
                """SELECT t.default_customer_preference, t.customer_preference_revision
                   FROM product.tenants t JOIN product.memberships m ON m.tenant_id = t.id
                   WHERE t.id = %s AND m.user_id = %s""",
                (principal.tenant_id, principal.user_id),
            ).fetchone()
            if row is None:
                raise KeyError("access_denied")
            return {"customer_preference": row[0], "revision": row[1]}

    def set_customer_default(self, principal: Principal, customer, expected_revision, confirmed) -> dict:
        """Compare-and-swap one tenant default; lost replies are recovered by readback."""
        if by_key(customer) is None or type(expected_revision) is not int or expected_revision < 0 or confirmed is not True:
            raise ValueError("invalid_customer_default")
        with self._conn() as conn, conn.transaction():
            row = conn.execute(
                """UPDATE product.tenants t SET default_customer_preference = %s,
                       customer_preference_revision = customer_preference_revision + 1
                   WHERE t.id = %s AND t.customer_preference_revision = %s
                     AND EXISTS (SELECT 1 FROM product.memberships m WHERE m.tenant_id = t.id AND m.user_id = %s)
                   RETURNING default_customer_preference, customer_preference_revision""",
                (customer, principal.tenant_id, expected_revision, principal.user_id),
            ).fetchone()
            if row is None:
                if not conn.execute("SELECT 1 FROM product.memberships WHERE tenant_id = %s AND user_id = %s", (principal.tenant_id, principal.user_id)).fetchone():
                    raise KeyError("access_denied")
                raise ValueError("customer_default_conflict")
            return {"customer_preference": row[0], "revision": row[1]}

    def list_rules(self, tenant_id: str, *, catalog: bool = False) -> list[dict]:
        """``catalog`` adds display fields for the rules page; matching and fingerprints use the plain shape."""
        with self._conn() as conn:
            return self._list_rules(conn, tenant_id, catalog=catalog)

    @staticmethod
    def _list_rules(conn, tenant_id: str, *, catalog: bool = False) -> list[dict]:
        rows = conn.execute(
            # A rulebook revision's clauses live in this table too, but are never rules an audit can be bound to.
            "SELECT id, title, body, created_at, predecessor_id, case_context FROM product.rule_versions WHERE tenant_id = %s AND rulebook_revision_id IS NULL ORDER BY created_at DESC, id DESC",
            (tenant_id,),
        ).fetchall()
        out = []
        for row in rows:
            body = row[2] or {}
            item = {
                "id": str(row[0]),
                "title": row[1],
                "kind": str(body.get("kind") or "engine"),
                "created_at": row[3].isoformat(),
                "predecessor_id": str(row[4]) if row[4] else None,
                "customer_scope": customer_scope(body, row[5]),
                **{field: body.get(field) for field in ("type", "rule_profile", "customers", "models", "parts")},
            }
            suite_key = body.get("suite_key")
            if isinstance(suite_key, str) and suite_key:
                item["suite_key"] = suite_key
            if catalog:
                # A product preset names its checker by customer and preset key; the rule catalog shows it without reading each rule.
                preset_key = body.get("preset_key")
                if isinstance(preset_key, str) and preset_key:
                    item["preset_key"] = preset_key
                clauses = body.get("rules")
                item["clause_count"] = len(clauses) if isinstance(clauses, list) else 0
            out.append(item)
        return out

    def get_rule(self, tenant_id: str, rule_version_id: str) -> dict | None:
        parsed = _as_uuid(rule_version_id)
        if not parsed:
            return None
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT r.id, r.title, r.body, r.created_at, r.source_file_version_id,
                       fv.file_id, r.predecessor_id, r.created_by, r.case_context
                FROM product.rule_versions r
                LEFT JOIN product.file_versions fv ON fv.id = r.source_file_version_id
                WHERE r.tenant_id = %s AND r.id = %s AND r.rulebook_revision_id IS NULL
                """,
                (tenant_id, parsed),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": str(row[0]),
            "title": row[1],
            "body": row[2],
            "created_at": row[3].isoformat(),
            "source_file_version_id": str(row[4]) if row[4] else None,
            "source_file_id": str(row[5]) if row[5] else None,
            "predecessor_id": str(row[6]) if row[6] else None,
            "created_by": str(row[7]) if row[7] else None,
            "case_context": row[8] or {},
            "customer_scope": customer_scope(row[2], row[8]),
        }

    def _require_preparation_owner(self, conn, principal: Principal, draft_id: str) -> None:
        if not conn.execute(
            """SELECT 1 FROM product.audit_drafts d JOIN product.resources r ON r.id = d.id
            WHERE d.id = %s AND d.tenant_id = %s AND d.created_by = %s
            AND r.tenant_id = d.tenant_id AND r.kind = 'audit_draft'""",
            (draft_id, principal.tenant_id, principal.user_id),
        ).fetchone():
            raise KeyError("missing")

    def _preparation_items(self, conn, principal: Principal, preparation: dict) -> list[dict]:
        prepared = self._prepared_items(conn, principal, [{"file_version_id": row["file_version_id"], "role": "reference"} for row in preparation["files"]])
        for row, source in zip(preparation["files"], prepared):
            if row["validation_id"]:
                validation = self.get_file_validation(principal, row["validation_id"])
                if validation["source_file_version_id"] != row["file_version_id"] or validation["source_file_id"] != source["file_id"]:
                    raise ValueError("file_validation_required")
        return prepared

    def create_draft(self, principal: Principal, request_id, upload_preparation) -> dict:
        """The upload a person is preparing, before it becomes a task."""
        draft_id = _as_uuid(request_id) if isinstance(request_id, str) else None
        if not draft_id:
            raise ValueError("invalid_draft_request")
        preparation = normalize_preparation(upload_preparation)
        with self._conn() as conn:
            with conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("draft-create:" + draft_id,))
                existing = conn.execute("SELECT tenant_id, created_by FROM product.audit_drafts WHERE id = %s", (draft_id,)).fetchone()
                if existing:
                    resource = self.resource(draft_id)
                    if str(existing[0]) != principal.tenant_id or str(existing[1]) != principal.user_id or resource is None or not can_modify(principal, resource):
                        raise KeyError("missing")
                    saved = cast(dict, self._draft_public(conn, draft_id))
                    if saved.get("upload_preparation") != preparation or saved.get("task_id"):
                        raise ValueError("idempotency_conflict")
                    return saved
                if conn.execute("SELECT 1 FROM product.resources WHERE id = %s", (draft_id,)).fetchone():
                    raise KeyError("missing")
                prepared = self._preparation_items(conn, principal, preparation)
                conn.execute(
                    "INSERT INTO product.resources (id, tenant_id, kind) VALUES (%s, %s, 'audit_draft')",
                    (draft_id, principal.tenant_id),
                )
                conn.execute(
                    "INSERT INTO product.audit_drafts (id, tenant_id, created_by, status, case_context) VALUES (%s, %s, %s, %s, %s)",
                    (draft_id, principal.tenant_id, principal.user_id, DRAFT_OPEN, Jsonb({PREPARATION_KEY: preparation})),
                )
                for row in prepared:
                    conn.execute("INSERT INTO product.draft_items (draft_id, file_version_id, role) VALUES (%s, %s, 'reference')", (draft_id, row["file_version_id"]))
        return cast(dict, self.get_draft(draft_id))

    def get_draft(self, draft_id: str, principal: Principal | None = None) -> dict | None:
        parsed = _as_uuid(draft_id)
        if not parsed:
            return None
        with self._conn() as conn:
            draft = self._draft_public(conn, parsed)
            if principal is not None and draft and draft.get("upload_preparation") is not None:
                self._require_preparation_owner(conn, principal, parsed)
            return draft

    def _save_task_upload(self, conn, principal: Principal, task_id: str, task_revision: int, expected_revision: int, value) -> dict:
        # Keep the previous recognition intact. Only a successful rematch replaces
        # its inputs; a second tab cannot approve it while changes are pending.
        task = self._task_draft(conn, principal, task_id, lock=True, modify=True)
        context = task["case_context"] or {}
        pending = context.get(PENDING_UPLOAD_KEY)
        if task["status"] != DRAFT_OPEN or task["task_completion_reason"] or self.draft_writeback(conn, task_id):
            raise ValueError("task_input_locked")
        if type(task_revision) is not int or task_revision != task["input_revision"] or type(expected_revision) is not int or expected_revision != (pending["revision"] if pending else 0):
            raise ValueError("draft_revision_conflict")
        if (self._task_confirmation_receipt(conn, principal, task_id) or {}).get("state") == "pending":
            raise ValueError("task_input_locked")
        preparation = normalize_preparation(value)
        if preparation["predecessor_id"] != (str(task["predecessor_id"]) if task["predecessor_id"] else None):
            raise ValueError("upload_preparation_input_conflict")
        if pending:
            validate_preparation_update(pending["preparation"], preparation)
        else:
            previous = {str(row[0]) for row in conn.execute("SELECT file_version_id FROM product.draft_items WHERE draft_id = %s", (task_id,))}
            if not previous.issubset({row["file_version_id"] for row in preparation["files"]}):
                raise ValueError("task_file_provenance_required")
        self._preparation_items(conn, principal, preparation)
        context[PENDING_UPLOAD_KEY] = {"revision": expected_revision + 1, "preparation": preparation}
        conn.execute("UPDATE product.audit_drafts SET case_context=%s, updated_at=now() WHERE id=%s", (Jsonb(context), task_id))
        return cast(dict, self._draft_public(conn, task_id))

    def save_draft(self, principal: Principal, draft_id: str, upload_preparation, expected_revision, writeback_target=None, *, task_revision=None) -> dict:
        parsed = _as_uuid(draft_id)
        if not parsed:
            raise KeyError("missing")
        with self._conn() as conn:
            with conn.transaction():
                if task_revision is not None:
                    if writeback_target is not None:
                        raise ValueError("task_input_locked")
                    return self._save_task_upload(conn, principal, parsed, task_revision, expected_revision, upload_preparation)
                draft = conn.execute(
                    "SELECT tenant_id, status, task_fingerprint, case_context, input_revision FROM product.audit_drafts WHERE id = %s FOR UPDATE",
                    (parsed,),
                ).fetchone()
                if not draft or str(draft[0]) != principal.tenant_id:
                    raise KeyError("missing")
                if draft[2] is not None or draft[1] != DRAFT_OPEN:
                    raise ValueError("task_input_locked")
                self._require_preparation_owner(conn, principal, parsed)
                previous_preparation = (draft[3] or {}).get(PREPARATION_KEY)
                if previous_preparation is None or upload_preparation is None:
                    raise ValueError("invalid_upload_preparation")
                if type(expected_revision) is not int or expected_revision < 0:
                    raise ValueError("invalid_draft_revision")
                if draft[4] != expected_revision:
                    raise ValueError("draft_revision_conflict")
                preparation = normalize_preparation(upload_preparation)
                validate_preparation_update(previous_preparation, preparation)
                self._preparation_items(conn, principal, preparation)
                if writeback_target is not None:
                    # The target belongs to the same revision as the saved
                    # inputs. Promotion holds this row lock too, so a late
                    # save cannot replace the target of an accepted task.
                    self.save_draft_writeback(conn, parsed, normalize_external_ref(writeback_target) if writeback_target else None)
                unchanged = {item["file_version_id"]: item for item in previous_preparation["files"]} if preparation["customer_preference"] == previous_preparation["customer_preference"] else {}
                prior = self._prior_analysis(conn, parsed)
                conn.execute("DELETE FROM product.draft_items WHERE draft_id = %s", (parsed,))
                for item in preparation["files"]:
                    vid = item["file_version_id"]
                    analysis = prior[vid][0] if vid in prior and unchanged.get(vid) == item else None
                    conn.execute("INSERT INTO product.draft_items (draft_id, file_version_id, role, analysis_job_id) VALUES (%s, %s, 'reference', %s)", (parsed, vid, analysis))
                conn.execute(
                    "UPDATE product.audit_drafts SET case_context = %s, input_revision = input_revision + 1, updated_at = now() WHERE id = %s",
                    (Jsonb({PREPARATION_KEY: preparation}), parsed),
                )
                return cast(dict, self._draft_public(conn, parsed))

    def read_fact_answers(self, principal: Principal, round_id: str) -> dict:
        from .fact_answers import read_answers

        return read_answers(self, principal, round_id)

    def apply_fact_answer(self, principal: Principal, round_id: str, payload: dict) -> dict:
        from .fact_answers import apply_answer

        return apply_answer(self, principal, round_id, payload)

    def read_fact_answer_operation(self, principal: Principal, round_id: str, operation_id: str) -> dict | None:
        from .fact_answers import read_operation

        return read_operation(self, principal, round_id, operation_id)

    def export_fact_answers(self, principal: Principal, round_id: str) -> dict:
        from .fact_answers import export_answers

        return export_answers(self, principal, round_id)

    def get_report(self, principal: Principal, round_id: str, fingerprint: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT {REPORT_COLUMNS} FROM product.report_exports WHERE round_id=%s AND tenant_id=%s AND created_by=%s AND fingerprint=%s",
                (round_id, principal.tenant_id, principal.user_id, fingerprint),
            ).fetchone()
        return _report_public(row) if row else None

    def report_export(self, principal: Principal, round_id: str, ident: str) -> dict | None:
        """One of the person's own report documents of the round, whatever its content; another's is not found."""
        if _as_uuid(ident) is None:
            return None
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT {REPORT_COLUMNS} FROM product.report_exports WHERE id=%s AND round_id=%s AND tenant_id=%s AND created_by=%s",
                (ident, round_id, principal.tenant_id, principal.user_id),
            ).fetchone()
        return _report_public(row) if row else None

    def claim_report(self, principal: Principal, round_id: str, fingerprint: str, *, action_id: str | None = None, attachments: list[dict] | None = None) -> str | None:
        """Claim delivering this document; the claim holds it (its lease is its own id) until released. `action_id`: the
        signing action delivering it, whose receipt shows the result; `attachments`: the report PDFs it attaches (#359)."""
        ident = str(uuid.uuid4())
        with self._conn() as conn:
            row = conn.execute(
                f"""INSERT INTO product.report_exports (id,round_id,tenant_id,created_by,fingerprint,status,action_id,attachments,lease,lease_until,confirmed_blocks)
                   VALUES (%s,%s,%s,%s,%s,'creating',%s,%s,%s,now() + {REPORT_LEASE},0)
                   ON CONFLICT (round_id, created_by, fingerprint) DO UPDATE
                   SET id=EXCLUDED.id, status='creating', error_code=NULL, action_id=EXCLUDED.action_id, attachments=EXCLUDED.attachments,
                       read_only=NULL, read_only_error=NULL, lease=EXCLUDED.lease, lease_until=EXCLUDED.lease_until, confirmed_blocks=0
                   WHERE report_exports.status='failed' AND report_exports.document_id IS NULL
                   RETURNING id""",
                (ident, round_id, principal.tenant_id, principal.user_id, fingerprint, action_id, Jsonb(attachments or []), ident),
            ).fetchone()
        return ident if row else None

    def lease_report(self, principal: Principal, round_id: str, ident: str) -> dict | None:
        """Hold one of the person's delivered report documents to retry a step (#359), unless a request is finishing it now.
        None when it is not theirs, not delivered, from before #359, or held."""
        if _as_uuid(ident) is None:
            return None
        lease = str(uuid.uuid4())
        with self._conn() as conn:
            row = conn.execute(
                f"""UPDATE product.report_exports SET lease=%s, lease_until=now() + {REPORT_LEASE}
                   WHERE id=%s AND round_id=%s AND tenant_id=%s AND created_by=%s AND document_id IS NOT NULL AND attachments IS NOT NULL
                     AND status IN ('ready','unknown','writing') AND (lease IS NULL OR lease_until <= now())
                   RETURNING status, document_id, read_only, attachments, fingerprint, confirmed_blocks""",
                (lease, ident, round_id, principal.tenant_id, principal.user_id),
            ).fetchone()
        return {"lease": lease, "status": row[0], "document_id": row[1], "read_only": row[2], "attachments": row[3], "fingerprint": row[4], "confirmed_blocks": row[5]} if row else None

    def save_report_step(
        self, principal: Principal, ident: str, lease: str, *, read_only: tuple[str, str | None] | None = None, attachments: list[dict] | None = None, confirmed_blocks: int | None = None
    ) -> bool:
        """Record a step's result while holding the delivery, renewing the hold; False when another request holds it now."""
        sets: list[str] = [f"lease_until = now() + {REPORT_LEASE}"]
        values: list[object] = []
        if confirmed_blocks is not None:
            sets.append("confirmed_blocks=GREATEST(confirmed_blocks, %s)")
            values.append(confirmed_blocks)
        if read_only is not None:
            sets.append("read_only=%s, read_only_error=%s")
            values.extend(read_only)
        if attachments is not None:
            sets.append("attachments=%s")
            values.append(Jsonb(attachments))
        with self._conn() as conn:
            row = conn.execute(
                f"UPDATE product.report_exports SET {', '.join(sets)} WHERE id=%s AND tenant_id=%s AND created_by=%s AND lease=%s RETURNING 1",
                (*values, ident, principal.tenant_id, principal.user_id, lease),
            ).fetchone()
        return row is not None

    def release_report(self, principal: Principal, ident: str, lease: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE product.report_exports SET lease=NULL, lease_until=NULL WHERE id=%s AND tenant_id=%s AND created_by=%s AND lease=%s",
                (ident, principal.tenant_id, principal.user_id, lease),
            )

    def round_report_pdfs(self, principal: Principal, round_id: str) -> dict[str, dict]:
        """The round's file report PDFs of its current result, by audited file version (#359): what its Feishu report
        document names and attaches after the package report. Only PDFs that were made; the caller decides what a
        missing one means."""
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT j.id, j.payload->>'source_file_version_id', j.result FROM product.audit_rounds r
                   JOIN engine.jobs j ON j.audit_round_id = r.id AND j.tenant_id = r.tenant_id AND j.kind = 'report_pdf' AND j.status = 'succeeded'
                     AND j.payload->>'task_id' = r.source_draft_id::text AND j.payload->>'result_attempt' = r.result_attempt::text
                   WHERE r.id = %s AND r.tenant_id = %s""",
                (round_id, principal.tenant_id),
            ).fetchall()
        found = {}
        for report_id, version, result in rows:
            artifact = (result or {}).get("artifact") or {}
            fingerprint = report_fingerprint((result or {}).get("sha256"))
            if artifact.get("content_type") == "application/pdf" and artifact.get("filename") and fingerprint:
                found[version] = {"report_id": str(report_id), "filename": artifact["filename"], "fingerprint": fingerprint}
        return found

    def round_package_report(self, principal: Principal, round_id: str) -> dict | None:
        """The round's package report PDF of its current result, with the frozen content it was rendered from: what its
        Feishu report document puts first and is written from (#385). None until it is made."""
        with self._conn() as conn:
            row = conn.execute(
                """SELECT j.id, j.payload, j.result FROM product.audit_rounds r
                   JOIN engine.jobs j ON j.audit_round_id = r.id AND j.tenant_id = r.tenant_id AND j.kind = %s AND j.status = 'succeeded'
                     AND j.payload->>'task_id' = r.source_draft_id::text AND j.payload->>'result_attempt' = r.result_attempt::text
                   WHERE r.id = %s AND r.tenant_id = %s""",
                (PACKAGE_REPORT, round_id, principal.tenant_id),
            ).fetchone()
        if not row:
            return None
        report_id, payload, result = row
        artifact = (result or {}).get("artifact") or {}
        fingerprint = report_fingerprint((result or {}).get("sha256"))
        if artifact.get("content_type") != "application/pdf" or not artifact.get("filename") or not fingerprint:
            return None
        return {"report_id": str(report_id), "filename": artifact["filename"], "fingerprint": fingerprint, "package_input": payload["package_input"]}

    def report_pdf_body(self, principal: Principal, report_id: str, fingerprint: str) -> bytes:
        """A report PDF's bytes, exactly the ones its fingerprint names; anything else is refused, never attached."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT result FROM engine.jobs WHERE id = %s AND tenant_id = %s AND kind = ANY(%s) AND status = 'succeeded'",
                (_as_uuid(report_id), principal.tenant_id, list(REPORT_KINDS)),
            ).fetchone()
        result = (row[0] if row else None) or {}
        if not result.get("object_key") or report_fingerprint(result.get("sha256")) != fingerprint:
            raise KeyError("missing")
        body = self.objects.get(result["object_key"])
        if not body.startswith(b"%PDF-") or sha256_bytes(body) != result["sha256"]:
            raise ValueError("report_artifact_conflict")
        return body

    def settle_report(self, principal: Principal, ident: str, status: str, document_id: str | None = None, error_code: str | None = None, *, lease: str | None = None) -> bool:
        with self._conn() as conn:
            # The claim still holds it (#359): renewed here, so no retry can start while it goes on to the next step.
            row = conn.execute(
                f"""UPDATE product.report_exports SET status=%s, document_id=COALESCE(%s,document_id), error_code=%s,
                       lease_until = now() + {REPORT_LEASE}
                   WHERE id=%s AND tenant_id=%s AND created_by=%s AND lease=%s AND status IN ('creating','writing','unknown') RETURNING 1""",
                (status, document_id, error_code, ident, principal.tenant_id, principal.user_id, lease or ident),
            ).fetchone()
        return row is not None

    def get_round(self, round_id: str, *, read_view: bool = False, principal: Principal | None = None) -> dict | None:
        parsed = _as_uuid(round_id)
        if not parsed:
            return None
        with self._conn() as conn:
            if read_view:
                with conn.transaction():
                    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                    return self._round_public(conn, parsed, read_view=True, principal=principal)
            return self._round_public(conn, parsed, principal=principal)

    def round_task(self, principal: Principal, round_id: str) -> dict | None:
        """The task a round belongs to, as its page shows it; None for a round accepted without one."""
        parsed = _as_uuid(round_id)
        if not parsed:
            return None
        with self._conn() as conn:
            row = conn.execute("SELECT source_draft_id FROM product.audit_rounds WHERE id = %s AND tenant_id = %s", (parsed, principal.tenant_id)).fetchone()
        if not row or not row[0]:
            return None
        try:
            return self.get_audit_task(principal, str(row[0]))
        except (KeyError, ValueError):
            return None

    def round_customer(self, round_id: str) -> str:
        """The customer whose rules the round's task chose (#361); a task's customer does not change once accepted."""
        parsed = _as_uuid(round_id)
        if not parsed:
            return ""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT d.customer_preference FROM product.audit_rounds r JOIN product.audit_drafts d ON d.id = r.source_draft_id WHERE r.id = %s",
                (parsed,),
            ).fetchone()
        return (row[0] or "") if row else ""

    def list_rounds(self, principal: Principal, limit: int = 50, offset: int = 0, q: str = "", execution: str = "", unreviewed: bool = False) -> list[dict]:
        needle = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT r.id, GREATEST(r.created_at,
                     (SELECT max(j.updated_at) FROM engine.jobs j WHERE j.audit_round_id = r.id),
                     (SELECT max(v.updated_at) FROM product.reviews v WHERE v.round_id = r.id)) AS activity_at
                   FROM product.audit_rounds r
                   LEFT JOIN product.audit_drafts d ON d.id = r.source_draft_id
                   WHERE r.tenant_id = %s
                     AND (%s = '' OR r.execution = %s)
                     AND (NOT %s OR EXISTS (
                         SELECT 1 FROM product.findings f WHERE f.round_id = r.id
                         AND NOT EXISTS (SELECT 1 FROM product.reviews v WHERE v.round_id = f.round_id AND v.item_key = f.item_key)))
                     AND (%s = '' OR r.case_context::text ILIKE %s OR EXISTS (
                         SELECT 1 FROM product.round_inputs i JOIN product.file_versions f ON f.id = i.file_version_id
                         WHERE i.round_id = r.id AND (f.original_filename ILIKE %s OR i.rule_title ILIKE %s)))
                   ORDER BY activity_at DESC, r.id DESC LIMIT %s OFFSET %s""",
                (principal.tenant_id, execution, execution, unreviewed, q, needle, needle, needle, limit, offset),
            ).fetchall()
            return self._round_histories(conn, [str(row[0]) for row in rows])

    def save_review(
        self,
        principal: Principal,
        round_id: str,
        item_key: str,
        judgment: str,
        rationale: str,
        next_step: str,
        version: int,
        citations: list[dict] | None = None,
        *,
        severity: str | None = None,
        mcp_operation_id: str | None = None,
    ) -> dict:
        text, why, nxt, seen = normalize_review(judgment, rationale, next_step, version)
        if severity is not None and severity not in {"A", "B", "C"}:
            raise ValueError("invalid_review_severity")
        parsed = _as_uuid(round_id)
        key = str(item_key or "").strip()
        if not parsed or not key:
            raise KeyError("missing")
        with self._conn() as conn:
            with conn.transaction():
                if mcp_operation_id is not None:
                    # This identity arrives only through the in-process adapter.
                    # The review and its transport receipt commit together, so a
                    # process loss cannot turn a saved review into a version conflict.
                    operation = conn.execute(
                        """SELECT o.arguments,o.state,o.result FROM product.mcp_operations o
                           JOIN product.mcp_grants g ON g.id=o.grant_id
                           WHERE o.id=%s AND o.tool='record_review' AND g.user_id=%s AND g.tenant_id=%s
                           AND g.revoked_at IS NULL AND g.expires_at>now() AND 'reviews:write'=ANY(g.scopes)
                           FOR UPDATE OF o""",
                        (mcp_operation_id, principal.user_id, principal.tenant_id),
                    ).fetchone()
                    command = {"item_key": item_key, "judgment": judgment, "rationale": rationale, "next_step": next_step, "version": version}
                    if citations is not None:
                        command["citations"] = citations
                    if severity is not None:
                        command["severity"] = severity
                    if not operation or operation[0].get("path") != f"/rounds/{round_id}/reviews" or operation[0].get("body") != command:
                        raise ValueError("invalid_review_confirmation")
                    if operation[1] == "succeeded":
                        return operation[2]["data"]
                    if operation[1] != "running":
                        raise ValueError("invalid_review_confirmation")
                # A signed round is corrected only after its signer withdraws the signoff (#357); signing waits on this lock.
                signed = conn.execute("SELECT signed_at FROM product.audit_rounds WHERE id = %s FOR SHARE", (parsed,)).fetchone()
                if signed and signed[0] is not None:
                    raise ValueError("round_signed")
                finding = conn.execute(
                    "SELECT 1 FROM product.findings WHERE round_id = %s AND item_key = %s",
                    (parsed, key),
                ).fetchone()
                if not finding:
                    coverage_row = conn.execute("SELECT coverage FROM product.audit_rounds WHERE id = %s", (parsed,)).fetchone()
                    coverage = (coverage_row[0] or {}).get("rule_items", []) if coverage_row else []
                    if not any(key == f"coverage:{row.get('file_version_id')}:{row.get('id')}" and row.get("coverage") != "executed" for row in coverage):
                        raise KeyError("missing")
                cites = citations or []
                if not isinstance(cites, list) or len(cites) > 20:
                    raise ValueError("invalid_review_citations")
                versions = {str(row[0]) for row in conn.execute("SELECT file_version_id FROM product.round_inputs WHERE round_id = %s", (parsed,)).fetchall()}
                for cite in cites:
                    if (
                        not isinstance(cite, dict)
                        or cite.get("file_version_id") not in versions
                        or any(not isinstance(cite.get(field), str) or not cite[field].strip() or len(cite[field]) > 4000 for field in ("location", "excerpt"))
                    ):
                        raise ValueError("invalid_review_citations")
                if text.startswith("manual-") and (not why or not cites):
                    raise ValueError("manual_review_evidence_required")
                # A correction adds the next version; earlier ones stay as they were (#358).
                latest = conn.execute(
                    "SELECT version, severity FROM product.reviews WHERE round_id = %s AND item_key = %s ORDER BY version DESC LIMIT 1",
                    (parsed, key),
                ).fetchone()
                if (latest[0] if latest else 0) != seen:
                    raise ValueError("review_conflict")
                kept = latest[1] if latest else None
                if severity is not None and severity != kept and not why:
                    raise ValueError("review_severity_reason_required")
                try:
                    conn.execute(
                        """
                        INSERT INTO product.reviews
                            (round_id, item_key, user_id, judgment, rationale, next_step, version, citations, severity)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (parsed, key, principal.user_id, text, why, nxt, seen + 1, Jsonb(cites), severity if severity is not None else kept),
                    )
                except UniqueViolation as exc:
                    raise ValueError("review_conflict") from exc
                # The same projection as GET /rounds/{id}: the Web compares the two after saving.
                result = cast(dict, self._round_public(conn, parsed, principal=principal))
                if mcp_operation_id is not None:
                    conn.execute(
                        """UPDATE product.mcp_operations SET state='succeeded',updated_at=now(),result=%s
                                    WHERE id=%s AND state='running'""",
                        (Jsonb({"data": result, "http_status": 200, "probes": [f"/rounds/{round_id}"]}), mcp_operation_id),
                    )
                return result

    def review_history(self, round_id: str, item_key: str) -> list[dict]:
        """Every version of one item's human review, newest first, with who wrote it."""
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT r.judgment, r.rationale, r.next_step, r.version, r.citations, r.severity, r.updated_at,
                          (SELECT i.display_name FROM product.identities i WHERE i.user_id = r.user_id ORDER BY i.display_name IS NULL LIMIT 1)
                   FROM product.reviews r WHERE r.round_id = %s AND r.item_key = %s ORDER BY r.version DESC""",
                (_as_uuid(round_id), item_key),
            ).fetchall()
        return [{**_review_public(*row[:6]), "reviewed_at": row[6].isoformat(), "reviewer": row[7] or ""} for row in rows]

    def round_work(self, round_id: str) -> RoundWork | None:
        parsed = _as_uuid(round_id)
        if not parsed:
            return None
        with self._conn() as conn:
            head = conn.execute(
                """
                SELECT id, tenant_id, result_attempt, created_by, deep_mode
                FROM product.audit_rounds WHERE id = %s
                """,
                (parsed,),
            ).fetchone()
            if not head:
                return None
            rows = conn.execute(
                """
                SELECT i.role, fv.file_id, fv.id, fv.original_filename, fv.status, fv.object_key, fv.content_type,
                       i.rule_version_id, i.rule_title, i.rule_body, fv.sha256, i.rule_execution,
                       rv.source_file_version_id
                FROM product.round_inputs i
                JOIN product.file_versions fv ON fv.id = i.file_version_id
                LEFT JOIN product.rule_versions rv ON rv.id = i.rule_version_id AND rv.tenant_id = fv.tenant_id
                WHERE i.round_id = %s
                ORDER BY i.role, fv.original_filename
                """,
                (parsed,),
            ).fetchall()
        return RoundWork(
            str(head[0]),
            str(head[1]),
            [
                RoundInput(
                    row[0],
                    str(row[1]),
                    str(row[2]),
                    row[3],
                    row[4],
                    row[5],
                    row[6],
                    str(row[7]) if row[7] else None,
                    row[8],
                    row[9],
                    row[10],
                    row[11],
                    str(row[12]) if row[12] else None,
                )
                for row in rows
            ],
            head[2],
            str(head[3]) if head[3] else "",
            "deep" if head[4] else "standard",
        )

    def _fail_exhausted_reports(self) -> None:
        """A report job whose lease ran out this many times keeps killing the worker that takes it (out of memory,
        a crash). It fails like any failed report, notification included, instead of being taken again forever;
        the audit's conclusion is untouched and the report can be regenerated."""
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT id, kind, payload, attempt, lease_owner, tenant_id FROM engine.jobs
                WHERE kind = ANY(%s) AND status = 'leased' AND lease_until < now() AND attempt >= %s""",
                ([*REPORT_KINDS, "report_zip"], MAX_REPORT_ATTEMPTS),
            ).fetchall()
        for row in rows:
            payload = row[2] or {}
            claimed = ClaimedJob(str(row[0]), row[1], payload, int(row[3]), payload.get("round_id"), str(row[5]) if row[5] else None)
            result: dict[str, Any] = {"error": row[1] + "_failed", "reason": "attempts_exhausted"}
            if row[1] == "report_zip":
                result["outcomes"] = [{"reference": source["reference"], "state": "failed", "reason": "ZIP 工作失败；原报告保留。"} for source in payload.get("sources", [])]
            self.complete_job(claimed, row[4] or "", result, "failed")

    def claim_job(self, worker_ident: str) -> ClaimedJob | None:
        """The oldest claimable job."""
        self._fail_exhausted_reports()
        with self._conn() as conn:
            with conn.transaction():
                row = conn.execute(
                    """
                    SELECT id, kind, payload, tenant_id FROM engine.jobs j
                    WHERE kind <> ALL(%s)
                    AND (
                        (status = 'queued' AND (lease_until IS NULL OR lease_until < now()))
                        OR (status = 'leased' AND kind <> ALL(%s) AND lease_until IS NOT NULL AND lease_until < now())
                    )
                    ORDER BY created_at
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                    """,
                    # Notices and work-item writebacks and submissions are the API process's alone; a Worker holds no Feishu credentials.
                    (["feishu_notification", "task_confirmation", "rule_answers_notification", MEEGO_SUBMISSION, MEEGO_WRITEBACK], list(FILE_PREPARATION_KINDS)),
                ).fetchone()
                if not row:
                    return None
                updated = cast(
                    tuple[Any, ...],
                    conn.execute(
                        """
                    UPDATE engine.jobs
                    SET status = 'leased',
                        attempt = attempt + 1,
                        lease_owner = %s,
                        lease_until = now() + interval '30 seconds',
                        updated_at = now()
                    WHERE id = %s
                    RETURNING attempt, payload
                    """,
                        (worker_ident, row[0]),
                    ).fetchone(),
                )
                conn.execute(
                    """
                    INSERT INTO engine.attempts (id, job_id, attempt, worker_id, diagnostic)
                    VALUES (gen_random_uuid(), %s, %s, %s, '{}'::jsonb)
                    """,
                    (row[0], updated[0], worker_ident),
                )
                payload = updated[1] or {}
                round_id = payload.get("round_id") if isinstance(payload, dict) else None
                tenant_id = row[3]
                if round_id and row[1] == "audit":
                    conn.execute(
                        """
                        UPDATE product.audit_rounds
                        SET execution = %s
                        WHERE id = %s AND execution IN (%s, %s, %s)
                        """,
                        (EXEC_RUNNING, round_id, EXEC_QUEUED, EXEC_RUNNING, EXEC_FAILED),
                    )
                return ClaimedJob(
                    str(row[0]),
                    row[1],
                    payload,
                    int(updated[0]),
                    str(round_id) if round_id else None,
                    str(tenant_id) if tenant_id else None,
                )

    def renew_job_lease(self, claimed: ClaimedJob, worker_ident: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                """UPDATE engine.jobs SET lease_until = now() + interval '30 seconds', updated_at = now()
                WHERE id = %s AND attempt = %s AND lease_owner = %s AND status = 'leased'
                  AND (kind <> 'audit' OR lease_until > clock_timestamp()) RETURNING id""",
                (claimed.id, claimed.attempt, worker_ident),
            ).fetchone()
            return row is not None

    def audit_progress(self, claimed: ClaimedJob, worker_ident: str, progress: dict) -> bool:
        safe = dict(progress)
        safe["updated_at"] = _now().isoformat()
        with self._conn() as conn:
            row = conn.execute(
                """UPDATE engine.attempts a
                   SET diagnostic = a.diagnostic || %s
                   FROM engine.jobs j
                   WHERE j.id = %s AND j.attempt = %s AND j.lease_owner = %s
                     AND j.status = 'leased' AND j.lease_until > clock_timestamp()
                     AND a.job_id = j.id AND a.attempt = j.attempt RETURNING a.id""",
                (Jsonb({"progress": safe}), claimed.id, claimed.attempt, worker_ident),
            ).fetchone()
            return row is not None

    def broadcast_activity(self, claimed: ClaimedJob, step: dict) -> None:
        """A live deep step to the task's viewers: a notice only, nothing is stored."""
        if not claimed.round_id:
            return
        with self._conn() as conn:
            conn.execute(
                """SELECT pg_notify('audit_task_events', json_build_object(
                       'tenant', r.tenant_id, 'task', r.source_draft_id, 'kind', 'activity', 'activity', %s::jsonb)::text)
                   FROM product.audit_rounds r WHERE r.id = %s AND r.source_draft_id IS NOT NULL""",
                (Jsonb(step), claimed.round_id),
            )

    def complete_job(self, claimed: ClaimedJob, worker_ident: str, result: dict, outcome: str = "succeeded") -> bool:
        coverage = result.get("coverage") or {}
        findings = result.get("findings") or []
        execution = EXEC_COMPLETED if outcome == "succeeded" else EXEC_FAILED
        with self._conn() as conn:
            with conn.transaction():
                task_id = claimed.payload.get("task_id") if claimed.kind in {"file_analysis", *REPORT_KINDS, "report_zip"} else None
                if claimed.kind == "audit" and claimed.round_id:
                    source = conn.execute("SELECT source_draft_id FROM product.audit_rounds WHERE id = %s", (claimed.round_id,)).fetchone()
                    task_id = str(source[0]) if source and source[0] else None
                if task_id:
                    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("task-notification:" + task_id,))
                won = conn.execute(
                    """
                    UPDATE engine.jobs
                    SET status = %s, lease_until = NULL, updated_at = now(),
                        result = CASE WHEN kind = ANY(%s) THEN %s ELSE result END
                    WHERE id = %s AND attempt = %s AND lease_owner = %s AND status = 'leased'
                      AND (kind <> 'audit' OR lease_until > clock_timestamp())
                    RETURNING id
                    """,
                    (
                        "succeeded" if outcome == "succeeded" else "failed",
                        [*FILE_PREPARATION_KINDS, *REPORT_KINDS, "report_zip"],
                        Jsonb(result) if claimed.kind in {*FILE_PREPARATION_KINDS, *REPORT_KINDS, "report_zip"} else None,
                        claimed.id,
                        claimed.attempt,
                        worker_ident,
                    ),
                ).fetchone()
                if not won:
                    return False
                conn.execute(
                    """
                    UPDATE engine.attempts
                    SET finished_at = now(), outcome = %s, diagnostic = diagnostic || %s
                    WHERE job_id = %s AND attempt = %s
                    """,
                    (
                        outcome,
                        Jsonb(_attempt_diagnostic(claimed, result, findings)),
                        claimed.id,
                        claimed.attempt,
                    ),
                )
                if claimed.kind != "audit" or not claimed.round_id:
                    if (
                        task_id
                        and claimed.kind == "file_analysis"
                        and not claimed.payload.get("preparing")
                        and not conn.execute(
                            """SELECT 1 FROM product.draft_items i LEFT JOIN engine.jobs j ON j.id = i.analysis_job_id
                        WHERE i.draft_id = %s AND i.selection = 'selected' AND (j.status IS NULL OR j.status IN ('queued', 'leased'))""",
                            (task_id,),
                        ).fetchone()
                    ):
                        self._queue_task_notification(conn, task_id, "confirmation")
                    # A regenerated or backfilled report changes no task's completion, so it sends no completion notice.
                    if task_id and claimed.kind in REPORT_KINDS and not claimed.payload.get("regeneration_request_id") and not claimed.payload.get("backfill_request_id"):
                        self._queue_finished_notification(conn, task_id, claimed.payload["source_round_id"])
                    if task_id and claimed.kind == "report_zip" and outcome == "succeeded":
                        self._queue_task_notification(conn, task_id, "zip_ready", claimed.round_id, package_id=claimed.id)
                    return True
                if findings:
                    inputs = conn.execute(
                        "SELECT file_version_id, rule_version_id, rule_body FROM product.round_inputs WHERE round_id = %s",
                        (claimed.round_id,),
                    ).fetchall()
                    versions = tuple(str(version) for version, _revision, _body in inputs)
                    rules = {
                        str(version): (str(revision), {str(rule["id"]): str(rule.get("rule_to_check") or "") for rule in body.get("rules", ()) if rule.get("id")})
                        for version, revision, body in inputs
                        if revision and isinstance(body, dict)
                    }
                    findings = [freeze_published_finding(row, references=versions, frozen_rules=rules, deep=claimed.payload.get("analysis_mode") == "deep") for row in findings]
                    failed = {row["item_key"] for row in findings if row["status"] == "ERR"}
                    if failed and coverage.get("rule_items"):
                        coverage = {
                            **coverage,
                            "rule_items": [{**item, "status": "ERR", "coverage": "execution_error"} if item.get("item_key") in failed else item for item in coverage["rule_items"]],
                        }
                    result = {**result, "findings": findings, "coverage": coverage}
                updated = conn.execute(
                    """
                    UPDATE product.audit_rounds
                    SET execution = %s, result_attempt = %s, coverage = %s
                    WHERE id = %s AND (result_attempt IS NULL OR result_attempt < %s)
                    RETURNING id
                    """,
                    (execution, claimed.attempt, Jsonb(coverage), claimed.round_id, claimed.attempt),
                ).fetchone()
                if not updated:
                    return False
                for row in findings:
                    conn.execute(
                        """
                        INSERT INTO product.findings
                            (id, round_id, item_key, classification, item, priority, status, suggestions, locator)
                        VALUES (gen_random_uuid(), %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (round_id, item_key) DO UPDATE
                          SET classification = EXCLUDED.classification,
                              item = EXCLUDED.item,
                              priority = EXCLUDED.priority,
                              status = EXCLUDED.status,
                              suggestions = EXCLUDED.suggestions,
                              locator = EXCLUDED.locator,
                              updated_at = now()
                        """,
                        (
                            claimed.round_id,
                            row["item_key"],
                            row.get("classification") or "",
                            row.get("item") or "",
                            row.get("priority") or "",
                            row["status"],
                            row.get("suggestions") or "",
                            Jsonb(row.get("locator")) if row.get("locator") is not None else None,
                        ),
                    )
                if outcome == "succeeded":
                    self._queue_file_reports(conn, claimed, result)
                # One package report per result, a failed round's too (#385), made after the file reports.
                if claimed.tenant_id:
                    queue_package_report(self, conn, claimed.tenant_id, claimed.round_id)
                # A round from a Feishu Project work item goes back to it as soon as it ends, without anyone opening
                # the work item and without waiting for report files (#388/#389).
                queue_meego_writeback(conn, str(claimed.round_id))
                if task_id:
                    self._queue_finished_notification(conn, task_id, claimed.round_id)
                return True

    def _queue_file_reports(self, conn, claimed: ClaimedJob, result: dict) -> None:
        head = conn.execute("SELECT source_draft_id, case_context FROM product.audit_rounds WHERE id = %s AND tenant_id = %s", (claimed.round_id, claimed.tenant_id)).fetchone()
        if not head or not head[0] or not conn.execute("SELECT id FROM product.audit_drafts WHERE id = %s AND task_fingerprint IS NOT NULL", (head[0],)).fetchone():
            return
        rows = conn.execute(
            """SELECT i.file_version_id, i.role, i.rule_version_id, i.rule_title, i.rule_body, v.original_filename, i.rule_execution
            FROM product.round_inputs i JOIN product.file_versions v ON v.id = i.file_version_id WHERE i.round_id = %s""",
            (claimed.round_id,),
        ).fetchall()
        inputs = [
            {
                "file_version_id": str(row[0]),
                "role": row[1],
                "rule": {"id": str(row[2]), "title": row[3], "body": row[4]} if row[2] else None,
                "checker_verification": frozen_checker_verification(row[6]),
            }
            for row in rows
        ]
        round = {
            "id": claimed.round_id,
            "execution": "completed",
            "result_attempt": claimed.attempt,
            "result_job_id": claimed.id,
            "inputs": inputs,
            "coverage": result.get("coverage") or {},
            "findings": result.get("findings") or [],
            **_executor_public(claimed.payload),
        }
        originals = {str(row[0]): row[5] for row in rows}
        recognition = self._frozen_recognition(conn, str(head[0]))
        audited_at = conn.execute("SELECT now()").fetchone()[0].isoformat()
        audits = round_file_audits(round, set(originals), for_report=True)
        for frozen in inputs:
            if frozen["file_version_id"] not in audits:
                continue
            audit = audits[frozen["file_version_id"]]
            if not report_eligible(audit["checks"], audit["execution"] != "completed", audit["unmapped_findings"]):
                continue
            audit = deepcopy(audit)
            audit.pop("report")
            for check in audit["checks"]:
                check.pop("review", None)
                check.pop("review_item_key", None)
                if check["finding"]:
                    check["finding"].pop("review", None)
            payload = {
                "task_id": str(head[0]),
                "source_round_id": claimed.round_id,
                "source_file_version_id": frozen["file_version_id"],
                "result_attempt": claimed.attempt,
                "report_input": {
                    "filename": originals[frozen["file_version_id"]],
                    "originals": originals,
                    "roles": {entry["file_version_id"]: entry["role"] for entry in inputs},
                    "excluded_files": (head[1] or {}).get("excluded_files", []),
                    "audit": audit,
                    # Frozen recognition, never later display corrections.
                    "recognition": recognition.get(frozen["file_version_id"], dict.fromkeys(DISPLAY_FIELDS)),
                    "audited_at": audited_at,
                },
            }
            conn.execute(
                """INSERT INTO engine.jobs (id, tenant_id, audit_round_id, kind, payload, status)
                VALUES (%s, %s, %s, 'report_pdf', %s, 'queued') ON CONFLICT DO NOTHING""",
                (uuid.uuid4(), claimed.tenant_id, claimed.round_id, Jsonb(payload)),
            )

    def _frozen_recognition(self, conn, task_id: str) -> dict[str, dict]:
        """Recognized file information of the accepted Task; corrections are separate."""
        draft = conn.execute("SELECT input_revision FROM product.audit_drafts WHERE id = %s", (task_id,)).fetchone()
        return {version: found["recognition"] for version, found in self._frozen_analysis(conn, task_id, draft[0]).items()} if draft else {}

    def _frozen_analysis(self, conn, task_id: str, revision: int) -> dict[str, dict]:
        """Each file's recognition bound to the task's revision, as the task page shows it: its recognized fields and
        document type. A file whose recognition ended unbound or never ended has none."""
        rows = conn.execute(
            """SELECT i.file_version_id, j.status, j.payload, j.result FROM product.draft_items i
            LEFT JOIN engine.jobs j ON j.id = i.analysis_job_id WHERE i.draft_id = %s""",
            (task_id,),
        ).fetchall()
        found = {}
        for version_id, status, payload, result in rows:
            if status in {"succeeded", "failed", "cancelled"} and self._analysis_snapshot_bound(payload or {}, result or {}, task_id, revision, str(version_id)):
                metadata = (result or {}).get("metadata") or {}
                found[str(version_id)] = {"recognition": {key: metadata.get(key) for key in DISPLAY_FIELDS}, "document_type": (result or {}).get("document_type")}
        return found

    def _frozen_report_view(self, report_id: str, payload: dict, status: str, result: dict | None, *, mine: bool) -> dict:
        """A frozen report PDF's state; regenerating a failed one changes the task, so only its creator (mine) may."""
        state = {"queued": "pending", "leased": "generating", "succeeded": "ready"}.get(status, "failed")
        result = result or {}
        if state == "ready" and not result.get("artifact"):
            state = "failed"
        return {
            "state": state,
            "report_id": report_id,
            "reason": "报告生成失败。审核结果已保存。" if state == "failed" else None,
            "artifact": result.get("artifact") if state == "ready" else None,
            "generated_at": result.get("generated_at") if state == "ready" else None,
            # The PDF as people compare it with a Feishu report document (#359).
            "fingerprint": report_fingerprint(result.get("sha256")) if state == "ready" else None,
            "regenerate_allowed": mine and state == "failed" and status == "failed",
            "regenerate_reason": ("重试前将重新检查可用额度，不产生新的审核费用。" if self.settings.usage_charge_enabled else None) if mine else "只有任务发起人可以重新生成报告。",
            **({"generation_request": {"request_id": payload["regeneration_request_id"], "state": "accepted", "reason": None}} if payload.get("regeneration_request_id") else {}),
        }

    def _task_file_reports(self, conn, tenant_id, task_id, round_id, result_attempt, *, mine: bool) -> tuple[dict, datetime | None]:
        """Each file's report of the round's current result."""
        rows = conn.execute(
            """SELECT id, payload, status, result, updated_at FROM engine.jobs
            WHERE tenant_id = %s AND audit_round_id = %s AND kind = 'report_pdf' AND payload->>'task_id' = %s
              AND payload->>'result_attempt' = %s""",
            (tenant_id, round_id, task_id, str(result_attempt)),
        ).fetchall()
        reports = {row[1]["source_file_version_id"]: self._frozen_report_view(str(row[0]), row[1], row[2], row[3], mine=mine) for row in rows}
        return reports, max((row[4] for row in rows), default=None)

    def _report_recovery_context(self, conn, principal: Principal, reference: dict, *, lock: bool = False) -> tuple[dict, str]:
        if not valid_report_reference(reference):
            raise ValueError("invalid_report_regeneration")
        self._task_draft(conn, principal, reference["task_id"], modify=lock, lock=lock)
        package = is_package_reference(reference)
        row = conn.execute(
            "SELECT payload, status FROM engine.jobs WHERE id = %s AND tenant_id = %s AND kind = %s" + (" FOR UPDATE" if lock else ""),
            (reference["report_id"], principal.tenant_id, PACKAGE_REPORT if package else "report_pdf"),
        ).fetchone()
        if not row:
            raise KeyError("missing")
        payload, state = row
        task = self._recognition_public(conn, principal, reference["task_id"])
        if package:
            report = task.get("package_report") or {}
            expected = {"task_id": payload["task_id"], "round_id": payload["source_round_id"], "result_attempt": payload["result_attempt"], "report_id": reference["report_id"], "scope": "package"}
            if expected != reference or task["round_id"] != reference["round_id"] or report.get("reference") != reference:
                raise KeyError("missing")
            return report, state
        expected = {
            "task_id": payload["task_id"],
            "round_id": payload["source_round_id"],
            "file_version_id": payload["source_file_version_id"],
            "result_attempt": payload["result_attempt"],
            "report_id": reference["report_id"],
        }
        file = next((file for file in task["files"] if file["file"]["id"] == reference["file_version_id"] and file.get("audit")), None)
        if (
            expected != reference
            or task["round_id"] != reference["round_id"]
            or file is None
            or file["audit"]["result_attempt"] != reference["result_attempt"]
            or file["audit"]["report"]["report_id"] != reference["report_id"]
        ):
            raise KeyError("missing")
        return file["audit"]["report"], state

    def _report_recovery_receipt(self, conn, principal: Principal, reference: dict, request_id: str) -> bool:
        row = conn.execute("SELECT tenant_id, kind, payload FROM engine.jobs WHERE id = %s", (request_id,)).fetchone()
        if row is None:
            return False
        if str(row[0]) != principal.tenant_id or row[1] != "report_pdf_request" or row[2].get("created_by") != principal.user_id:
            raise KeyError("missing")
        if row[2].get("reference") != reference:
            raise ValueError("idempotency_conflict")
        return True

    def regenerate_audit_report(self, principal: Principal, reference: dict, request_id: str, *, usage_policy=None) -> dict:
        if not isinstance(request_id, str) or _as_uuid(request_id) != request_id:
            raise ValueError("invalid_report_regeneration")
        with self._conn() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("report-recovery:" + request_id,))
            report, state = self._report_recovery_context(conn, principal, reference, lock=True)
            if not self._report_recovery_receipt(conn, principal, reference, request_id):
                if state != "failed" or report["state"] != "failed":
                    raise ValueError("report_recovery_unavailable")
                self._check_usage_policy(conn, principal, usage_policy)
                added: dict = {"regeneration_request_id": request_id}
                # A package report whose content could not be frozen is built now, or nothing changes (#385).
                frozen = conn.execute("SELECT payload ? 'package_input' FROM engine.jobs WHERE id = %s", (reference["report_id"],)).fetchone()
                if is_package_reference(reference) and not (frozen and frozen[0]):
                    added["package_input"] = package_report_content(self, conn, principal.tenant_id, reference["round_id"])
                conn.execute(
                    """UPDATE engine.jobs SET status = 'queued', result = NULL, lease_owner = NULL, lease_until = NULL,
                    payload = payload || %s, updated_at = now() WHERE id = %s""",
                    (Jsonb(added), reference["report_id"]),
                )
                conn.execute(
                    """INSERT INTO engine.jobs (id, tenant_id, audit_round_id, kind, payload, status)
                    VALUES (%s, %s, %s, 'report_pdf_request', %s, 'succeeded')""",
                    (request_id, principal.tenant_id, reference["round_id"], Jsonb({"created_by": principal.user_id, "reference": reference})),
                )
                report, _state = self._report_recovery_context(conn, principal, reference)
            return {"reference": reference, "receipt": {"request_id": request_id, "state": "accepted", "reason": None}, "report": report}

    def backfill_package_report(self, principal: Principal, task_id: str, body: object) -> dict:
        from product.store.package_reports import backfill

        return backfill(self, principal, task_id, body)

    def read_audit_report_regeneration(self, principal: Principal, reference: dict, request_id: str) -> dict | None:
        if not isinstance(request_id, str) or _as_uuid(request_id) != request_id:
            raise ValueError("invalid_report_regeneration")
        with self._conn() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            report, _state = self._report_recovery_context(conn, principal, reference)
            if not self._report_recovery_receipt(conn, principal, reference, request_id):
                return None
            return {"reference": reference, "receipt": {"request_id": request_id, "state": "accepted", "reason": None}, "report": report}

    def write_audit_report(self, claimed: ClaimedJob, body: bytes, generated_at: str) -> dict:
        if claimed.kind not in REPORT_KINDS or not claimed.tenant_id or not body.startswith(b"%PDF-") or not 0 < len(body) <= 64 * 1024 * 1024:
            raise ValueError("invalid_report_pdf")
        if claimed.kind == PACKAGE_REPORT:
            # The package report names itself in its frozen content (`{task number}-整包审核报告.pdf`).
            name = original_filename(claimed.payload["package_input"]["filename"])
            filename = name if len(name) <= 255 else name[: 255 - 4] + ".pdf"
        else:
            suffix = "-审核报告.pdf"
            filename = original_filename(claimed.payload["report_input"]["filename"])[: 255 - len(suffix)] + suffix
        return self._write_report_artifact(claimed, body, generated_at, filename, "application/pdf")

    def _write_report_artifact(self, claimed: ClaimedJob, body: bytes, generated_at: str, filename: str, content_type: str) -> dict:
        extension = "pdf" if content_type == "application/pdf" else "zip"
        key = f"reports/{claimed.tenant_id}/{claimed.id}/{claimed.attempt}.{extension}"
        digest = sha256_bytes(body)
        try:
            self.objects.put_exclusive(key, body, content_type)
        except ObjectExists:
            pass
        observed = self.objects.get(key)
        if len(observed) != len(body) or sha256_bytes(observed) != digest:
            raise ValueError("report_artifact_conflict")
        return {
            "artifact": {
                "artifact_id": f"{claimed.id}:{claimed.attempt}",
                "filename": filename,
                "content_type": content_type,
                "byte_size": len(body),
            },
            "object_key": key,
            "sha256": digest,
            "generated_at": generated_at,
        }

    def _report_source(self, conn, principal: Principal, task: dict, reference: dict, artifact_id: str | None = None) -> dict:
        row = conn.execute(
            "SELECT payload, result, status FROM engine.jobs WHERE id = %s AND tenant_id = %s AND kind = %s",
            (reference["report_id"], principal.tenant_id, PACKAGE_REPORT if is_package_reference(reference) else "report_pdf"),
        ).fetchone()
        return self._frozen_report_source(task, reference, row, artifact_id)

    @staticmethod
    def _frozen_report_source(task: dict, reference: dict, row, artifact_id: str | None = None) -> dict:
        """One frozen report PDF the reader may have: a file's report (with its rule), or the round's package report,
        which has no rule. Either belongs to the task's current round and result."""
        if not row:
            raise KeyError("missing")
        payload, result, state = row
        package = is_package_reference(reference)
        if package:
            if "source_file_version_id" in payload or reference != (task.get("package_report") or {}).get("reference"):
                raise KeyError("missing")
            expected = {"report_id": reference["report_id"], "task_id": payload["task_id"], "round_id": payload["source_round_id"], "result_attempt": payload["result_attempt"], "scope": "package"}
            file = None
        else:
            expected = {
                "report_id": reference["report_id"],
                "task_id": payload["task_id"],
                "round_id": payload["source_round_id"],
                "file_version_id": payload["source_file_version_id"],
                "result_attempt": payload["result_attempt"],
            }
            file = next((file for file in task["files"] if file["file"]["id"] == expected["file_version_id"] and file.get("audit")), None)
            if file is None or file["audit"]["result_attempt"] != expected["result_attempt"]:
                raise KeyError("missing")
        if reference != expected or task["id"] != expected["task_id"] or task["round_id"] != expected["round_id"]:
            raise KeyError("missing")
        artifact = (result or {}).get("artifact")
        if artifact and artifact_id is not None and artifact["artifact_id"] != artifact_id:
            raise KeyError("missing")
        if state != "succeeded" or not artifact:
            raise ValueError("report_not_ready")
        return {
            "reference": reference,
            "artifact": artifact,
            "object_key": result["object_key"],
            "sha256": result["sha256"],
            "rule": {key: file["audit"]["rule"][key] for key in ("id", "title")} if file else None,
            "generated_at": result["generated_at"],
            **({"checker_verification": deepcopy(payload["report_input"]["audit"]["checker_verification"])} if payload.get("report_input", {}).get("audit", {}).get("checker_verification") else {}),
        }

    def _report_package_sources(self, conn, principal, reports, task):
        tasks = {task["id"]: task}
        rows = conn.execute(
            "SELECT id, payload, result, status FROM engine.jobs WHERE id = ANY(%s::uuid[]) AND tenant_id = %s AND kind = ANY(%s)",
            ([reference["report_id"] for reference in reports], principal.tenant_id, list(REPORT_KINDS)),
        ).fetchall()
        reports_by_id = {str(row[0]): row[1:] for row in rows}
        sources = []
        # The package report, which names no file, comes first.
        for reference in sorted(reports, key=lambda reference: (reference.get("file_version_id", ""), reference["report_id"])):
            task_id = reference["task_id"]
            if task_id not in tasks:
                tasks[task_id] = self._recognition_public(conn, principal, task_id)
            sources.append(self._frozen_report_source(tasks[task_id], reference, reports_by_id.get(reference["report_id"])))
        return sources

    def accept_report_package(self, principal: Principal, body: dict) -> dict:
        request_id, reports = body.get("request_id"), body.get("reports")
        if (
            set(body) != {"request_id", "reports"}
            or not isinstance(request_id, str)
            or _as_uuid(request_id) != request_id
            or not isinstance(reports, list)
            or not 2 <= len(reports) <= 100
            or not all(valid_report_reference(reference) for reference in reports)
            or len({tuple(sorted(reference.items())) for reference in reports}) != len(reports)
        ):
            raise ValueError("invalid_report_package")
        task_id = min(reference["task_id"] for reference in reports)
        with self._conn() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("report-package:" + request_id,))
            task = self._recognition_public(conn, principal, task_id)
            request = {"created_by": principal.user_id, "task_id": task_id, "reports": reports}
            existing = conn.execute("SELECT tenant_id, kind, payload FROM engine.jobs WHERE id = %s", (request_id,)).fetchone()
            if existing:
                if str(existing[0]) != principal.tenant_id or existing[1] != "report_zip_request" or existing[2].get("created_by") != principal.user_id:
                    raise KeyError("missing")
                if {key: existing[2][key] for key in request} != request:
                    raise ValueError("idempotency_conflict")
                return self._report_package_public(conn, principal, task, request_id, existing[2])
            sources = self._report_package_sources(conn, principal, reports, task)
            if sum(source["artifact"]["byte_size"] for source in sources) > MAX_UPLOAD_BYTES:
                raise ValueError("report_package_too_large")
            frozen = {"created_by": principal.user_id, "task_id": task_id, "sources": sources}
            fingerprint = sha256_bytes(json.dumps(frozen, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode())
            package_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"ppap-report-zip:{principal.tenant_id}:{fingerprint}"))
            if request_id == package_id:
                raise ValueError("idempotency_conflict")
            conn.execute(
                """INSERT INTO engine.jobs (id, tenant_id, audit_round_id, kind, payload, status)
                VALUES (%s, %s, %s, 'report_zip', %s, 'queued') ON CONFLICT (id) DO NOTHING""",
                (package_id, principal.tenant_id, task["round_id"], Jsonb(frozen)),
            )
            canonical = conn.execute("SELECT tenant_id, kind, payload FROM engine.jobs WHERE id = %s", (package_id,)).fetchone()
            if not canonical or str(canonical[0]) != principal.tenant_id or canonical[1] != "report_zip" or canonical[2] != frozen:
                raise ValueError("idempotency_conflict")
            request["package_id"] = package_id
            conn.execute(
                """INSERT INTO engine.jobs (id, tenant_id, audit_round_id, kind, payload, status)
                VALUES (%s, %s, %s, 'report_zip_request', %s, 'succeeded') ON CONFLICT (id) DO NOTHING""",
                (request_id, principal.tenant_id, task["round_id"], Jsonb(request)),
            )
            receipt = conn.execute("SELECT tenant_id, kind, payload FROM engine.jobs WHERE id = %s", (request_id,)).fetchone()
            if not receipt or str(receipt[0]) != principal.tenant_id or receipt[1] != "report_zip_request" or receipt[2] != request:
                raise ValueError("idempotency_conflict")
            return self._report_package_public(conn, principal, task, request_id, request)

    def retry_report_package(self, principal: Principal, source_request_id: str, body: dict, *, usage_policy=None) -> dict:
        if (
            set(body) != {"request_id", "package_id", "expected_attempt"}
            or any(not isinstance(value, str) or _as_uuid(value) != value for value in (source_request_id, body.get("request_id"), body.get("package_id")))
            or type(body.get("expected_attempt")) is not int
            or body["expected_attempt"] < 1
        ):
            raise ValueError("invalid_report_package_recovery")
        request_id = body["request_id"]
        with self._conn() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("report-package:" + request_id,))
            source = conn.execute("SELECT tenant_id, kind, payload FROM engine.jobs WHERE id = %s", (source_request_id,)).fetchone()
            if not source or str(source[0]) != principal.tenant_id or source[1] != "report_zip_request" or source[2].get("created_by") != principal.user_id:
                raise KeyError("missing")
            original = source[2]
            task_ids = sorted({reference["task_id"] for reference in original["reports"]})
            for task_id in task_ids:
                self._task_draft(conn, principal, task_id, lock=True, modify=False)
            task = self._recognition_public(conn, principal, original["task_id"])
            if original["package_id"] != body["package_id"]:
                raise KeyError("missing")
            row = conn.execute(
                "SELECT status, attempt FROM engine.jobs WHERE id = %s AND tenant_id = %s AND kind = 'report_zip' FOR UPDATE",
                (body["package_id"], principal.tenant_id),
            ).fetchone()
            if not row:
                raise KeyError("missing")
            request = {**original, "retry_of_request_id": source_request_id, "expected_attempt": body["expected_attempt"]}
            existing = conn.execute("SELECT tenant_id, kind, payload FROM engine.jobs WHERE id = %s", (request_id,)).fetchone()
            if existing:
                if str(existing[0]) != principal.tenant_id or existing[1] != "report_zip_request" or existing[2].get("created_by") != principal.user_id:
                    raise KeyError("missing")
                if existing[2] != request:
                    raise ValueError("idempotency_conflict")
                return self._report_package_public(conn, principal, task, request_id, request)
            self._report_package_public(conn, principal, task, source_request_id, original)
            if row != ("failed", body["expected_attempt"]):
                raise ValueError("report_package_recovery_unavailable")
            self._check_usage_policy(conn, principal, usage_policy)
            conn.execute(
                "UPDATE engine.jobs SET status = 'queued', result = NULL, lease_owner = NULL, lease_until = NULL, updated_at = now() WHERE id = %s",
                (body["package_id"],),
            )
            conn.execute(
                """INSERT INTO engine.jobs (id, tenant_id, audit_round_id, kind, payload, status)
                VALUES (%s, %s, %s, 'report_zip_request', %s, 'succeeded')""",
                (request_id, principal.tenant_id, task["round_id"], Jsonb(request)),
            )
            return self._report_package_public(conn, principal, task, request_id, request)

    def _report_package_public(self, conn, principal, task, request_id, request) -> dict:
        row = conn.execute("SELECT payload, status, result, attempt FROM engine.jobs WHERE id = %s AND tenant_id = %s AND kind = 'report_zip'", (request["package_id"], principal.tenant_id)).fetchone()
        if not row or request["created_by"] != principal.user_id or row[0]["created_by"] != principal.user_id or row[0]["task_id"] != task["id"]:
            raise KeyError("missing")
        frozen, status, result, attempt = row
        sources = self._report_package_sources(conn, principal, request["reports"], task)
        if sources != frozen["sources"]:
            raise ValueError("report_artifact_conflict")
        result = result or {}
        state = {"queued": "pending", "leased": "generating", "succeeded": "ready"}.get(status, "failed")
        outcomes = result.get("outcomes") or [{"reference": reference, "state": "pending", "reason": None} for reference in request["reports"]]
        return {
            "package_id": request["package_id"],
            "attempt": attempt,
            "reports": request["reports"],
            "receipt": {"request_id": request_id, "state": "accepted", "reason": None},
            "state": state,
            "outcomes": [
                {
                    **next(item for item in outcomes if item["reference"] == reference),
                    "filename": next(source["artifact"]["filename"] for source in sources if source["reference"] == reference),
                    "checker_verification": next(source.get("checker_verification") for source in sources if source["reference"] == reference),
                }
                for reference in request["reports"]
            ],
            "artifact": result.get("artifact") if state == "ready" else None,
            "reason": ("ZIP 打包失败，已就绪的 PDF 不受影响。" + ("重试前将重新检查可用额度，不产生新的审核费用。" if self.settings.usage_charge_enabled else "")) if state == "failed" else None,
            "retry_allowed": status == "failed",
        }

    def get_report_package(self, principal: Principal, request_id: str) -> dict | None:
        if _as_uuid(request_id) != request_id:
            raise KeyError("missing")
        with self._conn() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            row = conn.execute("SELECT tenant_id, kind, payload FROM engine.jobs WHERE id = %s", (request_id,)).fetchone()
            if not row:
                return None
            if str(row[0]) != principal.tenant_id or row[1] != "report_zip_request" or row[2]["created_by"] != principal.user_id:
                raise KeyError("missing")
            task = self._recognition_public(conn, principal, row[2]["task_id"])
            return self._report_package_public(conn, principal, task, request_id, row[2])

    def build_report_package(self, claimed: ClaimedJob, generated_at: str, cancelled) -> dict:
        import tempfile
        from zipfile import ZIP_STORED, ZipFile

        if claimed.kind != "report_zip" or not claimed.tenant_id:
            raise ValueError("invalid_report_package")
        outcomes = [{"reference": source["reference"], "state": "pending", "reason": None} for source in claimed.payload["sources"]]
        manifest: list[dict] = []
        try:
            with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as target:
                with ZipFile(target, "w", compression=ZIP_STORED) as archive:
                    for index, source in enumerate(claimed.payload["sources"], 1):
                        if cancelled.is_set():
                            raise ValueError("report_lease_unknown")
                        try:
                            body = self.objects.get(source["object_key"])
                            if not body.startswith(b"%PDF-") or len(body) != source["artifact"]["byte_size"] or sha256_bytes(body) != source["sha256"]:
                                raise ValueError("report_artifact_conflict")
                        except Exception:
                            outcomes[index - 1] = {"reference": source["reference"], "state": "failed", "reason": "PDF 未能读取或校验，未打入 ZIP。"}
                            continue
                        outcomes[index - 1] = {"reference": source["reference"], "state": "prepared", "reason": None}
                        prefix = f"{index:03d}-"
                        stem = source["artifact"]["filename"][:-4].encode()[: 255 - len(prefix) - 4].decode("utf-8", "ignore")
                        name = prefix + stem + ".pdf"
                        archive.writestr(name, body)
                        manifest.append({"archive_name": name, "filename": source["artifact"]["filename"], **{key: source[key] for key in ("reference", "rule", "generated_at", "sha256")}})
                    archive.writestr("报告清单.txt", json.dumps({"reports": manifest}, ensure_ascii=False, indent=2).encode())
                if any(item["state"] == "failed" for item in outcomes):
                    return {"outcomes": outcomes, "error": "report_package_source_failed"}
                target.seek(0)
                body = target.read(MAX_UPLOAD_BYTES + 1)
                if len(body) > MAX_UPLOAD_BYTES or cancelled.is_set():
                    raise ValueError("report_package_unavailable")
                return {**self._write_report_artifact(claimed, body, generated_at, "审核报告.zip", "application/zip"), "outcomes": outcomes}
        except Exception:
            return {"outcomes": outcomes, "error": "report_package_artifact_failed"}

    def report_package_zip(self, principal: Principal, request_id: str, package_id: str, artifact_id: str) -> tuple[dict, bytes]:
        package = self.get_report_package(principal, request_id)
        if not package or package["package_id"] != package_id or package["artifact"] and package["artifact"]["artifact_id"] != artifact_id:
            raise KeyError("missing")
        if package["state"] != "ready" or not package["artifact"]:
            raise ValueError("report_not_ready")
        with self._conn() as conn:
            row = conn.execute("SELECT result FROM engine.jobs WHERE id = %s AND tenant_id = %s AND kind = 'report_zip'", (package_id, principal.tenant_id)).fetchone()
        if not row or row[0]["artifact"] != package["artifact"]:
            raise ValueError("report_artifact_conflict")
        body = self.objects.get(row[0]["object_key"])
        if not body.startswith(b"PK") or len(body) != package["artifact"]["byte_size"] or sha256_bytes(body) != row[0]["sha256"]:
            raise ValueError("report_artifact_conflict")
        return package["artifact"], body

    def audit_report_pdf(self, principal: Principal, reference: dict, artifact_id: str) -> tuple[dict, bytes]:
        report_id = _as_uuid(reference["report_id"])
        if report_id is None or report_id != reference["report_id"]:
            raise KeyError("missing")
        with self._conn() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            draft = self._task_draft(conn, principal, reference["task_id"], modify=False)
            task_id = str(draft["id"])
            # Downloads retain the Task's complete file-access checks, but do not
            # need recognition, reviews, display edits, ZIPs or sharing projections.
            files = conn.execute(
                """SELECT i.file_version_id FROM product.draft_items i
                JOIN product.file_versions f ON f.id = i.file_version_id
                WHERE i.draft_id = %s ORDER BY i.position""",
                (task_id,),
            ).fetchall()
            self._prepared_items(conn, principal, [{"file_version_id": str(row[0]), "role": "reference"} for row in files])
            if is_package_reference(reference):
                current = conn.execute(
                    """WITH current_round AS (
                        SELECT id, result_attempt, tenant_id FROM product.audit_rounds
                        WHERE source_draft_id = %s AND tenant_id = %s ORDER BY created_at LIMIT 1
                    )
                    SELECT r.id, r.result_attempt, j.id FROM current_round r
                    JOIN engine.jobs j ON j.audit_round_id = r.id AND j.tenant_id = r.tenant_id AND j.kind = %s
                      AND j.payload->>'task_id' = %s AND j.payload->>'result_attempt' = r.result_attempt::text""",
                    (task_id, principal.tenant_id, PACKAGE_REPORT, task_id),
                ).fetchone()
                if not current:
                    raise KeyError("missing")
                package = {"task_id": task_id, "round_id": str(current[0]), "result_attempt": current[1], "report_id": str(current[2]), "scope": "package"}
                source = self._report_source(conn, principal, {"id": task_id, "round_id": str(current[0]), "files": [], "package_report": {"reference": package}}, reference, artifact_id)
            else:
                rows = conn.execute(
                    """WITH current_round AS (
                        SELECT id, result_attempt FROM product.audit_rounds
                        WHERE source_draft_id = %s AND tenant_id = %s ORDER BY created_at LIMIT 1
                    )
                    SELECT r.id, r.result_attempt, i.file_version_id, i.rule_version_id, i.rule_title
                    FROM current_round r JOIN product.round_inputs i ON i.round_id = r.id
                    JOIN product.draft_items d ON d.draft_id = %s AND d.file_version_id = i.file_version_id
                    WHERE i.role = 'target' AND i.rule_version_id IS NOT NULL AND d.selection = 'selected'""",
                    (task_id, principal.tenant_id, task_id),
                ).fetchall()
                if not rows:
                    raise KeyError("missing")
                task = {
                    "id": task_id,
                    "round_id": str(rows[0][0]),
                    "files": [{"file": {"id": str(row[2])}, "audit": {"result_attempt": row[1], "rule": {"id": str(row[3]), "title": row[4]}}} for row in rows],
                }
                source = self._report_source(conn, principal, task, reference, artifact_id)
        body = self.objects.get(source["object_key"])
        if not body.startswith(b"%PDF-") or len(body) != source["artifact"]["byte_size"] or sha256_bytes(body) != source["sha256"]:
            raise ValueError("report_artifact_conflict")
        return source["artifact"], body

    def _rule_for_tenant(self, conn, rule_id: str, tenant_id: str):
        return conn.execute(
            "SELECT id, title, body FROM product.rule_versions WHERE id = %s AND tenant_id = %s",
            (rule_id, tenant_id),
        ).fetchone()

    def _prepared_items(self, conn, principal: Principal, items: list[dict]) -> list[dict[str, str]]:
        if not isinstance(items, list):
            raise ValueError("invalid_items")
        prepared: list[dict[str, str]] = []
        seen: set[str] = set()
        parsed = []
        for raw in items:
            if not isinstance(raw, dict):
                raise ValueError("invalid_items")
            vid = _as_uuid(str(raw.get("file_version_id") or ""))
            role = normalize_role(raw.get("role"))
            if not vid:
                raise ValueError("invalid_items")
            if vid in seen:
                raise ValueError("duplicate_item")
            seen.add(vid)
            parsed.append((vid, role))
        rows = (
            {
                str(row[0]): row
                for row in conn.execute(
                    """SELECT f.id, f.file_id, f.tenant_id, f.status, f.original_filename, r.kind, r.tenant_id,
                f.upload_request->>'feishu_folder_token' IS NULL OR
                    (f.upload_request->'cloud_upload'->>'phase' = 'ready' AND EXISTS
                        (SELECT 1 FROM product.file_version_sources s WHERE s.file_version_id = f.id
                         AND s.provider = 'feishu' AND s.object_ref = f.upload_request->'cloud_upload'->>'file_token'))
                FROM product.file_versions f LEFT JOIN product.resources r ON r.id = f.file_id
                WHERE f.id = ANY(%s::uuid[])""",
                    ([vid for vid, _role in parsed],),
                ).fetchall()
            }
            if parsed
            else {}
        )
        for vid, role in parsed:
            row = rows.get(vid)
            if not row or str(row[2]) != principal.tenant_id:
                raise KeyError("missing")
            if row[3] != READY or not row[7]:
                raise ValueError("file_not_ready")
            if row[5] != "file" or str(row[6]) != principal.tenant_id:
                raise KeyError("missing")
            prepared.append({"file_version_id": str(row[0]), "role": role, "file_id": str(row[1]), "original_filename": row[4]})
        return prepared

    def _bound_audit_items(self, conn, principal, items) -> list[dict]:
        prepared = self._prepared_items(conn, principal, items)
        for row, raw in zip(prepared, items):
            rule = self._rule_for_tenant(conn, raw["rule_version_id"], principal.tenant_id) if raw["rule_version_id"] else None
            if raw["rule_version_id"] and not rule:
                raise ValueError("unknown_rule")
            cast(dict[str, Any], row).update(
                rule_version_id=str(rule[0]) if rule else None,
                rule_title=rule[1] if rule else None,
                rule_body=rule[2] if rule else None,
                # freeze_selected_targets assigns the release artifact identity.
                rule_execution=None,
            )
        return prepared

    def _accept_locked(
        self,
        conn,
        principal: Principal,
        key: str,
        task_id: str,
        task_revision: int,
        *,
        usage_policy=None,
        expected_confirmation_basis_digest: str | None = None,
        require_confirmation_basis: bool = False,
        check_meego_materials: Callable[[str, set[str]], None] | None = None,
        approval=None,
    ) -> dict:
        # Serialize one tenant/key before reading existing acceptance, including
        # competing requests from different tasks. Hash collisions only serialize.
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (principal.tenant_id + ":" + key,))
        existing = conn.execute(
            """
            SELECT id, request_fingerprint, predecessor_id, source_draft_id, created_by FROM product.audit_rounds
            WHERE tenant_id = %s AND idempotency_key = %s
            """,
            (principal.tenant_id, key),
        ).fetchone()
        owned = self._task_draft(conn, principal, task_id, modify=True, lock=True)
        predecessor_id = str(owned["predecessor_id"]) if owned["predecessor_id"] else None
        if existing and (str(existing[3]) != task_id or str(existing[4]) != principal.user_id):
            raise ValueError("idempotency_conflict")
        if owned["input_revision"] != task_revision or PENDING_UPLOAD_KEY in (owned["case_context"] or {}):
            raise ValueError("task_revision_conflict")
        if owned["task_completion_reason"]:
            raise ValueError("task_input_locked")
        if owned["status"] == DRAFT_ACCEPTED and not existing:
            raise ValueError("draft_already_accepted")
        deep_mode = bool(owned["deep_mode"])
        task = self._recognition_public(conn, principal, task_id)
        selected = [row for row in task["files"] if row["selection"] == "selected"]
        recognized_metadata = {row["file"]["id"]: dict((row.get("match") or {}).get("metadata") or {}) for row in selected}
        recognized_types = {row["file"]["id"]: (row.get("match") or {}).get("document_type") for row in selected}
        basis = expected_confirmation_basis_digest
        basis_ready = isinstance(basis, str) and re.fullmatch(r"[a-f0-9]{64}", basis)
        if not existing and require_confirmation_basis and not basis_ready:
            raise ValueError("invalid_task_confirmation")
        # Old drafts without a chosen customer must be recognized again before acceptance.
        if not existing and not owned["customer_preference"]:
            raise ValueError("customer_required")
        if not existing and (
            task["state"] != "pending_confirm" or any((row["match"] or {}).get("state") not in {"matched", "reference", "unmatched"} or row["validation"]["state"] != "valid" for row in selected)
        ):
            raise ValueError("task_not_ready")
        if not existing:
            v4_customers = {customer for row in selected for customer in _preset_customers(((row["match"].get("rule") or {}).get("body") or {}))}
            if v4_customers - {owned["customer_preference"]}:
                raise ValueError("customer_scope_conflict")
            for row in selected:
                scope = row.get("validation_scope")
                rule_body = ((row.get("match") or {}).get("rule") or {}).get("body") or {}
                if scope and row["match"]["state"] != "reference" and (owned["customer_preference"] != "UAES" or rule_body.get("suite_key") != "UAES:U13"):
                    raise ValueError("validation_scope_mismatch")
            if require_confirmation_basis and task["confirmation_basis_digest"] != expected_confirmation_basis_digest:
                raise ValueError("task_confirmation_changed")
            if deep_mode and not task["deep_mode_option"]["available"]:
                # Accepting a deep task as standard would be a silent fallback.
                raise ValueError("deep_mode_unavailable")
        items = [
            {
                "file_version_id": row["file"]["id"],
                "role": "reference" if row["match"]["state"] == "reference" else "target",
                "rule_version_id": row["match"]["rule"]["id"] if row["match"]["rule"] else None,
            }
            for row in selected
            if (row["match"] or {}).get("state") == "reference" or (row["match"] or {}).get("state") == "matched" and row["match"]["rule"]
        ]
        if not existing:
            if len(items) > MAX_INPUT_FILES:
                raise ValueError("audit_input_count_exceeded")
            current_rules = {rule["id"] for rule in self._repository_audit_rules(conn, principal.tenant_id, owned["customer_preference"])}
            if any(item["role"] == "target" and item["rule_version_id"] not in current_rules for item in items):
                raise ValueError("rule_candidate_expired")
            for row in selected:
                if row["match"]["state"] == "unmatched":
                    conn.execute(
                        "UPDATE product.draft_items SET selection = 'removed', removal_reason = %s WHERE draft_id = %s AND file_version_id = %s",
                        ("未匹配到生效规则，未纳入审核", task_id, row["file"]["id"]),
                    )
        prepared = self._bound_audit_items(conn, principal, items)
        for item in prepared:
            item["frozen_metadata"] = recognized_metadata.get(item["file_version_id"], {})
            item["document_type"] = recognized_types.get(item["file_version_id"]) or (item.get("rule_body") or {}).get("type")
        require_targets(prepared)
        fingerprint = request_fingerprint(prepared)
        if existing:
            resource = self._resource(conn, str(existing[0]))
            if resource is None or not can_read(principal, resource):
                raise KeyError("missing")
            if existing[1] != fingerprint or (str(existing[2]) if existing[2] else None) != predecessor_id:
                raise ValueError("idempotency_conflict")
            return cast(dict, self._round_public(conn, str(existing[0])))
        target = self.draft_writeback(conn, task_id)
        if target is None and predecessor_id:
            # Other integrations retain their existing round-only inheritance.
            target = self._target_row(conn, "round_writeback_targets", "round_id", predecessor_id)
        live_materials: Callable[[], None] | None = None
        if target and target["provider"] == "meego":
            # The reviewed inputs and this check use the same locked task revision.
            # Replays return above: a later vendor change cannot invalidate the receipt.
            if check_meego_materials is None:
                # Only a submission from the work item checks its attachments (#389); nothing else accepts it.
                raise ValueError("meego_submit_in_work_item")
            source_refs = self.file_sources([item["file_version_id"] for item in prepared], "meego", snapshot=conn)
            # Every frozen file must itself be a Meego attachment. file_sources
            # omits a file with no Meego row, and that smaller set would still
            # pass the live subset check below.
            if any(item["file_version_id"] not in source_refs for item in prepared):
                raise ValueError("meego_material_changed")
            live_materials = partial(check_meego_materials, target["object_ref"], set(source_refs.values()))
        else:
            from product.precheck import duplicate_target_groups

            if duplicate_target_groups(selected):
                raise ValueError("duplicate_target_name")
        target_count = sum(1 for item in prepared if item["role"] == "target")
        payer: str | None = principal.user_id
        work_item = target["object_ref"] if target and target["provider"] == "meego" and target["object_kind"] == "work_item" else None
        if work_item and in_flight(conn, principal.tenant_id, work_item):
            # One audit of a work item at a time: the next submission waits for this round to end.
            raise ValueError("work_item_audit_in_progress")
        object_ref = target["object_ref"] if target and target["provider"] == "meego" else ""
        if principal.provider == PROVIDER_MEEGO:
            if approval is None or not object_ref or not basis_ready:
                raise ApprovalRequired(object_ref, target_count)
            payer = approval.cover(conn, principal, key, object_ref, target_count)
        if live_materials is not None:
            live_materials()
        round_id = str(uuid.uuid4())
        from product.store.suites import SuiteStore, freeze_round_execution

        snapshot = freeze_round_execution(self, conn, principal, round_id=round_id, prepared=prepared)
        execution_payload: dict[str, Any] = {
            "round_id": round_id,
            "executor": "ppap-checker-core",
            "executor_revision": snapshot.runtime_revision,
            "checker_snapshot_digest": snapshot.input_digest,
            "model_identity": dict(snapshot.model_identity),
        }
        if deep_mode:
            # Standard payloads stay byte-identical; only deep jobs name a mode.
            execution_payload["analysis_mode"] = "deep"
        if principal.provider == PROVIDER_MEEGO:
            if approval is not None and approval.direct_points and not self.settings.usage_charge_enabled:
                raise ValueError("usage_quota_unavailable")
            if payer is not None:
                self._check_ppap_points(conn, principal.tenant_id, audit_usage_points(target_count))
        else:
            self._check_usage_policy(conn, principal, usage_policy, audit_usage_points(target_count))
        # The task as confirmed, read before unmatched files left the audit.
        precheck = self._freeze_precheck(principal, task)
        job_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO product.resources (id, tenant_id, kind) VALUES (%s, %s, 'audit_round')",
            (round_id, principal.tenant_id),
        )
        conn.execute(
            """
            INSERT INTO product.audit_rounds (
                id, tenant_id, created_by, source_draft_id, predecessor_id,
                idempotency_key,
                request_fingerprint, execution, deep_mode, precheck
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                round_id,
                principal.tenant_id,
                principal.user_id,
                task_id,
                predecessor_id,
                key,
                fingerprint,
                EXEC_QUEUED,
                deep_mode,
                Jsonb(precheck) if precheck is not None else None,
            ),
        )
        for row in prepared:
            conn.execute(
                """INSERT INTO product.round_inputs (round_id, file_version_id, role, rule_version_id, rule_title, rule_body, rule_execution)
                VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (
                    round_id,
                    row["file_version_id"],
                    row["role"],
                    row["rule_version_id"],
                    row["rule_title"],
                    Jsonb(row["rule_body"]) if row["rule_body"] is not None else None,
                    Jsonb(row["rule_execution"]) if row.get("rule_execution") is not None else None,
                ),
            )
        SuiteStore(self.settings, self.objects, self.role).save_snapshot(conn, snapshot=snapshot)
        context = {k: v for k, v in (owned["case_context"] or {}).items() if k not in PRIVATE_UPLOAD_KEYS}
        exclusions = list(task.get("excluded_transfers", []))
        if not work_item:
            included = {item["file_version_id"] for item in prepared}
            exclusions.extend(
                {
                    "file_version_id": row["file"]["id"],
                    "name": row["file"]["original_filename"],
                    "reason": row["removal_reason"] or ("本次未选择" if row["selection"] == "unselected" else "未匹配到生效规则"),
                }
                for row in task["files"]
                if row["file"]["id"] not in included
            )
        if exclusions:
            context["excluded_files"] = exclusions
        conn.execute("UPDATE product.audit_rounds SET case_context = %s WHERE id = %s", (Jsonb(context), round_id))
        self.copy_writeback_to_round(conn, round_id, target)
        conn.execute(
            """
            INSERT INTO engine.jobs (id, tenant_id, audit_round_id, kind, payload, status)
            VALUES (%s, %s, %s, 'audit', %s, 'queued')
            """,
            (
                job_id,
                principal.tenant_id,
                round_id,
                Jsonb(execution_payload),
            ),
        )
        conn.execute("UPDATE product.audit_drafts SET status = %s, updated_at = now() WHERE id = %s", (DRAFT_ACCEPTED, task_id))
        # An annual contract counts accepted submissions directly, without trial or partner charges.
        if payer is not None:
            self._record_round_usage(conn, principal.tenant_id, payer, round_id, prepared, points_only=principal.provider == PROVIDER_MEEGO)
        if work_item:
            # Whatever else was prepared on this work item is closed by the round now accepted.
            close_other_drafts(conn, principal.tenant_id, work_item, task_id)
        if principal.provider == PROVIDER_MEEGO:
            approval.accepted(conn, principal, key, task_id, task_revision, str(basis), object_ref, target_count, round_id)
        self._queue_task_notification(conn, task_id, "started", round_id)
        return cast(dict, self._round_public(conn, round_id))

    def _freeze_precheck(self, principal: Principal, task: dict) -> dict | None:
        """Freeze the optional report after the file admission checks have passed."""
        from product.precheck_snapshot import current_precheck

        try:
            return current_precheck(self, principal, task)
        except Exception:  # noqa: BLE001 - a missing report does not prevent acceptance
            return None

    def round_precheck(self, principal: Principal, round_id: str) -> dict | None:
        """The precheck frozen with an accepted Round of the caller's tenant; the caller already authorized the task."""
        from product.precheck import OUTLINE_VERSION

        with self._conn() as conn:
            row = conn.execute("SELECT precheck FROM product.audit_rounds WHERE id = %s AND tenant_id = %s", (round_id, principal.tenant_id)).fetchone()
        snapshot = row[0] if row else None
        return snapshot if isinstance(snapshot, dict) and (snapshot.get("precheck") or {}).get("outline_version") == OUTLINE_VERSION else None

    def _check_usage_policy(self, conn, principal, policy, charge_points: int = 0) -> None:
        """``charge_points`` is what this action bills; what the trial does not cover must fit the person's quota."""
        if not self.settings.usage_charge_enabled:
            return
        item_id = self.settings.feishu_ai_item_id.strip()
        if not item_id or principal.provider != PROVIDER_FEISHU or policy is None:
            raise ValueError("usage_quota_unavailable")
        # Hold the same account lock through admission, free allocation and
        # enqueue. Replays return before this external read or any new charge.
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("usage:" + principal.tenant_id + ":" + item_id,))
        try:
            partner = policy(principal)
        except FeishuUsageError as error:
            raise ValueError("usage_quota_unavailable") from error
        if not isinstance(partner, PartnerAiItem):
            raise ValueError("usage_quota_unavailable")
        if not partner.enabled:
            raise ValueError("usage_ai_disabled")
        remaining = remaining_trial_points(self._trial_quota(conn, principal.tenant_id), self._trial_ledger_consumed(conn, principal.tenant_id, item_id))
        if remaining <= 0 and partner.user_quota <= 0:
            raise ValueError("usage_balance_empty")
        if partner.user_quota < max(0, int(charge_points) - remaining):
            raise ValueError("usage_balance_empty")

    def _check_ppap_points(self, conn, tenant_id: str, points: int) -> None:
        """The enterprise's PPAP points cover ``points``: checked under the lock its usage is recorded under."""
        if not self.settings.usage_charge_enabled:
            return
        item_id = self.settings.feishu_ai_item_id.strip()
        if not item_id:
            raise ValueError("usage_quota_unavailable")
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("usage:" + tenant_id + ":" + item_id,))
        if remaining_trial_points(self._trial_quota(conn, tenant_id), self._trial_ledger_consumed(conn, tenant_id, item_id)) < points:
            raise ValueError("points_insufficient")

    def ppap_points(self, tenant_id: str) -> dict:
        """The enterprise's PPAP points: what it has, what its audits used, what remains."""
        item_id = self.settings.feishu_ai_item_id.strip()
        with self._conn() as conn:
            total = self._trial_quota(conn, tenant_id)
            used = self._trial_ledger_consumed(conn, tenant_id, item_id) if item_id else 0
        return {"total": total, "used": used, "remaining": remaining_trial_points(total, used)}

    def _record_round_usage(self, conn, tenant_id: str, user_id: str, round_id, prepared, *, points_only: bool = False) -> None:
        """``user_id`` owns the usage: the person who confirmed, or the approver of a submission accepted under an approval.

        ``points_only``: the round is paid from the enterprise's PPAP points alone, never reported to Feishu.
        """
        if not self.settings.usage_charge_enabled:
            return
        item_id = self.settings.feishu_ai_item_id.strip()
        if not item_id:
            raise ValueError("usage_quota_unavailable")
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("usage:" + tenant_id + ":" + item_id,))
        consumed = self._trial_ledger_consumed(conn, tenant_id, item_id)
        remaining = remaining_trial_points(self._trial_quota(conn, tenant_id), consumed)
        for row in prepared:
            if row["role"] != "target":
                continue
            version = row["file_version_id"]
            for amount, trial in split_trial_and_partner(remaining, audit_usage_points(1)):
                if points_only and not trial:
                    raise ValueError("points_insufficient")
                conn.execute(
                    """INSERT INTO product.usage_events
                       (id, tenant_id, user_id, ai_item_id, consumed_points, is_free_trial,
                        external_status, trace_id, round_id, file_version_id)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (
                        str(uuid.uuid4()),
                        tenant_id,
                        user_id,
                        item_id,
                        amount,
                        trial,
                        "none" if trial else "pending",
                        new_trace_id(),
                        round_id,
                        version,
                    ),
                )
                if trial:
                    remaining -= amount

    def _draft_public(self, conn, draft_id: str) -> dict | None:
        row = conn.execute(
            """
            SELECT d.id, d.tenant_id, d.status, d.updated_at, d.predecessor_id, d.case_context, d.input_revision, d.task_fingerprint
            FROM product.audit_drafts d
            WHERE d.id = %s
            """,
            (draft_id,),
        ).fetchone()
        if not row:
            return None
        pending = (row[5] or {}).get(PENDING_UPLOAD_KEY)
        if pending:
            items = conn.execute(
                """SELECT 'reference', id, file_id, original_filename, status, NULL, NULL, NULL
                FROM product.file_versions WHERE tenant_id=%s AND id=ANY(%s::uuid[])""",
                (row[1], [f["file_version_id"] for f in pending["preparation"]["files"]]),
            ).fetchall()
        else:
            items = conn.execute(
                """
                SELECT i.role, fv.id, fv.file_id, fv.original_filename, fv.status, i.rule_version_id, r.title, r.body
                FROM product.draft_items i
                JOIN product.file_versions fv ON fv.id = i.file_version_id
                LEFT JOIN product.rule_versions r ON r.id = i.rule_version_id
                WHERE i.draft_id = %s
                ORDER BY i.role, fv.original_filename
                """,
                (draft_id,),
            ).fetchall()
        return {
            "id": str(row[0]),
            "status": row[2],
            "updated_at": row[3].isoformat(),
            "predecessor_id": str(row[4]) if row[4] else None,
            "case_context": {key: value for key, value in (row[5] or {}).items() if key not in PRIVATE_UPLOAD_KEYS},
            "upload_preparation": pending["preparation"] if pending else (row[5] or {}).get(PREPARATION_KEY),
            **({"task_revision": row[6]} if pending else {}),
            **({"matches": self._draft_matches(conn, draft_id)} if row[7] is None and PREPARATION_KEY in (row[5] or {}) else {}),
            "preparation_revision": pending["revision"] if pending else row[6] if PREPARATION_KEY in (row[5] or {}) and row[7] is None else None,
            "task_id": str(row[0]) if row[7] is not None else None,
            "writeback": public_target(self.draft_writeback(conn, str(row[0]))),
            "items": [
                {
                    "role": item[0],
                    "file_version_id": str(item[1]),
                    "file_id": str(item[2]),
                    "original_filename": item[3],
                    "status": item[4],
                    "rule_version_id": str(item[5]) if item[5] else None,
                    "rule": {"id": str(item[5]), "title": item[6], "body": item[7]} if item[5] else None,
                }
                for item in items
            ],
        }

    def _round_histories(self, conn, round_ids: list[str]) -> list[dict]:
        if not round_ids:
            return []
        with conn.pipeline():
            rounds = conn.execute(
                """SELECT r.id, r.execution, r.predecessor_id, r.created_at, r.case_context, r.coverage,
                r.source_draft_id, CASE WHEN d.task_fingerprint IS NOT NULL THEN d.id END,
                GREATEST(r.created_at,
                    (SELECT max(j.updated_at) FROM engine.jobs j WHERE j.audit_round_id = r.id),
                    (SELECT max(v.updated_at) FROM product.reviews v WHERE v.round_id = r.id))
                FROM product.audit_rounds r LEFT JOIN product.audit_drafts d ON d.id = r.source_draft_id WHERE r.id = ANY(%s::uuid[])""",
                (round_ids,),
            )
            inputs = conn.execute(
                """SELECT i.round_id, i.role, fv.original_filename, fv.id, i.rule_version_id, i.rule_title
                FROM product.round_inputs i JOIN product.file_versions fv ON fv.id = i.file_version_id
                WHERE i.round_id = ANY(%s::uuid[]) ORDER BY i.role, fv.original_filename""",
                (round_ids,),
            )
            counts = conn.execute(
                """SELECT round_id, status, COUNT(*), jsonb_agg(jsonb_build_object(
                    'item_key', item_key, 'status', status, 'locator', jsonb_build_object(
                        'file_version_id', locator->>'file_version_id', 'rule_item_id', locator->>'rule_item_id')))
                FROM product.findings WHERE round_id = ANY(%s::uuid[]) GROUP BY round_id, status""",
                (round_ids,),
            )
            reviews = conn.execute("SELECT round_id, item_key, judgment, rationale, citations FROM product.current_reviews WHERE round_id = ANY(%s::uuid[])", (round_ids,))
        by_id = {str(row[0]): row for row in rounds.fetchall()}
        groups = []
        for cursor in (inputs, counts, reviews):
            grouped: dict[str, list] = {}
            for row in cursor.fetchall():
                grouped.setdefault(str(row[0]), []).append(row[1:])
            groups.append(grouped)
        return [self._round_history(by_id[ident], *(group.get(ident, []) for group in groups)) for ident in round_ids if ident in by_id]

    def _round_history(self, row, inputs, counts, reviews) -> dict:
        result_counts = {"PASS": 0, "NG": 0, "ERR": 0, "UNABLE": 0, "NA": 0}
        findings = []
        finding_keys = set()
        reviewable_keys = set()
        for status, n, items in counts:
            keys = [item["item_key"] for item in items]
            finding_keys.update(keys)
            findings.extend(items)
            if status in result_counts:
                result_counts[status] = int(n)
                if status != "NA":
                    reviewable_keys.update(keys)
        coverage_items = (row[5] or {}).get("rule_items", [])
        uncovered = [item for item in coverage_items if isinstance(item, dict) and item.get("coverage") != "executed" and item.get("item_key") not in finding_keys]
        uncovered_count = len(uncovered)
        reviewable_keys.update(f"coverage:{item.get('file_version_id')}:{item.get('id')}" for item in uncovered)
        versions = {str(item[2]) for item in inputs}
        # Match the review workspace: a stored row alone does not complete a judgment.
        reviewed_count = sum(
            key in reviewable_keys
            and judgment in {"confirm", "disagree", "unknown", "manual-satisfied", "manual-unsatisfied"}
            and bool(rationale.strip())
            and (
                not judgment.startswith("manual-")
                or isinstance(citations, list)
                and bool(citations)
                and all(
                    isinstance(cite, dict) and cite.get("file_version_id") in versions and all(isinstance(cite.get(field), str) and cite[field].strip() for field in ("location", "excerpt"))
                    for cite in citations
                )
            )
            for key, judgment, rationale, citations in reviews
        )
        try:
            registration = json.loads((row[4] or {}).get("registration", "{}"))
            scope = registration.get("scope", {}) if isinstance(registration, dict) else {}
            scope = scope if isinstance(scope, dict) else {}
        except (ValueError, TypeError):
            scope = {}
        labels = {key: value.strip()[:200] for key, value in scope.items() if key in {"customer", "supplier", "part", "revision", "plant"} and isinstance(value, str)}
        return {
            "id": str(row[0]),
            "execution": row[1],
            "has_execution_error": has_execution_error(row[1], row[5] or {}, findings),
            "source_draft_id": str(row[6]) if row[6] else None,
            "task_id": str(row[7]) if row[7] else None,
            "updated_at": row[8].isoformat() if row[8] is not None else None,
            "predecessor_id": str(row[2]) if row[2] else None,
            "created_at": row[3].isoformat() if row[3] is not None else None,
            "inputs": [
                {
                    "role": item[0],
                    "original_filename": item[1],
                    "file_version_id": str(item[2]),
                    "rule": {"id": str(item[3]), "title": item[4]} if item[3] else None,
                }
                for item in inputs
            ],
            "result_counts": result_counts,
            "reviewed_count": reviewed_count,
            "uncovered_count": uncovered_count,
            "case_title": labels.get("part", ""),
            "case_scope": " · ".join(filter(None, (labels.get("customer"), labels.get("supplier"), f"图纸 Rev {labels['revision']}" if labels.get("revision") else "", labels.get("plant")))),
        }

    def _round_public(self, conn, round_id: str, *, read_view: bool = False, principal: Principal | None = None) -> dict | None:
        # These reads are independent. Send them together on the caller's connection.
        with conn.pipeline():
            round_read = conn.execute(
                """SELECT id, execution, coverage, predecessor_id,
                       source_draft_id, result_attempt, created_at, case_context,
                       EXISTS (SELECT 1 FROM product.audit_drafts d WHERE d.id = source_draft_id AND d.task_fingerprint IS NOT NULL),
                       (SELECT json_build_object('provider', provider, 'object_kind', object_kind, 'object_ref', object_ref)
                        FROM product.round_writeback_targets WHERE round_id = a.id), a.review_document_pairs, a.deep_mode, a.created_by,
                       a.signed_at, (SELECT i.display_name FROM product.actions x JOIN product.tenants t ON t.id = x.tenant_id
                        JOIN product.identities i ON i.user_id = x.user_id AND i.provider = t.provider AND i.tenant_key = t.external_key
                        WHERE x.id = a.signoff_action_id ORDER BY i.display_name <> '' DESC LIMIT 1)
                FROM product.audit_rounds a WHERE id = %s""",
                (round_id,),
            )
            inputs_read = conn.execute(
                """SELECT i.role, fv.id, fv.file_id, fv.original_filename, fv.status, i.rule_version_id, i.rule_title, i.rule_body,
                       fv.content_type, fv.byte_size, fv.sha256, i.rule_execution
                FROM product.round_inputs i
                JOIN product.file_versions fv ON fv.id = i.file_version_id
                WHERE i.round_id = %s ORDER BY i.role, fv.original_filename""",
                (round_id,),
            )
            findings_read = conn.execute(
                """SELECT f.item_key, f.classification, f.item, f.priority, f.status, f.suggestions, f.locator,
                       rv.judgment, rv.rationale, rv.next_step, rv.version, rv.citations, rv.severity
                FROM product.findings f
                LEFT JOIN product.current_reviews rv ON rv.round_id = f.round_id AND rv.item_key = f.item_key
                WHERE f.round_id = %s ORDER BY f.item_key""",
                (round_id,),
            )
            job_read = conn.execute(
                """SELECT j.payload, a.diagnostic, j.updated_at, j.id FROM engine.jobs j
                LEFT JOIN engine.attempts a ON a.job_id = j.id AND a.attempt = j.attempt
                WHERE j.audit_round_id = %s AND j.kind = 'audit' ORDER BY j.created_at LIMIT 1""",
                (round_id,),
            )
            reviews_read = conn.execute(
                "SELECT item_key, judgment, rationale, next_step, version, citations, severity FROM product.current_reviews WHERE round_id = %s AND item_key LIKE 'coverage:%%'", (round_id,)
            )
        row = round_read.fetchone()
        if not row:
            return None
        inputs = inputs_read.fetchall()
        findings = findings_read.fetchall()
        # A clause ID is an identity, not a lexical or numeric display order.
        clause_order = {identity: position for position, identity in enumerate((str(item[1]), str(clause["id"])) for item in inputs for clause in (item[7] or {}).get("rules", []))}
        findings.sort(
            key=lambda finding: (
                clause_order.get(
                    cast(
                        tuple[str, str],
                        ((finding[6] or {}).get("file_version_id"), str((finding[6] or {}).get("rule_item_id", ""))),
                    ),
                    len(clause_order),
                ),
                finding[0],
            )
        )
        job = job_read.fetchone()
        payload = job[0] if job else {}
        diagnostic = job[1] if job and job[1] else {}
        progress = diagnostic.get("progress")
        if progress and row[1] == EXEC_RUNNING:
            progress = {**progress, "updated_at": job[2].isoformat()}
        coverage = dict(row[2] or {})
        reviews = {review[0]: _review_public(*review[1:]) for review in reviews_read.fetchall()}
        if coverage.get("rule_items"):
            coverage["rule_items"] = [{**item, "review": reviews.get(f"coverage:{item.get('file_version_id')}:{item.get('id')}")} for item in coverage["rule_items"]]
        deep_reviews = _deep_reviews(coverage) if row[11] else {}
        body = {
            "id": str(row[0]),
            "execution": row[1],
            "coverage": coverage,
            "predecessor_id": str(row[3]) if row[3] else None,
            "source_draft_id": str(row[4]) if row[4] else None,
            "result_attempt": row[5],
            "result_job_id": str(job[3]) if job else None,
            "created_at": row[6].isoformat() if row[6] is not None else None,
            "case_context": row[7] or {},
            "writeback": public_target(row[9]),
            "review_document_pairs": row[10],
            "deep_mode": bool(row[11]),
            # Whether its creator signed it off, live (#357); what was signed is read with GET /rounds/{id}/signoff.
            "signoff": {"state": "signed", "signed_at": row[13].isoformat(), "signer": row[14] or ""} if row[13] else {"state": "unsigned", "signed_at": None, "signer": None},
            **_executor_public(payload),
            "progress": progress,
            "failure": diagnostic.get("failure"),
            "inputs": [
                {
                    "role": item[0],
                    "file_version_id": str(item[1]),
                    "file_id": str(item[2]),
                    "original_filename": item[3],
                    "status": item[4],
                    "rule_version_id": str(item[5]) if item[5] else None,
                    "rule": {"id": str(item[5]), "title": item[6], "body": item[7]} if item[5] else None,
                    "checker_verification": frozen_checker_verification(item[11]),
                    **({"deep_review": deep_reviews.get(str(item[1]))} if row[11] and item[0] == "target" else {}),
                }
                for item in inputs
            ],
            "findings": [
                {
                    "item_key": item[0],
                    "classification": item[1],
                    "item": item[2],
                    "priority": item[3],
                    "status": item[4],
                    "suggestions": item[5],
                    "locator": item[6],
                    "review": None if item[7] is None else _review_public(*item[7:13]),
                }
                for item in findings
            ],
        }
        if principal is not None:
            from product.store.review_hints import annotate

            annotate(self, conn, principal, body)
        if read_view:
            from .fact_answers import confirmed_results

            versions = {
                str(item[1]): {"id": str(item[1]), "file_id": str(item[2]), "original_filename": item[3], "status": item[4], "content_type": item[8], "byte_size": int(item[9]), "sha256": item[10]}
                for item in inputs
            }
            # Each file's origin, as the task page shows it.
            sources = {
                str(vid): {"provider": provider, "object_kind": kind}
                for vid, provider, kind in conn.execute(
                    "SELECT file_version_id, provider, object_kind FROM product.file_version_sources WHERE file_version_id = ANY(%s::uuid[])", (list(versions),)
                ).fetchall()
            }
            for vid, version in versions.items():
                version["origin"] = public_target(sources.get(vid))
            view = round_read_view({**body, "fact_results": confirmed_results(conn, round_id)}, versions)
            if row[8] and principal is not None:
                reports, _updated_at = self._task_file_reports(conn, principal.tenant_id, str(row[4]), round_id, row[5], mine=str(row[12]) == principal.user_id)
                for file in view["files"]:
                    if file["audit"] and file["file"]["id"] in reports:
                        file["audit"]["report"] = reports[file["file"]["id"]]
            body["read_view"] = view
        return body

    def trial_consumed_points(self, tenant_id: str, ai_item_id: str) -> int:
        with self._conn() as conn:
            return self._trial_ledger_consumed(conn, tenant_id, ai_item_id)

    def trial_quota(self, tenant_id: str) -> int:
        with self._conn() as conn:
            return self._trial_quota(conn, tenant_id)

    def _trial_quota(self, conn, tenant_id: str) -> int:
        """The tenant's free trial points: its own configured amount, else the shared one."""
        row = conn.execute("SELECT external_key FROM product.tenants WHERE id = %s AND provider = 'feishu'", (tenant_id,)).fetchone()
        return self.settings.trial_quota_points(str(row[0]) if row else "")

    def _trial_baseline_consumed(self, conn, tenant_id: str, ai_item_id: str) -> int:
        row = conn.execute(
            """SELECT b.consumed_points
               FROM product.tenants t
               JOIN product.trial_cutover_baselines b
                 ON b.provider = t.provider AND b.tenant_key = t.external_key AND b.ai_item_id = %s
               WHERE t.id = %s""",
            (ai_item_id, tenant_id),
        ).fetchone()
        return int(row[0]) if row else 0

    def _trial_ledger_consumed(self, conn, tenant_id: str, ai_item_id: str) -> int:
        current = int(
            conn.execute(
                """SELECT COALESCE(SUM(consumed_points), 0) FROM product.usage_events
               WHERE tenant_id = %s AND ai_item_id = %s AND is_free_trial""",
                (tenant_id, ai_item_id),
            ).fetchone()[0]
        )
        return current + self._trial_baseline_consumed(conn, tenant_id, ai_item_id)

    def file_source(self, file_version_id: str) -> dict | None:
        vid = _as_uuid(file_version_id)
        if not vid:
            return None
        with self._conn() as conn:
            return self._target_row(conn, "file_version_sources", "file_version_id", vid)

    def file_sources(self, file_version_ids: list[str], provider: str, *, snapshot=None) -> dict[str, str]:
        """Where each version was imported from, for one provider: ``{file_version_id: object_ref}``."""
        ids = [vid for vid in (_as_uuid(raw) for raw in file_version_ids) if vid]
        if not ids:
            return {}
        with self._conn() if snapshot is None else nullcontext(snapshot) as conn:
            rows = conn.execute(
                "SELECT file_version_id, object_ref FROM product.file_version_sources WHERE file_version_id = ANY(%s::uuid[]) AND provider = %s",
                (ids, provider),
            ).fetchall()
        return {str(row[0]): row[1] for row in rows}

    def save_file_source(self, file_version_id: str, object_kind: str, object_ref: str) -> None:
        vid = _as_uuid(file_version_id)
        if not vid:
            raise ValueError("invalid_items")
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO product.file_version_sources (file_version_id, provider, object_kind, object_ref)
                   VALUES (%s, 'feishu', %s, %s)
                   ON CONFLICT (file_version_id) DO UPDATE SET object_kind = EXCLUDED.object_kind, object_ref = EXCLUDED.object_ref""",
                (vid, object_kind, object_ref),
            )

    def save_draft_writeback(self, conn, draft_id: str, target: dict | None) -> None:
        conn.execute("DELETE FROM product.draft_writeback_targets WHERE draft_id = %s", (draft_id,))
        if not target:
            return
        conn.execute(
            """INSERT INTO product.draft_writeback_targets (draft_id, provider, object_kind, object_ref)
               VALUES (%s, %s, %s, %s)""",
            (draft_id, target["provider"], target["object_kind"], target["object_ref"]),
        )

    def _target_row(self, conn, table: str, key: str, ident: str) -> dict | None:
        row = conn.execute(
            f"SELECT provider, object_kind, object_ref FROM product.{table} WHERE {key} = %s",
            (ident,),
        ).fetchone()
        if not row:
            return None
        return {"provider": row[0], "object_kind": row[1], "object_ref": row[2]}

    def set_task_writeback(self, principal: Principal, task_id: str, target: dict) -> None:
        """Attach an external object as the task's writeback target; acceptance copies it to the round.

        The target is fixed once: it cannot change after acceptance, and a task
        started for one object is never re-pointed at another.
        """
        with self._conn() as conn, conn.transaction():
            draft = self._task_draft(conn, principal, task_id, lock=True, modify=True)
            if conn.execute("SELECT 1 FROM product.audit_rounds WHERE source_draft_id=%s", (draft["id"],)).fetchone():
                raise ValueError("task_input_locked")
            current = self.draft_writeback(conn, str(draft["id"]))
            if current and current != target:
                raise ValueError("writeback_target_conflict")
            if not current:
                self.save_draft_writeback(conn, str(draft["id"]), target)

    def draft_writeback(self, conn, draft_id: str) -> dict | None:
        stored = self._target_row(conn, "draft_writeback_targets", "draft_id", draft_id)
        if stored:
            return stored
        # Read pre-existing drafts without rewriting their history. New reaudits
        # persist the inherited target at creation.
        row = conn.execute(
            """SELECT w.object_ref FROM product.audit_drafts d
               LEFT JOIN product.audit_rounds r ON r.source_draft_id = d.id AND r.tenant_id = d.tenant_id
               JOIN product.round_writeback_targets w ON w.round_id = COALESCE(r.id, d.predecessor_id)
               WHERE d.id = %s AND w.provider = 'meego' AND w.object_kind = 'work_item'""",
            (draft_id,),
        ).fetchone()
        return {"provider": "meego", "object_kind": "work_item", "object_ref": row[0]} if row else None

    def round_writeback(self, round_id: str) -> dict | None:
        parsed = _as_uuid(round_id)
        if not parsed:
            return None
        with self._conn() as conn:
            return self._target_row(conn, "round_writeback_targets", "round_id", parsed)

    def copy_writeback_to_round(self, conn, round_id: str, target: dict | None) -> None:
        if not target:
            return
        conn.execute(
            """INSERT INTO product.round_writeback_targets (round_id, provider, object_kind, object_ref)
               VALUES (%s, %s, %s, %s)
               ON CONFLICT (round_id) DO UPDATE SET object_kind = EXCLUDED.object_kind, object_ref = EXCLUDED.object_ref""",
            (round_id, target["provider"], target["object_kind"], target["object_ref"]),
        )

    def usage_event_public(self, row: dict) -> dict:
        result = {
            key: row.get(key)
            for key in (
                "id",
                "user_id",
                "ai_item_id",
                "consumed_points",
                "is_free_trial",
                "external_status",
                "external_record_id",
                "external_confirmed_at",
                "debit_order_id",
                "debited_at",
                "trace_id",
                "created_at",
                "round_id",
                "file_version_id",
            )
        }
        for key in ("id", "user_id", "round_id", "file_version_id"):
            if result[key] is not None:
                result[key] = str(result[key])
        for key in ("created_at", "external_confirmed_at", "debited_at"):
            value = result[key]
            if value is not None and hasattr(value, "isoformat"):
                result[key] = value.isoformat()
        started = row.get("reporting_at")
        if isinstance(started, str):
            started = datetime.fromisoformat(started)
        if result["external_status"] == "reporting" and started and started < _now() - timedelta(seconds=120):
            result["external_status"] = "unknown"
        return result

    def list_usage_events(self, principal: Principal, limit: int = 50, offset: int = 0, since=None, until=None) -> list[dict]:
        with self._conn() as conn:
            rows = self._usage_rows(conn, principal, limit, offset, since, until)
        return [self.usage_event_public(row) for row in rows]

    def list_audit_usage(self, principal: Principal, query: dict, *, every_entry: bool = False) -> dict:
        from .usage import usage_page

        with self._conn() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            tenant = conn.execute("SELECT display_name FROM product.tenants WHERE id = %s", (principal.tenant_id,)).fetchone()
            if tenant is None:
                raise KeyError("missing")
            rows = self._usage_ledger(conn, principal.tenant_id, principal.provider, principal.app_id, principal.tenant_key)
            free = self._usage_free(conn, principal.tenant_id)
            archive = {(str(row[0]), str(row[1])): {"document_id": self._archive_document_id(principal, row), "sequence": row[5]} for row in self._archive_rows(conn, principal.tenant_id)}
            return usage_page(rows, query, {"id": principal.tenant_id, "name": tenant[0]}, free, archive, _now(), every_entry=every_entry)

    def _usage_ledger(self, conn, tenant_id: str, provider: str, app_id: str | None, tenant_key: str) -> list[dict]:
        """The tenant's usage slices with what the usage page shows of each: file, initiator (as named under the reader's
        app, or under any app when none is given), acceptance. The enterprise's own page and the operators' overview
        read the same rows (#390)."""
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT u.*, a.source_draft_id::text AS task_id, a.result_attempt, a.created_at AS accepted_at,
                    f.original_filename AS filename, COALESCE(NULLIF(identity.display_name, ''), '发起人信息不可用') AS initiator,
                    d.task_day, d.task_sequence
                FROM product.usage_events u
                LEFT JOIN product.audit_rounds a ON a.id = u.round_id AND a.tenant_id = u.tenant_id
                LEFT JOIN product.audit_drafts d ON d.id = a.source_draft_id AND d.tenant_id = a.tenant_id
                LEFT JOIN product.file_versions f ON f.id = u.file_version_id AND f.tenant_id = u.tenant_id
                LEFT JOIN LATERAL (SELECT i.display_name FROM product.identities i
                    WHERE i.user_id = u.user_id AND i.provider = %s AND (%s::text IS NULL OR i.app_id = %s) AND i.tenant_key = %s
                    ORDER BY i.created_at, i.id LIMIT 1) identity ON true
                WHERE u.tenant_id = %s ORDER BY u.created_at, u.id""",
                (provider, app_id, app_id, tenant_key, tenant_id),
            )
            return [{**row, **self.usage_event_public(row)} for row in cur.fetchall()]

    def _usage_free(self, conn, tenant_id: str) -> dict:
        """The tenant's free trial points as the usage page states them; unknown without the usage item."""
        item_id = self.settings.feishu_ai_item_id.strip()
        if not item_id:
            return {key: {"value": None, "reason": "尚未确认当前企业的用量项目与免费额度。"} for key in ("free_total", "free_remaining")}
        total = self._trial_quota(conn, tenant_id)
        return {
            "free_total": {"value": total, "reason": None},
            "free_remaining": {"value": remaining_trial_points(total, self._trial_ledger_consumed(conn, tenant_id, item_id)), "reason": None},
        }

    def operator_running(self) -> dict:
        """Every enterprise's accepted work that still runs, for platform operators (#420). Read-only."""
        from .operator_running import operator_running

        with self._conn() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            as_of = conn.execute("SELECT now()").fetchone()[0]  # type: ignore[index]
            return operator_running(conn, self.settings.feishu_app_id or None, as_of)

    def operator_usage(self, keys: list[str] | None = None, *, detail: bool = False) -> dict:
        """Enterprises' usage for platform operators (#390): every listed one, or the named ones (with initiators and
        files when `detail`). Read-only."""
        from .operator_usage import operator_usage

        with self._conn() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            return operator_usage(self, conn, keys, _now(), detail=detail)

    def _usage_rows(self, conn, principal, limit, offset, since, until):
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT * FROM product.usage_events
                   WHERE tenant_id = %s
                     AND (%s::date IS NULL OR created_at >= %s::date)
                     AND (%s::date IS NULL OR created_at < %s::date + INTERVAL '1 day')
                   ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s""",
                (principal.tenant_id, since, since, until, until, limit, offset),
            )
            return cur.fetchall()

    def usage_event(self, principal: Principal, event_id: str) -> dict | None:
        if not _as_uuid(event_id):
            return None
        with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """SELECT * FROM product.usage_events
                   WHERE id = %s AND tenant_id = %s""",
                (event_id, principal.tenant_id),
            )
            return cur.fetchone()

    def claim_usage_report(self, principal, event_id) -> str | None:
        claim = str(uuid.uuid4())
        with self._conn() as conn:
            row = conn.execute(
                """UPDATE product.usage_events SET external_status = 'reporting',
                          report_claim = %s, reporting_at = now()
                   WHERE id = %s AND tenant_id = %s AND user_id = %s
                     AND external_status = 'pending' AND NOT is_free_trial
                     AND debit_order_id IS NULL AND debited_at IS NULL
                   RETURNING id""",
                (claim, event_id, principal.tenant_id, principal.user_id),
            ).fetchone()
        return claim if row else None

    def reported_usage(
        self,
        app_id: str,
        ai_item_id: str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        tenant_key: str | None = None,
        trace_ids: list[str] | None = None,
    ) -> list[dict]:
        """Paid usage Feishu acknowledged receiving, newest first: what Feishu reconciles against this ISV."""
        where = ["u.ai_item_id = %s", "NOT u.is_free_trial", "u.external_status = 'confirmed'"]
        params: list[Any] = [app_id, ai_item_id]
        if start is not None:
            where.append("u.external_confirmed_at >= %s")
            params.append(start)
        if end is not None:
            where.append("u.external_confirmed_at <= %s")
            params.append(end)
        if tenant_key is not None:
            where.append("t.external_key = %s")
            params.append(tenant_key)
        if trace_ids:
            where.append("u.trace_id = ANY(%s)")
            params.append(trace_ids)
        with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""SELECT u.id, u.trace_id, u.consumed_points, u.created_at, u.external_confirmed_at, t.external_key AS tenant_key, i.subject
                FROM product.usage_events u
                JOIN product.tenants t ON t.id = u.tenant_id AND t.provider = 'feishu'
                LEFT JOIN product.identities i ON i.user_id = u.user_id AND i.provider = t.provider
                    AND i.tenant_key = t.external_key AND i.app_id = %s
                WHERE {" AND ".join(where)}
                ORDER BY u.external_confirmed_at DESC, u.id""",
                params,
            )
            return list(cur.fetchall())

    def pending_usage_sessions(self, app_id: str) -> Iterator[tuple[str, Session]]:
        # A viewer's session is never used to pay another user's obligation.
        # Expired/revoked authorization waits for that owner to sign in again.
        after_time, after_id = None, None
        while True:
            with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """SELECT u.id, u.created_at, u.user_id, u.tenant_id, s.access_token, s.expires_at,
                    s.access_expires_at, i.tenant_key, i.subject, i.display_name, m.role
                FROM product.usage_events u
                JOIN product.tenants t ON t.id = u.tenant_id AND t.provider = 'feishu'
                JOIN product.identities i ON i.user_id = u.user_id AND i.provider = t.provider
                    AND i.tenant_key = t.external_key AND i.app_id = %s
                JOIN product.memberships m ON m.user_id = u.user_id AND m.tenant_id = u.tenant_id
                JOIN LATERAL (
                    SELECT a.access_token, authority.expires_at, a.access_expires_at
                    FROM product.provider_authorizations a
                    JOIN LATERAL (
                        SELECT expires_at FROM product.sessions WHERE provider_authorization_id=a.id
                        AND user_id=u.user_id AND tenant_id=u.tenant_id AND revoked_at IS NULL AND expires_at>now()
                        UNION ALL
                        SELECT expires_at FROM product.mcp_grants WHERE provider_authorization_id=a.id
                        AND user_id=u.user_id AND tenant_id=u.tenant_id AND revoked_at IS NULL AND expires_at>now()
                        AND 'audits:execute'=ANY(scopes)
                    ) authority ON true
                    WHERE a.user_id=u.user_id AND a.tenant_id=u.tenant_id AND a.provider=i.provider
                    AND a.app_id=i.app_id AND a.subject=i.subject AND a.state='ready'
                    AND a.access_expires_at>now() AND a.access_token<>''
                    ORDER BY a.access_expires_at DESC LIMIT 1) s ON true
                WHERE u.external_status = 'pending' AND NOT u.is_free_trial
                    AND u.debit_order_id IS NULL AND u.debited_at IS NULL
                    AND (%s::timestamptz IS NULL OR (u.created_at, u.id) > (%s::timestamptz, %s::uuid))
                ORDER BY u.created_at, u.id LIMIT 20""",
                    (app_id, after_time, after_time, after_id),
                )
                rows = cur.fetchall()
            if not rows:
                return
            # Advance even when this page cannot pay, so one tenant's debt
            # cannot permanently hide another tenant's authorized pending work.
            after_time, after_id = rows[-1]["created_at"], rows[-1]["id"]
            for row in rows:
                yield (
                    str(row["id"]),
                    Session(
                        Principal(str(row["user_id"]), str(row["tenant_id"]), PROVIDER_FEISHU, app_id, row["tenant_key"], row["subject"], row["role"], row["display_name"]),
                        row["expires_at"],
                        row["access_token"],
                        access_expires_at=row["access_expires_at"],
                    ),
                )

    def settle_usage_external(self, principal, event_id, claim, status, record_id=None) -> dict:
        if status not in {"confirmed", "unknown"} or (status == "confirmed" and not record_id):
            raise ValueError("invalid_external_status")
        with self._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """UPDATE product.usage_events SET external_status = %s, external_record_id = %s,
                          external_confirmed_at = CASE WHEN %s = 'confirmed' THEN now() ELSE NULL END
                   WHERE id = %s AND tenant_id = %s AND user_id = %s
                     AND report_claim = %s AND external_status = 'reporting'
                   RETURNING *""",
                (status, record_id, status, event_id, principal.tenant_id, principal.user_id, claim),
            )
            row = cur.fetchone()
        if row is None:
            raise KeyError("usage_claim_lost")
        return row
