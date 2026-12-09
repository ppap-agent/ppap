"""A finished round is written back to its Feishu Project work item by the server (#388).

Nobody has to open the work item: the Worker that finishes a round queues the writeback, and the API process, which
holds the plugin's credentials, carries it out. Feishu Project accepts a write only in a person's name and checks that
person's own rights, so the server borrows one: first whoever answers for the round's spending (the approver of the
approval it was accepted under, else the person who started it), then the enterprise's other people connected through
the same plugin. Which of them could write is recorded with the result.
"""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID, uuid5

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from product.identity import PROVIDER_FEISHU, Principal

KIND = "meego_writeback"
# Everyone failing at once is more likely Feishu Project than each person's rights: it is tried again a few times
# before the writeback waits for a person of the enterprise to open the work item.
RETRIES = 4
MAX_WRITERS = 8
_FOREVER = "infinity"


def queue(conn, tenant_id: str, round_id: str) -> None:
    """In the transaction that finishes the round: one writeback per round that came from a work item.

    Whether the server writes in that space at all is the API's to say when it takes the writeback up: it holds the
    installations and their credentials, the Worker that finishes the round does not.
    """
    row = conn.execute("SELECT object_ref FROM product.round_writeback_targets WHERE round_id = %s AND provider = 'meego' AND object_kind = 'work_item'", (round_id,)).fetchone()
    if row is None:
        return
    conn.execute(
        """INSERT INTO engine.jobs (id, tenant_id, kind, payload, status, result)
           VALUES (%s, %s, %s, %s, 'queued', '{"state":"queued","reason":null}'::jsonb) ON CONFLICT DO NOTHING""",
        (str(uuid5(UUID(round_id), KIND)), tenant_id, KIND, Jsonb({"round_id": round_id, "object_ref": row[0]})),
    )


def claim(store, worker_ident: str) -> dict | None:
    """One due writeback. One whose process was lost is taken again: every step reads the work item before it writes."""
    with store._conn() as conn, conn.transaction():
        row = conn.execute(
            f"""SELECT id, tenant_id, payload, attempt FROM engine.jobs WHERE kind = '{KIND}' AND status IN ('queued', 'leased')
               AND (lease_until IS NULL OR lease_until < now()) ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT 1""",
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            """UPDATE engine.jobs SET status = 'leased', attempt = attempt + 1, lease_owner = %s, lease_until = now() + interval '15 minutes',
               result = '{"state":"writing","reason":null}'::jsonb, updated_at = now() WHERE id = %s""",
            (worker_ident, row[0]),
        )
        return {"id": str(row[0]), "tenant_id": str(row[1]), "worker": worker_ident, "attempt": row[3] + 1, **row[2]}


def finish(store, claimed: dict, result: dict) -> None:
    """Record how the writeback ended and as whom it wrote. What could not be written waits; nothing is sent twice blindly."""
    state = result["state"]
    status = {"written": "succeeded", "not_writable": "cancelled"}.get(state, "queued")
    lease: timedelta | str | None = None
    payload: dict = {}
    if state == "retry":
        # Another writer holds the work item.
        lease = timedelta(seconds=30)
    elif status == "queued" and claimed["attempt"] <= RETRIES and not result.get("partial"):
        # Nobody could write, or an outcome is not known. Taken up again later, every step reads the work item
        # before it writes, so what did land is found and not sent again.
        lease = timedelta(minutes=2 ** claimed["attempt"])
    elif status == "queued":
        # Still not written: the next person of the enterprise to open the work item sets it off again, as them.
        lease = _FOREVER
        payload = {"preferred": None}
    with store._conn() as conn, conn.transaction():
        conn.execute(
            f"""UPDATE engine.jobs SET status = %s, result = %s, payload = payload || %s, lease_owner = NULL, updated_at = now(),
               lease_until = {"'infinity'" if lease == _FOREVER else "now() + %s" if lease else "NULL"}
               WHERE id = %s AND kind = '{KIND}' AND lease_owner = %s AND status = 'leased'""",
            (status, Jsonb(result), Jsonb(payload), *([lease] if lease and lease != _FOREVER else []), claimed["id"], claimed["worker"]),
        )


def nudge(store, principal: Principal, object_ref: str) -> bool:
    """A person of the enterprise opened the work item: a writeback that waited for someone who can write is tried as them first."""
    if principal.provider != PROVIDER_FEISHU:
        return False
    with store._conn() as conn, conn.transaction():
        row = conn.execute(
            f"""UPDATE engine.jobs SET lease_until = NULL, payload = payload || %s, updated_at = now()
               WHERE tenant_id = %s AND kind = '{KIND}' AND payload->>'object_ref' = %s AND status = 'queued' AND lease_until = 'infinity' RETURNING id""",
            (Jsonb({"preferred": principal.user_id}), principal.tenant_id, object_ref),
        ).fetchone()
    return row is not None


def plan(store, tenant_id: str, round_id: str, preferred: str | None = None) -> dict | None:
    """The round's task and parties, and the people whose name the server may write in, in the order to try them."""
    with store._conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """SELECT r.source_draft_id, r.created_by, s.plugin_id, s.meego_tenant_key, s.submitted_by, a.approved_by
               FROM product.audit_rounds r
               LEFT JOIN product.meego_submissions s ON s.round_id = r.id AND s.state = 'accepted'
               LEFT JOIN product.meego_approvals a ON a.id = s.approval_id
               WHERE r.id = %s AND r.tenant_id = %s AND r.source_draft_id IS NOT NULL""",
            (round_id, tenant_id),
        )
        head = cur.fetchone()
        if head is None:
            return None
        approver = str(head["approved_by"]) if head["approved_by"] else None
        starter = str(head["created_by"])
        # Whoever answers for the round's spending comes first, even if they have since disconnected: approving
        # (or starting it themselves) covered writing its result back. Everyone else must be connected now.
        cur.execute(
            """SELECT DISTINCT ON (b.user_id, b.plugin_id) b.user_id, b.plugin_id, b.meego_tenant_key, b.user_key, b.revoked_at,
                      i.provider, i.app_id, i.tenant_key, i.subject, i.display_name, m.role
               FROM product.meego_bindings b
               JOIN product.tenants t ON t.id = b.tenant_id
               JOIN product.memberships m ON m.tenant_id = b.tenant_id AND m.user_id = b.user_id
               JOIN product.identities i ON i.user_id = b.user_id AND i.provider = t.provider AND i.tenant_key = t.external_key AND i.provider = %s
               WHERE b.tenant_id = %s AND b.provider_authorization_id IS NOT NULL
                 AND (%s::text IS NULL OR (b.plugin_id, b.meego_tenant_key) = (%s, %s))
                 AND (b.revoked_at IS NULL OR b.user_id = %s)
               ORDER BY b.user_id, b.plugin_id, b.revoked_at DESC NULLS FIRST, b.created_at DESC""",
            (PROVIDER_FEISHU, tenant_id, head["plugin_id"], head["plugin_id"], head["meego_tenant_key"], approver or starter),
        )
        first = [preferred, approver or starter]
        people = sorted(cur.fetchall(), key=lambda row: (first.index(str(row["user_id"])) if str(row["user_id"]) in first else len(first), row["revoked_at"] is not None, str(row["user_id"])))
        writers = [
            {
                "plugin_id": row["plugin_id"],
                "user_key": row["user_key"],
                "principal": Principal(str(row["user_id"]), tenant_id, row["provider"], row["app_id"], row["tenant_key"], row["subject"], row["role"], row["display_name"] or ""),
            }
            for row in people[:MAX_WRITERS]
        ]
        return {
            "task_id": str(head["source_draft_id"]),
            # Named in the comment so a reader does not take the writer for the author.
            "submitter": store._display_name(conn, tenant_id, str(head["submitted_by"] or head["created_by"])),
            "approver": store._display_name(conn, tenant_id, approver) if approver else None,
            "writers": writers,
        }
