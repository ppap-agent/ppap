"""The reviews of handed-in rounds of Feishu Project work items, as kept (ADR 0003): ``product.meego_reviews``.

A round is reviewed once: one row a round, with the stance on every item (``product.meego_review.validate``), the
decision, and a receipt for every step carried out in Feishu Project in the reviewer's name, so a step that landed is
never sent again. The row is 'writing' while its steps are carried out. It ends 'done' (approved or conditional, and
the reviewer's node completed) or 'returned' (rejected, and the hand-in node rolled back); 'node_pending' when all
was written but the reviewer's node could not be completed, so asking again only completes it; 'failed' when the
rollback was refused, and then the next request writes the review anew in the same row.

Every function takes the caller's connection: the route holds the work item's lock and decides what is one
transaction. Rows are read by round, never by the request's id, which changes when a failed review is given again.
"""

from __future__ import annotations

from datetime import datetime

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from product.meego import node as flow_node
from product.meego import node_time, personal_signature, review_target, same_node_visit, sources_visible
from product.meego_review import returned_items
from product.meego_writeback import DONE
from product.store.meego_writebacks import kept_materials

# A review in one of these states is being carried out: a new request only goes on with it.
IN_HAND = frozenset({"writing", "node_pending"})
# What ``close`` sets, and which of them end the review.
STATES = frozenset({"node_pending", "done", "returned", "failed"})
ENDED = frozenset({"done", "returned", "failed"})

_COLUMNS = """id::text AS id, tenant_id::text AS tenant_id, round_id::text AS round_id, object_ref, node_key,
              reviewer_user_id::text AS reviewer_user_id, reviewer_key, decision, items, category, deadline::text AS deadline,
              state, reason_code, steps, created_at, closed_at"""
# The round that speaks for a work item: the latest one accepted from it.
_LATEST_ROUND = """SELECT s.round_id FROM product.meego_submissions s JOIN product.audit_rounds r ON r.id = s.round_id
                   WHERE s.tenant_id = %s AND s.object_ref = %s AND s.state = 'accepted'
                   ORDER BY r.created_at DESC, r.id DESC LIMIT 1"""


def _one(conn, query: str, params: tuple) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(query, params)
        return cur.fetchone()


def input_files(conn, tenant_id: str, round_id: str) -> dict[str, list[str]]:
    """Only the names and roles of the frozen files, after the route has checked the reviewer's access."""
    rows = conn.execute(
        """SELECT i.role, f.original_filename FROM product.round_inputs i
           JOIN product.file_versions f ON f.id = i.file_version_id
           JOIN product.audit_rounds r ON r.id = i.round_id
           WHERE r.tenant_id = %s AND r.id = %s ORDER BY f.original_filename, f.id""",
        (tenant_id, round_id),
    ).fetchall()
    return {"audited": [name for role, name in rows if role == "target"], "references": [name for role, name in rows if role == "reference"]}


def read(conn, tenant_id: str, round_id: str, *, lock: bool = False) -> dict | None:
    """The review of a round, or None when it has none: ``id`` (the request that gave it), ``round_id``,
    ``object_ref``, ``node_key`` (the reviewer's node), ``reviewer_user_id``, ``reviewer_key``, ``decision``,
    ``items``, ``category``, ``deadline`` (``YYYY-MM-DD`` or None), ``state``, ``reason_code``, ``steps`` and when it
    was given and ended."""
    return _one(conn, f"SELECT {_COLUMNS} FROM product.meego_reviews WHERE tenant_id = %s AND round_id = %s" + (" FOR UPDATE" if lock else ""), (tenant_id, round_id))


def open(
    conn,
    *,
    review_id: str,
    tenant_id: str,
    round_id: str,
    object_ref: str,
    node_key: str,
    node_began_at: datetime | None,
    expects_signature: bool,
    reviewer_user_id: str,
    reviewer_key: str,
    content: dict,
    destinations: dict,
    binding: list,
) -> tuple[dict, bool]:
    """Keep the review a request asks for (``meego_review.validate``'s result) as the round's one review, 'writing'.

    Returned: the round's review as it now stands, and whether it is this request's. A round with no review takes
    this one. A review being carried out ('writing', 'node_pending') or ended ('done', 'returned') stays as it is
    and is returned with False: the request's content is not read, and the caller goes on with what is left of it
    or answers what became of it. A 'failed' review is written anew in its row, under this request's id, with no
    receipts. A request id that already names another round's review is refused (``invalid_review_request``).
    """
    steps: dict[str, dict] = {"target": {"fields": destinations, "binding": binding}}
    if node_began_at:
        steps["node"] = {"state": "bound" if content["decision"] == "rejected" else "pending", "began_at": node_began_at.isoformat()}
        if expects_signature and content["decision"] != "rejected":
            steps["personal_confirmation"] = {"state": "pending"}
    values = (tenant_id, round_id, object_ref, node_key, reviewer_user_id, reviewer_key, content["decision"], Jsonb(content["items"]), content.get("category"), content.get("deadline"), Jsonb(steps))
    named = conn.execute("SELECT round_id::text FROM product.meego_reviews WHERE id = %s", (review_id,)).fetchone()
    if named is not None and named[0] != str(round_id):
        raise ValueError("invalid_review_request")
    created = _one(
        conn,
        f"""INSERT INTO product.meego_reviews
            (id, tenant_id, round_id, object_ref, node_key, reviewer_user_id, reviewer_key, decision, items, category, deadline, steps, state)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'writing')
            ON CONFLICT (round_id) DO NOTHING RETURNING {_COLUMNS}""",
        (review_id, *values),
    )
    if created is not None:
        return created, True
    existing = read(conn, tenant_id, round_id, lock=True)
    if existing is None:
        # The round's review belongs to another enterprise: not this caller's to see or replace.
        raise KeyError("missing")
    if existing["state"] != "failed":
        return existing, False
    rewritten = _one(
        conn,
        f"""UPDATE product.meego_reviews
            SET id = %s, object_ref = %s, node_key = %s, reviewer_user_id = %s, reviewer_key = %s, decision = %s, items = %s, category = %s, deadline = %s,
                steps = %s, state = 'writing', reason_code = NULL, created_at = now(), closed_at = NULL
            WHERE tenant_id = %s AND round_id = %s AND state = 'failed' RETURNING {_COLUMNS}""",
        (review_id, *values[2:], tenant_id, round_id),
    )
    assert rewritten is not None  # The row is locked and was 'failed' a statement ago.
    return rewritten, True


def note(conn, round_id: str, step: str, receipt: dict) -> None:
    """Record what became of one step of the round's review (``product.meego_writeback.Steps``'s receipts), over what
    was recorded for it before."""
    conn.execute("UPDATE product.meego_reviews SET steps = steps || jsonb_build_object(%s::text, %s::jsonb) WHERE round_id = %s", (step, Jsonb(receipt), round_id))


def close(conn, round_id: str, state: str, reason: str | None = None) -> None:
    """Say what became of the round's review: 'done', 'returned' or 'failed', which end it, or 'node_pending', which
    leaves the reviewer's node to be completed. ``reason`` is the code of why it is not 'done' or 'returned'."""
    if state not in STATES:
        raise ValueError("invalid_review_state")
    conn.execute(
        "UPDATE product.meego_reviews SET state = %s, reason_code = %s, closed_at = CASE WHEN %s THEN now() END WHERE round_id = %s",
        (state, reason, state in ENDED, round_id),
    )


def visit_status(handed: dict | None, flow: dict | None) -> str | None:
    """What the saved approval means for the current native node, without changing the historical decision."""
    if not handed or handed["review_state"] not in {"writing", "node_pending", "done"} or handed["review_decision"] == "rejected":
        return None
    node = flow_node(flow, handed["review_node_key"])
    if not node:
        return "visit_unverified"
    if handed.get("review_binding") and (handed["review_binding"] != (flow or {}).get("review_binding") or review_target(flow, handed["node_key"], active=False) is not node):
        return "completion_unverified" if node["state"] == "done" else "visit_unverified"
    began = node_time(handed["review_began_at"])
    finished = node_time(handed["review_finished_at"])
    if node["state"] == "done":
        # Older completed receipts kept the native finish only. It must still identify this exact completion.
        if (
            handed["review_state"] == "done"
            and finished
            and finished >= handed["review_created_at"]
            and node["finished_at"] == finished
            and (node["began_at"] is None or node["began_at"] <= finished)
            and (handed["review_began_at"] is None or same_node_visit(node, handed["review_began_at"]))
        ):
            return None
        return "completion_unverified"
    prior = finished or began
    if node["state"] == "ongoing" and prior and node["began_at"] and node["began_at"] > prior:
        return "review_reopened"
    if node["state"] != "ongoing" or handed["review_state"] == "done" or not began or node["began_at"] != began:
        return "visit_unverified"
    return None


def observe_node(conn, row: dict, node: dict | None) -> str | None:
    """Reconcile the signed decision, the reviewer's native signature and the node's progress under the item lock."""
    if not node or node["state"] not in {"ongoing", "done"} or node["key"] != row["node_key"] or row["decision"] not in {"approved", "conditional"} or row["state"] not in IN_HAND:
        return None
    steps = row["steps"] or {}
    attempt = steps.get("node") or {}
    if not same_node_visit(node, attempt.get("began_at")) or attempt.get("state") not in {"pending", "attempting", "refused", "unknown"}:
        return None
    needed = ("fields", "checks", "upload") if row["decision"] == "conditional" else ("fields", "checks")
    if not all((steps.get(step) or {}).get("state") in DONE for step in needed):
        return None

    kept = steps.get("personal_confirmation")
    signed = personal_signature(node, row["reviewer_key"], row["created_at"], kept)
    if attempt.get("state") == "pending" and not (signed and signed["state"] == "observed"):
        return None
    if signed is not None:
        if signed["state"] == "observed" and signed != kept:
            note(conn, row["round_id"], "personal_confirmation", signed)
        elif kept is None:
            note(conn, row["round_id"], "personal_confirmation", {"state": "pending"})
        if signed["state"] == "unverified" or (node["state"] == "done" and signed["state"] != "observed"):
            return "completion_unverified" if node["state"] == "done" else "signature_unverified"
        if signed["state"] == "observed" and node["state"] == "ongoing":
            return "awaiting_node"

    began, finished = node["began_at"], node["finished_at"]
    if node["state"] != "done" or not began or not finished or finished < max(began, row["created_at"]):
        return None
    note(conn, row["round_id"], "observed_completion", {"state": "observed", "began_at": began.isoformat(), "at": finished.isoformat()})
    close(conn, row["round_id"], "done")
    return "done"


def latest(conn, tenant_id: str, object_ref: str) -> dict | None:
    """The review of the work item's latest round, as the summary shows it: ``{"round_id", "decision", "state",
    "reason_code"}``; None when that round has no review."""
    return _one(
        conn,
        f"SELECT round_id::text AS round_id, decision, state, reason_code FROM product.meego_reviews WHERE tenant_id = %s AND round_id = ({_LATEST_ROUND})",
        (tenant_id, tenant_id, object_ref),
    )


def returned(conn, tenant_id: str, object_ref: str, round_id: str) -> list[dict] | None:
    """What the supplier is shown when the work item's latest round was returned by its reviewer: the field, the file
    and the reviewer's words of each rejected item (``meego_review.returned_items``). None when the latest round was
    not returned through a review: an earlier round's rejection says nothing about the files handed in since."""
    row = conn.execute(
        "SELECT items FROM product.meego_reviews WHERE tenant_id = %s AND object_ref = %s AND state = 'returned' AND round_id = %s",
        (tenant_id, object_ref, round_id),
    ).fetchone()
    return returned_items(row[0]) if row else None


def previous_rejected(conn, tenant_id: str, object_ref: str, reviewer_key: str, visible: set[tuple[str, str]], *, before_round: str) -> list[dict]:
    """What this reviewer rejected the last time the work item was returned: ``[{"text", "words"}]``, as they were.

    The last review that returned the work item before ``before_round`` (the round now under
    review), when this reviewer gave it; another reviewer's is not shown as theirs. Nothing is inferred about
    whether an item was fixed since, and no stance is carried into the round now under review (ADR 0003, ruling 9).
    """
    row = conn.execute(
        """SELECT v.reviewer_key, v.items, v.round_id::text FROM product.meego_reviews v
           JOIN product.audit_rounds r ON r.id = v.round_id
           WHERE v.tenant_id = %s AND v.object_ref = %s AND v.state = 'returned'
             AND (r.created_at, r.id) < (SELECT created_at, id FROM product.audit_rounds WHERE id = %s)
           ORDER BY r.created_at DESC, r.id DESC LIMIT 1""",
        (tenant_id, object_ref, before_round),
    ).fetchone()
    if row is None or row[0] != reviewer_key or not sources_visible(kept_materials(conn, row[2]), visible):
        return []
    return [{"text": item.get("text") or "", "words": item.get("words") or ""} for item in row[1] if item.get("stance") == "rejected"]
