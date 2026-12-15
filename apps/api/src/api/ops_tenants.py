"""Enterprises in the back office (`/ops`, #430): each enterprise's entrances, settings and Feishu Project spaces, and
one timeline of what operators changed.

Reads are for platform operators on their own web sign-in, as for usage; they lift enterprise isolation for these
reads alone. Registering and disabling a space are signing moments, as for the configuration. Admission and an
enterprise's own free points are changed through `/ops/config`; an enterprise's own model through `/ops/tenant-models`.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from product import meego_spaces
from product import runtime_config as rc
from product.db import connect
from product.logs import emit
from product.meego import MeegoClient, MeegoError
from product.meego_configuration import MeegoConfiguration
from product.settings import MeegoConfigurationInstallation, Settings
from pydantic import BaseModel, ConfigDict, Field

from api import web_contract as wc
from api.ops import TENANT_KEY, TenantNames, operator_refusal
from api.signing import RECENT_SIGN_IN, signing

NAMES_SECONDS = 600
KEY = r"^[A-Za-z0-9_.:-]{1,128}$"


class SpaceRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_key: str = Field(pattern=KEY)
    plugin_id: str = Field(pattern=KEY)
    project_key: str = Field(pattern=KEY)
    # Empty: any type, chosen by the space's administrators in the plugin.
    work_item_type_keys: list[str] = Field(default_factory=list, max_length=50)


class SpaceDisabling(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plugin_id: str = Field(pattern=KEY)
    project_key: str = Field(pattern=KEY)


SPACE_STATUS = {
    "space_already_registered": 409,
    "installation_conflict": 409,
    "prior_approvals_present": 409,
    "space_work_unfinished": 409,
    "space_not_registered": 404,
    "space_not_found": 404,
    "space_admin_not_found": 409,
    "enterprise_not_allowed": 409,
    "installation_mismatch": 409,
    "invalid_work_item_type": 422,
    "unknown_plugin": 404,
}


def _refuse(code: str, status: int | None = None, **detail: Any) -> JSONResponse:
    return JSONResponse({"error": code, **detail}, status_code=status or SPACE_STATUS.get(code, 422))


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def admitted_keys(values: dict) -> list[str] | None:
    """The admitted enterprises a revision names; None when it names none."""
    if rc.ALLOWLIST not in values:
        return None
    return [part.strip() for part in values[rc.ALLOWLIST].split(",") if part.strip()]


def overrides(values: dict) -> dict[str, int]:
    try:
        found = json.loads(values.get(rc.OVERRIDES) or "{}")
    except ValueError:
        return {}
    return {str(key): int(value) for key, value in found.items()} if isinstance(found, dict) else {}


class OpsTenants:
    def __init__(self, store: Any, settings: Settings, names: TenantNames, http: httpx.Client):
        self.store, self.settings, self.names, self.http = store, settings, names, http

    def conn(self):
        return connect(self.settings, "api")

    def client(self, plugin: str) -> MeegoClient:
        return MeegoClient(
            self.http,
            self.settings,
            plugin_id=plugin,
            installations=lambda: meego_spaces.registrations(self.store, plugin),
            on_removed=lambda space: meego_spaces.record_removal(self.store, plugin, space),
        )

    # --- names and settings ------------------------------------------------------------------------------------------

    def admitted(self, values: dict, key: str) -> bool:
        listed = admitted_keys(values)
        return (self.settings.profile != "production") if not listed else key in listed

    def settings_by_tenant(self, conn) -> dict[str, dict]:
        """Every enterprise with a setting of its own, with what is set."""
        found = rc.current(conn)
        values = found.values if found else {}
        own = overrides(values)
        models = {row[0] for row in conn.execute("SELECT t.external_key FROM product.tenant_model_credentials c JOIN product.tenants t ON t.id = c.tenant_id WHERE t.provider = 'feishu'").fetchall()}
        spaces = dict(conn.execute("SELECT ppap_tenant_key, count(*) FROM product.meego_spaces WHERE disabled_at IS NULL GROUP BY ppap_tenant_key").fetchall())
        keys = set(admitted_keys(values) or []) | set(own) | models | set(spaces)
        return {key: self.summary(values, key, own, models, spaces) for key in keys}

    def summary(self, values: dict, key: str, own: dict[str, int], models: set[str], spaces: dict[str, int]) -> dict:
        return {"admitted": self.admitted(values, key), "quota_points": own.get(key), "own_model": key in models, "spaces": int(spaces.get(key, 0))}

    def access_requests(self, conn) -> list[dict]:
        """Enterprises whose Feishu sign-in was refused and that are still not admitted."""
        found = rc.current(conn)
        values = found.values if found else {}
        rows = conn.execute("SELECT tenant_key, attempts, last_at FROM product.tenant_access_denials ORDER BY last_at DESC").fetchall()
        waiting = [row for row in rows if not self.admitted(values, row[0])]
        names = self.names([row[0] for row in waiting])
        return [{"tenant_key": row[0], "name": names.get(row[0]), "attempts": int(row[1]), "last_at": row[2].isoformat()} for row in waiting]

    # --- one enterprise ----------------------------------------------------------------------------------------------

    def tenant(self, key: str) -> dict:
        with self.conn() as conn:
            found = rc.current(conn)
            values = found.values if found else {}
            own = overrides(values)
            tenant_id = conn.execute("SELECT id FROM product.tenants WHERE provider = 'feishu' AND external_key = %s", (key,)).fetchone()
            models = {key} if tenant_id and conn.execute("SELECT 1 FROM product.tenant_model_credentials WHERE tenant_id = %s", (tenant_id[0],)).fetchone() else set()
            spaces = dict(conn.execute("SELECT ppap_tenant_key, count(*) FROM product.meego_spaces WHERE disabled_at IS NULL AND ppap_tenant_key = %s GROUP BY 1", (key,)).fetchall())
            unfinished = self.unfinished(conn, key, str(tenant_id[0]) if tenant_id else None)
            item = self.settings.feishu_ai_item_id.strip()
            # Free points it used so far, the way its usage page counts them; unknown without the usage item.
            free_used = (self.store._trial_ledger_consumed(conn, str(tenant_id[0]), item) if tenant_id else 0) if item else None
            name = self.names([key]).get(key)
            space_names = [
                row[0]
                for row in conn.execute(
                    "SELECT project_name FROM product.meego_spaces WHERE ppap_tenant_key = %s AND disabled_at IS NULL AND project_name IS NOT NULL ORDER BY project_name", (key,)
                ).fetchall()
            ]
        operators = {tenant for tenant, _ in self.settings.fallback_operator_identities()} | {identity.split(":", 1)[0] for identity in rc.operator_identities(values.get(rc.OPERATORS, ""))}
        return {
            "tenant_key": key,
            "name": name,
            "hint": self.names.hints({key: name}).get(key),
            # Named after its spaces when no enterprise name is found.
            "space_names": space_names,
            "revision": found.id if found else None,
            **self.summary(values, key, own, models, spaces),
            "shared_quota_points": self.settings.feishu_free_trial_quota_points,
            "free_used": free_used,
            "operators_enterprise": key in operators,
            "unfinished": unfinished,
        }

    @staticmethod
    def unfinished(conn, key: str, tenant_id: str | None) -> dict:
        """What closing an enterprise would end: its accepted work, Feishu Project submissions and writebacks, notices."""
        if tenant_id is None:
            return {"work": 0, "submissions": 0, "writebacks": 0, "notifications": 0}
        submissions = conn.execute("SELECT count(*) FROM product.meego_submissions WHERE tenant_id = %s AND state IN ('preparing', 'waiting')", (tenant_id,)).fetchone()[0]
        jobs = dict(
            conn.execute(
                "SELECT kind, count(*) FROM engine.jobs WHERE tenant_id = %s AND kind IN ('meego_writeback', 'feishu_notification') AND status IN ('queued', 'leased') GROUP BY kind",
                (tenant_id,),
            ).fetchall()
        )
        return {
            "work": rc.unfinished_work(conn, tenant_id),
            "submissions": int(submissions),
            "writebacks": int(jobs.get("meego_writeback", 0)),
            "notifications": int(jobs.get("feishu_notification", 0)),
        }

    def entries(self, key: str) -> dict:
        """Who reaches PPAP for this enterprise: Feishu app sign-ins by channel, and its Feishu Project spaces and members."""
        with self.conn() as conn:
            people = conn.execute(
                """SELECT i.display_name, i.created_at,
                          (SELECT max(s.created_at) FROM product.sessions s JOIN product.tenants t ON t.id = s.tenant_id
                            WHERE s.user_id = i.user_id AND t.provider = 'feishu' AND t.external_key = i.tenant_key AND s.channel = 'web'),
                          (SELECT max(s.created_at) FROM product.sessions s JOIN product.tenants t ON t.id = s.tenant_id
                            WHERE s.user_id = i.user_id AND t.provider = 'feishu' AND t.external_key = i.tenant_key AND s.channel = 'docs'),
                          (SELECT max(GREATEST(g.created_at, COALESCE((SELECT max(k.used_at) FROM product.mcp_tokens k WHERE k.grant_id = g.id AND k.kind = 'refresh'), g.created_at)))
                             FROM product.mcp_grants g WHERE g.user_id = i.user_id AND g.provider = 'feishu' AND g.app_id = i.app_id AND g.subject = i.subject),
                          LEAST(
                            (SELECT min(s.created_at) FROM product.sessions s JOIN product.tenants t ON t.id = s.tenant_id
                              WHERE s.user_id = i.user_id AND t.provider = 'feishu' AND t.external_key = i.tenant_key AND s.channel IN ('web', 'docs')),
                            (SELECT min(g.created_at) FROM product.mcp_grants g WHERE g.user_id = i.user_id AND g.provider = 'feishu' AND g.app_id = i.app_id AND g.subject = i.subject))
                   FROM product.identities i WHERE i.provider = 'feishu' AND i.app_id = %s AND i.tenant_key = %s
                   ORDER BY i.created_at""",
                (self.settings.feishu_app_id, key),
            ).fetchall()
            spaces = meego_spaces.spaces(conn, key)
            members = conn.execute(
                """SELECT b.meego_name, min(b.created_at), max(s.created_at), b.plugin_id, b.meego_tenant_key
                   FROM product.meego_bindings b JOIN product.tenants t ON t.id = b.tenant_id
                   LEFT JOIN product.sessions s ON s.meego_binding_id = b.id
                   WHERE t.provider = 'feishu' AND t.external_key = %s AND b.revoked_at IS NULL
                   GROUP BY b.plugin_id, b.meego_tenant_key, b.user_key, b.meego_name ORDER BY min(b.created_at)""",
                (key,),
            ).fetchall()
        feishu = []
        for name, first, web, docs, mcp, earliest in people:
            channels = {"web": web, "docs": docs, "mcp": mcp}
            used = [channel for channel, at in channels.items() if at]
            latest = max((at for at in channels.values() if at), default=None)
            # The identity is made at the first sign-in; a sign-in kept from before it (an identity made later) is the
            # first, and with no sign-in kept the first is also the latest known.
            first = min(first, earliest) if earliest else first
            feishu.append({"name": name or None, "first_at": _iso(first), "last_at": _iso(latest or first), "channels": used})
        tenants = {(space["plugin_id"], space["meego_tenant_key"]): space["meego_tenant_name"] for space in spaces}
        return {
            "feishu": feishu,
            "spaces": [_space(space) for space in spaces],
            "members": [
                # Opening the plugin the first time is a use too.
                {"name": name or None, "first_at": _iso(first), "last_at": _iso(max(last, first) if last else first), "meego_tenant_name": tenants.get((plugin, meego_tenant))}
                for name, first, last, plugin, meego_tenant in members
            ],
        }

    # --- Feishu Project spaces ---------------------------------------------------------------------------------------

    def spaces(self) -> dict:
        with self.conn() as conn:
            found = meego_spaces.spaces(conn)
            names = self.names(sorted({space["ppap_tenant_key"] for space in found}))
        return {
            "spaces": [{**_space(space), "tenant_key": space["ppap_tenant_key"], "tenant_name": names.get(space["ppap_tenant_key"])} for space in found],
            "hints": self.names.hints(names) if names else {},
        }

    def candidates(self, key: str, *, only: tuple[str, str] | None = None) -> dict:
        """Spaces of this enterprise's Feishu Project tenants the plugin is installed in and PPAP does not serve, each with
        an administrator Feishu Project confirms, as far as anyone who opened the plugin can tell."""
        found: list[dict] = []
        unreadable = 0
        plugins = [only[0]] if only else self.settings.meego_plugin_ids()
        for plugin in plugins:
            client = self.client(plugin)
            with self.conn() as conn:
                served = {row[0] for row in conn.execute("SELECT project_key FROM product.meego_spaces WHERE plugin_id = %s AND disabled_at IS NULL", (plugin,)).fetchall()}
                known = {
                    row[0]
                    for row in conn.execute(
                        """SELECT b.meego_tenant_key FROM product.meego_bindings b JOIN product.tenants t ON t.id = b.tenant_id
                           WHERE b.plugin_id = %s AND t.provider = 'feishu' AND t.external_key = %s
                           UNION SELECT meego_tenant_key FROM product.meego_spaces WHERE plugin_id = %s AND ppap_tenant_key = %s
                           UNION SELECT meego_tenant_key FROM product.meego_entry_attempts WHERE plugin_id = %s""",
                        (plugin, key, plugin, key, plugin),
                    ).fetchall()
                }
            for meego_tenant in sorted(known):
                try:
                    info = client.tenant(meego_tenant)
                    if info.get("feishu_tenant_key") != key:
                        continue
                    projects = [project for project in client.installed_projects(meego_tenant) if project not in served]
                except MeegoError:
                    unreadable += 1
                    continue
                for project in projects:
                    if only and project != only[1]:
                        continue
                    found.append(self._candidate(client, plugin, meego_tenant, info.get("name"), project))
        return {"spaces": found, "unreadable_tenants": unreadable}

    def _people(self, plugin: str, meego_tenant: str, project: str) -> list[str]:
        """Who may be asked about the space: its verified administrators first, then anyone who opened the plugin there."""
        with self.conn() as conn:
            rows = conn.execute(
                """SELECT user_key FROM (
                     SELECT user_key, 0 AS rank, verified_at AS at FROM product.meego_space_admins WHERE plugin_id = %s AND meego_tenant_key = %s AND project_key = %s
                     UNION ALL SELECT user_key, 1, created_at FROM product.meego_bindings WHERE plugin_id = %s AND meego_tenant_key = %s AND revoked_at IS NULL
                     UNION ALL SELECT user_key, 2, last_at FROM product.meego_entry_attempts WHERE plugin_id = %s AND meego_tenant_key = %s
                   ) AS people ORDER BY rank, at DESC""",
                (plugin, meego_tenant, project, plugin, meego_tenant, plugin, meego_tenant),
            ).fetchall()
        return list(dict.fromkeys(row[0] for row in rows))[:20]

    def _candidate(self, client: MeegoClient, plugin: str, meego_tenant: str, tenant_name: str | None, project: str) -> dict:
        name, admin, types = None, None, None
        for person in self._people(plugin, meego_tenant, project):
            try:
                detail = client.project(person, project)
            except MeegoError:
                continue
            name = name or (str(detail.get("name")) if detail.get("name") else None)
            administrators = detail.get("administrators")
            if isinstance(administrators, list) and person in administrators:
                try:
                    client.user(person, allowed_statuses=("activated",))
                    _, types = MeegoConfiguration(client, person, project).space()
                except MeegoError:
                    continue
                admin = person
                break
        with self.conn() as conn:
            approvals = conn.execute("SELECT 1 FROM product.meego_approvals WHERE plugin_id = %s AND project_key = %s AND withdrawn_at IS NULL LIMIT 1", (plugin, project)).fetchone()
        return {
            "plugin_id": plugin,
            "project_key": project,
            "project_name": name,
            "meego_tenant_key": meego_tenant,
            "meego_tenant_name": tenant_name,
            "admin_found": admin is not None,
            "types": types or [],
            "prior_approvals": approvals is not None,
            "_admin": admin,
        }

    def register(self, session, body: SpaceRegistration) -> JSONResponse:
        if body.plugin_id not in self.settings.meego_plugin_ids():
            return _refuse("unknown_plugin")
        found = [space for space in self.candidates(body.tenant_key, only=(body.plugin_id, body.project_key))["spaces"] if space["project_key"] == body.project_key]
        if not found:
            return _refuse("space_not_found")
        candidate = found[0]
        if candidate["_admin"] is None:
            return _refuse("space_admin_not_found")
        try:
            space = MeegoConfigurationInstallation(
                meego_tenant_key=candidate["meego_tenant_key"], project_key=body.project_key, ppap_tenant_key=body.tenant_key, work_item_type_keys=frozenset(body.work_item_type_keys)
            )
        except ValueError:
            return _refuse("invalid_work_item_type")
        client = self.client(body.plugin_id)
        principal = session.principal
        try:
            type_names = meego_spaces.verify(client, space, candidate["_admin"])
            meego_spaces.register(
                self.store,
                body.plugin_id,
                space,
                meego_spaces.Author(principal.display_name or "运营人员", principal.tenant_key, principal.subject),
                project_name=candidate["project_name"],
                tenant_name=candidate["meego_tenant_name"],
                type_names=type_names,
            )
        except meego_spaces.SpaceError as error:
            return _refuse(error.code, **error.detail)
        except MeegoError as error:
            return _refuse("meego_unavailable" if error.code == "meego_unavailable" else "installation_mismatch", 502 if error.code == "meego_unavailable" else None)
        emit("ops_meego_space_registered", plugin_id=body.plugin_id, types=len(body.work_item_type_keys))
        return JSONResponse({"registered": True})

    def disable(self, session, body: SpaceDisabling) -> JSONResponse:
        principal = session.principal
        try:
            meego_spaces.disable(self.store, body.plugin_id, body.project_key, meego_spaces.Author(principal.display_name or "运营人员", principal.tenant_key, principal.subject))
        except meego_spaces.SpaceError as error:
            return _refuse(error.code, **error.detail)
        emit("ops_meego_space_disabled", plugin_id=body.plugin_id)
        return JSONResponse({"disabled": True})

    def fill_names(self) -> None:
        """Read names of served spaces not named yet; one not read now is read again later."""
        with self.conn() as conn:
            pending = meego_spaces.unnamed(conn)
        for space in pending:
            client = self.client(space["plugin_id"])
            tenant_name = project_name = None
            try:
                tenant_name = space["meego_tenant_name"] or client.tenant(space["meego_tenant_key"]).get("name")
            except MeegoError:
                pass
            if not space["project_name"]:
                for person in self._people(space["plugin_id"], space["meego_tenant_key"], space["project_key"]):
                    try:
                        project_name = client.project(person, space["project_key"]).get("name") or None
                        break
                    except MeegoError:
                        continue
            if tenant_name or project_name:
                with self.conn() as conn:
                    meego_spaces.remember_names(conn, space["plugin_id"], space["project_key"], project_name, tenant_name)

    # --- one timeline ------------------------------------------------------------------------------------------------

    def changes(self, key: str | None) -> dict:
        """Configuration revisions, space registrations and enterprises' own models, newest first, in business terms."""
        from api.ops_config import revision_entries

        with self.conn() as conn:
            revisions = revision_entries(conn, self.settings, key)
            spaces = meego_spaces.changes(conn, key)
            models = self.store_models(conn, key)
            tenant_keys = {space["ppap_tenant_key"] for space in spaces} | {model["tenant_key"] for model in models}
            for revision in revisions:
                tenant_keys |= set(revision.pop("_tenants"))
            people = sorted({identity for revision in revisions for identity in revision.pop("_people")})
            names = self.names(sorted(tenant_keys))
        from api.ops_config import people_of

        entries = [{"kind": "config", **revision} for revision in revisions]
        entries += [
            {
                "kind": "space",
                "id": f"space-{row['id']}",
                "created_at": row["created_at"].isoformat(),
                "author": row["author_name"],
                "action": row["action"],
                "tenant_key": row["ppap_tenant_key"],
                "project_name": row["project_name"],
                "meego_tenant_name": row["meego_tenant_name"],
                "work_item_type_keys": row["work_item_type_keys"],
                "work_item_type_names": row["work_item_type_names"],
            }
            for row in spaces
        ]
        entries += [{"kind": "model", **model} for model in models]
        entries.sort(key=lambda entry: entry["created_at"], reverse=True)
        return {"entries": entries, "tenants": names, "hints": self.names.hints(names), "people": people_of(self, people)}

    @staticmethod
    def store_models(conn, key: str | None) -> list[dict]:
        rows = conn.execute(
            """SELECT c.id, t.external_key, c.action, c.before, c.after, c.author_name, c.created_at FROM product.tenant_model_changes c
               JOIN product.tenants t ON t.id = c.tenant_id WHERE %s::text IS NULL OR t.external_key = %s
               ORDER BY c.created_at DESC, c.id DESC LIMIT 500""",
            (key, key),
        ).fetchall()
        return [{"id": f"model-{row[0]}", "tenant_key": row[1], "action": row[2], "before": row[3], "after": row[4], "author": row[5], "created_at": row[6].isoformat()} for row in rows]


def _space(space: dict) -> dict:
    state = "active" if space["disabled_at"] is None else ("uninstalled" if space["disabled_by"] == "uninstalled" else "disabled")
    return {
        "plugin_id": space["plugin_id"],
        "project_key": space["project_key"],
        "project_name": space["project_name"],
        "meego_tenant_key": space["meego_tenant_key"],
        "meego_tenant_name": space["meego_tenant_name"],
        "work_item_type_keys": space["work_item_type_keys"],
        "work_item_type_names": space["work_item_type_names"] or {},
        "state": state,
        "enabled_at": _iso(space["enabled_at"]),
        "disabled_at": _iso(space["disabled_at"]),
    }


def register_ops_tenant_routes(app: FastAPI, store: Any, settings: Settings, session_of, names: TenantNames, http: httpx.Client) -> OpsTenants:
    ops = OpsTenants(store, settings, names, http)

    async def operator(request: Request):
        refused = await asyncio.to_thread(operator_refusal, request, session_of, settings)
        return refused, (None if refused else session_of(request))

    async def changer(request: Request):
        refused, session = await operator(request)
        if refused is None and (session.signed_in_at is None or datetime.now(timezone.utc) - session.signed_in_at > RECENT_SIGN_IN):
            refused = JSONResponse({"error": "reauthentication_required"}, status_code=401)
        return refused, session

    def known(tenant_key: str) -> bool:
        return bool(TENANT_KEY.match(tenant_key))

    @app.get("/ops/tenants/{tenant_key}", response_model=wc.OpsTenantSettings)
    async def ops_tenant(request: Request, tenant_key: str) -> JSONResponse:
        refused, _ = await operator(request)
        if refused:
            return refused
        if not known(tenant_key):
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse(await asyncio.to_thread(ops.tenant, tenant_key))

    @app.get("/ops/tenants/{tenant_key}/entries", response_model=wc.OpsTenantEntries)
    async def ops_tenant_entries(request: Request, tenant_key: str) -> JSONResponse:
        refused, _ = await operator(request)
        if refused:
            return refused
        if not known(tenant_key):
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse(await asyncio.to_thread(ops.entries, tenant_key))

    @app.get("/ops/tenants/{tenant_key}/meego-candidates", response_model=wc.OpsSpaceCandidates)
    async def ops_space_candidates(request: Request, tenant_key: str) -> JSONResponse:
        refused, _ = await operator(request)
        if refused:
            return refused
        if not known(tenant_key):
            return JSONResponse({"error": "not_found"}, status_code=404)
        found = await asyncio.to_thread(ops.candidates, tenant_key)
        return JSONResponse({**found, "spaces": [{name: value for name, value in space.items() if not name.startswith("_")} for space in found["spaces"]]})

    @app.get("/ops/meego-spaces", response_model=wc.OpsSpaces)
    async def ops_spaces(request: Request) -> JSONResponse:
        refused, _ = await operator(request)
        return refused or JSONResponse(await asyncio.to_thread(ops.spaces))

    @app.post("/ops/meego-spaces", response_model=wc.OpsSpaceSaved, dependencies=[Depends(signing)])
    async def ops_space_register(request: Request, body: SpaceRegistration) -> JSONResponse:
        refused, session = await changer(request)
        return refused or await asyncio.to_thread(ops.register, session, body)

    @app.post("/ops/meego-spaces/disable", response_model=wc.OpsSpaceSaved, dependencies=[Depends(signing)])
    async def ops_space_disable(request: Request, body: SpaceDisabling) -> JSONResponse:
        refused, session = await changer(request)
        return refused or await asyncio.to_thread(ops.disable, session, body)

    @app.get("/ops/changes", response_model=wc.OpsChanges)
    async def ops_changes(request: Request, tenant: str | None = Query(default=None, max_length=128)) -> JSONResponse:
        refused, _ = await operator(request)
        if refused:
            return refused
        if tenant is not None and not known(tenant):
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse(await asyncio.to_thread(ops.changes, tenant))

    if os.environ.get("PPAP_SERVICE") == "api" and settings.meego_enabled():
        stop = threading.Event()

        def names_loop() -> None:
            while not stop.wait(NAMES_SECONDS if ops_names_done[0] else 30):
                try:
                    ops.fill_names()
                    ops_names_done[0] = True
                except Exception:
                    emit("ops_space_names_failed")

        ops_names_done = [False]
        threading.Thread(target=names_loop, name="ops-space-names", daemon=True).start()
    return ops
