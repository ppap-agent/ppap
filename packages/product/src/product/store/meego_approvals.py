"""Approvals in a Feishu Project space.

An annual contract covers an exact registered type without spending points. A direct-pay space uses its own enterprise balance. Otherwise a space
administrator can approve one submission, one work item or the whole space, optionally up to a number of PPAP points.
What an approval used is what its accepted submissions cost (500 points a file, ``feishu_usage.AUDIT_COST_PER_FILE``),
counted whether or not the enterprise's usage is billed; a submission is covered only when its own cost still fits.
An approval belongs to the space: any of its administrators may withdraw or replace it. The round's usage belongs to
the approver, and is paid from the enterprise's PPAP points.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from psycopg.rows import dict_row

from product.feishu_usage import AUDIT_COST_PER_FILE, audit_usage_points
from product.identity import PROVIDER_MEEGO, Principal
from product.meego import WorkItemRef, work_item_url
from product.store.meego_writebacks import queue_open, work_item_rounds

SCOPES = ("submission", "work_item", "space")
# What the approval plan proposes as the limit of a new approval, in points.
SUGGESTED_MAX_POINTS = 50_000
# A limit is a whole number of files' cost, up to this.
MAX_POINTS = 100_000_000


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


def lock_space(conn, space: Space) -> None:
    """Submitting, approving, withdrawing and accepting in one space take turns: a limit is never overrun."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("meego-approval:" + ":".join(space.key),))


def direct_points(conn, space: Space) -> bool:
    """Only the currently registered payer, never a choice of customer standard, can enable direct charges."""
    return bool(
        conn.execute(
            """SELECT 1 FROM product.meego_spaces s JOIN product.tenants t
             ON t.provider='feishu' AND t.external_key=s.ppap_tenant_key
           WHERE t.id=%s AND s.plugin_id=%s AND s.meego_tenant_key=%s AND s.project_key=%s
             AND s.disabled_at IS NULL AND s.direct_points""",
            space.key,
        ).fetchone()
    )


CONTRACT_STATE = """CASE WHEN c.withdrawn_at IS NOT NULL THEN 'withdrawn'
                         WHEN c.starts_at > statement_timestamp() THEN 'scheduled'
                         WHEN c.ends_at <= statement_timestamp() THEN 'expired'
                         ELSE 'active' END"""


def _contract_status(conn, space: Space, work_item_type_key: str) -> dict | None:
    """An out-of-term scope never silently reverts to spending points. Terms are [start, end)."""
    row = conn.execute(
        f"""WITH terms AS (
               SELECT id::text, starts_at, ends_at, recorded_at, {CONTRACT_STATE} AS status
               FROM product.meego_annual_contracts c
               WHERE tenant_id=%s AND plugin_id=%s AND meego_tenant_key=%s AND project_key=%s AND work_item_type_key=%s)
           SELECT id, starts_at, ends_at, status FROM terms
           ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'scheduled' THEN 1 WHEN 'expired' THEN 2 ELSE 3 END,
                    CASE WHEN status='scheduled' THEN starts_at END, ends_at DESC, recorded_at DESC LIMIT 1""",
        (*space.key, work_item_type_key),
    ).fetchone()
    return {"id": row[0], "starts_at": row[1].isoformat(), "ends_at": row[2].isoformat(), "status": row[3]} if row else None


def close_other_drafts(conn, tenant_id: str, object_ref: str, task_id: str | None) -> None:
    """A work item has one task in hand at a time: every other task prepared there and never accepted is closed.

    What is closed is void: never accepted, never charged. Its records stay. A round already accepted is not touched.
    """
    conn.execute(
        """UPDATE product.audit_drafts d SET task_completion_reason = 'replaced', updated_at = now()
           WHERE d.tenant_id = %s AND d.id IS DISTINCT FROM %s AND d.task_fingerprint IS NOT NULL AND d.task_completion_reason IS NULL AND d.status = 'open'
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


# A one-submission approval can only be used while its target still waits.
_IN_FORCE = """a.withdrawn_at IS NULL AND (a.scope <> 'submission' OR EXISTS (
    SELECT 1 FROM product.meego_submissions s WHERE s.tenant_id = a.tenant_id AND s.id::text = a.target AND s.state = 'waiting'))"""
# SQL: the points approval ``a`` has used, what its accepted submissions cost (accepted ones alone name it).
_USED = f"(SELECT {AUDIT_COST_PER_FILE} * COALESCE(SUM(s.target_count), 0) FROM product.meego_submissions s WHERE s.approval_id = a.id)"


def active_approval_count(conn, plugin: str, project: str) -> int:
    """Space registration must account for approvals under any previous payer."""
    return conn.execute(
        f"SELECT count(*) FROM product.meego_approvals a WHERE a.plugin_id = %s AND a.project_key = %s AND {_IN_FORCE}",
        (plugin, project),
    ).fetchone()[0]


def _scoped(conn, space: Space, key: str, object_ref: str) -> list[tuple[str, str, int | None, int]]:
    """The approvals in force that name one submission of a work item, most specific first: (id, approver, limit, used)."""
    return conn.execute(
        f"""SELECT a.id::text, a.approved_by::text, a.max_points, {_USED}::bigint
           FROM product.meego_approvals a
           WHERE a.tenant_id = %s AND a.plugin_id = %s AND a.meego_tenant_key = %s AND a.project_key = %s AND {_IN_FORCE}
             AND ((a.scope = 'submission' AND a.target = %s) OR (a.scope = 'work_item' AND a.target = %s) OR a.scope = 'space')
           ORDER BY array_position(%s::text[], a.scope)""",
        (*space.key, key, object_ref, list(SCOPES)),
    ).fetchall()


def covering(conn, space: Space, key: str, object_ref: str, need: int) -> tuple[str, str] | None:
    """The approval (id, approver) that covers one submission of a work item costing ``need`` points: the most specific
    one whose limit still has room for all of it."""
    return next(((approval_id, approver) for approval_id, approver, limit, used in _scoped(conn, space, key, object_ref) if limit is None or used + need <= limit), None)


def short_of(conn, space: Space, key: str, object_ref: str, need: int) -> str | None:
    """Why approvals that name this submission still do not cover it, for the space administrator: their limits have
    no room for its cost. None when one covers it, or when none names it (it simply waits for an approval)."""
    rows = _scoped(conn, space, key, object_ref)
    if not rows or covering(conn, space, key, object_ref, need):
        return None
    # Every limit here is set: an approval without one would have covered it.
    left = max(max(limit - used, 0) for _id, _approver, limit, used in rows if limit is not None)
    return f"批准的点数上限不够：还剩 {left:,} 点，这次需要 {need:,} 点。请提高上限，或只批准这一次。"


class SubmissionGate:
    """What accepting one submission of a work item asks of the space's approvals. The submission's id is its
    confirmation request's id."""

    def __init__(self, plugin_id: str, meego_tenant_key: str, user_key: str, object_ref: str):
        self.plugin_id, self.meego_tenant_key, self.user_key, self.object_ref = plugin_id, meego_tenant_key, user_key, object_ref
        # Set when this confirmation left the submission waiting for approval.
        self.waiting = False
        self.direct_points = False
        self._approval_id: str | None = None
        self._annual_contract_id: str | None = None

    def _space(self, principal: Principal, object_ref: str) -> Space:
        return Space(principal.tenant_id, self.plugin_id, self.meego_tenant_key, WorkItemRef.parse(object_ref).project_key)

    def lock(self, conn, principal: Principal) -> None:
        """Before anything of the acceptance is locked: the space's turn, taken first as submitting and approving take it."""
        lock_space(conn, self._space(principal, self.object_ref))

    def cover(self, conn, principal: Principal, key: str, object_ref: str, target_count: int) -> str | None:
        """Return the points payer, or None for a contract. Changing the cost basis requires a fresh request."""
        space = self._space(principal, object_ref)
        lock_space(conn, space)
        row = conn.execute(
            """SELECT intended_contract_id::text, direct_points FROM product.meego_submissions
               WHERE id=%s AND tenant_id=%s AND plugin_id=%s AND meego_tenant_key=%s AND object_ref=%s
                 AND submitted_by=%s AND state IN ('preparing', 'waiting') FOR UPDATE""",
            (key, principal.tenant_id, self.plugin_id, self.meego_tenant_key, object_ref, principal.user_id),
        ).fetchone()
        if row is None:
            raise ValueError("submission_closed")
        if row[1] != direct_points(conn, space):
            raise ValueError("meego_contract_changed")
        if row[1]:
            self.direct_points = True
            return principal.user_id
        term = _contract_status(conn, space, WorkItemRef.parse(object_ref).work_item_type_key)
        if row[0] != (term["id"] if term else None):
            raise ValueError("meego_contract_changed")
        if term:
            if term["status"] != "active":
                raise ValueError("meego_contract_inactive")
            self._annual_contract_id = term["id"]
            return None
        found = covering(conn, space, key, object_ref, audit_usage_points(target_count))
        if found is None:
            raise ApprovalRequired(object_ref, target_count)
        self._approval_id = found[0]
        return found[1]

    def wait(self, conn, principal: Principal, key: str, task_id: str, revision: int, digest: str, object_ref: str, target_count: int) -> None:
        """Leave the prepared submission waiting for approval, with the task it stands for. Nothing is accepted or charged."""
        lock_space(conn, self._space(principal, object_ref))
        row = conn.execute(
            "SELECT state, draft_id, input_revision, submitted_by FROM product.meego_submissions WHERE id = %s AND tenant_id = %s AND object_ref = %s FOR UPDATE",
            (key, principal.tenant_id, object_ref),
        ).fetchone()
        if row is None or str(row[3]) != principal.user_id:
            raise ValueError("submission_closed")
        if row[0] == "preparing":
            conn.execute(
                """UPDATE product.meego_submissions SET state = 'waiting', draft_id = %s, input_revision = %s, confirmation_basis_digest = %s,
                   target_count = %s WHERE id = %s""",
                (task_id, revision, digest, target_count, key),
            )
        elif row[0] != "waiting" or (str(row[1]), row[2]) != (task_id, revision):
            raise ValueError("submission_closed")
        self.waiting = True

    def accepted(self, conn, principal: Principal, key: str, task_id: str, revision: int, digest: str, object_ref: str, target_count: int, round_id: str) -> None:
        """Freeze the acceptance basis and actual file count atomically with the round."""
        if not self.direct_points and self._approval_id is None and self._annual_contract_id is None:
            raise ValueError("approval_required")
        saved = conn.execute(
            """UPDATE product.meego_submissions SET state = 'accepted', approval_id = %s, annual_contract_id = %s, round_id = %s,
                    closed_at = statement_timestamp(), reason = NULL, reason_code = NULL,
                    draft_id = %s, input_revision = %s, confirmation_basis_digest = %s, target_count = %s
               WHERE id = %s AND tenant_id = %s AND object_ref = %s AND submitted_by = %s AND state IN ('preparing', 'waiting')
                 AND (draft_id IS NULL OR draft_id = %s)
                 AND (intended_contract_id IS NULL OR EXISTS (
                     SELECT 1 FROM product.meego_annual_contracts WHERE id=intended_contract_id
                       AND withdrawn_at IS NULL AND starts_at <= statement_timestamp() AND ends_at > statement_timestamp()))
               RETURNING id""",
            (self._approval_id, self._annual_contract_id, round_id, task_id, revision, digest, target_count, key, principal.tenant_id, object_ref, principal.user_id, task_id),
        ).fetchone()
        if not saved:
            # The space and submission are locked, but the contract can expire during live file checks.
            raise ValueError("meego_contract_inactive" if self._annual_contract_id else "submission_closed")
        # In the same transaction: the work item is told at once that a new round is under way.
        queue_open(conn, principal.tenant_id, round_id, object_ref)


def retake_waiting(conn, space: Space) -> None:
    """The space's waiting submissions are taken up again by their preparation jobs, a little later: whatever an
    approval now covers is accepted there if the approving request did not see it through."""
    conn.execute(
        """UPDATE engine.jobs j SET status = 'queued', lease_owner = NULL, lease_until = now() + interval '1 minute', updated_at = now(),
                  payload = j.payload || '{"failures": 0}'::jsonb, result = '{"state":"queued","reason":null}'::jsonb
           FROM product.meego_submissions s
           WHERE j.kind = 'meego_submission' AND j.status <> 'leased' AND j.payload->>'submission_id' = s.id::text
             AND s.tenant_id = %s AND s.plugin_id = %s AND s.meego_tenant_key = %s AND split_part(s.object_ref, '/', 1) = %s AND s.state = 'waiting'""",
        space.key,
    )


def work_item_link(settings, object_ref: str, name: str) -> dict:
    """A work item as the plan names it: by the name its submitter read, else by its number, with its address and the
    three keys the host opens it by."""
    item = WorkItemRef.parse(object_ref)
    return {
        "ref": object_ref,
        "name": name or "工作项 " + item.work_item_id,
        "url": work_item_url(settings, item),
        "project_key": item.project_key,
        "work_item_type_key": item.work_item_type_key,
        "work_item_id": item.work_item_id,
    }


class MeegoApprovals:
    def __init__(self, product):
        self.product = product

    def payment(self, space: Space, work_item_type_key: str) -> tuple[bool, dict | None]:
        with self.product._conn() as conn:
            if direct_points(conn, space):
                return True, None
            return False, _contract_status(conn, space, work_item_type_key)

    def _public(self, conn, row: dict) -> dict:
        about = row["work_item"]
        return {
            "id": str(row["id"]),
            "scope": row["scope"],
            "target": row["target"],
            # The work item a work-item or single-submission approval is about, as its submitter named it.
            "work_item": work_item_link(self.product.settings, about, row["work_item_name"] or "") if about else None,
            "max_points": row["max_points"],
            "used_points": row["used_points"],
            # No room left for even one file.
            "exhausted": row["max_points"] is not None and row["used_points"] + AUDIT_COST_PER_FILE > row["max_points"],
            "approved_by": self.product._display_name(conn, str(row["tenant_id"]), str(row["approved_by"])),
            "approved_at": row["approved_at"].isoformat(),
            "withdrawn_at": row["withdrawn_at"].isoformat() if row["withdrawn_at"] else None,
        }

    _APPROVAL = f"""SELECT a.*, {_USED}::bigint AS used_points,
                          COALESCE(about.object_ref, CASE WHEN a.scope = 'work_item' THEN a.target END) AS work_item, about.work_item_name
                   FROM product.meego_approvals a
                   LEFT JOIN LATERAL (SELECT s.object_ref, s.work_item_name FROM product.meego_submissions s
                        WHERE s.tenant_id = a.tenant_id AND ((a.scope = 'work_item' AND s.object_ref = a.target) OR (a.scope = 'submission' AND s.id::text = a.target))
                        ORDER BY s.created_at DESC LIMIT 1) about ON true"""
    _SPACE = "a.tenant_id = %s AND a.plugin_id = %s AND a.meego_tenant_key = %s AND a.project_key = %s"

    @staticmethod
    def _admits(principal: Principal, space: Space) -> None:
        # The caller verified this person administers the space; the approval is made in the space's enterprise.
        if principal.provider != PROVIDER_MEEGO or principal.app_id != space.plugin_id or principal.tenant_id != space.tenant_id:
            raise KeyError("missing")

    def record_admin(self, principal: Principal, space: Space, user_key: str) -> None:
        """Feishu Project just confirmed this person administers the space: remember them as one who may write back its results."""
        self._admits(principal, space)
        with self.product._conn() as conn, conn.transaction():
            conn.execute(
                """INSERT INTO product.meego_space_admins (tenant_id, plugin_id, meego_tenant_key, project_key, user_key, user_id)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (tenant_id, plugin_id, meego_tenant_key, project_key, user_key) DO UPDATE SET user_id = EXCLUDED.user_id, verified_at = now()""",
                (*space.key, user_key, principal.user_id),
            )

    def approve(self, principal: Principal, space: Space, scope: str, target: str, max_points: int | None) -> dict:
        """Approve for the space: one submission, one work item or the whole space, optionally up to a number of points,
        a whole number of files' cost.

        Approving a scope that has an approval in force changes that approval's limit: what was
        used under it still counts. A fresh allowance is the limit raised, or a new approval once it is withdrawn.
        The space's waiting submissions are set to be taken up again in the same transaction, so what the approval
        now covers is accepted even if this request is not seen through.
        """
        self._admits(principal, space)
        if scope not in SCOPES or (max_points is not None and (type(max_points) is not int or not 0 < max_points <= MAX_POINTS or max_points % AUDIT_COST_PER_FILE)):
            raise ValueError("invalid_approval")
        with self.product._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            lock_space(conn, space)
            if direct_points(conn, space):
                raise ValueError("direct_points")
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
            cur.execute(
                f"UPDATE product.meego_approvals a SET max_points = %s WHERE {self._SPACE} AND a.scope = %s AND a.target = %s AND a.withdrawn_at IS NULL RETURNING a.id",
                (max_points, *space.key, scope, target),
            )
            changed = cur.fetchone()
            approval_id = str(changed["id"]) if changed else str(uuid.uuid4())
            if not changed:
                cur.execute(
                    """INSERT INTO product.meego_approvals (id, tenant_id, plugin_id, meego_tenant_key, project_key, scope, target, max_points, approved_by)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (approval_id, *space.key, scope, target, max_points, principal.user_id),
                )
            retake_waiting(conn, space)
            cur.execute(self._APPROVAL + " WHERE a.id = %s", (approval_id,))
            return self._public(conn, cur.fetchone())

    def withdraw(self, principal: Principal, space: Space, approval_id: str) -> dict:
        """Withdraw an approval of the space, whoever gave it. Rounds already accepted under it stand."""
        self._admits(principal, space)
        with self.product._conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            lock_space(conn, space)
            cur.execute(
                f"UPDATE product.meego_approvals a SET withdrawn_by = %s, withdrawn_at = now() WHERE {self._SPACE} AND a.id::text = %s AND {_IN_FORCE}",
                (principal.user_id, *space.key, approval_id),
            )
            cur.execute(self._APPROVAL + f" WHERE {self._SPACE} AND a.id::text = %s", (*space.key, approval_id))
            row = cur.fetchone()
            if not row:
                raise KeyError("missing")
            return self._public(conn, row)

    def read(self, principal: Principal, space: Space, approval_id: str) -> dict:
        """One approval of the space as it stands, in force or not."""
        self._admits(principal, space)
        with self.product._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(self._APPROVAL + f" WHERE {self._SPACE} AND a.id::text = %s", (*space.key, approval_id))
            row = cur.fetchone()
            if not row:
                raise KeyError("missing")
            return self._public(conn, row)

    def space_allowance(self, principal: Principal, space: Space) -> str:
        """Can the current whole-space approval cover at least one file? A particular submission is priced at acceptance."""
        self._admits(principal, space)
        with self.product._conn() as conn:
            if direct_points(conn, space):
                return "direct"
            row = conn.execute(
                f"""SELECT a.max_points IS NULL OR {_USED} + %s <= a.max_points
                    FROM product.meego_approvals a WHERE {self._SPACE} AND a.scope = 'space' AND a.withdrawn_at IS NULL""",
                (AUDIT_COST_PER_FILE, *space.key),
            ).fetchone()
        if row is None:
            return "none"
        return "available" if row[0] else "exhausted"

    def listing(self, principal: Principal, space: Space) -> dict:
        """What the space's administrators decide on: the approvals in force and the submissions that wait."""
        self._admits(principal, space)
        with self.product._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(self._APPROVAL + f" WHERE {self._SPACE} AND {_IN_FORCE} ORDER BY a.approved_at DESC, a.id", space.key)
            approvals = [self._public(conn, row) for row in cur.fetchall()]
            direct = direct_points(conn, space)
            waiting = []
            for row in self._waiting(cur, space):
                need = audit_usage_points(row["target_count"])
                key, object_ref = str(row["id"]), row["object_ref"]
                waiting.append(
                    {
                        "submission_id": key,
                        "work_item": work_item_link(self.product.settings, object_ref, row["work_item_name"]),
                        "target_count": row["target_count"],
                        "points": need,
                        "submitted_by": self.product._display_name(conn, space.tenant_id, str(row["submitted_by"])),
                        "submitted_at": row["created_at"].isoformat(),
                        # Which round of the work item this would be, counted as the work item's rounds are numbered.
                        "attempt": row["attempt"],
                        # An approval in force covers it now (it is accepted shortly), or why the ones that name it do not.
                        "covered": covering(conn, space, key, object_ref, need) is not None,
                        "reason": short_of(conn, space, key, object_ref, need),
                    }
                )
        return {"direct_points": direct, "waiting": waiting, "waiting_points": sum(row["points"] for row in waiting), "approvals": approvals}

    @staticmethod
    def _waiting(cur, space: Space) -> list[dict]:
        # A submission whose task was changed afterwards no longer stands for what was prepared.
        cur.execute(
            f"""SELECT s.*, 1 + (SELECT COUNT(*) FROM {work_item_rounds("s.tenant_id", "s.meego_tenant_key", "s.object_ref")}) AS attempt
               FROM product.meego_submissions s JOIN product.audit_drafts d ON d.id = s.draft_id AND d.input_revision = s.input_revision
               WHERE s.tenant_id = %s AND s.plugin_id = %s AND s.meego_tenant_key = %s AND split_part(s.object_ref, '/', 1) = %s AND s.state = 'waiting'
               ORDER BY s.created_at, s.id""",
            space.key,
        )
        return cur.fetchall()

    def covers(self, row: dict) -> bool:
        """Some approval in force has room for this submission's cost now. Accepting it checks again, in the space's turn."""
        space = Space(str(row["tenant_id"]), row["plugin_id"], row["meego_tenant_key"], WorkItemRef.parse(row["object_ref"]).project_key)
        with self.product._conn() as conn:
            return covering(conn, space, str(row["id"]), row["object_ref"], audit_usage_points(row["target_count"])) is not None

    def waiting(self, space: Space) -> list[tuple[dict, Principal]]:
        """The space's waiting submissions with their submitters, oldest first."""
        from product.store.meego_submissions import submitter_of

        found = []
        with self.product._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            for row in self._waiting(cur, space):
                if submitter := submitter_of(conn, row):
                    found.append((row, submitter))
        return found
