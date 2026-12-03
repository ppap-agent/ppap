"""Rulebook revisions as product data.

A revision belongs to one enterprise and names one registered customer, a version and a revision number. Its clauses
are rows of `product.rule_versions`, one per document type, written once and never offered to an audit. The revisions
shipped with the product (`<template_root>/<customer>/rulebook`) are copied in when a member of the enterprise signs in;
later revisions come from the clarification loop or from the offline import, through the same checks. Nothing here
decides which revision audits use.
"""

from __future__ import annotations

import logging
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from psycopg.types.json import Jsonb

from product import checker_wordings, customers, rulebooks
from product.logs import emit

ORIGINS = {"shipped", "local", "clarification"}


def _member(conn, principal) -> None:
    if not conn.execute("SELECT 1 FROM product.memberships WHERE tenant_id=%s AND user_id=%s AND role='member'", (principal.tenant_id, principal.user_id)).fetchone():
        raise KeyError("missing")


def _head(conn, tenant_id: str, customer_id: str, version: str, revision: int):
    return conn.execute(
        """SELECT id, base_version, base_revision, changes, origin, digest, created_at, clarified_at
           FROM product.rulebook_revisions WHERE tenant_id=%s AND customer_id=%s AND version=%s AND revision=%s""",
        (tenant_id, customer_id, version, revision),
    ).fetchone()


def _documents(conn, revision_id) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT body FROM product.rule_versions WHERE rulebook_revision_id=%s ORDER BY (body->>'position')::int", (revision_id,)).fetchall()
    return [{"key": body["type"], "title": body["title"], "clauses": [{"id": rule["id"], "category": rule["category"], "text": rule["rule_to_check"]} for rule in body["rules"]]} for (body,) in rows]


def _insert(conn, tenant_id: str, user_id: str | None, customer_id: str, version: str, revision: int, base: dict | None, documents: list[dict], changes: dict, origin: str) -> str:
    ident = str(uuid.uuid4())
    conn.execute(
        """INSERT INTO product.rulebook_revisions(id, tenant_id, customer_id, version, revision, base_version, base_revision, changes, origin, digest, created_by)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (ident, tenant_id, customer_id, version, revision, base and base["version"], base and base["revision"], Jsonb(changes), origin, rulebooks.digest(documents), user_id),
    )
    for position, document in enumerate(documents):
        body = {
            "kind": "rulebook",
            "type": document["key"],
            "title": document["title"],
            "position": position,
            "rules": [{"id": clause["id"], "category": clause["category"], "rule_to_check": clause["text"]} for clause in document["clauses"]],
        }
        conn.execute(
            "INSERT INTO product.rule_versions(id, tenant_id, title, body, created_by, rulebook_revision_id) VALUES (%s,%s,%s,%s,%s,%s)",
            (str(uuid.uuid4()), tenant_id, document["title"], Jsonb(body), user_id, ident),
        )
    return ident


def ensure_shipped(conn, tenant_id: str, root: Path) -> None:
    """Copy in the revisions shipped with the product that this enterprise does not have yet. A shipped revision that
    no longer matches what was copied is reported and left as copied: a stored revision never changes."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("rulebook-revisions:" + tenant_id,))
    for customer_id in rulebooks.shipped_customers(root):
        for row in rulebooks.list_revisions(root, customer_id):
            found = rulebooks.read_revision(root, customer_id, row["version"], row["revision"])
            if found is None:
                continue
            head = _head(conn, tenant_id, customer_id, row["version"], row["revision"])
            if head is None:
                changes = rulebooks.recorded_changes(found["documents"])
                _insert(conn, tenant_id, None, customer_id, row["version"], row["revision"], found["base"], found["documents"], changes, "shipped")
            elif head[4] == "shipped" and head[5] != rulebooks.digest(found["documents"]):
                emit("rulebook_shipped_revision_differs", level=logging.WARNING, customer_id=customer_id, version=row["version"], revision=row["revision"])


def _summary(head, customer_id: str, version: str, revision: int, documents: list[dict]) -> dict[str, Any]:
    changes = head[3] or {}
    counts = Counter(changes[clause["id"]]["kind"] for document in documents for clause in document["clauses"] if clause["id"] in changes)
    return {
        "id": str(head[0]),
        "customer_id": customer_id,
        "version": version,
        "revision": revision,
        "clause_count": sum(len(document["clauses"]) for document in documents),
        "base": {"version": head[1], "revision": head[2]} if head[1] else None,
        "changes": {kind: counts.get(kind, 0) for kind in ("same", "changed", "new")} if changes else None,
        "origin": head[4],
        "created_at": head[6].isoformat(),
        "clarified": head[7] is not None,
        # Clauses an installed checker program is written against, in this very wording.
        "checker_count": sum(1 for document in documents for clause in document["clauses"] if checker_wordings.has_checker(customer_id, clause["id"], rulebooks.clause_digest(clause["text"]))),
    }


def list_revisions(store, principal, customer_id: str, root: Path) -> dict:
    """Every revision of a customer's rulebook this enterprise has, oldest first."""
    with store._conn() as conn, conn.transaction():
        _member(conn, principal)
        keys = conn.execute("SELECT version, revision FROM product.rulebook_revisions WHERE tenant_id=%s AND customer_id=%s", (principal.tenant_id, customer_id)).fetchall()
        rows = []
        for version, revision in sorted(keys, key=lambda key: (tuple(int(part) for part in key[0][1:].split(".")), key[1])):
            head = _head(conn, principal.tenant_id, customer_id, version, revision)
            rows.append(_summary(head, customer_id, version, revision, _documents(conn, head[0])))
        return {"revisions": rows}


def read_revision(store, principal, customer_id: str, version: str, revision: int, root: Path) -> dict | None:
    """One revision: its clauses by document type, each with how it changed and on what grounds."""
    with store._conn() as conn, conn.transaction():
        _member(conn, principal)
        head = _head(conn, principal.tenant_id, customer_id, version, revision)
        if head is None:
            return None
        documents = _documents(conn, head[0])
        changes = head[3] or {}
        for document in documents:
            for clause in document["clauses"]:
                clause["change"] = changes.get(clause["id"])
                clause["digest"] = rulebooks.clause_digest(clause["text"])
                clause["checker"] = checker_wordings.has_checker(customer_id, clause["id"], clause["digest"])
        return {**_summary(head, customer_id, version, revision, documents), "documents": documents}


def create_revision(store, principal, customer_id: str, payload: Any, root: Path) -> dict:
    """Write one revision, once. The same content again is the revision already written; other content under the same
    name is refused. The questionnaires of earlier revisions stay open: their unanswered cards can still be answered (#375)."""
    with store._conn() as conn, conn.transaction():
        _member(conn, principal)
        version, revision = write_revision(conn, principal, customer_id, payload)
    found = read_revision(store, principal, customer_id, version, revision, root)
    assert found is not None
    return found


def write_revision(conn, principal, customer_id: str, payload: Any) -> tuple[str, int]:
    """`create_revision` inside the caller's transaction; the caller has checked membership."""
    required = {"version", "revision", "base", "documents", "changes", "origin"}
    if not isinstance(payload, dict) or set(payload) != required or customers.find(customer_id) is None:
        raise ValueError("invalid_rulebook_revision")
    version, revision, base, origin = payload["version"], payload["revision"], payload["base"], payload["origin"]
    if not isinstance(version, str) or not rulebooks._VERSION.fullmatch(version) or type(revision) is not int or revision < 0 or origin not in ORIGINS - {"shipped"}:
        raise ValueError("invalid_rulebook_revision")
    if base is not None and (
        not isinstance(base, dict)
        or set(base) != {"version", "revision"}
        or not isinstance(base["version"], str)
        or not rulebooks._VERSION.fullmatch(base["version"])
        or type(base["revision"]) is not int
    ):
        raise ValueError("invalid_rulebook_revision")
    if revision > 0 and base != {"version": version, "revision": revision - 1}:
        raise ValueError("rulebook_revision_base_required")
    documents, changes = payload["documents"], payload["changes"]
    previous = None
    if base is not None:
        previous = _head(conn, principal.tenant_id, customer_id, base["version"], base["revision"])
        if previous is None:
            raise ValueError("rulebook_revision_base_missing")
    problems = rulebooks.revision_problems(documents, changes, _documents(conn, previous[0]) if previous and revision > 0 else None)
    if problems:
        raise ValueError("invalid_rulebook_revision:" + "；".join(problems)[:1000])
    existing = _head(conn, principal.tenant_id, customer_id, version, revision)
    if existing is not None:
        if existing[5] != rulebooks.digest(documents) or (existing[3] or {}) != changes:
            raise ValueError("rulebook_revision_exists")
    else:
        _insert(conn, principal.tenant_id, principal.user_id, customer_id, version, revision, base, documents, changes, origin)
    return version, revision


def clarify(store, principal, customer_id: str, version: str, revision: int, root: Path) -> dict:
    """Record that this revision has no open question left. Deciding that is the caller's; here it is only written, once."""
    with store._conn() as conn, conn.transaction():
        _member(conn, principal)
        mark_clarified(conn, principal, customer_id, version, revision)
    found = read_revision(store, principal, customer_id, version, revision, root)
    assert found is not None
    return found


def mark_clarified(conn, principal, customer_id: str, version: str, revision: int) -> None:
    """Nothing is left to ask on the version: the revision is marked clarified and the version's questionnaires close,
    their answers kept. A card still before the customer, unanswered and not withdrawn, keeps it from closing (#375)."""
    head = _head(conn, principal.tenant_id, customer_id, version, revision)
    if head is None:
        raise KeyError("missing")
    waiting = conn.execute(
        """SELECT q.question_key FROM product.rule_questions q JOIN product.rule_questionnaires n ON n.id = q.questionnaire_id
           WHERE n.tenant_id=%s AND n.customer_id=%s AND n.rulebook_version=%s AND n.rulebook_revision<=%s AND n.closed_at IS NULL
             AND q.withdrawn IS NULL
             AND NOT EXISTS (SELECT 1 FROM product.rule_question_answers a WHERE a.questionnaire_id = q.questionnaire_id AND a.question_key = q.question_key)
           ORDER BY q.question_key LIMIT 5""",
        (principal.tenant_id, customer_id, version, revision),
    ).fetchall()
    if waiting:
        raise ValueError("open_cards_remain:" + "、".join(row[0] for row in waiting))
    conn.execute("UPDATE product.rulebook_revisions SET clarified_at=now() WHERE id=%s AND clarified_at IS NULL", (head[0],))
    conn.execute(
        "UPDATE product.rule_questionnaires SET closed_at=now() WHERE tenant_id=%s AND customer_id=%s AND rulebook_version=%s AND rulebook_revision<=%s AND closed_at IS NULL",
        (principal.tenant_id, customer_id, version, revision),
    )


PLAN_STEPS = ("revision", "withdraw", "cards", "clarified")


def _latest(conn, tenant_id: str, customer_id: str, version: str) -> tuple[str, int]:
    row = conn.execute("SELECT max(revision) FROM product.rulebook_revisions WHERE tenant_id=%s AND customer_id=%s AND version=%s", (tenant_id, customer_id, version)).fetchone()
    if row is None or row[0] is None:
        raise ValueError("plan_step_requires_revision:withdraw")
    return version, row[0]


def apply_plan(store, principal, customer_id: str, payload: Any, root: Path) -> dict:
    """The steps a platform operator checked in one confirmation (#351), in one transaction: all take effect or none.
    Each step needs what comes before it, already written or written earlier in this plan: cards and "clarified" a
    revision that exists. Withdrawing cards (#375) acts on the version's questionnaires, whichever revision asked them.
    Steps left unchecked, and why, are only recorded with the request; they come back as the next plan."""
    from product.store import rule_questionnaires

    if not isinstance(payload, dict) or not set(payload) <= {"steps", "unselected", "reason"} or not isinstance(payload.get("steps"), list) or not payload["steps"]:
        raise ValueError("invalid_rulebook_plan")
    steps = payload["steps"]
    kinds = [step.get("step") if isinstance(step, dict) else None for step in steps]
    if any(kind not in PLAN_STEPS for kind in kinds) or len(set(kinds)) != len(kinds) or kinds != sorted(kinds, key=PLAN_STEPS.index):
        raise ValueError("invalid_rulebook_plan")
    if any(not isinstance(step.get("body"), dict) for step in steps):
        raise ValueError("invalid_rulebook_plan")
    unselected = payload.get("unselected") or []
    if not isinstance(unselected, list) or not set(unselected) <= set(PLAN_STEPS) - set(kinds) or not isinstance(payload.get("reason") or "", str):
        raise ValueError("invalid_rulebook_plan")
    target: tuple[str, int] | None = None
    with store._conn() as conn, conn.transaction():
        _member(conn, principal)
        for step in steps:
            body, kind = step["body"], step["step"]
            try:
                if kind == "revision":
                    target = write_revision(conn, principal, customer_id, body)
                    continue
                if kind == "withdraw":
                    if target is not None and body.get("version") != target[0]:
                        raise ValueError("invalid_rulebook_plan")
                    rule_questionnaires.withdraw_cards(conn, principal, customer_id, body)
                    target = target or _latest(conn, principal.tenant_id, customer_id, body["version"])
                    continue
                at = (body.get("version"), body.get("revision")) if kind != "cards" else ((body.get("rulebook") or {}).get("version"), (body.get("rulebook") or {}).get("revision"))
                if not isinstance(at[0], str) or type(at[1]) is not int or (target is not None and at != target):
                    raise ValueError("invalid_rulebook_plan")
                target = (at[0], at[1])
                if _head(conn, principal.tenant_id, customer_id, *target) is None:
                    raise ValueError(f"plan_step_requires_revision:{kind}")
                if kind == "cards":
                    if body.get("customer_id") != customer_id:
                        raise ValueError("invalid_rulebook_plan")
                    rule_questionnaires.put_cards(conn, principal, body)
                else:
                    if set(body) != {"version", "revision"}:
                        raise ValueError("invalid_rulebook_plan")
                    mark_clarified(conn, principal, customer_id, *target)
            except ValueError as exc:
                code, _, detail = str(exc).partition(":")
                raise ValueError(f"{code}:{kind}" + (f"：{detail}" if detail and not code.startswith("plan_step") else "")) from None
    assert target is not None
    found = read_revision(store, principal, customer_id, target[0], target[1], root)
    return {"done": kinds, "unselected": unselected, "revision": found}
