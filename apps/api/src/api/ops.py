"""The operators' back office (`/ops`, #390): every enterprise's usage and the work still running (#420), read-only, for
platform operators only.

Only a person's own web sign-in reaches it: delegated MCP calls, the Docs add-on, the Feishu Project plugin and card
clicks are refused, and the signed-in person must be on the platform operator list. Enterprise isolation is lifted for
these reads alone. Legacy paid records come from the same legacy query as Feishu's usage reconciliation; when it cannot
be read, the legacy part says so and the current figures still show.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from product.db import connect
from product.feishu_usage import OPEN_API, FeishuUsageError, tenant_access_token
from product.logs import emit
from product.settings import Settings
from product.store.operator_usage import never_signed_in

from api import web_contract as wc
from api.usage_search import LegacyUnavailable, legacy_items

SHANGHAI = ZoneInfo("Asia/Shanghai")
TENANT_QUERY_URL = OPEN_API + "/tenant/v2/tenant/query"
TENANT_KEY = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
NAME_SECONDS, NO_NAME_SECONDS = 6 * 3600, 600
# How long one page waits for Feishu names; a name not read by then shows as not found and is read again next time.
NAME_WAIT_SECONDS = 5


def operator_refusal(request: Request, session_of, settings: Settings) -> JSONResponse | None:
    """Why this request may not read the back office, or None when it may."""
    if request.scope.get("ppap.delegation") is not None or request.scope.get("ppap.card_session") is not None or request.headers.get("authorization", "")[:7].lower() == "bearer ":
        return JSONResponse({"error": "web_session_required"}, status_code=403)
    session = session_of(request)
    if session is None:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    person = session.principal
    if person.provider != "feishu" or not settings.platform_operator(person.tenant_key, person.subject):
        return JSONResponse({"error": "platform_operator_required"}, status_code=403)
    return None


def legacy_paid(http: httpx.Client, settings: Settings, tenant_key: str | None = None) -> list[dict] | None:
    """Legacy paid records of this usage item, or None when legacy cannot be read."""
    url, item = settings.legacy_usage_search_url.strip(), settings.feishu_ai_item_id.strip()
    if not url or not item:
        return None
    try:
        raw = legacy_items(http, url, {"ai_item_id": item, "start_time": None, "end_time": None, "tenant_key": tenant_key, "trace_ids": None})
    except LegacyUnavailable:
        emit("ops_legacy_usage_unavailable")
        return None
    return [_legacy_record(row) for row in raw if isinstance(row, dict)]


def _legacy_record(row: dict) -> dict:
    amount = row.get("usage_amount")
    credit = amount.get("credit") if isinstance(amount, dict) else None
    occurred = None
    try:
        details = json.loads(row.get("details") or "{}")
        local = datetime.strptime(str(details.get("OpenApp_OperationTime")), "%Y-%m-%d %H:%M:%S").replace(tzinfo=SHANGHAI)
        occurred = local.isoformat()
    except (TypeError, ValueError, AttributeError):
        pass
    key = row.get("tenant_key")
    return {"tenant_key": key if isinstance(key, str) and key else None, "points": credit if isinstance(credit, int) and credit >= 0 else None, "occurred_at": occurred}


class TenantNames:
    """Each enterprise's name as Feishu gives it, kept for a while; failing that, the name of the Feishu Project tenant
    whose spaces it pays for; None when neither is known."""

    def __init__(self, http: httpx.Client, settings: Settings, store: Any):
        self.http, self.settings, self.store = http, settings, store
        self.known: dict[str, tuple[str | None, float]] = {}
        self.reading: set[str] = set()
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="ops-names")

    def __call__(self, keys: list[str]) -> dict[str, str | None]:
        now = time.monotonic()
        with self.lock:
            missing = [key for key in keys if (key not in self.known or self.known[key][1] <= now) and key not in self.reading]
            self.reading.update(missing)
        if missing:
            ticket = self.store.app_ticket(self.settings.feishu_app_id) or ""
            # A read that outlasts the wait still lands in the cache for the next page.
            wait([self.pool.submit(self._remember, key, ticket) for key in missing], timeout=NAME_WAIT_SECONDS)
        with self.lock:
            found = {key: self.known[key][0] if key in self.known else None for key in keys}
        unnamed = [key for key in keys if not found[key]]
        if unnamed:
            with connect(self.settings, "api") as conn:
                rows = conn.execute(
                    "SELECT DISTINCT ON (ppap_tenant_key) ppap_tenant_key, meego_tenant_name FROM product.meego_spaces WHERE ppap_tenant_key = ANY(%s) AND meego_tenant_name IS NOT NULL",
                    (unnamed,),
                ).fetchall()
            found.update({row[0]: row[1] for row in rows})
        return found

    def hints(self, names: dict[str, str | None]) -> dict[str, str]:
        """Something to tell apart each enterprise without a name: a space it pays for, else someone who signed in."""
        unnamed = [key for key, name in names.items() if not name]
        if not unnamed:
            return {}
        with connect(self.settings, "api") as conn:
            spaces = conn.execute(
                """SELECT DISTINCT ON (ppap_tenant_key) ppap_tenant_key, project_name FROM product.meego_spaces
                   WHERE ppap_tenant_key = ANY(%s) AND project_name IS NOT NULL
                   ORDER BY ppap_tenant_key, disabled_at IS NULL DESC, enabled_at DESC NULLS LAST, project_name, plugin_id, project_key""",
                (unnamed,),
            ).fetchall()
            people = conn.execute(
                """SELECT DISTINCT ON (tenant_key) tenant_key, display_name FROM product.identities
                   WHERE provider = 'feishu' AND app_id = %s AND tenant_key = ANY(%s) AND display_name <> ''
                   ORDER BY tenant_key, created_at DESC, display_name""",
                (self.settings.feishu_app_id, unnamed),
            ).fetchall()
        found = {key: f"{name} 登录过" for key, name in people}
        found.update({key: f"空间「{name}」" for key, name in spaces})
        return found

    def _remember(self, key: str, ticket: str) -> None:
        try:
            name = self._read(key, ticket)
        finally:
            with self.lock:
                self.reading.discard(key)
        with self.lock:
            self.known[key] = (name, time.monotonic() + (NAME_SECONDS if name else NO_NAME_SECONDS))

    def _read(self, tenant_key: str, ticket: str) -> str | None:
        try:
            token = tenant_access_token(self.http, self.settings.feishu_app_id, self.settings.feishu_app_secret, ticket, tenant_key)
            response = self.http.get(TENANT_QUERY_URL, headers={"Authorization": "Bearer " + token}, timeout=10)
            body = response.json()
        except (FeishuUsageError, httpx.HTTPError, ValueError):
            return None
        tenant = (body.get("data") or {}).get("tenant") if isinstance(body, dict) and body.get("code") == 0 else None
        name = tenant.get("name") if isinstance(tenant, dict) else None
        return name.strip() if isinstance(name, str) and name.strip() else None


def _legacy(records: list[dict] | None, tenant_key: str, trial_points: int) -> dict:
    mine = None if records is None else [row for row in records if row["tenant_key"] == tenant_key]
    return {
        "paid_count": None if mine is None else len(mine),
        "paid_points": None if mine is None else sum(row["points"] or 0 for row in mine),
        "trial_points": trial_points,
    }


def _row(tenant: dict, names: dict, hints: dict, records: list[dict] | None) -> dict:
    return {
        "tenant_key": tenant["tenant_key"],
        "name": names.get(tenant["tenant_key"]),
        "hint": hints.get(tenant["tenant_key"]),
        "current": tenant["current"],
        "file_count": tenant["file_count"],
        "points": tenant["points"],
        "states": tenant["states"],
        "unattributed_points": tenant["unattributed_points"],
        "channels": tenant["channels"],
        "free": tenant["free"],
        "legacy": _legacy(records, tenant["tenant_key"], tenant["legacy_trial_points"]),
    }


def register_ops_routes(app: FastAPI, store: Any, settings: Settings, session_of, http: httpx.Client) -> None:
    from api.ops_config import register_ops_config_routes
    from api.ops_models import register_ops_model_routes
    from api.ops_tenants import register_ops_tenant_routes

    names = TenantNames(http, settings, store)
    register_ops_config_routes(app, store, settings, session_of, names)
    register_ops_model_routes(app, store, settings, session_of, names)
    tenants_ops = register_ops_tenant_routes(app, store, settings, session_of, names, http)

    def enterprise_view() -> tuple[dict[str, dict], list[dict]]:
        with tenants_ops.conn() as conn:
            return tenants_ops.settings_by_tenant(conn), tenants_ops.access_requests(conn)

    @app.exception_handler(RequestValidationError)
    async def validation_refused(request: Request, error: RequestValidationError):
        # The back office's writes carry keys: their refusals name the fields, never the values sent.
        if request.url.path.startswith("/ops/"):
            return JSONResponse({"detail": [{key: value for key, value in item.items() if key not in ("input", "ctx")} for item in error.errors()]}, status_code=422)
        return await request_validation_exception_handler(request, error)

    @app.get("/ops/usage", response_model=wc.OpsUsageOverview)
    async def ops_usage(request: Request) -> JSONResponse:
        refused = await asyncio.to_thread(operator_refusal, request, session_of, settings)
        if refused:
            return refused
        current, records, (configured, requests) = await asyncio.gather(asyncio.to_thread(store.operator_usage), asyncio.to_thread(legacy_paid, http, settings), asyncio.to_thread(enterprise_view))
        tenants = {row["tenant_key"]: row for row in current["tenants"]}
        # An enterprise found only in legacy paid records, or only in its own settings, may still have signed in here
        # without using anything.
        legacy_only = sorted(({row["tenant_key"] for row in records or [] if row["tenant_key"]} | set(configured)) - tenants.keys())
        if legacy_only:
            for row in (await asyncio.to_thread(store.operator_usage, legacy_only))["tenants"]:
                tenants[row["tenant_key"]] = row
        for key in legacy_only:
            tenants.setdefault(key, never_signed_in(settings, key, 0))
        found = await asyncio.to_thread(names, sorted(tenants))
        hints = await asyncio.to_thread(names.hints, found)
        none = {"admitted": False, "quota_points": None, "own_model": False, "spaces": 0}
        rows = [{**_row(tenant, found, hints, records), "settings": configured.get(tenant["tenant_key"], none)} for tenant in tenants.values()]
        rows.sort(key=lambda row: (-row["points"], -(row["legacy"]["paid_points"] or 0), row["name"] or "￿", row["tenant_key"]))
        unassigned = None if records is None else sum(1 for row in records if not row["tenant_key"])
        return JSONResponse(
            {"as_of": current["as_of"], "timezone": "Asia/Shanghai", "legacy": {"available": records is not None, "unassigned_count": unassigned}, "tenants": rows, "access_requests": requests}
        )

    @app.get("/ops/running", response_model=wc.OpsRunning)
    async def ops_running(request: Request) -> JSONResponse:
        refused = await asyncio.to_thread(operator_refusal, request, session_of, settings)
        if refused:
            return refused
        current = await asyncio.to_thread(store.operator_running)
        found = await asyncio.to_thread(names, sorted({item["tenant_key"] for item in current["items"]}))
        hints = await asyncio.to_thread(names.hints, {key: name for key, name in found.items() if any(item["known"] and item["tenant_key"] == key for item in current["items"])})
        items = [{**item, "name": found.get(item["tenant_key"]), "hint": hints.get(item["tenant_key"])} for item in current["items"]]
        return JSONResponse({"as_of": current["as_of"], "timezone": "Asia/Shanghai", "items": items})

    @app.get("/ops/usage/{tenant_key}", response_model=wc.OpsTenantUsageDetail)
    async def ops_tenant_usage(request: Request, tenant_key: str) -> JSONResponse:
        refused = await asyncio.to_thread(operator_refusal, request, session_of, settings)
        if refused:
            return refused
        if not TENANT_KEY.match(tenant_key):
            return JSONResponse({"error": "not_found"}, status_code=404)
        current, records = await asyncio.gather(asyncio.to_thread(store.operator_usage, [tenant_key], detail=True), asyncio.to_thread(legacy_paid, http, settings, tenant_key))
        records = None if records is None else [row for row in records if row["tenant_key"] == tenant_key]
        if current["tenants"]:
            tenant = current["tenants"][0]
        elif records:
            tenant = never_signed_in(settings, tenant_key, 0, detail=True)
        else:
            # Unknown here; while legacy is unread nobody can say it is unknown there too.
            return JSONResponse({"error": "not_found" if records is not None else "legacy_unavailable"}, status_code=404)
        found = await asyncio.to_thread(names, [tenant_key])
        hints = await asyncio.to_thread(names.hints, found)
        legacy_records = None if records is None else sorted(({"occurred_at": row["occurred_at"], "points": row["points"]} for row in records), key=lambda row: row["occurred_at"] or "", reverse=True)
        return JSONResponse(
            {
                "as_of": current["as_of"],
                "timezone": "Asia/Shanghai",
                "tenant": _row(tenant, found, hints, records),
                "initiators": tenant["initiators"],
                "files": tenant["files"],
                "legacy_records": legacy_records,
            }
        )
