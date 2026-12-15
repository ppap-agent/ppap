from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from collections.abc import Callable, Collection
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, Response
from product import build_product_store
from product.capabilities import report as capability_report
from product.db import postgres_ready
from product.feishu import (
    AppMismatch,
    AppTicket,
    CardAction,
    CardCall,
    Challenge,
    EncryptedEvent,
    FeishuError,
    UnauthenticatedEvent,
    UserTokens,
    accept_event,
    authorize_url,
    exchange_code,
    exchange_host_code,
    refresh_user_token,
    user_info,
)
from product.feishu_drive import (
    FeishuDocLinksError,
    FeishuExportError,
    FeishuGrantMissing,
    FeishuMetaError,
    PermanentFailure,
    UnsupportedDocType,
    import_drive_material,
    list_doc_links,
)
from product.feishu_personal_upload import PersonalDriveClient, UploadRejected, UploadUnknown
from product.feishu_usage import (
    FeishuUsageError,
    query_tenant_ai_item,
    quota_payload,
    quota_unavailable,
    remaining_trial_points,
)
from product.feishu_writeback import (
    FeishuWritebackError,
    round_return_url,
    write_round_history,
)
from product.files import (
    MAX_UPLOAD_BYTES,
    ObjectExists,
    ObjectMissing,
    attachment_content_disposition,
    original_filename,
    safe_content_type,
)
from product.fixtures import SUBJECTS
from product.identity import DOCS_SESSION_SECONDS, DOCS_TOKEN_PREFIX, EDITION_COOKIE, SESSION_COOKIE, ProviderAuthError, Session, new_token, safe_return_to
from product.logs import QUIET_PATHS, bind, emit, new_request_id, reset, round_id_from_path
from product.logs import configure as configure_logs
from product.mcp import McpError
from product.runtime_config import service_runtime
from product.settings import Settings, load_settings
from product.storage import object_store_ready
from product.store import AuthStore, actions
from product.store.meego import MeegoStore
from product.writeback_targets import public_target
from starlette.types import ASGIApp

from api import web_contract as wc
from api.access import object_denied
from api.audit_routes import register_audit_routes
from api.card_actions import handle_card_call
from api.feishu_jsapi_routes import register_feishu_jsapi_routes
from api.intents import register_intent_routes
from api.mcp_pages import page
from api.meego_routes import MEEGO_ROUTES, register_meego_routes
from api.meego_submit import run_meego_submissions
from api.notifications import run_meego_writebacks, run_task_notifications
from api.office_routes import register_office_routes
from api.precheck_routes import register_precheck_routes
from api.receipts import register_receipt_routes
from api.report_routes import register_report_routes
from api.rule_routes import register_rule_routes
from api.sharing_routes import register_sharing_routes
from api.signing import SigningRefused, is_signing, signing
from api.signing import refused as signing_refused
from api.support_routes import register_support_routes
from api.task_events import register_task_event_routes
from api.template_routes import register_template_routes
from api.usage_reporting import run_pending_usage
from api.usage_search import register_usage_search_route

Probe = Callable[[Settings], dict[str, str]]


@dataclass
class _MeegoTraffic:
    prefix: str
    calls: int = 0


# Sync FastAPI handlers inherit the inbound request's context in their thread. Only that request's
# counter is shared with its HTTPX hook. Independent worker threads have no foreground request.
_meego_traffic: ContextVar[_MeegoTraffic | None] = ContextVar("meego_traffic", default=None)


def _count_meego_call(outgoing: httpx.Request) -> None:
    traffic = _meego_traffic.get()
    if traffic is not None and str(outgoing.url).startswith(traffic.prefix):
        traffic.calls += 1


def _cookie_kwargs(settings: Settings) -> dict:
    return {
        "httponly": True,
        "samesite": "lax",
        "secure": settings.profile == "production",
        "max_age": 43200,
        "path": "/",
    }


def _start_feishu_session(store, settings: Settings, info: dict, tokens, *, channel: str = "web", ttl_seconds: int = 43200):
    if not settings.tenant_allowed(str(info.get("tenant_key") or "")):
        # The back office lists enterprises refused here so operators can admit them.
        store.record_access_denial(str(info.get("tenant_key") or ""))
        return None
    principal = store.upsert_feishu_identity(info["tenant_key"], info["subject"], info["display_name"])
    return principal, store.create_session(principal, tokens, ttl_seconds, channel)


def _edition_cookie_kwargs(settings: Settings) -> dict:
    return {
        "httponly": False,
        "samesite": "lax",
        "secure": settings.profile == "production",
        "max_age": 31536000,
        "path": "/",
    }


WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


async def _error_code(response):
    """A refused request's own code, read from its small JSON body; the response is passed on unchanged."""
    if response.status_code < 400 or not response.headers.get("content-type", "").startswith("application/json"):
        return response, None
    body = b"".join([chunk async for chunk in response.body_iterator])
    from starlette.responses import Response as Plain

    rebuilt = Plain(content=body, status_code=response.status_code, headers=dict(response.headers), media_type=response.media_type)
    try:
        code = json.loads(body).get("error") if len(body) <= 4096 else None
    except ValueError:
        code = None
    return rebuilt, code if isinstance(code, str) else None


class CurrentOrigins(CORSMiddleware):
    """CORS for the origins the configuration names now: a plugin added in the back office works without a restart."""

    def __init__(self, app: ASGIApp, /, *, origins: Callable[[], Collection[str]], **options: Any) -> None:
        super().__init__(app, allow_origins=(), **options)
        self.origins = origins

    def is_allowed_origin(self, origin: str) -> bool:
        return origin in self.origins()


def create_app(
    settings: Settings | None = None,
    postgres_probe: Probe | None = None,
    object_store_probe: Probe | None = None,
    auth_store: AuthStore | None = None,
    http: httpx.Client | None = None,
) -> FastAPI:
    # A running API service loads the back office's current configuration first and keeps it current (#390).
    config_runtime = service_runtime() if settings is None else None
    settings = settings or load_settings()
    if config_runtime is not None:
        config_runtime.attach(settings)
    postgres_probe = postgres_probe or postgres_ready
    object_store_probe = object_store_probe or object_store_ready
    store = auth_store or build_product_store(settings)
    meego_store = MeegoStore(store)
    http = http or httpx.Client()
    request_hooks = getattr(http, "event_hooks", {}).get("request") if settings.meego_enabled() or config_runtime is not None else None
    meego_api_prefix = str(httpx.URL(settings.meego_base_url.rstrip("/") + "/open_api/")) if request_hooks is not None else ""
    if request_hooks is not None and _count_meego_call not in request_hooks:
        request_hooks.append(_count_meego_call)
    mcp_server = None

    @asynccontextmanager
    async def lifespan(_app):
        stop = threading.Event()
        notifier = None
        usage_reporter = None
        if config_runtime is not None:
            config_runtime.start(stop)
        if settings.feishu_app_id and settings.feishu_app_secret:
            notifier = threading.Thread(target=run_task_notifications, args=(store, settings, stop), name="ppap-notifier", daemon=True)
            notifier.start()
        # Configuration loaded later may turn these on: a running service keeps the loops and each pass reads the switch.
        if settings.meego_enabled() or config_runtime is not None:
            threading.Thread(target=run_meego_writebacks, args=(store, _app.state.write_meego_round, stop, settings), name="ppap-meego-writeback", daemon=True).start()
            threading.Thread(target=run_meego_submissions, args=(_app.state.meego_submissions, stop, settings), name="ppap-meego-submission", daemon=True).start()
        if (settings.usage_charge_enabled or config_runtime is not None) and settings.feishu_app_id and settings.feishu_app_secret:
            usage_reporter = threading.Thread(target=run_pending_usage, args=(store, settings, stop), name="ppap-usage", daemon=True)
            usage_reporter.start()
        try:
            async with AsyncExitStack() as stack:
                if mcp_server is not None:
                    await stack.enter_async_context(mcp_server.lifespan(mcp_server))
                yield
        finally:
            stop.set()
            if notifier:
                await asyncio.to_thread(notifier.join, 1)
            if usage_reporter:
                await asyncio.to_thread(usage_reporter.join, 1)

    app = FastAPI(title="PPAP Product API", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.add_middleware(
        CurrentOrigins,
        # Meego plugin pages run on their own origin and authenticate with a
        # Bearer host session; SameSite=Lax cookies are never sent to them.
        origins=lambda: settings.web_origins() + (settings.meego_plugin_origins if settings.meego_enabled() else []),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Accept", "Content-Type", "Authorization", "X-PPAP-Intent"],
        expose_headers=["Content-Disposition", "X-Content-SHA256", "X-Request-ID", "X-PPAP-Action"],
    )
    configure_logs(settings)

    def session_of(request: Request):
        request.state.authenticated_principal = None
        request.state.meego_binding = None
        from product.mcp import Delegation, McpError

        delegated = request.scope.get("ppap.delegation")
        # A card button's call, made in-process as the person Feishu verified (#355, CR-06); no network request sets it.
        carded = request.scope.get("ppap.card_session")
        host_token = docs_token = ""
        authorization = request.headers.get("authorization", "")
        if not isinstance(delegated, Delegation) and not isinstance(carded, Session) and authorization[:7].lower() == "bearer ":
            bearer = authorization[7:].strip()
            if bearer.startswith(DOCS_TOKEN_PREFIX):
                docs_token = bearer
            elif settings.meego_enabled():
                host_token = bearer
        channel = "docs" if docs_token else "web"
        session: Session | None
        if isinstance(carded, Session):
            session, raw = carded, ""
        elif isinstance(delegated, Delegation):
            try:
                current = app.state.mcp_store.delegation(delegated.id)
            except McpError:
                return None
            session = current.session
            raw = ""
        elif host_token:
            # Meego plugin host session: Bearer only, never a browser cookie. It serves the plugin's own routes and
            # nothing else: there each read is checked by Feishu Project against this person's rights on the work item,
            # while the enterprise's task, round, file and history routes would show every supplier's (#388).
            route = getattr(request.scope.get("route"), "path", None) or request.url.path
            if not route.startswith(MEEGO_ROUTES):
                return None
            loaded = meego_store.load_host_session(host_token)
            if loaded is None:
                return None
            session, request.state.meego_binding = loaded
            raw = ""
        else:
            # A Docs add-on session is a Bearer token only; a web session is a cookie only.
            raw = docs_token or request.cookies.get(SESSION_COOKIE, "")
            if not raw:
                return None
            session = store.load_session(raw, channel)
            if not session:
                return None
            if not settings.tenant_allowed(session.principal.tenant_key):
                # An enterprise no longer admitted: its web and Docs add-on sessions end at once.
                store.revoke_session(raw)
                return None
        refresh_possible = session.needs_refresh(datetime.now(timezone.utc))
        # A card click carries no Feishu user token of its own, and a Feishu Project host session acts with the
        # Feishu Project identity alone (#388): for both there is nothing to renew.
        tokenless = isinstance(carded, Session) or bool(host_token)
        try:
            session = session if tokenless else store.fresh_provider_session(session, lambda token: refresh_user_token(http, settings, token))
        except ProviderAuthError as exc:
            if exc.status == 503:
                raise HTTPException(503, exc.code, headers={"Retry-After": "5"}) from None
            if raw:
                store.revoke_session(raw)
            return None
        if raw and refresh_possible:
            # A concurrent logout or membership removal must not resurrect it.
            session = store.load_session(raw, channel)
        elif isinstance(delegated, Delegation) and refresh_possible:
            try:
                session = app.state.mcp_store.delegation(delegated.id).session
            except McpError:
                return None
        if host_token and session and not validate_meego_host(session, request.state.meego_binding):
            request.state.meego_binding = None
            return None
        if session:
            request.state.authenticated_principal = session.principal
            if request.method in WRITE_METHODS and getattr(request.state, "action_id", None) is None:
                # What this person does now is recorded before it takes effect (#362).
                route = request.scope.get("route")
                # A proposal named by the request is linked only when it is this person's own (#348).
                named = request.headers.get("x-ppap-intent", "").strip()
                request.state.intent = app.state.mcp_store.intent(session.principal, named) if _is_uuid(named) and hasattr(app.state, "mcp_store") else None
                request.state.action_id = actions.start(
                    store,
                    session.principal,
                    channel=request.scope.get("ppap.channel") or ("mcp" if isinstance(delegated, Delegation) else "meego" if host_token else channel),
                    grant_id=delegated.id if isinstance(delegated, Delegation) else None,
                    intent_id=request.state.intent["id"] if request.state.intent else None,
                    method=request.method,
                    route=getattr(route, "path", request.url.path),
                    path=request.url.path,
                    params=getattr(request.state, "action_params", {}),
                )
        return session

    def principal_of(request: Request):
        session = session_of(request)
        return session.principal if session else None

    app.state.session_of = session_of
    app.add_exception_handler(SigningRefused, signing_refused)

    @app.middleware("http")
    async def observe_request(request: Request, call_next):
        request_id = new_request_id(request.headers.get("x-request-id", ""))
        path = request.url.path
        tokens = bind(request_id=request_id, round_id=round_id_from_path(path))
        started = time.perf_counter()
        if request.method in WRITE_METHODS:
            content_type = request.headers.get("content-type", "")
            if content_type.startswith("application/json"):
                request.state.action_params = actions.parameters(await request.body(), content_type)
            elif content_type:
                request.state.action_params = {"content_type": content_type.split(";")[0], "bytes": int(request.headers.get("content-length") or 0)}
        traffic = _MeegoTraffic(meego_api_prefix) if meego_api_prefix and path.startswith("/integrations/meego/") else None
        traffic_token = _meego_traffic.set(traffic)
        try:
            try:
                response = await call_next(request)
            except BaseException:
                if getattr(request.state, "action_id", None):
                    await asyncio.to_thread(actions.finish, store, request.state.action_id, 500)
                raise
            if getattr(request.state, "action_id", None):
                response, error = await _error_code(response)
                await asyncio.to_thread(actions.finish, store, request.state.action_id, response.status_code, error)
                if is_signing(request.scope.get("route")):
                    # A signing action as recorded is the person's receipt (#361); the page shows it.
                    response.headers["x-ppap-action"] = request.state.action_id
            principal = getattr(request.state, "authenticated_principal", None)
            if principal:
                tokens.extend(bind(tenant_id=principal.tenant_id))
            if path not in QUIET_PATHS:
                level = logging.INFO if settings.profile == "production" or str(settings.LOG_FORMAT).strip().lower() == "json" else logging.DEBUG
                emit(
                    "http_request",
                    level=level,
                    method=request.method,
                    path=path,
                    status=response.status_code,
                    ms=int((time.perf_counter() - started) * 1000),
                    meego_api_calls=traffic.calls if traffic is not None else None,
                )
            response.headers["x-request-id"] = request_id
            return response
        finally:
            _meego_traffic.reset(traffic_token)
            reset(tokens)

    def require_file(request: Request, file_id: str, *, modify: bool = False):
        principal = principal_of(request)
        if not principal:
            return None, JSONResponse({"error": "unauthenticated"}, status_code=401)
        return principal, object_denied(store, principal, file_id, modify=modify, kind="file")

    def require_file_version(request: Request, file_id: str, version_id: str):
        principal = principal_of(request)
        if not principal:
            return None, JSONResponse({"error": "unauthenticated"}, status_code=401)
        try:
            return store.read_file_version(principal, file_id, version_id), None
        except KeyError:
            return None, JSONResponse({"error": "access_denied"}, status_code=403)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "alive"}

    @app.get("/version")
    def version() -> dict[str, str]:
        return {"git_sha": settings.git_sha}

    @app.get("/public-config", response_model=wc.PublicConfig)
    def public_config() -> dict[str, object]:
        cfg = settings.public_config()
        cfg["login"] = "feishu" if settings.feishu_app_id and settings.feishu_app_secret else "disabled"
        cfg["personal_drive_upload"] = cfg["login"] == "feishu"
        return cfg

    @app.get("/capabilities")
    def capabilities() -> dict[str, dict[str, str]]:
        body = capability_report(settings)
        if body["feishu"]["state"] == "configured":
            try:
                body["feishu"].update(store.app_ticket_status(settings.feishu_app_id))
            except Exception:
                body["feishu"]["app_ticket"] = "unproven"
        return body

    @app.get("/ready")
    def ready() -> JSONResponse:
        postgres = postgres_probe(settings)
        objects = object_store_probe(settings)
        ok = postgres.get("state") == "ok" and objects.get("state") == "ok"
        body = {
            "status": "ready" if ok else "not_ready",
            "git_sha": settings.git_sha,
            "postgres": postgres,
            "object_storage": objects,
        }
        return JSONResponse(body, status_code=200 if ok else 503)

    @app.post("/integrations/feishu/events")
    async def feishu_events(body: dict) -> JSONResponse:
        parsed = accept_event(settings, body)
        if isinstance(parsed, Challenge):
            return JSONResponse({"challenge": parsed.value})
        if isinstance(parsed, AppTicket):
            if parsed.issued_at is None:
                return JSONResponse({"error": "invalid_ticket_timestamp"}, status_code=400)
            updated = await asyncio.to_thread(store.save_app_ticket, settings.feishu_app_id, parsed.value, issued_at=parsed.issued_at)
            emit("feishu_app_ticket_received", updated=updated)
            return JSONResponse({"ok": True})
        if isinstance(parsed, CardCall):
            return await handle_card_call(app, store, parsed)
        if isinstance(parsed, CardAction):
            # Cards sent before signing moved to the Web still carry a start button (#355): send the person to the page.
            return JSONResponse({"toast": {"type": "info", "content": "请点「查看并核对规则」，在页面上核对后开始审核。"}})
        if isinstance(parsed, UnauthenticatedEvent):
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        if isinstance(parsed, AppMismatch):
            return JSONResponse({"error": "app_mismatch"}, status_code=403)
        if isinstance(parsed, EncryptedEvent):
            return JSONResponse({"error": "encrypted_event_not_configured"}, status_code=400)
        return JSONResponse({"error": "ignored"}, status_code=400)

    @app.get("/login/feishu", response_model=None)
    def login_feishu(return_to: str = "") -> RedirectResponse | JSONResponse:
        if not settings.feishu_app_id or not settings.feishu_app_secret:
            return JSONResponse({"error": "feishu_disabled"}, status_code=409)
        state = new_token()
        store.save_state(state, safe_return_to(return_to, settings))
        return RedirectResponse(authorize_url(settings, state), status_code=302)

    @app.get("/login/feishu/callback")
    def login_feishu_callback(code: str = "", state: str = "", error: str = "") -> RedirectResponse:
        dest = store.consume_state(state) if state else None
        fallback = settings.canonical_web_url() + "/"
        if not dest:
            return RedirectResponse(fallback, status_code=303)

        def failed(reason: str) -> RedirectResponse:
            parts = urlsplit(dest)
            query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "auth_error"]
            query.append(("auth_error", reason))
            return RedirectResponse(urlunsplit(parts._replace(query=urlencode(query))), status_code=303)

        if error or not code:
            return failed("cancelled" if error == "access_denied" else "failed")
        try:
            tokens = exchange_code(http, settings, code)
            info = user_info(http, tokens.access_token)
            started = _start_feishu_session(store, settings, info, tokens)
            if started is None:
                return failed("tenant_not_allowed")
            _principal, raw = started
        except FeishuError:
            return failed("failed")
        response = RedirectResponse(dest, status_code=303)
        response.set_cookie(SESSION_COOKIE, raw, **_cookie_kwargs(settings))
        return response

    def _host_code_session(body: dict, *, channel: str, ttl_seconds: int):
        """Exchange a Feishu host code for a session on one channel; returns (principal, raw) or an error response."""
        code = str(body.get("code") or "").strip()
        if not code:
            return JSONResponse({"error": "invalid_host_code"}, status_code=400)
        if code.startswith("isolated-dev:"):
            if settings.profile != "isolated-dev":
                return JSONResponse({"error": "invalid_host_code"}, status_code=400)
            name = code.split(":", 1)[1]
            if name not in SUBJECTS:
                return JSONResponse({"error": "unknown_fixture"}, status_code=400)
            store.seed_isolated_dev()
            principal = store.principal_for_fixture(name)
            now = datetime.now(timezone.utc)
            tokens = UserTokens(
                "user-access",
                "user-refresh",
                now + timedelta(hours=1),
                now + timedelta(days=7),
            )
            return principal, store.create_session(principal, tokens, ttl_seconds, channel)
        if not settings.feishu_app_id or not settings.feishu_app_secret:
            return JSONResponse({"error": "feishu_disabled"}, status_code=409)
        redirect_uri = str(body.get("redirect_uri") or "").strip() or None
        try:
            tokens = exchange_host_code(http, settings, code, redirect_uri)
            info = user_info(http, tokens.access_token)
            started = _start_feishu_session(store, settings, info, tokens, channel=channel, ttl_seconds=ttl_seconds)
            if started is None:
                return JSONResponse({"error": "tenant_not_allowed"}, status_code=403)
            return started
        except FeishuError:
            return JSONResponse({"error": "feishu_host_login_failed"}, status_code=502)

    @app.post("/login/feishu/host", response_model=wc.PrincipalPublic, openapi_extra=wc.openapi_body(wc.HostLoginRequest))
    def login_feishu_host(body: dict) -> JSONResponse:
        started = _host_code_session(body, channel="web", ttl_seconds=43200)
        if isinstance(started, JSONResponse):
            return started
        principal, raw = started
        response = JSONResponse(principal.public())
        response.set_cookie(SESSION_COOKIE, raw, **_cookie_kwargs(settings))
        return response

    @app.post("/login/feishu/addon", response_model=wc.AddonSession, openapi_extra=wc.openapi_body(wc.HostLoginRequest))
    def login_feishu_addon(body: dict) -> JSONResponse:
        """Sign the Docs add-on in. It runs in a frame inside Feishu, so it gets a short Bearer session and no cookie."""
        started = _host_code_session(body, channel="docs", ttl_seconds=DOCS_SESSION_SECONDS)
        if isinstance(started, JSONResponse):
            return started
        principal, raw = started
        return JSONResponse({**principal.public(), "session_token": raw}, headers={"Cache-Control": "no-store"})

    @app.post("/logout")
    def logout(request: Request) -> JSONResponse:
        raw = request.cookies.get(SESSION_COOKIE, "")
        if raw:
            store.revoke_session(raw)
        response = JSONResponse({"ok": True})
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    def _enter_edition(request: Request, edition: str, return_to: str = "") -> Response:
        default = settings.canonical_web_url() + ("/tasks/new" if edition == "current" else "/")
        target = safe_return_to(return_to, settings)
        if not return_to.strip() or target != return_to or urlsplit(target).path in {"/enter-current", "/enter-legacy"}:
            target = default
        principal = principal_of(request)
        if principal is None:
            dest = settings.canonical_web_url() + "/enter-" + edition
            if return_to:
                dest += "?" + urlencode({"return_to": target})
            login = settings.public_api_url.rstrip("/") + "/login/feishu?return_to=" + quote(dest, safe="")
            if reason := request.query_params.get("auth_error"):
                message = {"cancelled": "已取消飞书登录。", "tenant_not_allowed": "当前企业尚未开通此版本。"}.get(reason, "飞书登录未完成。")
                return page("未进入 PPAP", f'<p>{message}可以关闭此页，或重新登录后回到原目标。</p><a href="{escape(login, quote=True)}">重新登录</a>', 401)
            return RedirectResponse(login, status_code=302)
        if not settings.tenant_allowed(principal.tenant_key):
            return JSONResponse({"error": "not_found"}, status_code=404)
        response = RedirectResponse(target, status_code=302)
        response.set_cookie(EDITION_COOKIE, edition, **_edition_cookie_kwargs(settings))
        return response

    @app.get("/enter-current", response_model=None)
    def enter_current(request: Request, return_to: str = "") -> Response:
        return _enter_edition(request, "current", return_to)

    @app.get("/enter-legacy", response_model=None)
    def enter_legacy(request: Request) -> Response:
        return _enter_edition(request, "legacy")

    @app.get("/me", response_model=wc.PrincipalPublic)
    def me(request: Request) -> JSONResponse:
        principal = principal_of(request)
        if not principal:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        return JSONResponse(principal.public())

    @app.post("/files", response_model=wc.FileVersion, status_code=201, openapi_extra=wc.openapi_body(wc.FileCreateRequest))
    def files_create(body: dict, request: Request) -> JSONResponse:
        principal = principal_of(request)
        if not principal:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        if ("request_id" in body or "sha256" in body) and (not body.get("request_id") or not body.get("sha256")):
            return JSONResponse({"error": "invalid_upload"}, status_code=400)
        try:
            version = store.create_staging(
                principal,
                str(body.get("original_filename") or ""),
                str(body.get("content_type") or "application/octet-stream"),
                int(body.get("byte_size") or 0),
                request_id=body.get("request_id"),
                expected_sha256=body.get("sha256"),
                feishu_folder_token=body.get("feishu_folder_token"),
            )
        except KeyError:
            return JSONResponse({"error": "access_denied"}, status_code=403)
        except (ValueError, TypeError) as exc:
            code = "upload_request_conflict" if str(exc) == "upload_request_conflict" else "invalid_upload"
            return JSONResponse({"error": code}, status_code=409 if code == "upload_request_conflict" else 400)
        return JSONResponse(version.public(), status_code=201)

    @app.post("/files/{file_id}/versions", response_model=wc.FileVersion, status_code=201, openapi_extra=wc.openapi_body(wc.FileCreateRequest))
    def files_new_version(file_id: str, body: dict, request: Request) -> JSONResponse:
        principal, denied = require_file(request, file_id, modify=True)
        if denied:
            return denied
        if ("request_id" in body or "sha256" in body) and (not body.get("request_id") or not body.get("sha256")):
            return JSONResponse({"error": "invalid_upload"}, status_code=400)
        try:
            version = store.create_staging(
                principal,
                str(body.get("original_filename") or ""),
                str(body.get("content_type") or "application/octet-stream"),
                int(body.get("byte_size") or 0),
                file_id=file_id,
                request_id=body.get("request_id"),
                expected_sha256=body.get("sha256"),
                feishu_folder_token=body.get("feishu_folder_token"),
            )
        except KeyError:
            return JSONResponse({"error": "access_denied"}, status_code=403)
        except (ValueError, TypeError) as exc:
            code = "upload_request_conflict" if str(exc) == "upload_request_conflict" else "invalid_upload"
            return JSONResponse({"error": code}, status_code=409 if code == "upload_request_conflict" else 400)
        return JSONResponse(version.public(), status_code=201)

    @app.get("/file-uploads/{request_id}", response_model=wc.AuditUploadItem)
    def files_upload_get(request_id: str, request: Request) -> JSONResponse:
        principal = principal_of(request)
        if not principal:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        try:
            started = time.monotonic()
            receipt = store.get_upload_request(principal, request_id)
            emit(
                "upload_recovery",
                upload_id=receipt["request_id"],
                stage="read",
                outcome=receipt["state"],
                resume_allowed=receipt["resume_allowed"],
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
        except KeyError:
            return JSONResponse({"error": "access_denied"}, status_code=403)
        except ValueError:
            return JSONResponse({"error": "invalid_upload_request"}, status_code=400)
        return JSONResponse(receipt)

    @app.put("/files/{file_id}/versions/{version_id}/blob", response_model=wc.FileVersion)
    async def files_blob(file_id: str, version_id: str, request: Request):
        principal, denied = require_file(request, file_id, modify=True)
        if denied:
            return denied
        version = store.get_version(file_id, version_id)
        if version is None or version.tenant_id != principal.tenant_id:
            return JSONResponse({"error": "access_denied"}, status_code=403)
        chunks: list[bytes] = []
        total = 0
        started = time.monotonic()
        stage, outcome = "receive", "interrupted"
        try:
            async for chunk in request.stream():
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    outcome = "too_large"
                    return JSONResponse({"error": outcome}, status_code=413)
                chunks.append(chunk)
            stage, outcome = "store", "unknown"
            try:
                updated = store.put_blob(version, b"".join(chunks))
            except ObjectExists:
                outcome = "object_exists"
                return JSONResponse({"error": outcome}, status_code=409)
            except ValueError as exc:
                outcome = "upload_content_conflict" if str(exc) == "upload_content_conflict" else "invalid_upload"
                return JSONResponse({"error": outcome}, status_code=409 if outcome == "upload_content_conflict" else 400)
            outcome = updated.status
        finally:
            emit("upload_local", upload_id=version.id, received_bytes=total, stage=stage, outcome=outcome, elapsed_ms=int((time.monotonic() - started) * 1000))
        return JSONResponse(updated.public())

    @app.post("/files/{file_id}/versions/{version_id}/finalize", response_model=wc.FileVersion, openapi_extra=wc.openapi_body(wc.FileFinalizeRequest, required=False))
    async def files_finalize(file_id: str, version_id: str, request: Request) -> JSONResponse:
        principal, denied = require_file(request, file_id, modify=True)
        if denied:
            return denied
        version = store.get_version(file_id, version_id)
        if version is None or version.tenant_id != principal.tenant_id:
            return JSONResponse({"error": "access_denied"}, status_code=403)
        raw = await request.body()
        payload = {}
        if raw:
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = {}
            if isinstance(parsed, dict):
                payload = parsed
        expected = payload.get("sha256")
        expected = str(expected) if expected else None
        try:
            ready = store.finalize_version(version, expected)
        except ObjectMissing:
            return JSONResponse({"error": "missing_object"}, status_code=409)
        except ValueError as exc:
            code = str(exc)
            status = 409 if code in {"sha256_mismatch", "sha256_conflict", "finalize_conflict", "not_staging", "missing_object"} else 400
            return JSONResponse({"error": code}, status_code=status)
        return JSONResponse(version_payload(ready))

    @app.get("/files/{file_id}/versions/{version_id}", response_model=wc.FileVersion)
    def files_version_get(file_id: str, version_id: str, request: Request) -> JSONResponse:
        version, denied = require_file_version(request, file_id, version_id)
        if denied:
            return denied
        return JSONResponse(version_payload(version))

    @app.get("/files/{file_id}/versions/{version_id}/download")
    def files_download(file_id: str, version_id: str, request: Request) -> Response:
        version, denied = require_file_version(request, file_id, version_id)
        if denied:
            return denied
        try:
            data = store.version_bytes(version)
        except (ValueError, ObjectMissing):
            return JSONResponse({"error": "not_ready"}, status_code=409)
        try:
            filename = original_filename(version.original_filename)
        except ValueError:
            filename = "download"
        return Response(
            content=data,
            media_type=safe_content_type(version.content_type),
            headers={
                "Content-Disposition": attachment_content_disposition(filename),
                "X-Content-SHA256": version.sha256 or "",
            },
        )

    @app.get("/files/{file_id}/versions/{version_id}/preview", response_model=wc.PreviewResponse)
    def files_preview(file_id: str, version_id: str, request: Request, sheet: str = Query("", max_length=100), start_row: int = Query(1, ge=1, le=1048576)):
        from product.preview import MAX_PREVIEW_BYTES, document_preview

        version, denied = require_file_version(request, file_id, version_id)
        if denied:
            return denied
        if version.byte_size > MAX_PREVIEW_BYTES:
            return JSONResponse({"available": False, "notice": "文件过大，请下载原件。"})
        try:
            return JSONResponse(document_preview(store.version_bytes(version), version.original_filename, sheet, start_row))
        except Exception:
            return JSONResponse({"available": False, "notice": "无法预览，请下载原件。"})

    def persist_imported(principal, imported):
        version = store.create_staging(principal, imported.filename, imported.content_type, len(imported.data))
        store.put_blob(version, imported.data)
        ready = store.finalize_version(version)
        token = str(getattr(imported, "file_token", "") or "").strip()
        kind = str(getattr(imported, "doc_type", "") or "").strip()
        if token:
            store.save_file_source(ready.id, kind or "file", token)
        return ready

    def version_payload(version):
        body = version.public()
        body["origin"] = public_target(store.file_source(version.id))
        return body

    def feishu_material_error(exc: Exception) -> JSONResponse | None:
        if isinstance(exc, FeishuGrantMissing):
            return JSONResponse({"error": "feishu_user_token_missing"}, status_code=409)
        if isinstance(exc, UnsupportedDocType):
            return JSONResponse({"error": "unsupported_doc_type"}, status_code=400)
        if isinstance(exc, FeishuMetaError):
            return JSONResponse({"error": "feishu_meta_failed"}, status_code=502)
        if isinstance(exc, PermanentFailure):
            return JSONResponse({"error": "feishu_download_failed", "message": str(exc)}, status_code=502)
        if isinstance(exc, FeishuExportError):
            return JSONResponse({"error": "feishu_export_failed"}, status_code=502)
        if isinstance(exc, ValueError):
            code = str(exc)
            if code == "empty_response":
                return JSONResponse({"error": "empty_response"}, status_code=422)
            if code == "too_large":
                return JSONResponse({"error": "too_large"}, status_code=413)
            if code == "invalid_file_token":
                return JSONResponse({"error": "invalid_file_token"}, status_code=400)
            if code in {
                "rule_required",
                "unknown_rule",
                "target_required",
                "invalid_role",
                "invalid_compare_file_tokens",
            }:
                return JSONResponse({"error": code}, status_code=400)
            if code == "idempotency_conflict":
                return JSONResponse({"error": code}, status_code=409)
            return JSONResponse({"error": "invalid_upload"}, status_code=400)
        if isinstance(exc, (ObjectExists, ObjectMissing)):
            return JSONResponse({"error": "invalid_upload"}, status_code=400)
        if isinstance(exc, KeyError):
            return JSONResponse({"error": "access_denied"}, status_code=403)
        return None

    @app.get("/integrations/feishu/files", response_model=wc.DriveFilesList)
    def feishu_files_list(request: Request, folder_token: str = "", page_token: str = ""):
        from product.feishu_drive import list_drive_folder

        session = session_of(request)
        if not session:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        if not session.access_token:
            return JSONResponse({"error": "feishu_user_token_missing"}, status_code=409)
        try:
            return JSONResponse(list_drive_folder(http, session.access_token, folder_token, page_token))
        except ValueError:
            return JSONResponse({"error": "invalid_folder_query"}, status_code=400)
        except FeishuGrantMissing:
            return JSONResponse({"error": "feishu_user_token_missing"}, status_code=409)
        except FeishuMetaError:
            return JSONResponse({"error": "feishu_folder_failed"}, status_code=502)

    @app.get("/integrations/feishu/root-folder", response_model=wc.DriveFile)
    def feishu_root_folder(request: Request):
        session = session_of(request)
        if not session:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        if not session.access_token:
            return JSONResponse({"error": "feishu_user_token_missing"}, status_code=409)
        try:
            return PersonalDriveClient(http, session.access_token).root_folder()
        except UploadRejected as exc:
            if exc.needs_sign_in:
                return JSONResponse({"error": "feishu_user_token_missing"}, status_code=409)
            return JSONResponse({"error": "feishu_folder_failed"}, status_code=502)
        except UploadUnknown:
            return JSONResponse({"error": "feishu_folder_failed"}, status_code=502)

    @app.post("/file-uploads/{request_id}/feishu", response_model=wc.AuditUploadItem)
    def files_personal_upload(request_id: str, request: Request):
        session = session_of(request)
        if not session:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        if not session.access_token:
            return JSONResponse({"error": "feishu_user_token_missing"}, status_code=409)
        try:
            return store.upload_to_personal_drive(session.principal, request_id, PersonalDriveClient(http, session.access_token))
        except KeyError:
            return JSONResponse({"error": "access_denied"}, status_code=403)
        except ValueError as exc:
            conflict = str(exc) == "upload_request_conflict"
            return JSONResponse({"error": "upload_request_conflict" if conflict else "invalid_upload_request"}, status_code=409 if conflict else 400)

    @app.post("/integrations/feishu/files/import", response_model=wc.FileVersion, status_code=201, openapi_extra=wc.openapi_body(wc.FeishuFileImportRequest))
    def feishu_files_import(body: dict, request: Request) -> JSONResponse:
        session = session_of(request)
        if not session:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        if not session.access_token:
            return JSONResponse({"error": "feishu_user_token_missing"}, status_code=409)
        file_token = str(body.get("file_token") or "").strip()
        doc_type = str(body.get("doc_type") or "").strip() or None
        if not file_token:
            return JSONResponse({"error": "invalid_file_token"}, status_code=400)
        try:
            if "request_id" in body:
                ready = store.receive_drive_upload(session.principal, body["request_id"], file_token, doc_type, lambda: import_drive_material(http, session.access_token, file_token, doc_type))
            else:
                imported = import_drive_material(http, session.access_token, file_token, doc_type)
                ready = persist_imported(session.principal, imported)
        except Exception as exc:
            if isinstance(exc, ValueError) and str(exc) in {"upload_request_conflict", "upload_content_conflict"}:
                return JSONResponse({"error": str(exc)}, status_code=409)
            mapped = feishu_material_error(exc)
            if mapped:
                return mapped
            raise
        return JSONResponse(version_payload(ready), status_code=201)

    @app.get("/integrations/feishu/docs/links", response_model=wc.DocLinksResponse)
    def feishu_doc_links(request: Request, file_token: str = "") -> JSONResponse:
        session = session_of(request)
        if not session:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        if not session.access_token:
            return JSONResponse({"error": "feishu_user_token_missing"}, status_code=409)
        try:
            links = list_doc_links(http, session.access_token, file_token)
        except ValueError as exc:
            if str(exc) == "invalid_file_token":
                return JSONResponse({"error": "invalid_file_token"}, status_code=400)
            raise
        except FeishuGrantMissing:
            return JSONResponse({"error": "feishu_user_token_missing"}, status_code=409)
        except FeishuDocLinksError:
            return JSONResponse({"error": "feishu_doc_links_failed"}, status_code=502)
        return JSONResponse(
            {
                "doc_links": [
                    {
                        "token": item["token"],
                        "name": item["name"],
                        "doc_type": item["doc_type"],
                        "type": item["doc_type"],
                        "url": item["url"],
                    }
                    for item in links
                ]
            }
        )

    def _document_target(file_token: str) -> dict | None:
        token = file_token.strip()
        if not token or len(token) > 200 or "/" in token or ".." in token:
            return None
        return {"provider": "feishu", "object_kind": "docx", "object_ref": token}

    @app.put("/integrations/feishu/tasks/{task_id}/document", response_model=wc.TaskDocumentResponse, openapi_extra=wc.openapi_body(wc.TaskDocumentRequest))
    def feishu_task_document(task_id: str, body: dict, request: Request) -> JSONResponse:
        """Record the Feishu document a task was started from, before the task is accepted."""
        principal = principal_of(request)
        if principal is None:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        target = _document_target(str(body.get("file_token") or ""))
        if target is None:
            return JSONResponse({"error": "invalid_file_token"}, status_code=400)
        try:
            store.set_task_writeback(principal, task_id, target)
        except KeyError:
            return JSONResponse({"error": "access_denied"}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        return JSONResponse({"task_id": task_id})

    @app.get("/integrations/feishu/docs/audits", response_model=wc.AuditRecognitionTasks)
    def feishu_doc_audits(request: Request, file_token: str = "") -> JSONResponse:
        """The enterprise's audits started from one Feishu document, newest first."""
        principal = principal_of(request)
        if principal is None:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        target = _document_target(file_token)
        if target is None:
            return JSONResponse({"error": "invalid_file_token"}, status_code=400)
        try:
            tasks = store.list_audit_tasks(principal, 20, 0, target=target)
        except (KeyError, ValueError):
            return JSONResponse({"error": "access_denied"}, status_code=403)
        tasks.sort(key=lambda task: task["created_at"], reverse=True)
        return JSONResponse({"tasks": tasks, "next_offset": None})

    @app.get("/integrations/feishu/usage/quota", response_model=wc.QuotaEstimate)
    def feishu_usage_quota(request: Request, ai_item_id: str = "", target_count: int | None = Query(None, ge=0, le=200)) -> JSONResponse:
        from product.feishu_usage import estimate_audit

        session = session_of(request)
        if not session:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        if not session.access_token:
            return JSONResponse({"error": "feishu_user_token_missing"}, status_code=409)
        item_id = (ai_item_id or settings.feishu_ai_item_id or "").strip()
        if not item_id:
            return JSONResponse({"error": "feishu_ai_item_missing"}, status_code=409)
        consumed = store.trial_consumed_points(session.principal.tenant_id, item_id)
        remaining = remaining_trial_points(store.trial_quota(session.principal.tenant_id), consumed)
        partner = None
        try:
            partner = query_tenant_ai_item(http, session.access_token, item_id)
        except FeishuUsageError:
            partner = None
        if target_count is None:
            if partner is None:
                body = quota_unavailable("检查额度异常", "检查AI包额度时发生异常")
                # user_quota 0 here is not a balance; readers must not show it as one.
                body["unavailable"] = True
                body["remaining_trial_ai_points"] = remaining
                body["usage_charge_enabled"] = settings.usage_charge_enabled
                return JSONResponse(body)
            body = quota_payload(partner, remaining)
            body["usage_charge_enabled"] = settings.usage_charge_enabled
            return JSONResponse(body)
        return JSONResponse(estimate_audit(target_count, remaining, partner, settings.usage_charge_enabled))

    register_report_routes(app, store, session_of, http, settings)
    register_office_routes(app, store, principal_of, settings)

    @app.post("/integrations/feishu/rounds/{round_id}/writeback", dependencies=[Depends(signing)], response_model=wc.WritebackResponse)
    def feishu_round_writeback(round_id: str, request: Request) -> JSONResponse:
        session = session_of(request)
        if not session:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        if not session.access_token:
            return JSONResponse({"error": "feishu_user_token_missing"}, status_code=409)
        if denied := object_denied(store, session.principal, round_id, modify=True):
            return denied
        round_body = store.get_round(round_id, principal=session.principal)
        if round_body is None:
            return JSONResponse({"error": "access_denied"}, status_code=403)
        stored = store.round_writeback(round_id) or {}
        file_token = str(stored.get("object_ref") or "").strip() if stored.get("provider") == "feishu" else ""
        if not file_token:
            return JSONResponse({"error": "writeback_target_missing"}, status_code=409)
        return_url = round_return_url(settings.canonical_web_url(), round_body)
        try:
            result = write_round_history(http, session.access_token, file_token, round_body, return_url)
        except McpError as exc:
            return JSONResponse({"error": exc.code}, status_code=exc.status)
        except FeishuWritebackError as exc:
            code = str(exc)
            if code == "invalid_file_token":
                return JSONResponse({"error": code}, status_code=400)
            if code in {"round_incomplete", "round_has_errors"}:
                return JSONResponse({"error": code}, status_code=409)
            return JSONResponse({"error": "feishu_writeback_failed"}, status_code=502)
        result["round_id"] = round_body["id"]
        result["return_url"] = return_url
        return JSONResponse(result)

    @app.post("/isolated-dev/reap-staging")
    def isolated_dev_reap(body: dict, request: Request) -> JSONResponse:
        if settings.profile != "isolated-dev":
            return JSONResponse({"error": "not_found"}, status_code=404)
        if not principal_of(request):
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        try:
            max_age = int(body.get("max_age_seconds", 86400))
            reaped = store.reap_staging(max_age)
        except (TypeError, ValueError):
            return JSONResponse({"error": "invalid_age"}, status_code=400)
        return JSONResponse({"reaped": reaped})

    @app.post("/isolated-dev/sessions")
    def isolated_dev_session(body: dict) -> JSONResponse:
        if settings.profile != "isolated-dev":
            return JSONResponse({"error": "not_found"}, status_code=404)
        name = str(body.get("subject") or "")
        if name not in SUBJECTS:
            return JSONResponse({"error": "unknown_fixture"}, status_code=400)
        store.seed_isolated_dev()
        principal = store.principal_for_fixture(name)
        raw = store.create_session(principal)
        response = JSONResponse(principal.public())
        response.set_cookie(SESSION_COOKIE, raw, **_cookie_kwargs(settings))
        return response

    def quota_for(request, principal):
        session = session_of(request)
        if not session or session.principal != principal or not session.access_token:
            raise FeishuUsageError("feishu_user_token_missing")
        return query_tenant_ai_item(http, session.access_token, settings.feishu_ai_item_id)

    validate_meego_host, app.state.write_meego_round, app.state.meego_submissions = register_meego_routes(app, store, meego_store, session_of, http, settings)
    register_audit_routes(app, store, principal_of, quota_for)
    register_precheck_routes(app, store, principal_of)
    register_task_event_routes(app, store, principal_of)
    from api.fact_answers import register_fact_answer_routes

    register_fact_answer_routes(app, store, principal_of)
    from api.signoff_routes import register_signoff_routes

    register_signoff_routes(app, store, principal_of)
    from api.rule_questionnaires import register_rule_questionnaire_routes

    register_rule_questionnaire_routes(app, store, principal_of)
    from api.rulebooks import register_rulebook_routes

    register_rulebook_routes(app, store, principal_of, settings)
    register_rule_routes(app, store, principal_of)
    register_support_routes(app, principal_of, settings)
    register_template_routes(app, store, session_of, http, settings)
    register_sharing_routes(app, store, session_of, http, settings)
    register_feishu_jsapi_routes(app, store, session_of, http, settings)
    register_intent_routes(app, session_of)
    register_receipt_routes(app, store, session_of)
    register_usage_search_route(app, store, settings)
    from api.ops import register_ops_routes

    register_ops_routes(app, store, settings, session_of, http)
    wc.add_ui_contract(app)
    if settings.mcp_enabled:
        from api.mcp_server import install_mcp

        mcp_server = install_mcp(app, store, http, session_of)
    return app


app = create_app()
