"""Feishu Project (Meego) OpenAPI client for the plugin host.

Every work-item call carries the plugin token plus the bound person's
``X-User-Key`` and ``x-auth-mode: 1``, so Meego applies that person's own space
and object rights. Without the mode header some reads fall back to a compatible
mode that may return what the person cannot see:
https://project.feishu.cn/b/helpcenter/1p8d7djs/x7bjo7aw
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

import httpx

from product.meego_fields import StandardField, own
from product.settings import MeegoConfigurationInstallation, Settings

TIMEOUT = httpx.Timeout(20.0)
DOWNLOAD_TIMEOUT = httpx.Timeout(60.0, connect=20.0)
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024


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

    def __init__(self, code: str, *, unknown: bool = False, refusal: str | None = None, platform: int | None = None):
        super().__init__(code)
        self.code = code
        # True when the request may have reached Meego and its effect is not known.
        self.unknown = unknown
        self.refusal = refusal or ("permission" if code in {"meego_access_denied", "meego_user_inactive"} else None)
        # Feishu Project's own error code, for telling people why in plain words; never shown as such.
        self.platform = platform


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


def _item_row(payload: dict, item: WorkItemRef) -> dict:
    """Never use another item's field values as evidence of delivery or permission."""
    rows = payload.get("data")
    matches = [r for r in rows if isinstance(r, dict) and str(r.get("id")) == item.work_item_id] if isinstance(rows, list) else []
    if not matches:
        raise MeegoError("meego_work_item_not_found", refusal=_UNSEEN)
    if len(matches) != 1 or not isinstance(matches[0].get("fields"), list):
        raise MeegoError("meego_work_item_failed")
    return matches[0]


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


def _error_code(payload: dict) -> int | None:
    for key in ("err_code", "code"):
        if isinstance(payload.get(key), int):
            return payload[key]
    error = payload.get("error")
    if isinstance(error, dict) and isinstance(error.get("code"), int):
        return error["code"]
    return None


def _message(payload: dict) -> str:
    """Feishu Project's own words about an error, outer and inner, as one string."""
    error = next((value for value in (payload.get("error"), payload.get("err")) if isinstance(value, dict)), {})
    return " ".join(str(text) for text in (payload.get("err_msg"), payload.get("msg"), error.get("msg")) if text)


class MeegoClient:
    _lock = threading.Lock()
    _tokens: dict[tuple[str, str], tuple[str, float]] = {}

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
        self.installations = installations or (lambda: settings.meego_configuration_installations.get(self.plugin_id, ()))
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

    def _json(self, response: httpx.Response, stage: str) -> dict:
        """The answer's body, or the failure it tells."""
        try:
            payload = response.json()
        except ValueError:
            raise MeegoError(f"meego_{stage}_failed", unknown=response.status_code >= 500) from None
        if not isinstance(payload, dict):
            raise MeegoError(f"meego_{stage}_failed", unknown=response.status_code >= 500)
        code = _error_code(payload)
        if response.status_code >= 500:
            raise MeegoError(f"meego_{stage}_failed", unknown=True)
        if response.status_code == 429:
            # Too many requests: nothing was done, and Feishu Project will take it later.
            raise MeegoError("meego_unavailable")
        if code == TOKEN_INVALID:
            with self._lock:
                self._tokens.pop((self.base, self.plugin_id), None)
            raise MeegoError(f"meego_{stage}_failed", platform=code)
        if response.status_code >= 400 and code in (None, 0):
            # Refused without Feishu Project's own code (a gateway, say): nothing says the request itself is wrong.
            raise MeegoError(f"meego_{stage}_failed")
        if response.status_code >= 400 or (code not in (None, 0)):
            message = _message(payload)
            refusal = "permission" if code in NO_PERMISSION or (code == 50006 and any(word in message.lower() for word in _NO_RIGHT)) else "request"
            # Another space, a wrong space key or no rights all read as no access, never as a service fault.
            if code in (10001, 30005, 1000052062, 1000052063, 1000050255):
                raise MeegoError("meego_access_denied", refusal=refusal, platform=code)
            raise MeegoError(f"meego_{stage}_failed", refusal=refusal, platform=code)
        return payload

    def plugin_token(self) -> str:
        key = (self.base, self.plugin_id)
        with self._lock:
            cached = self._tokens.get(key)
            if cached and cached[1] > time.monotonic() + 60:
                return cached[0]
        try:
            response = self.http.post(
                self.base + "/open_api/authen/plugin_token",
                json={"plugin_id": self.plugin_id, "plugin_secret": self.plugin_secret, "type": 0},
                timeout=TIMEOUT,
            )
        except httpx.HTTPError:
            raise MeegoError("meego_unavailable") from None
        try:
            data = self._json(response, "plugin_token").get("data") or {}
        except MeegoError as exc:
            # The plugin's own credentials were not taken (a secret changed, say): not this request's fault nor anyone's
            # rights, so what needed the token is tried again later, once they are put right.
            raise MeegoError("meego_plugin_token_failed", platform=exc.platform) from None
        token = str(data.get("token") or "")
        if not token:
            raise MeegoError("meego_plugin_token_failed")
        expire = float(data.get("expire_time") or 7200)
        with self._lock:
            self._tokens[key] = (token, time.monotonic() + expire)
        return token

    def person_headers(self, user_key: str) -> dict[str, str]:
        """Plugin token used as this person, with reads strictly limited to what they may see."""
        return {"X-Plugin-Token": self.plugin_token(), "X-User-Key": user_key, "x-auth-mode": "1"}

    def _post(self, path: str, body: dict, user_key: str, stage: str, *, timeout=TIMEOUT, idempotency: str | None = None) -> dict:
        headers = self.person_headers(user_key) if user_key else {"X-Plugin-Token": self.plugin_token()}
        headers["Content-Type"] = "application/json"
        if idempotency:
            # Feishu Project dedupes a write per plugin token and interface; a token lasts two hours, so a write
            # whose outcome is unknown is still read back before anything is sent again.
            headers["X-IDEM-UUID"] = idempotency
        try:
            response = self.http.post(self.base + path, json=body, headers=headers, timeout=timeout)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            # Never sent: Feishu Project could not be reached, which says nothing about this person's rights.
            raise MeegoError("meego_unavailable") from None
        except httpx.HTTPError:
            raise MeegoError(f"meego_{stage}_failed", unknown=True) from None
        return self._json(response, stage)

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
        user_key = str(data.get("user_key") or "").strip()
        tenant_key = str(data.get("saas_tenant_key") or "").strip()
        if not user_key or not tenant_key:
            raise MeegoError("meego_auth_failed")
        person = self.user(user_key, allowed_statuses=allowed_statuses)
        return MeegoUser(user_key, tenant_key, person["name"], person["email"], person["out_id"], person["status"])

    def user(self, user_key: str, *, allowed_statuses: tuple[str, ...] | None = None) -> dict[str, str]:
        payload = self._post("/open_api/user/query", {"user_keys": [user_key]}, user_key, "user")
        rows = payload.get("data") or []
        row = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else {}
        status = str(row.get("status") or "")
        if allowed_statuses is not None and row.get("user_key") != user_key:
            raise MeegoError("meego_auth_failed")
        if status not in (allowed_statuses if allowed_statuses is not None else ("", "activated")):
            raise MeegoError("meego_user_inactive")
        raw_names = row.get("name")
        names: dict = raw_names if isinstance(raw_names, dict) else {}
        name = str(row.get("name_cn") or names.get("zh_cn") or names.get("default") or row.get("name_en") or "")
        return {"name": name, "email": str(row.get("email") or ""), "out_id": str(row.get("out_id") or ""), "status": status}

    def administered_space(self, user_key: str, project_key: str) -> dict:
        data = self._post("/open_api/projects/detail", {"project_keys": [project_key], "user_key": user_key}, user_key, "project").get("data")
        project = data.get(project_key) if isinstance(data, dict) else None
        if not isinstance(project, dict) or project.get("project_key") != project_key:
            raise MeegoError("meego_access_denied")
        administrators = project.get("administrators")
        if not isinstance(administrators, list) or user_key not in administrators:
            raise MeegoError("meego_access_denied")
        return project

    def field_catalog(self, user_key: str, project_key: str, type_key: str) -> list[dict]:
        data = self._post(f"/open_api/{project_key}/field/all", {"work_item_type_key": type_key}, user_key, "field").get("data")
        if not isinstance(data, list) or any(not isinstance(f, dict) or not isinstance(f.get("field_key"), str) or not f["field_key"] or not f.get("field_type_key") for f in data):
            raise MeegoError("meego_field_failed")
        return data

    def work_item_files(self, user_key: str, item: WorkItemRef, bound: Mapping[str, Mapping]) -> dict:
        """The files this work item holds in the attachment fields the space bound, and a count of those in the others.

        ``bound`` is the space's choice per field key: ``{"type_code", "reference"}``. The field decides what a file is,
        so every file carries its field's key and name, the type and whether it is only compared against. Fields come in
        ``bound``'s order, files in the field's. ``bound_field_keys`` are the bound fields this work item type still has
        as attachment fields. An empty field may be absent from the item's values even when the catalogue lists it.
        ``audit_fields_available`` checks the definitions of fields bound for audit; references are optional.
        ``others`` counts, without reading any, the files in attachment fields that are neither
        bound nor PPAP's own, so a reviewer is told which fields nobody audited.
        """
        payload = self._post(
            f"/open_api/{item.project_key}/work_item/{item.work_item_type_key}/query",
            {"work_item_ids": [int(item.work_item_id)]},
            user_key,
            "work_item",
        )
        row = _item_row(payload, item)
        # Work-item values need not repeat a field's name; the type's definitions give it, and say which fields are
        # attachments and which are PPAP's own.
        definitions = {
            f["field_key"]: f for f in self.field_catalog(user_key, item.project_key, item.work_item_type_key) if f.get("field_type_key") == "multi_file" and not f.get("is_obsoleted") and not own(f)
        }
        held: dict[str, list[dict]] = {}
        for field in row["fields"]:
            if not isinstance(field, dict) or field.get("field_key") not in definitions:
                continue
            key, values = field["field_key"], field.get("field_value")
            if values is None:
                continue
            if not isinstance(values, list) or key in held:
                raise MeegoError("meego_work_item_failed")
            files = [value for value in values if isinstance(value, dict) and value.get("uid") and value.get("name")]
            if len(files) != len(values):
                # A partial response cannot establish the submission scope or invalidate an earlier round.
                raise MeegoError("meego_work_item_failed")
            held[key] = files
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
        audit_fields_available = all(key in definitions for key, binding in bound.items() if not binding.get("reference"))
        return {
            "name": str(row.get("name") or ""),
            "files": files,
            "bound_field_keys": present,
            "visible_sources": {(key, str(file["uid"])) for key, values in held.items() for file in values},
            "audit_fields_available": audit_fields_available,
            "others": others,
            "ended": _ended(row.get("work_item_status")),
        }

    def installed(self, space: MeegoConfigurationInstallation) -> bool:
        """Read both sides from the provider. A failed lookup is not an uninstall."""
        params = {"tenant_key": space.meego_tenant_key}
        headers = {"X-Plugin-Token": self.plugin_token()}
        try:
            response = self.http.get(self.base + "/open_api/commercial/tenant", params=params, headers=headers, timeout=TIMEOUT)
            payload = self._json(response, "installation")
            value = payload.get("data", payload)
            tenant = value.get("tenant") if isinstance(value, dict) else None
            if not isinstance(tenant, dict) or tenant.get("tenant_key") != space.meego_tenant_key or tenant.get("tenant_key_lark") != space.ppap_tenant_key:
                return False
            response = self.http.post(self.base + "/open_api/tenant/projects/install/list", params=params, headers=headers, timeout=TIMEOUT)
            data = self._json(response, "installation").get("data")
        except httpx.HTTPError:
            raise MeegoError("meego_unavailable") from None
        if not isinstance(data, dict) or data.get("tenant_key") != space.meego_tenant_key or not isinstance(data.get("project_key_list"), list):
            raise MeegoError("meego_installation_failed")
        projects = data["project_key_list"]
        if any(not isinstance(key, str) or not key for key in projects):
            raise MeegoError("meego_installation_failed")
        if space.project_key in projects:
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

    def download(self, user_key: str, item: WorkItemRef, uid: str) -> bytes:
        headers = {**self.person_headers(user_key), "Content-Type": "application/json"}
        url = f"{self.base}/open_api/{item.project_key}/work_item/{item.work_item_type_key}/{item.work_item_id}/file/download"
        try:
            with self.http.stream("POST", url, json={"uuid": uid}, headers=headers, timeout=DOWNLOAD_TIMEOUT) as response:
                if response.status_code >= 400 or "application/json" in response.headers.get("content-type", ""):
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

    def _put(self, path: str, body: dict, user_key: str, stage: str, *, idempotency: str | None = None) -> dict:
        headers = {**self.person_headers(user_key), "Content-Type": "application/json", **({"X-IDEM-UUID": idempotency} if idempotency else {})}
        try:
            response = self.http.put(self.base + path, json=body, headers=headers, timeout=TIMEOUT)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise MeegoError("meego_unavailable") from None
        except httpx.HTTPError:
            raise MeegoError(f"meego_{stage}_failed", unknown=True) from None
        return self._json(response, stage)

    def standard_field(self, user_key: str, item: WorkItemRef, standard: StandardField) -> dict | None:
        """The space's field for one PPAP role on this work item type, or None when the space has no usable one."""
        chosen, _ = standard.resolve(self.field_catalog(user_key, item.project_key, item.work_item_type_key))
        return chosen

    def update_field_options(self, user_key: str, project_key: str, type_key: str, field_key: str, changes: list[dict], idempotency: str) -> None:
        """Add or rename options of a select field: /b/helpcenter/1p8d7djs/tcu33puw (action 0 adds, 1 renames keeping the ID).

        Never sends ``authorized_roles``: the field's permission is the space administrator's, set in 字段管理. On the demo
        space (2026-12-11) roles set through the OpenAPI stayed after adding an option without it; a permission set in
        字段管理 and a rename (action 1) were not tested separately.
        """
        self._put(f"/open_api/{project_key}/field/{type_key}", {"field_key": field_key, "field_value": changes}, user_key, "field_options", idempotency=idempotency)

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
        """What the named fields of this work item hold now, as Feishu Project returns each; None for one that holds nothing."""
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
