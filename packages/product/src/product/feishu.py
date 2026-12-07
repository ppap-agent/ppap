"""Feishu store-app event and OAuth helpers. Application identity is not email."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, cast
from urllib.parse import urlencode

import httpx

from product.identity import constant_time_equal
from product.settings import Settings

AUTHORIZE_URL = "https://accounts.feishu.cn/open-apis/authen/v1/authorize"
TOKEN_URL = "https://open.feishu.cn/open-apis/authen/v2/oauth/token"
USER_INFO_URL = "https://open.feishu.cn/open-apis/authen/v1/user_info"


@dataclass(frozen=True)
class Challenge:
    value: str


@dataclass(frozen=True)
class AppTicket:
    value: str
    issued_at: Decimal | None = None


@dataclass(frozen=True)
class CardAction:
    """A start button on a card sent before signing moved to the Web; it only answers with a pointer to the page."""

    tenant_key: str
    subject: str
    notification_id: str
    message_id: str


# The signing calls a card button may make (#355, CR-06): the same route the Web calls, as the person who clicked.
CARD_CALLS = (re.compile(r"/audit-tasks/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/confirm"),)


@dataclass(frozen=True)
class CardCall:
    """A card button's signing call: who clicked (Feishu-verified), on which message, and the route with its body."""

    tenant_key: str
    subject: str
    message_id: str
    method: str
    path: str
    body: dict


@dataclass(frozen=True)
class EncryptedEvent:
    pass


@dataclass(frozen=True)
class UnknownEvent:
    pass


@dataclass(frozen=True)
class UnauthenticatedEvent:
    pass


@dataclass(frozen=True)
class AppMismatch:
    pass


@dataclass(frozen=True)
class UserTokens:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    access_expires_at: datetime
    refresh_expires_at: datetime


def callback_url(settings: Settings) -> str:
    return settings.public_api_url.rstrip("/") + "/login/feishu/callback"


# Every user-identity scope the app has enabled, requested at each sign-in. Feishu grants a person only what an
# authorization page asked them for, so a scope left out here is missing for everyone who first signed in after it was
# left out (2026-12-01: new tenants could not upload to their own Drive). Keep in step with the app's enabled list.
USER_SCOPES = (
    "offline_access",
    "tenant:tenant:readonly",
    "partner_ai:credential:write",
    "partner_ai:tenant_ai_item:read",
    "drive:drive",
    "drive:drive.metadata:readonly",
    "drive:drive.search:readonly",
    "drive:file",
    "drive:file:readonly",
    "drive:file:upload",
    "drive:file:download",
    "docs:doc",
    "docs:document.comment:write_only",
    "docs:document.media:upload",
    "docs:permission.member:auth",
    "docs:permission.setting:read",
    "docs:permission.setting:write_only",
    "docx:document",
    "docx:document:create",
    "docx:document:readonly",
    "docx:document:write_only",
    "docx:document.block:convert",
)


def authorize_url(settings: Settings, state: str) -> str:
    params = {
        "client_id": settings.feishu_app_id,
        "response_type": "code",
        "redirect_uri": callback_url(settings),
        "state": state,
        "scope": " ".join(USER_SCOPES),
    }
    return AUTHORIZE_URL + "?" + urlencode(params)


def event_token(body: dict) -> str:
    header_value = body.get("header")
    header = header_value if isinstance(header_value, dict) else {}
    token = header.get("token") or body.get("token") or ""
    return token.strip() if isinstance(token, str) else ""


def event_app_id(body: dict) -> str:
    header_value = body.get("header")
    event_value = body.get("event")
    header = header_value if isinstance(header_value, dict) else {}
    event = event_value if isinstance(event_value, dict) else {}
    app_id = header.get("app_id") or event.get("app_id") or ""
    return app_id.strip() if isinstance(app_id, str) else ""


def ticket_event_time(body: dict, header: dict) -> Decimal | None:
    """P1 ts is decimal seconds; P2 create_time is integer milliseconds."""
    raw = header.get("create_time") if body.get("schema") == "2.0" else body.get("ts")
    pattern = r"[0-9]{1,16}" if body.get("schema") == "2.0" else r"[0-9]{1,12}(?:\.[0-9]{1,18})?"
    if not isinstance(raw, str) or not re.fullmatch(pattern, raw):
        return None
    issued_at = Decimal(raw) / 1000 if body.get("schema") == "2.0" else Decimal(raw)
    return issued_at if 0 < issued_at <= Decimal(str(datetime.now(timezone.utc).timestamp())) + 300 else None


def parse_event(body: dict) -> Challenge | AppTicket | CardAction | CardCall | EncryptedEvent | UnknownEvent:
    if not isinstance(body, dict):
        return UnknownEvent()
    if body.get("type") == "url_verification" or "challenge" in body and not body.get("event"):
        challenge = body.get("challenge")
        if isinstance(challenge, str) and challenge:
            return Challenge(challenge)
    if body.get("encrypt") and not body.get("event"):
        return EncryptedEvent()
    event_value = body.get("event")
    header_value = body.get("header")
    event = event_value if isinstance(event_value, dict) else {}
    header = header_value if isinstance(header_value, dict) else {}
    ticket = event.get("app_ticket")
    event_type = header.get("event_type") or event.get("type") or body.get("type")
    if event_type == "app_ticket" and isinstance(ticket, str) and ticket.strip():
        return AppTicket(ticket.strip(), ticket_event_time(body, header))
    if event_type == "card.action.trigger" and body.get("schema") == "2.0":
        operator, action, context = (event.get(key) for key in ("operator", "action", "context"))
        if not isinstance(operator, dict) or not isinstance(action, dict) or not isinstance(context, dict):
            return UnknownEvent()
        value = action.get("value")
        if action.get("tag") != "button" or not isinstance(value, dict):
            return UnknownEvent()
        who = (operator.get("tenant_key"), operator.get("open_id"), context.get("open_message_id"))
        if not all(isinstance(field, str) and field.strip() and len(field) <= 256 for field in who):
            return UnknownEvent()
        tenant_key, subject, message_id = (cast(str, field).strip() for field in who)
        call = value.get("call")
        if set(value) == {"call"} and isinstance(call, dict) and set(call) == {"method", "path", "body"}:
            if call["method"] == "POST" and isinstance(call["path"], str) and any(route.fullmatch(call["path"]) for route in CARD_CALLS) and isinstance(call["body"], dict):
                return CardCall(tenant_key, subject, message_id, call["method"], call["path"], call["body"])
            return UnknownEvent()
        if set(value) == {"action", "notification_id"} and value["action"] == "confirm_audit_task" and isinstance(value["notification_id"], str) and value["notification_id"].strip():
            return CardAction(tenant_key, subject, value["notification_id"].strip(), message_id)
    return UnknownEvent()


def accept_event(settings: Settings, body: dict) -> Challenge | AppTicket | CardAction | CardCall | EncryptedEvent | UnknownEvent | UnauthenticatedEvent | AppMismatch:
    """Feishu Verification Token plus app_id binding. Not a generic webhook framework."""
    parsed = parse_event(body)
    if isinstance(parsed, (EncryptedEvent, UnknownEvent)):
        return parsed
    expected = settings.feishu_verification_token.strip()
    got = event_token(body)
    if not expected or not got or not constant_time_equal(got, expected):
        return UnauthenticatedEvent()
    if isinstance(parsed, (AppTicket, CardAction, CardCall)):
        app_id = event_app_id(body)
        if not app_id or app_id != settings.feishu_app_id:
            return AppMismatch()
        if isinstance(parsed, AppTicket):
            event = body.get("event")
            if isinstance(event, dict) and "app_id" in event and event["app_id"] != settings.feishu_app_id:
                return AppMismatch()
    return parsed


class FeishuError(Exception):
    pass


class RefreshNotSent(FeishuError):
    """The transport failed before it could send the refresh request."""


def _seconds(value: object) -> int:
    try:
        return max(0, int(cast(Any, value)))
    except (TypeError, ValueError):
        return 0


def _user_tokens(http, payload_body: dict) -> UserTokens:
    try:
        response = http.post(
            TOKEN_URL,
            json=payload_body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            timeout=20,
        )
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("invalid_token_response")
    except (httpx.HTTPError, ValueError) as error:
        if payload_body.get("grant_type") != "authorization_code":
            raise
        raise FeishuError("token_exchange_failed") from error
    token = payload.get("access_token")
    if response.status_code >= 400 or payload.get("code") not in (0, None) or not token:
        raise FeishuError("token_exchange_failed")
    now = datetime.now(timezone.utc)
    access_expires = now + timedelta(seconds=_seconds(payload.get("expires_in")))
    refresh_value = payload.get("refresh_token")
    refresh = refresh_value if isinstance(refresh_value, str) else ""
    if refresh:
        refresh_expires = now + timedelta(seconds=_seconds(payload.get("refresh_token_expires_in")))
    else:
        refresh_expires = access_expires
    return UserTokens(str(token), refresh, access_expires, refresh_expires)


def exchange_code(http, settings: Settings, code: str, redirect_uri: str | None = None) -> UserTokens:
    payload = {
        "grant_type": "authorization_code",
        "client_id": settings.feishu_app_id,
        "client_secret": settings.feishu_app_secret,
        "code": code,
    }
    uri = (redirect_uri or "").strip()
    if uri:
        payload["redirect_uri"] = uri
    else:
        payload["redirect_uri"] = callback_url(settings)
    return _user_tokens(http, payload)


def exchange_host_code(http, settings: Settings, code: str, redirect_uri: str | None = None) -> UserTokens:
    payload = {
        "grant_type": "authorization_code",
        "client_id": settings.feishu_app_id,
        "client_secret": settings.feishu_app_secret,
        "code": code,
    }
    uri = (redirect_uri or "").strip()
    if uri:
        payload["redirect_uri"] = uri
    return _user_tokens(http, payload)


def refresh_user_token(http, settings: Settings, refresh_token: str) -> UserTokens:
    if not refresh_token:
        raise FeishuError("refresh_token_missing")
    try:
        return _user_tokens(
            http,
            {
                "grant_type": "refresh_token",
                "client_id": settings.feishu_app_id,
                "client_secret": settings.feishu_app_secret,
                "refresh_token": refresh_token,
            },
        )
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        raise RefreshNotSent("provider_temporarily_unavailable") from None


def user_info(http, user_access_token: str) -> dict[str, str]:
    try:
        response = http.get(
            USER_INFO_URL,
            headers={"Authorization": "Bearer " + user_access_token, "Content-Type": "application/json"},
            timeout=20,
        )
        payload = response.json()
    except (httpx.HTTPError, ValueError) as error:
        raise FeishuError("user_info_unavailable") from error
    if not isinstance(payload, dict):
        raise FeishuError("user_info_unavailable")
    data = payload.get("data")
    if not isinstance(data, dict):
        data = payload
    tenant_key = str(data.get("tenant_key") or data.get("tenantKey") or "").strip()
    subject = str(data.get("open_id") or data.get("openId") or "").strip()
    if response.status_code >= 400 or payload.get("code") not in (None, 0) or not tenant_key or not subject:
        raise FeishuError("user_info_missing_tenant_or_subject")
    return {
        "tenant_key": tenant_key,
        "subject": subject,
        "display_name": str(data.get("name") or ""),
        **{key: data[key].strip() for key in ("mobile", "email", "enterprise_email", "union_id") if isinstance(data.get(key), str)},
    }
