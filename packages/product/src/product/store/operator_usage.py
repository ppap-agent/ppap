"""Every enterprise's usage as its own usage page states it over all history, for platform operators (#390).

Each figure comes from the same ledger read and the same file settlement as the enterprise's `/usage` page. An
enterprise is listed when it has current usage records or a legacy trial baseline for this usage item; the caller,
which reads legacy, asks again by name for enterprises it found only in legacy paid records. Nothing here writes.
"""

from __future__ import annotations

from datetime import datetime

from .usage import usage_page

STATES = ("charged", "pending", "processing", "unknown", "trial")
ALL_HISTORY = {"range": "all", "search": "", "settlement": "", "page": 1, "page_size": 10}


def _states() -> dict:
    return {state: {"count": 0, "points": 0} for state in STATES}


def _free(total: int | None, remaining: int | None) -> dict | None:
    return None if total is None or remaining is None else {"total": total, "used": total - remaining}


def operator_usage(store, conn, keys: list[str] | None, as_of: datetime, *, detail: bool) -> dict:
    """Every listed enterprise (`keys` None), or exactly the named ones that this version knows of."""
    settings = store.settings
    item = settings.feishu_ai_item_id.strip()
    current = conn.execute(
        """SELECT t.id::text, t.external_key FROM product.tenants t
           WHERE t.provider = 'feishu'
             AND ((%(keys)s::text[] IS NULL
                   AND (EXISTS (SELECT 1 FROM product.usage_events u WHERE u.tenant_id = t.id)
                        OR EXISTS (SELECT 1 FROM product.trial_cutover_baselines b
                                   WHERE b.provider = t.provider AND b.tenant_key = t.external_key AND b.ai_item_id = %(item)s)))
                  OR t.external_key = ANY(%(keys)s::text[]))
           ORDER BY t.external_key""",
        {"keys": keys, "item": item},
    ).fetchall()
    tenants = [_current_tenant(store, conn, str(row[0]), str(row[1]), item, as_of, detail=detail) for row in current]
    # Enterprises that took legacy trial points but never signed in to this version: nothing current, the trial
    # baseline counted against their own or the shared free points.
    never = conn.execute(
        """SELECT b.tenant_key, b.consumed_points FROM product.trial_cutover_baselines b
           WHERE b.provider = 'feishu' AND b.ai_item_id = %(item)s AND (%(keys)s::text[] IS NULL OR b.tenant_key = ANY(%(keys)s::text[]))
             AND NOT EXISTS (SELECT 1 FROM product.tenants t WHERE t.provider = b.provider AND t.external_key = b.tenant_key)
           ORDER BY b.tenant_key""",
        {"keys": keys, "item": item},
    ).fetchall()
    tenants += [never_signed_in(settings, str(row[0]), int(row[1]), detail=detail) for row in never]
    return {"as_of": as_of.isoformat(), "tenants": tenants}


def never_signed_in(settings, tenant_key: str, trial_baseline: int, *, detail: bool = False) -> dict:
    """An enterprise with nothing current: every state 0, the free points its own or the shared amount."""
    total = settings.trial_quota_points(tenant_key) if settings.feishu_ai_item_id.strip() else None
    used = None if total is None else min(total, max(0, trial_baseline))
    result = {
        "tenant_key": tenant_key,
        "current": False,
        "file_count": 0,
        "points": 0,
        "states": _states(),
        "unattributed_points": 0,
        "channels": {"meego": 0, "other": 0},
        "free": None if total is None else {"total": total, "used": used},
        "legacy_trial_points": max(0, trial_baseline),
    }
    return {**result, "initiators": [], "files": []} if detail else result


def _current_tenant(store, conn, tenant_id: str, tenant_key: str, item: str, as_of: datetime, *, detail: bool) -> dict:
    # Initiators are named as this web app knows them, as the enterprise's own usage page names them.
    ledger = store._usage_ledger(conn, tenant_id, "feishu", store.settings.feishu_app_id or None, tenant_key)
    balance = store._enterprise_points(conn, tenant_id, item)
    free = store._usage_free(balance)
    # Which audit of its document each file was, as the enterprise's own usage page says it.
    archive = {(str(row[0]), str(row[1])): {"document_id": None, "sequence": row[5]} for row in store._archive_rows(conn, tenant_id)} if detail else {}
    page = usage_page(ledger, ALL_HISTORY, {"id": tenant_id, "name": ""}, free, archive, as_of, every_entry=True)
    # A round counts for the Feishu Project entrance when a Feishu Project submission was accepted as it.
    meego = {str(row[0]) for row in conn.execute("SELECT round_id FROM product.meego_submissions WHERE tenant_id = %s AND state = 'accepted' AND round_id IS NOT NULL", (tenant_id,))}
    states = _states()
    for entry in page["entries"]:
        state = states[entry["settlement"]["state"]]
        state["count"] += 1
        state["points"] += entry["points"]
    points = sum(row["consumed_points"] for row in ledger)
    via_meego = sum(row["consumed_points"] for row in ledger if row.get("round_id") and str(row["round_id"]) in meego)
    result = {
        "tenant_key": tenant_key,
        "current": True,
        "file_count": len(page["entries"]),
        "points": points,
        "states": states,
        "unattributed_points": page["unattributed"]["points"],
        "channels": {"meego": via_meego, "other": points - via_meego},
        "free": _free(free["free_total"]["value"], free["free_remaining"]["value"]),
        "legacy_trial_points": balance["baseline"],
    }
    if not detail:
        return result
    initiators: dict[str, dict] = {}
    files = []
    for entry in page["entries"]:
        person = initiators.setdefault(entry["initiator"], {"name": entry["initiator"], "file_count": 0, "points": 0, "states": _states()})
        person["file_count"] += 1
        person["points"] += entry["points"]
        state = person["states"][entry["settlement"]["state"]]
        state["count"] += 1
        state["points"] += entry["points"]
        files.append(
            {
                "usage_id": entry["usage_id"],
                "occurred_at": entry["occurred_at"],
                "debited_at": entry["debited_at"],
                "filename": entry["filename"],
                "audit_sequence": entry["audit_sequence"],
                "initiator": entry["initiator"],
                "points": entry["points"],
                "allocation": entry["allocation"],
                "orders": entry["orders"],
                "order_reason": entry["order_reason"],
                "settlement": entry["settlement"],
                "channel": "meego" if entry["reference"]["round_id"] in meego else "other",
            }
        )
    ordered = sorted(initiators.values(), key=lambda person: (-person["points"], person["name"]))
    return {**result, "initiators": ordered, "files": files}
