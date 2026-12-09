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
from datetime import datetime, timedelta, timezone

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from product.feishu_usage import audit_usage_points
from product.identity import PROVIDER_FEISHU, PROVIDER_MEEGO, Principal
from product.meego import WorkItemRef

SCOPES = ("submission", "work_item", "space")
NOTICE_KIND = "meego_approval_notification"
# At most one notice per person and space in this time; what is submitted meanwhile is told together when it is up.
NOTICE_WINDOW = timedelta(minutes=10)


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


def supersede(conn, tenant_id: str, object_ref: str, task_id: str) -> None:
    """A work item has one submission at a time: this task's takes the place of whatever was prepared or waited there.

    Whoever has the work item may replace what was not accepted yet, whoever prepared it. What is replaced is void:
    never accepted, never charged. Its records stay, closed. A round already accepted is not touched.
    """
    conn.execute(
        "UPDATE product.meego_submissions SET state = 'replaced', closed_at = now() WHERE tenant_id = %s AND object_ref = %s AND state = 'waiting' AND draft_id <> %s",
        (tenant_id, object_ref, task_id),
    )
    conn.execute(
        """UPDATE product.audit_drafts d SET task_completion_reason = 'replaced', updated_at = now()
           WHERE d.tenant_id = %s AND d.id <> %s AND d.task_fingerprint IS NOT NULL AND d.task_completion_reason IS NULL AND d.status = 'open'
             AND NOT EXISTS (SELECT 1 FROM product.audit_rounds r WHERE r.source_draft_id = d.id)
             AND %s = COALESCE(
                 (SELECT w.object_ref FROM product.draft_writeback_targets w WHERE w.draft_id = d.id AND w.provider = 'meego' AND w.object_kind = 'work_item'),
                 (SELECT w.object_ref FROM product.round_writeback_targets w WHERE w.round_id = d.predecessor_id AND w.provider = 'meego' AND w.object_kind = 'work_item'))""",
        (tenant_id, task_id, object_ref),
    )


def in_flight(conn, tenant_id: str, object_ref: str) -> bool:
    """A round of this work item is still being audited: nothing takes its place until it ends."""
    return bool(
        conn.execute(
            """SELECT 1 FROM product.audit_rounds r JOIN product.round_writeback_targets w ON w.round_id = r.id
               WHERE r.tenant_id = %s AND w.provider = 'meego' AND w.object_kind = 'work_item' AND w.object_ref = %s
                 AND r.execution NOT IN ('completed', 'failed') LIMIT 1""",
            (tenant_id, object_ref),
        ).fetchone()
    )


class SubmissionGate:
    """What accepting one member's submission asks of the enterprise's approvals."""

    def __init__(self, plugin_id: str, meego_tenant_key: str, user_key: str):
        self.plugin_id, self.meego_tenant_key, self.user_key = plugin_id, meego_tenant_key, user_key
        # The submission left waiting by this request, if it was not accepted.
        self.waiting: dict | None = None
        # The work item's name as this person read it while submitting; the approval plan shows it.
        self.work_item_name = ""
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
            supersede(conn, principal.tenant_id, object_ref, task_id)
        if known and known[4] in {"replaced", "rejected"}:
            # The same task, unchanged, submitted again after it was set aside.
            conn.execute("UPDATE product.meego_submissions SET state = 'waiting', reason = NULL, closed_at = NULL, created_at = now() WHERE id = %s", (key,))
            _queue_notices(conn, self._space(principal, object_ref))
        elif not known:
            conn.execute(
                """INSERT INTO product.meego_submissions
                   (id, tenant_id, draft_id, submitted_by, plugin_id, meego_tenant_key, user_key, object_ref,
                    input_revision, confirmation_basis_digest, target_count, state, work_item_name)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'waiting', %s)""",
                (key, principal.tenant_id, task_id, principal.user_id, self.plugin_id, self.meego_tenant_key, self.user_key, object_ref, revision, digest, target_count, self.work_item_name[:500]),
            )
            _queue_notices(conn, self._space(principal, object_ref))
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
                input_revision, confirmation_basis_digest, target_count, state, approval_id, round_id, closed_at, work_item_name)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'accepted', %s, %s, now(), %s)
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
                self.work_item_name[:500],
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
            # The work item a work-item or single-submission approval is about, as its submitter named it.
            "work_item": row["work_item"],
            "work_item_name": row["work_item_name"] or "",
            "max_audits": row["max_audits"],
            "used_audits": row["used"],
            "approved_by": self.product._display_name(conn, str(row["tenant_id"]), str(row["approved_by"])),
            "approved_at": row["approved_at"].isoformat(),
            "withdrawn_at": row["withdrawn_at"].isoformat() if row["withdrawn_at"] else None,
        }

    _APPROVAL = """SELECT a.*, (SELECT COUNT(*) FROM product.meego_submissions s WHERE s.approval_id = a.id) AS used,
                          COALESCE(about.object_ref, CASE WHEN a.scope = 'work_item' THEN a.target END) AS work_item, about.work_item_name
                   FROM product.meego_approvals a
                   LEFT JOIN LATERAL (SELECT s.object_ref, s.work_item_name FROM product.meego_submissions s
                        WHERE s.tenant_id = a.tenant_id AND ((a.scope = 'work_item' AND s.object_ref = a.target) OR (a.scope = 'submission' AND s.id::text = a.target))
                        ORDER BY s.created_at DESC LIMIT 1) about ON true"""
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

    def read(self, principal: Principal, space: Space, approval_id: str) -> dict:
        """One approval of the enterprise as it stands, in force or not."""
        if principal.provider != PROVIDER_FEISHU or principal.tenant_id != space.tenant_id:
            raise KeyError("missing")
        with self.product._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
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
            # An approval of one submission is spent once that submission is audited: nothing is left to withdraw.
            spent = "a.scope = 'submission' AND EXISTS (SELECT 1 FROM product.meego_submissions s WHERE s.approval_id = a.id)"
            cur.execute(self._APPROVAL + f" WHERE {self._SPACE} AND a.withdrawn_at IS NULL AND NOT ({spent}) ORDER BY a.approved_at DESC, a.id", space.key)
            approvals = [self._public(conn, row) for row in cur.fetchall()]
            waiting = []
            for row in self._waiting(cur, space):
                waiting.append(
                    {
                        **_public_submission(row),
                        "task_id": str(row["draft_id"]),
                        "work_item": row["object_ref"],
                        "work_item_name": row["work_item_name"],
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


# Notices ---------------------------------------------------------------------


def work_item_label(name: str, object_ref: str) -> str:
    """How a work item is called where its name may be missing: by name, else by its number."""
    return name or "工作项 " + object_ref.rsplit("/", 1)[-1]


def _queue_notices(conn, space: Space) -> None:
    """In the submission's own transaction: tell the enterprise's people who connected their PPAP account through this
    plugin that something waits. The first notice goes out at once; what is submitted within the window after it is told
    together in one more when the window is up, so nobody gets a message per submission and none goes untold."""
    now = datetime.now(timezone.utc)
    people = conn.execute(
        """SELECT DISTINCT user_id::text FROM product.meego_bindings
           WHERE tenant_id = %s AND plugin_id = %s AND meego_tenant_key = %s AND revoked_at IS NULL AND provider_authorization_id IS NOT NULL""",
        space.key[:3],
    ).fetchall()
    where = ":".join(space.key[1:])
    for (user,) in sorted(people):
        last = conn.execute(
            f"""SELECT id, status, payload->>'due' FROM engine.jobs WHERE tenant_id = %s AND kind = '{NOTICE_KIND}'
               AND payload->>'space' = %s AND payload->>'user_id' = %s ORDER BY created_at DESC, id DESC LIMIT 1""",
            (space.tenant_id, where, user),
        ).fetchone()
        if last is not None and last[1] == "queued":
            continue  # not sent yet: it tells this submission too
        due = now
        if last is not None and datetime.fromisoformat(last[2]) + NOTICE_WINDOW > now:
            due = datetime.fromisoformat(last[2]) + NOTICE_WINDOW
        payload = {"space": where, "user_id": user, "plugin_id": space.plugin_id, "meego_tenant_key": space.meego_tenant_key, "project_key": space.project_key, "due": due.isoformat()}
        conn.execute(
            f"""INSERT INTO engine.jobs (id, tenant_id, kind, payload, status, result, lease_until, created_at)
               VALUES (%s, %s, '{NOTICE_KIND}', %s, 'queued', '{{"state":"queued","reason":null}}'::jsonb, %s, clock_timestamp())""",
            (str(uuid.uuid4()), space.tenant_id, Jsonb(payload), due if due > now else None),
        )


def claim_notice(store, worker_ident: str) -> dict | None:
    """One due notice, with what it tells: how much waits in the space now. A person whose PPAP connection has ended is
    not sent anything, and a notice with nothing left to tell is dropped: the next due one is looked at."""
    while True:
        with store._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            row = conn.execute(
                f"""SELECT id, tenant_id, payload FROM engine.jobs WHERE kind = '{NOTICE_KIND}' AND status = 'queued'
                   AND (lease_until IS NULL OR lease_until < now()) ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT 1""",
            ).fetchone()
            if row is None:
                return None
            ident, tenant_id, payload = str(row[0]), str(row[1]), row[2]
            space = Space(tenant_id, payload["plugin_id"], payload["meego_tenant_key"], payload["project_key"])
            _lock(conn, space)
            identity = conn.execute(
                """SELECT i.tenant_key, i.subject FROM product.identities i JOIN product.tenants t ON t.provider = i.provider AND t.external_key = i.tenant_key
                   JOIN product.memberships m ON m.user_id = i.user_id AND m.tenant_id = t.id
                   JOIN product.meego_bindings b ON b.user_id = i.user_id AND b.tenant_id = t.id AND b.plugin_id = %s AND b.meego_tenant_key = %s
                        AND b.revoked_at IS NULL AND b.provider_authorization_id IS NOT NULL
                   WHERE i.user_id = %s AND t.id = %s AND i.provider = %s AND i.app_id = %s LIMIT 1""",
                (space.plugin_id, space.meego_tenant_key, payload["user_id"], tenant_id, PROVIDER_FEISHU, store.settings.feishu_app_id),
            ).fetchone()
            waiting = MeegoApprovals._waiting(cur, space)
            dropped = "recipient_unavailable" if identity is None else "nothing_to_tell" if not waiting else None
            if dropped:
                conn.execute(
                    "UPDATE engine.jobs SET status = 'cancelled', result = %s, lease_until = NULL, updated_at = now() WHERE id = %s", (Jsonb({"state": "suppressed", "reason": dropped}), ident)
                )
                continue
            conn.execute(
                """UPDATE engine.jobs SET status = 'leased', attempt = attempt + 1, lease_owner = %s, lease_until = now() + interval '90 seconds',
                   result = '{"state":"dispatching","reason":null}'::jsonb, updated_at = now() WHERE id = %s""",
                (worker_ident, ident),
            )
            return {
                "id": ident,
                "kind": NOTICE_KIND,
                "tenant_key": identity[0],
                "receive_id": identity[1],
                "worker": worker_ident,
                "project_key": space.project_key,
                "count": len(waiting),
                "points": sum(audit_usage_points(item["target_count"]) for item in waiting),
                "work_items": list(dict.fromkeys(work_item_label(item["work_item_name"], item["object_ref"]) for item in waiting)),
            }
