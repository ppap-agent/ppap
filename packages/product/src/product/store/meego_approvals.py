"""Submissions and approvals in a Feishu Project space (#388).

The files are the submitter's, the spending is the enterprise's. A member who
acts with the Feishu Project identity alone submits the audit they prepared;
it is accepted only under an approval of the enterprise that pays. An approval
covers one submission, one work item or the whole space, optionally up to a
number of audits, and belongs to the enterprise: whoever may approve may also
withdraw or replace it. The round's usage belongs to the approver.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from psycopg.rows import dict_row

from product.feishu_usage import audit_usage_points
from product.identity import PROVIDER_FEISHU, PROVIDER_MEEGO, Principal
from product.meego import WorkItemRef

SCOPES = ("submission", "work_item", "space")


class ApprovalRequired(ValueError):
    """No approval covers this submission; nothing was accepted or charged."""

    def __init__(self, object_ref: str, target_count: int):
        super().__init__("approval_required")
        self.object_ref = object_ref
        self.target_count = target_count


@dataclass(frozen=True)
class Space:
    """One space of one installation, in the enterprise its audits belong to."""

    tenant_id: str
    plugin_id: str
    meego_tenant_key: str
    project_key: str

    @property
    def key(self) -> tuple[str, str, str, str]:
        return self.tenant_id, self.plugin_id, self.meego_tenant_key, self.project_key


def _lock(conn, space: Space) -> None:
    """Approving, withdrawing and accepting in one space take turns: a limit is never overrun."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("meego-approval:" + ":".join(space.key),))


class SubmissionGate:
    """What accepting one member's submission asks of the enterprise's approvals."""

    def __init__(self, plugin_id: str, meego_tenant_key: str, user_key: str):
        self.plugin_id, self.meego_tenant_key, self.user_key = plugin_id, meego_tenant_key, user_key
        # The submission left waiting by this request, if it was not accepted.
        self.waiting: dict | None = None
        self._approval_id: str | None = None

    def _space(self, principal: Principal, object_ref: str) -> Space:
        return Space(principal.tenant_id, self.plugin_id, self.meego_tenant_key, WorkItemRef.parse(object_ref).project_key)

    def cover(self, conn, principal: Principal, key: str, object_ref: str) -> str | None:
        """The approver whose approval covers this submission: the most specific one that still has room."""
        space = self._space(principal, object_ref)
        _lock(conn, space)
        rows = conn.execute(
            """SELECT a.id, a.approved_by, a.max_audits,
                      (SELECT COUNT(*) FROM product.meego_submissions s WHERE s.approval_id = a.id) AS used
               FROM product.meego_approvals a
               WHERE a.tenant_id = %s AND a.plugin_id = %s AND a.meego_tenant_key = %s AND a.project_key = %s AND a.withdrawn_at IS NULL
                 AND ((a.scope = 'submission' AND a.target = %s) OR (a.scope = 'work_item' AND a.target = %s) OR a.scope = 'space')
               ORDER BY array_position(%s::text[], a.scope)""",
            (*space.key, key, object_ref, list(SCOPES)),
        ).fetchall()
        for approval_id, approver, limit, used in rows:
            if limit is None or used < limit:
                self._approval_id = str(approval_id)
                return str(approver)
        return None

    def wait(self, conn, principal: Principal, key: str, task_id: str, revision: int, digest: str, object_ref: str, target_count: int) -> None:
        """Leave the submission waiting for approval. A work item has one waiting: a new one replaces it."""
        _lock(conn, self._space(principal, object_ref))
        known = conn.execute("SELECT tenant_id, draft_id, submitted_by, input_revision, state FROM product.meego_submissions WHERE id = %s FOR UPDATE", (key,)).fetchone()
        if known and (str(known[0]), str(known[1]), str(known[2]), known[3]) != (principal.tenant_id, task_id, principal.user_id, revision):
            raise ValueError("idempotency_conflict")
        if not known or known[4] in {"replaced", "rejected"}:
            conn.execute(
                "UPDATE product.meego_submissions SET state = 'replaced', closed_at = now() WHERE tenant_id = %s AND object_ref = %s AND state = 'waiting'",
                (principal.tenant_id, object_ref),
            )
        if known and known[4] in {"replaced", "rejected"}:
            # The same task, unchanged, submitted again after it was set aside.
            conn.execute("UPDATE product.meego_submissions SET state = 'waiting', reason = NULL, closed_at = NULL, created_at = now() WHERE id = %s", (key,))
        elif not known:
            conn.execute(
                """INSERT INTO product.meego_submissions
                   (id, tenant_id, draft_id, submitted_by, plugin_id, meego_tenant_key, user_key, object_ref,
                    input_revision, confirmation_basis_digest, target_count, state)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'waiting')""",
                (key, principal.tenant_id, task_id, principal.user_id, self.plugin_id, self.meego_tenant_key, self.user_key, object_ref, revision, digest, target_count),
            )
        self.waiting = submission_of(conn, principal.tenant_id, task_id)

    def accepted(self, conn, principal: Principal, key: str, task_id: str, revision: int, digest: str, object_ref: str, target_count: int, round_id: str) -> None:
        """Record which approval this round was accepted under; a waiting submission of the work item is settled by it."""
        if self._approval_id is None:
            raise ValueError("approval_required")
        conn.execute(
            "UPDATE product.meego_submissions SET state = 'replaced', closed_at = now() WHERE tenant_id = %s AND object_ref = %s AND state = 'waiting' AND id <> %s",
            (principal.tenant_id, object_ref, key),
        )
        saved = conn.execute(
            """INSERT INTO product.meego_submissions
               (id, tenant_id, draft_id, submitted_by, plugin_id, meego_tenant_key, user_key, object_ref,
                input_revision, confirmation_basis_digest, target_count, state, approval_id, round_id, closed_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'accepted', %s, %s, now())
               ON CONFLICT (id) DO UPDATE SET state = 'accepted', approval_id = EXCLUDED.approval_id, round_id = EXCLUDED.round_id,
                    closed_at = now(), reason = NULL
               WHERE product.meego_submissions.state = 'waiting' AND product.meego_submissions.draft_id = EXCLUDED.draft_id
                 AND product.meego_submissions.submitted_by = EXCLUDED.submitted_by
               RETURNING id""",
            (
                key,
                principal.tenant_id,
                task_id,
                principal.user_id,
                self.plugin_id,
                self.meego_tenant_key,
                self.user_key,
                object_ref,
                revision,
                digest,
                target_count,
                self._approval_id,
                round_id,
            ),
        ).fetchone()
        if not saved:
            raise ValueError("idempotency_conflict")


def _public_submission(row: dict) -> dict:
    return {
        "id": str(row["id"]),
        "state": row["state"],
        "reason": row["reason"],
        "input_revision": row["input_revision"],
        "target_count": row["target_count"],
        "points": audit_usage_points(row["target_count"]),
        "submitted_at": row["created_at"].isoformat(),
    }


def submission_of(conn, tenant_id: str, task_id: str) -> dict | None:
    """The latest submission of a task, whatever became of it."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """SELECT id, state, reason, input_revision, target_count, created_at FROM product.meego_submissions
               WHERE tenant_id = %s AND draft_id = %s ORDER BY created_at DESC, id DESC LIMIT 1""",
            (tenant_id, task_id),
        )
        row = cur.fetchone()
    return _public_submission(row) if row else None


class MeegoApprovals:
    def __init__(self, product):
        self.product = product

    def task_submission(self, tenant_id: str, task_id: str) -> dict | None:
        with self.product._conn() as conn:
            return submission_of(conn, tenant_id, task_id)

    def _public(self, conn, row: dict) -> dict:
        return {
            "id": str(row["id"]),
            "scope": row["scope"],
            "target": row["target"] or None,
            "max_audits": row["max_audits"],
            "used_audits": row["used"],
            "approved_by": self.product._display_name(conn, str(row["tenant_id"]), str(row["approved_by"])),
            "approved_at": row["approved_at"].isoformat(),
            "withdrawn_at": row["withdrawn_at"].isoformat() if row["withdrawn_at"] else None,
        }

    _APPROVAL = """SELECT a.*, (SELECT COUNT(*) FROM product.meego_submissions s WHERE s.approval_id = a.id) AS used
                   FROM product.meego_approvals a"""
    _SPACE = "a.tenant_id = %s AND a.plugin_id = %s AND a.meego_tenant_key = %s AND a.project_key = %s"

    def approve(self, principal: Principal, space: Space, scope: str, target: str, max_audits: int | None, *, usage_policy=None) -> dict:
        """Approve as the enterprise. The approver is present: their own Feishu authorization confirms the enterprise's eligibility, once."""
        if principal.provider != PROVIDER_FEISHU or principal.tenant_id != space.tenant_id:
            raise KeyError("missing")
        if scope not in SCOPES or (max_audits is not None and (type(max_audits) is not int or not 0 < max_audits <= 10_000)):
            raise ValueError("invalid_approval")
        with self.product._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            _lock(conn, space)
            if scope == "space":
                target = ""
            elif scope == "work_item":
                try:
                    if WorkItemRef.parse(target).project_key != space.project_key:
                        raise ValueError
                except ValueError:
                    raise ValueError("invalid_approval") from None
            else:
                cur.execute(
                    """SELECT 1 FROM product.meego_submissions WHERE id::text = %s AND tenant_id = %s AND plugin_id = %s AND meego_tenant_key = %s
                       AND split_part(object_ref, '/', 1) = %s AND state = 'waiting'""",
                    (target, *space.key),
                )
                if not cur.fetchone():
                    raise ValueError("submission_not_waiting")
            self.product._check_usage_policy(conn, principal, usage_policy)
            cur.execute(
                f"UPDATE product.meego_approvals a SET withdrawn_by = %s, withdrawn_at = now() WHERE {self._SPACE} AND a.scope = %s AND a.target = %s AND a.withdrawn_at IS NULL",
                (principal.user_id, *space.key, scope, target),
            )
            approval_id = str(uuid.uuid4())
            cur.execute(
                """INSERT INTO product.meego_approvals (id, tenant_id, plugin_id, meego_tenant_key, project_key, scope, target, max_audits, approved_by)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (approval_id, *space.key, scope, target, max_audits, principal.user_id),
            )
            cur.execute(self._APPROVAL + " WHERE a.id = %s", (approval_id,))
            return self._public(conn, cur.fetchone())

    def withdraw(self, principal: Principal, space: Space, approval_id: str) -> dict:
        """Withdraw an approval of the enterprise, whoever made it. Rounds already accepted under it stand."""
        if principal.provider != PROVIDER_FEISHU or principal.tenant_id != space.tenant_id:
            raise KeyError("missing")
        with self.product._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            _lock(conn, space)
            cur.execute(
                f"UPDATE product.meego_approvals a SET withdrawn_by = %s, withdrawn_at = now() WHERE {self._SPACE} AND a.id::text = %s AND a.withdrawn_at IS NULL",
                (principal.user_id, *space.key, approval_id),
            )
            cur.execute(self._APPROVAL + f" WHERE {self._SPACE} AND a.id::text = %s", (*space.key, approval_id))
            row = cur.fetchone()
            if not row:
                raise KeyError("missing")
            return self._public(conn, row)

    def listing(self, principal: Principal, space: Space) -> dict:
        """What the enterprise decides on in this space: its approvals in force and the submissions that wait."""
        if principal.provider != PROVIDER_FEISHU or principal.tenant_id != space.tenant_id:
            raise KeyError("missing")
        with self.product._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(self._APPROVAL + f" WHERE {self._SPACE} AND a.withdrawn_at IS NULL ORDER BY a.approved_at DESC, a.id", space.key)
            approvals = [self._public(conn, row) for row in cur.fetchall()]
            waiting = []
            for row in self._waiting(cur, space):
                waiting.append(
                    {
                        **_public_submission(row),
                        "task_id": str(row["draft_id"]),
                        "work_item": row["object_ref"],
                        "submitted_by": self.product._display_name(conn, space.tenant_id, str(row["submitted_by"])),
                        # How many times this work item has been submitted, this one included.
                        "ordinal": row["ordinal"],
                    }
                )
        return {"approvals": approvals, "waiting": waiting, "waiting_points": sum(row["points"] for row in waiting)}

    @staticmethod
    def _waiting(cur, space: Space) -> list[dict]:
        # A submission whose task was changed afterwards no longer stands for what the person prepared.
        cur.execute(
            """SELECT s.*, (SELECT COUNT(*) FROM product.meego_submissions p WHERE p.tenant_id = s.tenant_id AND p.object_ref = s.object_ref
                            AND p.state IN ('waiting', 'accepted') AND p.created_at <= s.created_at) AS ordinal
               FROM product.meego_submissions s JOIN product.audit_drafts d ON d.id = s.draft_id AND d.input_revision = s.input_revision
               WHERE s.tenant_id = %s AND s.plugin_id = %s AND s.meego_tenant_key = %s AND split_part(s.object_ref, '/', 1) = %s AND s.state = 'waiting'
               ORDER BY s.created_at, s.id""",
            space.key,
        )
        return cur.fetchall()

    def waiting(self, space: Space) -> list[tuple[dict, Principal]]:
        """The space's waiting submissions with their submitters, oldest first."""
        found = []
        with self.product._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            for row in self._waiting(cur, space):
                cur.execute(
                    """SELECT i.app_id, i.tenant_key, i.subject, i.display_name, m.role FROM product.identities i
                       JOIN product.memberships m ON m.user_id = i.user_id AND m.tenant_id = %s
                       WHERE i.user_id = %s AND i.provider = %s AND i.app_id = %s AND i.subject = %s""",
                    (space.tenant_id, row["submitted_by"], PROVIDER_MEEGO, row["plugin_id"], row["user_key"]),
                )
                who = cur.fetchone()
                if who:
                    submitter = Principal(str(row["submitted_by"]), space.tenant_id, PROVIDER_MEEGO, who["app_id"], who["tenant_key"], who["subject"], who["role"], who["display_name"])
                    found.append((row, submitter))
        return found

    def reject(self, submission_id: str, reason: str) -> None:
        """An approval covered it, but it could not be accepted as submitted; the person submits again."""
        with self.product._conn() as conn, conn.transaction():
            conn.execute(
                "UPDATE product.meego_submissions SET state = 'rejected', reason = %s, closed_at = now() WHERE id = %s AND state = 'waiting'",
                (reason[:200], submission_id),
            )
