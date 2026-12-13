"""Operator registration for another installation of an existing plugin. Never accept a payer from an event."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime

import httpx
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from product.meego import MeegoClient, MeegoError, WorkItemRef, audit_only, review_target
from product.settings import MeegoConfigurationInstallation, MeegoReviewPath, Settings


class Registration(MeegoConfigurationInstallation):
    enabled_at: datetime | None = None


def registrations(store, settings: Settings, plugin: str) -> list[Registration]:
    """Disabled rows also shadow static entries. A space must never resolve to two payers."""
    active = {item.project_key: Registration(**item.model_dump()) for item in settings.meego_configuration_installations.get(plugin, ())}
    with store._conn() as conn:
        rows = conn.execute(
            """SELECT project_key, meego_tenant_key, ppap_tenant_key, review_paths, enabled_at, disabled_at
               FROM product.meego_installations WHERE plugin_id=%s""",
            (plugin,),
        ).fetchall()
    for key, tenant, payer, paths, enabled, disabled in rows:
        original = active.pop(key, None)
        if disabled or (original and (original.meego_tenant_key, original.ppap_tenant_key) != (tenant, payer)):
            continue
        active[key] = Registration(project_key=key, meego_tenant_key=tenant, ppap_tenant_key=payer, review_paths=paths, enabled_at=enabled)
    payers: dict[str, set[str]] = {}
    for item in active.values():
        payers.setdefault(item.meego_tenant_key, set()).add(item.ppap_tenant_key)
    return [item for item in active.values() if len(payers[item.meego_tenant_key]) == 1]


def record_removal(store, plugin: str, space: MeegoConfigurationInstallation) -> None:
    """A delayed observation cannot disable a more recent installation."""
    with store._conn() as conn, conn.transaction():
        if getattr(space, "enabled_at", None) is None:
            conn.execute(
                """INSERT INTO product.meego_installations (plugin_id, project_key, meego_tenant_key, ppap_tenant_key, review_paths, disabled_at)
                   VALUES (%s, %s, %s, %s, %s, now()) ON CONFLICT (plugin_id, project_key) DO NOTHING""",
                (plugin, space.project_key, space.meego_tenant_key, space.ppap_tenant_key, Jsonb(space.model_dump(mode="json")["review_paths"])),
            )
            return
        conn.execute(
            """UPDATE product.meego_installations SET disabled_at=now()
               WHERE plugin_id=%s AND project_key=%s AND enabled_at=%s AND disabled_at IS NULL""",
            (plugin, space.project_key, getattr(space, "enabled_at", None)),
        )


def verify(client: MeegoClient, space: MeegoConfigurationInstallation, admin: str, samples: dict) -> None:
    """Provider-owned identity and one actual work item per template version. No changes to Feishu."""
    if not client.settings.tenant_allowed(space.ppap_tenant_key) or not client.plugin_secret:
        raise ValueError("enterprise_not_allowed")
    if not client.installed(space):
        raise ValueError("installation_mismatch")
    client.user(admin, allowed_statuses=("activated",))
    client.administered_space(admin, space.project_key)
    seen = set()
    for path in space.review_paths:
        for version in path.versions:
            name = f"{path.work_item_type_key}/{path.template_id}/{version}"
            if name in seen or not str(samples.get(name, "")).isdigit():
                raise ValueError("ambiguous_or_missing_example")
            seen.add(name)
            item = WorkItemRef(space.project_key, path.work_item_type_key, str(samples[name]))
            flow = client.workflow(admin, item)
            bound = flow and flow.get("review_path") == path and flow["review_binding"][:2] == [path.template_id, version]
            if not bound or not (audit_only(flow) or review_target(flow, path.handin, active=False)):
                raise ValueError("review_path_mismatch")
    if not seen:
        raise ValueError("missing_review_path")


def change(store, settings: Settings, plugin: str, space: MeegoConfigurationInstallation, *, disable: bool) -> str:
    """Serialize registration by plugin. No reassignment, activation by event, or revival of existing approvals."""
    key = (plugin, space.project_key)
    with store._conn() as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("meego-install:" + plugin,))
        static = settings.meego_configuration_installations.get(plugin, ())
        owners = [(x.project_key, x.meego_tenant_key, x.ppap_tenant_key) for x in static]
        owners.extend(conn.execute("SELECT project_key, meego_tenant_key, ppap_tenant_key FROM product.meego_installations WHERE plugin_id=%s", (plugin,)).fetchall())
        if any((project == space.project_key and tenant != space.meego_tenant_key) or (tenant == space.meego_tenant_key and payer != space.ppap_tenant_key) for project, tenant, payer in owners):
            raise ValueError("installation_conflict")
        old = conn.execute("SELECT review_paths, disabled_at FROM product.meego_installations WHERE plugin_id=%s AND project_key=%s", key).fetchone()
        original = next((x for x in static if x.project_key == space.project_key), None)
        paths = space.model_dump(mode="json")["review_paths"]
        for route in paths:
            route["versions"].sort()
        if disable:
            if old and old[1]:
                return "disabled"
            if old:
                paths = old[0]
            elif original:
                paths = original.model_dump(mode="json")["review_paths"]
            else:
                raise ValueError("installation_missing")
        else:
            if old and not old[1]:
                if [MeegoReviewPath.model_validate(path) for path in old[0]] != space.review_paths:
                    raise ValueError("active_binding_conflict")
                return "active"
            if not old and original:
                if original != space:
                    raise ValueError("active_binding_conflict")
                return "active"
            if conn.execute(
                """SELECT 1 FROM product.meego_approvals WHERE plugin_id=%s AND project_key=%s
                                  AND withdrawn_at IS NULL LIMIT 1""",
                key,
            ).fetchone():
                raise ValueError("prior_approvals_present")
        conn.execute(
            """INSERT INTO product.meego_installations (plugin_id,project_key,meego_tenant_key,ppap_tenant_key,review_paths,disabled_at)
                         VALUES (%s,%s,%s,%s,%s,CASE WHEN %s THEN now() END)
                         ON CONFLICT (plugin_id,project_key) DO UPDATE SET review_paths=excluded.review_paths,disabled_at=excluded.disabled_at,
                         enabled_at=CASE WHEN excluded.disabled_at IS NULL THEN now() ELSE product.meego_installations.enabled_at END""",
            (*key, space.meego_tenant_key, space.ppap_tenant_key, Jsonb(paths), disable),
        )
    return "disabled" if disable else "active"


def main() -> int:
    from product.composition import build_product_store
    from product.settings import load_settings

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("verify", "enable", "disable"))
    args = parser.parse_args()
    settings = load_settings()
    store = build_product_store(settings, role="api")
    try:
        request = json.load(sys.stdin)
        plugin = request["plugin_id"]
        space = MeegoConfigurationInstallation.model_validate(request["installation"])
        if not plugin or not settings.meego_plugin_secret_for(plugin):
            raise ValueError("unknown_plugin")
        if args.action != "disable":
            with httpx.Client() as http:
                client = MeegoClient(http, settings, plugin_id=plugin, installations=lambda: [space])
                verify(client, space, request["admin"], request["samples"])
        result = "verified" if args.action == "verify" else change(store, settings, plugin, space, disable=args.action == "disable")
    except (ValidationError, KeyError, TypeError, json.JSONDecodeError):
        print("invalid_registration", file=sys.stderr)
        return 1
    except (ValueError, MeegoError) as exc:
        print(exc.code if isinstance(exc, MeegoError) else str(exc), file=sys.stderr)
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
