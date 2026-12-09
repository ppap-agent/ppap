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
from collections.abc import Iterator
from dataclasses import dataclass

import httpx

from product.meego_fields import CONCLUSION, MATERIAL, REPORT, STANDARDS, active_options
from product.settings import Settings

TIMEOUT = httpx.Timeout(20.0)
DOWNLOAD_TIMEOUT = httpx.Timeout(60.0, connect=20.0)
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
UPLOAD_TIMEOUT = httpx.Timeout(60.0, connect=20.0)


class MeegoError(Exception):
    """A Meego call failed. ``code`` is safe to return to the plugin."""

    def __init__(self, code: str, *, unknown: bool = False):
        super().__init__(code)
        self.code = code
        # True when the request may have reached Meego and its effect is not known.
        self.unknown = unknown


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


class MeegoClient:
    _lock = threading.Lock()
    _tokens: dict[tuple[str, str], tuple[str, float]] = {}
    # Feishu Project tenant -> its Feishu enterprise; a tenant never changes enterprise.
    _enterprises: dict[tuple[str, str], str] = {}

    def __init__(self, http: httpx.Client, settings: Settings, *, ai_node: bool = False, plugin_id: str = ""):
        self.http = http
        self.settings = settings
        self.base = settings.meego_base_url.rstrip("/")
        # The AI node app is a separate plugin; only its own token may change its nodes.
        self.ai_node = ai_node
        # A customer enterprise may run its own copy of the plugin; its codes and calls carry that plugin.
        self._plugin_id = plugin_id.strip() or settings.meego_plugin_id.strip()

    @property
    def plugin_id(self) -> str:
        return self.settings.meego_ai_node_plugin_id if self.ai_node else self._plugin_id

    @property
    def plugin_secret(self) -> str:
        return self.settings.meego_ai_node_plugin_secret if self.ai_node else self.settings.meego_plugin_secret_for(self._plugin_id)

    def _json(self, response: httpx.Response, stage: str) -> dict:
        try:
            payload = response.json()
        except ValueError:
            raise MeegoError(f"meego_{stage}_failed", unknown=response.status_code >= 500) from None
        if not isinstance(payload, dict):
            raise MeegoError(f"meego_{stage}_failed")
        if response.status_code >= 500:
            raise MeegoError(f"meego_{stage}_failed", unknown=True)
        code = _error_code(payload)
        if response.status_code >= 400 or (code not in (None, 0)):
            # Another space, a wrong space key or no rights all read as no access, never as a service fault.
            if code in (10001, 30005, 1000052062, 1000052063, 1000050255):
                raise MeegoError("meego_access_denied")
            raise MeegoError(f"meego_{stage}_failed")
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
        data = self._json(response, "plugin_token").get("data") or {}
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

    def _post(self, path: str, body: dict, user_key: str, stage: str, *, timeout=TIMEOUT) -> dict:
        headers = self.person_headers(user_key) if user_key else {"X-Plugin-Token": self.plugin_token()}
        headers["Content-Type"] = "application/json"
        try:
            response = self.http.post(self.base + path, json=body, headers=headers, timeout=timeout)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise MeegoError(f"meego_{stage}_failed") from None
        except httpx.HTTPError:
            raise MeegoError(f"meego_{stage}_failed", unknown=True) from None
        return self._json(response, stage)

    def exchange_code(self, code: str, profile: MeegoClient | None = None, *, allowed_statuses: tuple[str, ...] | None = None) -> MeegoUser:
        """Exchange a host auth code issued to this client's app; ``profile`` reads the person's profile when this app cannot."""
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
        person = (profile or self).user(user_key, allowed_statuses=allowed_statuses)
        return MeegoUser(user_key, tenant_key, person["name"], person["email"], person["out_id"], person["status"])

    def feishu_tenant(self, meego_tenant_key: str, *, verify: bool = False) -> str:
        """Resolve the Feishu enterprise via the ISV API: /b/helpcenter/1p8d7djs/x86fpblb."""
        key = (self.base, meego_tenant_key)
        with self._lock:
            if not verify and key in self._enterprises:
                return self._enterprises[key]
        try:
            response = self.http.get(
                self.base + "/open_api/commercial/tenant",
                params={"tenant_key": meego_tenant_key},
                headers={"X-Plugin-Token": self.plugin_token()},
                timeout=TIMEOUT,
            )
        except httpx.HTTPError:
            raise MeegoError("meego_unavailable") from None
        tenant = (self._json(response, "tenant").get("data") or {}).get("tenant") or {}
        if str(tenant.get("tenant_key") or "") != meego_tenant_key or not str(tenant.get("tenant_key_lark") or "").strip():
            raise MeegoError("meego_tenant_failed")
        enterprise = str(tenant["tenant_key_lark"]).strip()
        with self._lock:
            self._enterprises[key] = enterprise
        return enterprise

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

    def user_by_union_id(self, tenant_key: str, union_id: str) -> str | None:
        """Vendor's exact, tenant-scoped lookup. Never fall back to name, e-mail or open ID."""
        payload = self._post("/open_api/user/query", {"tenant_key": tenant_key, "out_ids": [union_id]}, "", "user")
        rows = payload.get("data")
        if not isinstance(rows, list):
            return None
        matches = [row for row in rows if isinstance(row, dict) and row.get("out_id") == union_id]
        if len(matches) != 1 or matches[0].get("status") != "activated":
            return None
        key = matches[0].get("user_key")
        return key if isinstance(key, str) and _safe_segment(key) else None

    def field_catalog(self, user_key: str, project_key: str, type_key: str) -> list[dict]:
        data = self._post(f"/open_api/{project_key}/field/all", {"work_item_type_key": type_key}, user_key, "field").get("data")
        if not isinstance(data, list) or any(not isinstance(f, dict) or not isinstance(f.get("field_key"), str) or not f["field_key"] or not f.get("field_type_key") for f in data):
            raise MeegoError("meego_field_failed")
        return data

    def work_item_files(self, user_key: str, item: WorkItemRef) -> dict:
        payload = self._post(
            f"/open_api/{item.project_key}/work_item/{item.work_item_type_key}/query",
            {"work_item_ids": [int(item.work_item_id)]},
            user_key,
            "work_item",
        )
        rows = payload.get("data") or []
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            raise MeegoError("meego_work_item_not_found")
        row = next((row for row in rows if isinstance(row, dict) and str(row.get("id")) == item.work_item_id), None)
        if row is None:
            raise MeegoError("meego_work_item_not_found")
        if not isinstance(row.get("fields"), list):
            raise MeegoError("meego_work_item_failed")
        # The package read and the upload target are the same field. Work-item values need not
        # repeat its alias/name; never include unrelated business attachments or past reports.
        source = self.material_field(user_key, item)
        files = []
        for field in row["fields"]:
            if not source or not isinstance(field, dict) or field.get("field_key") != source or field.get("field_type_key") != "multi_file":
                continue
            for value in field.get("field_value") or []:
                if isinstance(value, dict) and value.get("uid") and value.get("name"):
                    files.append(
                        {
                            "uid": str(value["uid"]),
                            "name": str(value["name"]),
                            "size": str(value.get("size") or ""),
                            "content_type": str(value.get("type") or ""),
                            "field_key": str(field.get("field_key") or ""),
                        }
                    )
        return {"name": str(row.get("name") or ""), "files": files, "attachment_field_keys": [source] if source else []}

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

    def _put(self, path: str, body: dict, user_key: str, stage: str) -> dict:
        headers = {**self.person_headers(user_key), "Content-Type": "application/json"}
        try:
            response = self.http.put(self.base + path, json=body, headers=headers, timeout=TIMEOUT)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise MeegoError(f"meego_{stage}_failed") from None
        except httpx.HTTPError:
            raise MeegoError(f"meego_{stage}_failed", unknown=True) from None
        return self._json(response, stage)

    def conclusion_field(self, user_key: str, item: WorkItemRef) -> tuple[str, dict[str, str]] | None:
        """The space's single-select field for the PPAP conclusion and its option ids by label.

        A space opts in by creating it; it is found by its integration alias, else its name.
        """
        chosen, _ = CONCLUSION.resolve(self.field_catalog(user_key, item.project_key, item.work_item_type_key))
        if not chosen:
            return None
        return str(chosen["field_key"]), active_options(chosen)

    def field_option(self, user_key: str, item: WorkItemRef, field_key: str) -> str | None:
        """The option id a single-select field holds on this work item now, or None when empty."""
        payload = self._post(
            f"/open_api/{item.project_key}/work_item/{item.work_item_type_key}/query",
            {"work_item_ids": [int(item.work_item_id)], "fields": [field_key]},
            user_key,
            "work_item",
        )
        rows = payload.get("data") or []
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            raise MeegoError("meego_work_item_not_found")
        for field in rows[0].get("fields") or []:
            if isinstance(field, dict) and field.get("field_key") == field_key:
                value = field.get("field_value")
                if isinstance(value, dict):
                    value = value.get("value")
                return str(value) if value not in (None, "") else None
        return None

    def set_field(self, user_key: str, item: WorkItemRef, field_key: str, value: str, label: str) -> None:
        # Verified on a real space: a bare option id is rejected (20006 "field is illegal"); the option object is accepted.
        self._put(
            f"/open_api/{item.project_key}/work_item/{item.work_item_type_key}/{item.work_item_id}",
            {"update_fields": [{"field_key": field_key, "field_value": {"label": label, "value": value}}]},
            user_key,
            "field_update",
        )

    def report_field(self, user_key: str, item: WorkItemRef) -> str | None:
        """The space's attachment field for written-back reports; a space opts in by creating it."""
        chosen, _ = REPORT.resolve(self.field_catalog(user_key, item.project_key, item.work_item_type_key), legacy_report=True)
        return str(chosen["field_key"]) if chosen else None

    def material_field(self, user_key: str, item: WorkItemRef) -> str | None:
        """The attachment field that holds the PPAP package: the one with the material alias or name,
        else the only attachment field that is not for reports. None when the space has no clear one."""
        fields = self.field_catalog(user_key, item.project_key, item.work_item_type_key)
        chosen, conflict = MATERIAL.resolve(fields)
        if chosen:
            return str(chosen["field_key"])
        if conflict:
            return None
        # Older spaces may use a single generic attachment in the absence of a dedicated material field.
        generic = [f for f in fields if f.get("field_type_key") == "multi_file" and not f.get("is_obsoleted") and not any(s.matches(f) for s in STANDARDS)]
        return str(generic[0]["field_key"]) if len(generic) == 1 else None

    def field_file_names(self, user_key: str, item: WorkItemRef, field_key: str) -> set[str]:
        """Names of the files an attachment field holds now."""
        payload = self._post(
            f"/open_api/{item.project_key}/work_item/{item.work_item_type_key}/query",
            {"work_item_ids": [int(item.work_item_id)], "fields": [field_key]},
            user_key,
            "work_item",
        )
        rows = payload.get("data") or []
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            raise MeegoError("meego_work_item_not_found")
        names: set[str] = set()
        for field in rows[0].get("fields") or []:
            if isinstance(field, dict) and field.get("field_key") == field_key:
                names.update(str(value.get("name")) for value in field.get("field_value") or [] if isinstance(value, dict) and value.get("name"))
        return names

    def upload_file(self, user_key: str, item: WorkItemRef, field_key: str, name: str, content: bytes, content_type: str) -> None:
        """Append one file to an attachment field."""
        headers = self.person_headers(user_key)
        url = f"{self.base}/open_api/{item.project_key}/work_item/{item.work_item_type_key}/{item.work_item_id}/file/upload"
        try:
            response = self.http.post(url, headers=headers, data={"field_key": field_key}, files={"file": (name, content, content_type)}, timeout=UPLOAD_TIMEOUT)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise MeegoError("meego_upload_failed") from None
        except httpx.HTTPError:
            raise MeegoError("meego_upload_failed", unknown=True) from None
        self._json(response, "upload")

    # AI node (only with the AI node app's client) ------------------------

    def ai_node_state(self, user_key: str, item: WorkItemRef, state_key: str) -> tuple[str, str]:
        """The node's flow state (e.g. DOING, PASSED) and its AI status (idle, running, done, stopped)."""
        body = {"project_key": item.project_key, "work_item_id": int(item.work_item_id), "state_key": state_key}
        data = self._post("/open_api/ai_node/query", body, user_key, "ai_node_query").get("data") or {}
        info = data.get("ai_info")
        status = info.get("status") if isinstance(info, dict) else ""
        return str(data.get("node_state") or ""), str(status or "")

    def ai_node_done(self, user_key: str, item: WorkItemRef, state_key: str) -> None:
        """Mark the node's AI work done; Meego accepts this only while it is running."""
        body = {"project_key": item.project_key, "work_item_id": int(item.work_item_id), "state_key": state_key, "status": "done"}
        self._post("/open_api/ai_node/edit", body, user_key, "ai_node_edit")

    def ai_node_complete(self, user_key: str, item: WorkItemRef, state_key: str) -> None:
        """Complete the node so the flow moves on; Meego accepts this only after the AI status is done."""
        body = {"project_key": item.project_key, "work_item_id": int(item.work_item_id), "state_key": state_key}
        self._post("/open_api/ai_node/confirm", body, user_key, "ai_node_confirm")

    def _comment_object(self, item: WorkItemRef) -> dict:
        return {"type": "WORKITEM", "work_item_type_key": item.work_item_type_key, "work_item_id": item.work_item_id}

    def comment_texts(self, user_key: str, item: WorkItemRef) -> Iterator[str]:
        """Read until the marker is found by the caller or absence is established."""
        cursor = ""
        seen = {cursor}
        while True:
            payload = self._post(
                "/open_api/comment/query",
                {"object": self._comment_object(item), "project_key": item.project_key, "paginator": {"direction": "DESC", "cursor": cursor, "page_size": 50}},
                user_key,
                "comment_query",
            )
            data = payload.get("data")
            if not isinstance(data, dict) or not isinstance(data.get("comments"), list):
                raise MeegoError("meego_unavailable")
            for comment in data["comments"]:
                if not isinstance(comment, dict) or comment.get("status") == "DELETED":
                    continue
                rich = (comment.get("content") or {}).get("rich_text") or {}
                yield str(rich.get("doc_text") or "")
            cursor = str(data.get("next_cursor") or "")
            if not cursor:
                return
            if cursor in seen:
                raise MeegoError("meego_unavailable")
            seen.add(cursor)

    def add_comment(self, user_key: str, item: WorkItemRef, paragraphs: list[str]) -> str:
        rich = [{"type": "paragraph", "content": [{"type": "text", "text": text}]} for text in paragraphs if text]
        payload = self._post(
            "/open_api/comment/create",
            {"object": self._comment_object(item), "project_key": item.project_key, "content": {"type": "RICHTEXT", "rich_text": rich}},
            user_key,
            "comment",
        )
        return str((payload.get("data") or {}).get("comment_id") or "")
