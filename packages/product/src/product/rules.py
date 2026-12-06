"""Customer preset rule versions in the product rule table, and file-preparation job kinds."""

from __future__ import annotations

import json
import uuid
from typing import Any

from audit.kinds import PpapDocumentType

FILE_PREPARATION_KINDS = ("file_analysis", "file_validation")


class RuleParseError(ValueError):
    """Public error codes must not contain source text or provider responses."""


def document_types() -> list[str]:
    return [item.get_type_name() for item in PpapDocumentType if item != PpapDocumentType.UNKNOWN]


def normalize_document_type(value: Any) -> str:
    """Known names are canonicalized; new enterprise document types need no seed."""
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 200 or any(ord(char) < 32 for char in value):
        raise ValueError("unknown_rule_type")
    value = value.strip()
    kind = PpapDocumentType.from_string(value)
    if value.casefold() in {"unknown", PpapDocumentType.UNKNOWN.get_type_name().casefold()}:
        raise ValueError("unknown_rule_type")
    return kind.get_type_name() if kind != PpapDocumentType.UNKNOWN else value


def customer_scope(body: dict, case_context: dict | None = None) -> str:
    """An empty customer list is not proof that the user confirmed all customers."""
    if body.get("customers"):
        return "restricted"
    if (case_context or {}).get("customer_scope") == "all":
        return "all"
    try:
        registration = json.loads((case_context or {}).get("registration") or "{}")
        if isinstance(registration, dict) and isinstance(registration.get("scope"), dict) and registration["scope"].get("allCustomers") is True:
            return "all"
    except (TypeError, ValueError):
        pass
    return "unconfirmed"


def latest_rule_versions(rules: list[dict]) -> list[dict]:
    """One newest published version per explicit predecessor chain, not per type."""
    by_id = {rule["id"]: rule for rule in rules}
    newest: dict[Any, dict[Any, Any]] = {}
    for rule in rules:
        root = rule["id"]
        seen = {root}
        while by_id[root].get("predecessor_id") in by_id:
            root = by_id[root]["predecessor_id"]
            if root in seen:
                raise ValueError("invalid_rule_versions")
            seen.add(root)
        previous = newest.get(root)
        if previous is None or (rule.get("created_at") or "", rule["id"]) > (previous.get("created_at") or "", previous["id"]):
            newest[root] = rule
    return sorted(newest.values(), key=lambda rule: (rule.get("type") or "", rule["title"], rule["id"]))


def install_customer_presets(conn, tenant_id: str) -> None:
    """Idempotently publish product-owned inputs into the existing rule table.

    Source revisions create new immutable versions. User uploads cannot replace
    these rows or become their successors through the publication API.
    """
    from audit.presets import customer_presets, preset_rule_body
    from psycopg.types.json import Jsonb

    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("customer-presets:" + tenant_id,))
    existing = conn.execute(
        """SELECT id, body FROM product.rule_versions
           WHERE tenant_id = %s AND body->>'rule_profile' = 'v4'
           ORDER BY created_at DESC, id DESC""",
        (tenant_id,),
    ).fetchall()
    latest: dict[str, tuple[str, dict]] = {}
    for identifier, body in existing:
        latest.setdefault(body.get("preset_key"), (str(identifier), body))
    for preset in customer_presets():
        body = preset_rule_body(preset.customer, preset.entry_id)
        predecessor = latest.get(preset.entry_id)
        if predecessor is not None and predecessor[1] == body:
            continue
        rule_id = str(uuid.uuid4())
        conn.execute(
            """INSERT INTO product.rule_versions (id, tenant_id, title, body, predecessor_id, case_context)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (rule_id, tenant_id, preset.title, Jsonb(body), predecessor[0] if predecessor else None, Jsonb({"origin": "product_preset", "source_path": preset.source_path})),
        )
