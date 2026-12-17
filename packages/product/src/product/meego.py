"""Feishu Project (Meego) OpenAPI client for the plugin host.

Every work-item call carries the plugin token plus the bound person's
``X-User-Key`` and ``x-auth-mode: 1``, so Meego applies that person's own space
and object rights. Without the mode header some reads fall back to a compatible
mode that may return what the person cannot see:
https://project.feishu.cn/b/helpcenter/1p8d7djs/x7bjo7aw
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime
from typing import NotRequired, TypedDict, cast

import httpx

from product.logs import emit
from product.settings import MeegoConfigurationInstallation, Settings

TIMEOUT = httpx.Timeout(20.0)
FILE_TIMEOUT = httpx.Timeout(60.0, connect=20.0)
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
MAX_UPLOAD_BYTES = 100 * 1024 * 1024


# Feishu Project's own answers that this person may not do this: /b/helpcenter/1p8d7djs/5aueo3jr (10301 the operator has
# no rights in the space, 10302 resigned, 10404 no access to the space), 10001 "No Permission" / "Operation Not
# Permitted" on the work-item and file interfaces, 10005 not a space administrator.
NO_PERMISSION = frozenset({10001, 10005, 10301, 10302, 10404})
# 10211 Token Info Is Invalid (/b/helpcenter/1p8d7djs/5aueo3jr): the plugin token is not (or no longer) taken. That says
# nothing about the request or anyone's rights: the token is fetched again, and the call tried again later.
TOKEN_INVALID = 10211
# 更新工作项 (/b/helpcenter/1p8d7djs/3e73r2k5) answers 50006 both for "No right to edit" and for a value too long.
_NO_RIGHT = ("no right", "permission", "无权限", "没有权限")
# Reads are strict per person (x-auth-mode 1): a work item that answers with nothing is one this person cannot see.
_UNSEEN = "permission"


class MeegoError(Exception):
    """A Meego call failed. ``code`` is safe to return to the plugin."""

    def __init__(
        self, code: str, *, unknown: bool = False, refusal: str | None = None, platform: int | None = None, status: int | None = None, inner_code: int | None = None, request_id: str | None = None
    ):
        super().__init__(code)
        self.code = code
        # True when the request may have reached Meego and its effect is not known.
        self.unknown = unknown
        self.refusal = refusal or ("permission" if code in {"meego_access_denied", "meego_user_inactive"} else None)
        # Feishu Project's own error code, for telling people why in plain words; never shown as such.
        self.platform = platform
        self.status = status
        self.inner_code = inner_code
        self.request_id = request_id


@dataclass(frozen=True)
class MeegoUser:
    user_key: str
    tenant_key: str
    name: str = ""
    email: str = ""
    out_id: str = ""
    status: str = ""


@dataclass(frozen=True)
class WorkItemRef:
    project_key: str
    work_item_type_key: str
    work_item_id: str

    def object_ref(self) -> str:
        return f"{self.project_key}/{self.work_item_type_key}/{self.work_item_id}"

    @classmethod
    def parse(cls, value: str) -> WorkItemRef:
        parts = str(value or "").split("/")
        if len(parts) != 3 or not all(_safe_segment(p) for p in parts) or not parts[2].isdigit():
            raise ValueError("invalid_work_item")
        return cls(*parts)


class NativeField(TypedDict):
    field_key: str
    field_value: NotRequired[object]


class Attachment(TypedDict):
    uid: str
    name: str
    size: NotRequired[int | str]
    type: NotRequired[str]


def _fields(raw: object) -> list[NativeField]:
    if not isinstance(raw, list):
        raise MeegoError("meego_work_item_failed")
    seen = set()
    for entry in raw:
        key = entry.get("field_key") if isinstance(entry, dict) else None
        if not isinstance(key, str) or not key.strip() or key in seen:
            raise MeegoError("meego_work_item_failed")
        seen.add(key)
    return cast(list[NativeField], raw)


def _attachments(raw: object) -> list[Attachment]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise MeegoError("meego_work_item_failed")
    for value in raw:
        if not isinstance(value, dict) or any(not isinstance(value.get(key), str) or not value[key].strip() for key in ("uid", "name")):
            raise MeegoError("meego_work_item_failed")
    return cast(list[Attachment], raw)


def _item_row(payload: dict, item: WorkItemRef) -> dict:
    """Never use another item's field values as evidence of delivery or permission."""
    rows = payload.get("data")
    if not isinstance(rows, list) or any(not isinstance(row, dict) or not str(row.get("id")).isdigit() for row in rows):
        raise MeegoError("meego_work_item_failed")
    if not any(str(row["id"]) == item.work_item_id for row in rows):
        raise MeegoError("meego_work_item_not_found", refusal=_UNSEEN)
    if len(rows) != 1:
        raise MeegoError("meego_work_item_failed")
    _fields(rows[0].get("fields"))
    return rows[0]


# 终止 is the work item state "closed" (/b/helpcenter/1p8d7djs/z2ox1bjb: it excludes every other state when queried).
ABORTED_STATE = "closed"


def sources_visible(materials: Sequence[Mapping] | None, visible: set[tuple[str, str]]) -> bool:
    """Opinion text can draw on any input, including reference files. Check every original field and file
    against the current viewer's work-item response. Unknown historical provenance grants no access."""
    if not materials:
        return False
    return all(isinstance(file, Mapping) and (file.get("field_key"), file.get("uid")) in visible for file in materials)


def _ended(status: object) -> bool:
    """The work item was terminated or reached its end state (获取工作项详情 work_item_status, /b/helpcenter/1p8d7djs/r9jxqxnd):
    ``state_key`` "closed" or ``is_archived_state`` true. Anything else, or nothing read, is not taken for ended."""
    return isinstance(status, dict) and (status.get("state_key") == ABORTED_STATE or status.get("is_archived_state") is True)


def _safe_segment(value: str) -> bool:
    return bool(value) and len(value) <= 128 and all(c.isalnum() or c in "_-" for c in value)


def work_item_url(settings, item: WorkItemRef) -> str:
    """The work item's page in Feishu Project; the space key resolves to the space's own address."""
    return f"{settings.meego_base_url.rstrip('/')}/{item.project_key}/{item.work_item_type_key}/detail/{item.work_item_id}"


def work_item(project_key: str, work_item_type_key: str, work_item_id: str) -> WorkItemRef:
    return WorkItemRef.parse(f"{project_key}/{work_item_type_key}/{work_item_id}")


def _request_id(response: httpx.Response, errors: list[dict]) -> str | None:
    candidates = [response.headers.get("X-Tt-Logid"), response.headers.get("X-Request-Id"), *(e.get("log_id") for e in errors)]
    return next((value for value in candidates if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", value)), None)


class MeegoClient:
    _lock = threading.Lock()
    _tokens: dict[tuple[str, str], tuple[str, float]] = {}
    _refreshing: dict[tuple[str, str], Future[str]] = {}

    def __init__(
        self,
        http: httpx.Client,
        settings: Settings,
        *,
        plugin_id: str = "",
        installations: Callable[[], Sequence[MeegoConfigurationInstallation]] | None = None,
        on_removed: Callable[[MeegoConfigurationInstallation], None] | None = None,
    ):
        self.on_removed = on_removed
        self.installations = installations or (lambda: ())
        self.http = http
        self.settings = settings
        self.base = settings.meego_base_url.rstrip("/")
        # A customer enterprise may run its own copy of the plugin; its codes and calls carry that plugin.
        self._plugin_id = plugin_id.strip() or settings.meego_plugin_id.strip()

    @property
    def plugin_id(self) -> str:
        return self._plugin_id

    @property
    def plugin_secret(self) -> str:
        return self.settings.meego_plugin_secret_for(self._plugin_id)

    def _json(self, response: httpx.Response, stage: str, *, write: bool = False) -> dict:
        """Decode ordinary, nested and file replies. Only a confirmed write may skip readback."""
        status = response.status_code
        try:
            body = response.json()
        except ValueError:
            body = None
        payload = body if isinstance(body, dict) else {}
        nested = [payload[key] for key in ("err", "error") if payload.get(key) is not None]
        errors = [value for value in nested if isinstance(value, dict)]
        codes = [payload[key] for key in ("err_code", "code") if key in payload]
        inner = [error["code"] for error in errors if "code" in error]
        malformed = len(nested) != len(errors) or any(type(value) is not int for value in (*codes, *inner))
        inner_code = next((value for value in inner if type(value) is int and value), None)
        code = next((value for value in codes if type(value) is int and value), inner_code)
        failure = f"meego_{stage}_failed"

        def fail(reason: str = failure, *, unknown: bool = False, refusal: str | None = None) -> MeegoError:
            request_id = _request_id(response, errors)
            emit("meego_response_failed", level=logging.WARNING, stage=stage, status=status, platform=code, inner_code=inner_code, meego_request_id=request_id, unknown=unknown, refusal=refusal)
            return MeegoError(reason, unknown=unknown, refusal=refusal, platform=code, status=status, inner_code=inner_code, request_id=request_id)

        if status >= 500:
            raise fail(unknown=True)
        if status == 429:
            raise fail("meego_unavailable")
        if malformed:
            raise fail(unknown=write and response.is_success)
        if TOKEN_INVALID in (code, inner_code):
            # A late rejection of an old request must not evict a newer token.
            key = self.base, self.plugin_id
            with self._lock:
                cached = self._tokens.get(key)
                if cached and cached[0] == response.request.headers.get("X-Plugin-Token"):
                    del self._tokens[key]
            raise fail()
        if code is not None:
            reported = {code, inner_code}
            message = " ".join(str(entry.get(key) or "") for entry in (payload, *errors) for key in ("err_msg", "msg", "message")).lower()
            permission = bool(NO_PERMISSION & reported) or (50006 in reported and any(word in message for word in _NO_RIGHT))
            if stage != "plugin_token" and reported.intersection((10001, 30005, 1000052062, 1000052063, 1000050255)):
                failure = "meego_access_denied"
            raise fail(failure, refusal=None if stage == "plugin_token" else "permission" if permission else "request")
        # Every current read asks for one object or a complete list. A partial page cannot prove absence.
        data = payload.get("data")
        if not write and (payload.get("has_more") or (isinstance(data, dict) and data.get("has_more"))):
            raise fail()
        read_result = "data" in payload or (stage == "installation" and "tenant" in payload)
        if not response.is_success or (write and not (codes or inner)) or (not write and not read_result):
            raise fail(unknown=write and response.is_success)
        return payload

    def plugin_token(self) -> str:
        key = (self.base, self.plugin_id)
        with self._lock:
            cached = self._tokens.get(key)
            if cached and cached[1] > time.monotonic() + 60:
                return cached[0]
            pending = self._refreshing.get(key)
            if pending is None:
                refresh: Future[str] = Future()
                self._refreshing[key] = refresh
        if pending is not None:
            return pending.result()
        try:
            token, expire = self._fetch_token()
            with self._lock:
                self._tokens[key] = (token, time.monotonic() + expire)
            refresh.set_result(token)
            return token
        except BaseException as exc:
            refresh.set_exception(exc)
            raise
        finally:
            with self._lock:
                del self._refreshing[key]

    def _fetch_token(self) -> tuple[str, int]:
        try:
            response = self.http.post(
                self.base + "/open_api/authen/plugin_token",
                json={"plugin_id": self.plugin_id, "plugin_secret": self.plugin_secret, "type": 0},
                timeout=TIMEOUT,
            )
        except httpx.HTTPError:
            raise MeegoError("meego_unavailable") from None
        data = self._json(response, "plugin_token").get("data")
        if not isinstance(data, dict):
            raise MeegoError("meego_plugin_token_failed")
        token, expire = data.get("token"), data.get("expire_time", 7200)
        if not isinstance(token, str) or not token.strip() or type(expire) is not int or expire <= 0:
            raise MeegoError("meego_plugin_token_failed")
        return token, expire

    def person_headers(self, user_key: str) -> dict[str, str]:
        """Plugin token used as this person, with reads strictly limited to what they may see."""
        if not user_key.strip():
            raise MeegoError("meego_auth_failed")
        return {"X-Plugin-Token": self.plugin_token(), "X-User-Key": user_key, "x-auth-mode": "1"}

    def _post(self, path: str, body: dict, user_key: str, stage: str, *, write: bool = False, file: tuple[str, bytes, str] | None = None) -> dict:
        headers = self.person_headers(user_key)
        try:
            if file is None:
                response = self.http.post(self.base + path, json=body, headers=headers, timeout=TIMEOUT)
            else:
                response = self.http.post(self.base + path, data=body, files={"file": file}, headers=headers, timeout=FILE_TIMEOUT)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            # Never sent: Feishu Project could not be reached, which says nothing about this person's rights.
            raise MeegoError("meego_unavailable") from None
        except httpx.HTTPError:
            raise MeegoError(f"meego_{stage}_failed", unknown=True) from None
        return self._json(response, stage, write=write)

    def exchange_code(self, code: str, *, allowed_statuses: tuple[str, ...] | None = None) -> MeegoUser:
        """Exchange a host auth code issued to this client's plugin for the person it names."""
        try:
            response = self.http.post(
                self.base + "/open_api/authen/user_plugin_token",
                json={"code": code, "grant_type": "authorization_code"},
                headers={"X-Plugin-Token": self.plugin_token()},
                timeout=TIMEOUT,
            )
        except httpx.HTTPError:
            raise MeegoError("meego_unavailable") from None
        data = self._json(response, "auth").get("data") or {}
        if not isinstance(data, dict):
            raise MeegoError("meego_auth_failed")
        user_key, tenant_key = data.get("user_key"), data.get("saas_tenant_key")
        if not isinstance(user_key, str) or not user_key.strip() or not isinstance(tenant_key, str) or not tenant_key.strip():
            raise MeegoError("meego_auth_failed")
        user_key, tenant_key = user_key.strip(), tenant_key.strip()
        person = self.user(user_key, allowed_statuses=allowed_statuses)
        return MeegoUser(user_key, tenant_key, person["name"], person["email"], person["out_id"], person["status"])

    def user(self, user_key: str, *, allowed_statuses: tuple[str, ...] | None = None) -> dict[str, str]:
        payload = self._post("/open_api/user/query", {"user_keys": [user_key]}, user_key, "user")
        rows = payload.get("data") or []
        row = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else {}
        status = str(row.get("status") or "")
        if row.get("user_key") != user_key or len(rows) != 1:
            raise MeegoError("meego_auth_failed")
        if status not in (allowed_statuses if allowed_statuses is not None else ("", "activated")):
            raise MeegoError("meego_user_inactive")
        raw_names = row.get("name")
        names: dict = raw_names if isinstance(raw_names, dict) else {}
        name = str(row.get("name_cn") or names.get("zh_cn") or names.get("default") or row.get("name_en") or "")
        return {"name": name, "email": str(row.get("email") or ""), "out_id": str(row.get("out_id") or ""), "status": status}

    def administered_space(self, user_key: str, project_key: str) -> dict:
        project = self.project(user_key, project_key)
        administrators = project.get("administrators")
        if not isinstance(administrators, list) or user_key not in administrators:
            raise MeegoError("meego_access_denied")
        return project

    def field_catalog(self, user_key: str, project_key: str, type_key: str) -> list[dict]:
        data = self._post(f"/open_api/{project_key}/field/all", {"work_item_type_key": type_key}, user_key, "field").get("data")
        if not isinstance(data, list) or any(not isinstance(f, dict) or any(not isinstance(f.get(key), str) or not f[key].strip() for key in ("field_key", "field_type_key")) for f in data):
            raise MeegoError("meego_field_failed")
        if len({f["field_key"] for f in data}) != len(data):
            raise MeegoError("meego_field_failed")
        return data

    def work_item_row(self, user_key: str, item: WorkItemRef, *, workflow: bool) -> dict:
        query: dict = {"work_item_ids": [int(item.work_item_id)]}
        if workflow:
            query["expand"] = {"need_workflow": True}
        payload = self._post(f"/open_api/{item.project_key}/work_item/{item.work_item_type_key}/query", query, user_key, "work_item")
        return _item_row(payload, item)

    def work_item_files(self, user_key: str, item: WorkItemRef, bound: Mapping[str, Mapping], *, scope: Mapping, row: dict | None = None) -> dict:
        """Read only the chosen form. The instance defines its form fields, the catalog their types."""
        node_scope = scope["kind"] == "node"
        if row is None:
            row = self.work_item_row(user_key, item, workflow=node_scope)
        fields = _fields(row.get("fields"))
        if node_scope:
            workflow = row.get("workflow_infos")
            nodes = workflow.get("workflow_nodes") if isinstance(workflow, dict) else None
            if str(row.get("template_id")) != scope["template_id"] or not isinstance(nodes, list):
                raise MeegoError("meego_work_item_failed")
            matches = [node for node in nodes if isinstance(node, dict) and str(node.get("id")) == scope["node_id"]]
            if len(matches) != 1 or not isinstance(matches[0].get("fields"), list):
                raise MeegoError("meego_work_item_failed")
            fields = _fields(matches[0]["fields"])
        included = {f["field_key"] for f in fields}
        definitions = {
            f["field_key"]: f
            for f in self.field_catalog(user_key, item.project_key, item.work_item_type_key)
            if f["field_key"] in included and not f.get("is_obsoleted") and f["field_type_key"] == "multi_file"
        }
        held = {field["field_key"]: _attachments(field.get("field_value")) for field in fields if field["field_key"] in definitions}
        present = [key for key in bound if key in definitions]
        files = [
            {
                "uid": str(value["uid"]),
                "name": str(value["name"]),
                "size": str(value.get("size") or ""),
                "content_type": str(value.get("type") or ""),
                "field_key": key,
                "field_name": str(definitions[key].get("field_name") or ""),
                "type_code": str(bound[key]["type_code"]),
                "reference": bool(bound[key].get("reference")),
            }
            for key in present
            for value in held.get(key, [])
        ]
        others = [{"field_key": key, "name": str(f.get("field_name") or ""), "count": len(held[key])} for key, f in definitions.items() if key not in bound and held.get(key)]
        # A field listed in the catalog may be hidden from this person. A visible empty field still has a key.
        audit_fields_available = all(key in definitions for key, binding in bound.items() if not binding.get("reference"))
        return {
            "name": str(row.get("name") or ""),
            "files": files,
            "bound_field_keys": present,
            "watch_field_keys": list(definitions),
            "visible_sources": {(key, str(file["uid"])) for key, values in held.items() for file in values},
            "audit_fields_available": audit_fields_available,
            "others": others,
            "ended": _ended(row.get("work_item_status")),
        }

    def tenant(self, meego_tenant_key: str) -> dict:
        """The Feishu Project tenant as the plugin sees it: its name and the Feishu enterprise it belongs to."""
        try:
            response = self.http.get(self.base + "/open_api/commercial/tenant", params={"tenant_key": meego_tenant_key}, headers={"X-Plugin-Token": self.plugin_token()}, timeout=TIMEOUT)
            payload = self._json(response, "installation")
        except httpx.HTTPError:
            raise MeegoError("meego_unavailable") from None
        value = payload.get("data", payload)
        tenant = value.get("tenant") if isinstance(value, dict) else None
        if not isinstance(tenant, dict) or tenant.get("tenant_key") != meego_tenant_key:
            return {}
        name = tenant.get("tenant_name") or tenant.get("name")
        return {"name": name.strip() if isinstance(name, str) and name.strip() else None, "feishu_tenant_key": tenant.get("tenant_key_lark")}

    def installed_projects(self, meego_tenant_key: str) -> list[str]:
        """The spaces of a Feishu Project tenant the plugin is installed in."""
        try:
            response = self.http.post(self.base + "/open_api/tenant/projects/install/list", params={"tenant_key": meego_tenant_key}, headers={"X-Plugin-Token": self.plugin_token()}, timeout=TIMEOUT)
            data = self._json(response, "installation").get("data")
        except httpx.HTTPError:
            raise MeegoError("meego_unavailable") from None
        if not isinstance(data, dict) or data.get("tenant_key") != meego_tenant_key or not isinstance(data.get("project_key_list"), list):
            raise MeegoError("meego_installation_failed")
        projects = data["project_key_list"]
        if any(not isinstance(key, str) or not key for key in projects):
            raise MeegoError("meego_installation_failed")
        return projects

    def project(self, user_key: str, project_key: str) -> dict:
        """A space as this person sees it: its name and administrators."""
        data = self._post("/open_api/projects/detail", {"project_keys": [project_key], "user_key": user_key}, user_key, "project").get("data")
        project = data.get(project_key) if isinstance(data, dict) else None
        if not isinstance(project, dict) or project.get("project_key") != project_key:
            raise MeegoError("meego_access_denied")
        return project

    def installed(self, space: MeegoConfigurationInstallation) -> bool:
        """Read both sides from the provider. A failed lookup is not an uninstall."""
        if self.tenant(space.meego_tenant_key).get("feishu_tenant_key") != space.ppap_tenant_key:
            return False
        if space.project_key in self.installed_projects(space.meego_tenant_key):
            return True
        if self.on_removed:
            self.on_removed(space)
        return False

    def registered_for(self, item: WorkItemRef, tenant: str, payer: str, created_at: datetime) -> bool:
        """Queued work may outlive the binding that authorized it."""
        if not self.plugin_secret or not self.settings.tenant_allowed(payer):
            return False
        for space in self.installations():
            if (space.project_key, space.meego_tenant_key, space.ppap_tenant_key) == (item.project_key, tenant, payer):
                since = getattr(space, "enabled_at", None)
                return space.allows_type(item.work_item_type_key) and (since is None or (created_at >= since and self.installed(space)))
        return False

    def attachments(self, user_key: str, item: WorkItemRef, field_key: str) -> list[Attachment]:
        return _attachments(self.field_values(user_key, item, [field_key])[field_key])

    def upload_file(self, user_key: str, item: WorkItemRef, field_key: str, name: str, content: bytes, content_type: str = "application/pdf") -> None:
        """Append one file. The receipt gives no UID, so the caller must read the field back."""
        # source: lpm ai docs "添加附件 请求体 file field_key" (47zp0n7n). An empty file can yield a false success.
        if not field_key.strip() or not name.strip() or not content:
            raise MeegoError("meego_upload_failed", refusal="request")
        if len(content) > MAX_UPLOAD_BYTES:
            raise MeegoError("file_too_large", refusal="request")
        path = f"/open_api/{item.project_key}/work_item/{item.work_item_type_key}/{item.work_item_id}/file/upload"
        self._post(path, {"field_key": field_key}, user_key, "upload", write=True, file=(name, content, content_type))

    def delete_file(self, user_key: str, item: WorkItemRef, field_key: str, uid: str) -> None:
        """Remove only the attachment identified by its opaque UID in the specified field."""
        # source: lpm ai docs "删除附件 uuids 请求示例" (lhvqwtl0).
        if not field_key.strip() or not isinstance(uid, str) or not uid.strip():
            raise MeegoError("meego_delete_failed", refusal="request")
        body = {"project_key": item.project_key, "work_item_id": item.work_item_id, "field_key": field_key, "uuids": [uid]}
        self._post("/open_api/file/delete", body, user_key, "delete", write=True)

    def download(self, user_key: str, item: WorkItemRef, uid: str) -> bytes:
        headers = {**self.person_headers(user_key), "Content-Type": "application/json"}
        url = f"{self.base}/open_api/{item.project_key}/work_item/{item.work_item_type_key}/{item.work_item_id}/file/download"
        try:
            with self.http.stream("POST", url, json={"uuid": uid}, headers=headers, timeout=FILE_TIMEOUT) as response:
                if not response.is_success or "json" in response.headers.get("content-type", "").lower():
                    response.read()
                    self._json(response, "download")
                    raise MeegoError("meego_download_failed")
                chunks, total = [], 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise MeegoError("file_too_large")
                    chunks.append(chunk)
        except httpx.HTTPError:
            raise MeegoError("meego_download_failed") from None
        return b"".join(chunks)

    def _put(self, path: str, body: dict, user_key: str, stage: str, *, idempotency: str) -> dict:
        headers = {**self.person_headers(user_key), "X-IDEM-UUID": idempotency}
        try:
            response = self.http.put(self.base + path, json=body, headers=headers, timeout=TIMEOUT)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise MeegoError("meego_unavailable") from None
        except httpx.HTTPError:
            raise MeegoError(f"meego_{stage}_failed", unknown=True) from None
        return self._json(response, stage, write=True)

    def _field_value(self, user_key: str, item: WorkItemRef, field_key: str, *, markdown: bool = False) -> dict | None:
        """One field of this work item as Feishu Project returns it now, or None when the work item has no value there."""
        body: dict = {"work_item_ids": [int(item.work_item_id)], "fields": [field_key]}
        if markdown:
            body["expand"] = {"need_rich_text_mark_down": True}
        payload = self._post(f"/open_api/{item.project_key}/work_item/{item.work_item_type_key}/query", body, user_key, "work_item")
        row = _item_row(payload, item)
        return next((field for field in row["fields"] if isinstance(field, dict) and field.get("field_key") == field_key), None)

    def field_option(self, user_key: str, item: WorkItemRef, field_key: str) -> str | None:
        """The option id a single-select field holds on this work item now, or None when empty."""
        field = self._field_value(user_key, item, field_key)
        value = field.get("field_value") if field else None
        if isinstance(value, dict):
            value = value.get("value")
        return str(value) if value not in (None, "") else None

    def field_values(self, user_key: str, item: WorkItemRef, field_keys: Sequence[str]) -> dict[str, object]:
        """A missing field and an explicit null both yield None. Use work_item_row when field visibility matters."""
        payload = self._post(f"/open_api/{item.project_key}/work_item/{item.work_item_type_key}/query", {"work_item_ids": [int(item.work_item_id)], "fields": list(field_keys)}, user_key, "work_item")
        row = _item_row(payload, item)
        read = {field.get("field_key"): field.get("field_value") for field in row["fields"] if isinstance(field, dict)}
        return {key: read.get(key) for key in field_keys}

    def set_field(self, user_key: str, item: WorkItemRef, field_key: str, option: tuple[str, str] | None, idempotency: str) -> None:
        """Set a single-select field to an option (label, id), or clear it with None."""
        value = {"label": option[0], "value": option[1]} if option else None
        self._put(
            f"/open_api/{item.project_key}/work_item/{item.work_item_type_key}/{item.work_item_id}",
            {"update_fields": [{"field_key": field_key, "field_value": value}]},
            user_key,
            "field_update",
            idempotency=idempotency,
        )

    def field_markdown(self, user_key: str, item: WorkItemRef, field_key: str) -> str:
        """A rich-text field as Markdown, or its plain text when Feishu Project gives no Markdown; empty when it holds nothing."""
        field = self._field_value(user_key, item, field_key, markdown=True) or {}
        written, value = field.get("field_value_markdown"), field.get("field_value")
        if isinstance(written, dict) and written.get("markdown"):
            return str(written["markdown"])
        return str(value.get("doc_text") or "") if isinstance(value, dict) else value if isinstance(value, str) else ""

    def field_text(self, user_key: str, item: WorkItemRef, field_key: str) -> str:
        """Plain text visible in a rich-text field, without a second copy of the Markdown."""
        value = self.field_values(user_key, item, [field_key])[field_key]
        return str(value.get("doc_text") or "") if isinstance(value, dict) else value if isinstance(value, str) else ""

    def set_markdown(self, user_key: str, item: WorkItemRef, field_key: str, markdown: str, idempotency: str) -> None:
        """Replace a rich-text field with Markdown: /b/helpcenter/1p8d7djs/3e73r2k5 (field_value_markdown)."""
        self.set_rich_fields(user_key, item, {field_key: markdown}, idempotency)

    def set_rich_fields(self, user_key: str, item: WorkItemRef, values: Mapping[str, str], idempotency: str) -> None:
        """Write a set of rich-text fields. An empty value clears a previous note."""
        updates = [{"field_key": key, "field_value_markdown": {"markdown": text}} if text else {"field_key": key, "field_value": None} for key, text in values.items()]
        self._put(
            f"/open_api/{item.project_key}/work_item/{item.work_item_type_key}/{item.work_item_id}",
            {"update_fields": updates},
            user_key,
            "field_update",
            idempotency=idempotency,
        )
