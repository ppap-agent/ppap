"""Feishu Project (Meego) OpenAPI client for the plugin host.

Every work-item call carries the plugin token plus the bound person's
``X-User-Key`` and ``x-auth-mode: 1``, so Meego applies that person's own space
and object rights. Without the mode header some reads fall back to a compatible
mode that may return what the person cannot see:
https://project.feishu.cn/b/helpcenter/1p8d7djs/x7bjo7aw
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

from product.meego_fields import StandardField, own
from product.settings import MeegoConfigurationInstallation, MeegoReviewPath, Settings

TIMEOUT = httpx.Timeout(20.0)
DOWNLOAD_TIMEOUT = httpx.Timeout(60.0, connect=20.0)
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024


# Feishu Project's own answers that this person may not do this: /b/helpcenter/1p8d7djs/5aueo3jr (10301 the operator has
# no rights in the space, 10302 resigned, 10404 no access to the space), 10001 "No Permission" / "Operation Not
# Permitted" on the work-item, comment and file interfaces, 10005 not a space administrator.
NO_PERMISSION = frozenset({10001, 10005, 10301, 10302, 10404})
# 10211 Token Info Is Invalid (/b/helpcenter/1p8d7djs/5aueo3jr): the plugin token is not (or no longer) taken. That says
# nothing about the request or anyone's rights: the token is fetched again, and the call tried again later.
TOKEN_INVALID = 10211
# 更新工作项 (/b/helpcenter/1p8d7djs/3e73r2k5) answers 50006 both for "No right to edit" and for a value too long.
_NO_RIGHT = ("no right", "permission", "无权限", "没有权限")
# Reads are strict per person (x-auth-mode 1): a work item that answers with nothing is one this person cannot see.
_UNSEEN = "permission"
# 节点完成/回滚 (/b/helpcenter/1p8d7djs/48ft4i1k) refusing because of where the node stands: 20016 not started yet, 20017
# completed already, 20037 not completed so it cannot be rolled back.
_NODE_STATE = frozenset({20016, 20017, 20037})
# 50006 on a node also answers a multi-person node this person confirmed already ("Task has been finished", same page).
_CONFIRMED = "has been finished"
# How Feishu Project names a field in a refusal, seen on the demo space (2026-12-11): ``测试必填(field_7zllh1) required``
# for an empty required field (20038), ``Unable to edit "测试结论" (field_mlfsgk)`` for a locked one (10001). The key in
# ASCII brackets ends it; a name may hold brackets of its own (「8. 测量系统分析(确认结果）」).
_NAMED = re.compile(r"\(([A-Za-z][A-Za-z0-9_]*)\)")
_QUOTED = re.compile(r'"([^"]*)"\s*$')


def named_fields(message: str) -> tuple[dict[str, str], ...]:
    """The fields a refusal names, each as its key and the name Feishu Project wrote before it (empty when it wrote none).

    Only one field per message was seen; with several, the key of each is exact and its name is what stands between the
    previous one and it, less the joining words.
    """
    matches = list(_NAMED.finditer(message))
    # A custom field's key reads ``field_…``; where one is named, other bracketed words belong to the names.
    matches = [match for match in matches if match.group(1).startswith("field_")] or matches
    found, start = [], 0
    for match in matches:
        before = message[start : match.start()]
        quoted = _QUOTED.search(before)
        name = quoted.group(1) if quoted else re.sub(r"^\s*(?:required\b)?[\s,;，；、]*", "", before).strip()
        found.append({"field_key": match.group(1), "name": name.strip()})
        start = match.end()
    return tuple(found)


def _node_refusal(code: int, message: str) -> str:
    """Why Feishu Project did not complete or roll back a node, as one of the kinds people are told apart by.

    Seen on the demo space (2026-12-11): transition conditions not met answers HTTP 500 with 50006 and "Cannot complete
    the node as transition conditions are not met."; an empty required field 400 with 20038, naming it; a locked field
    in ``fields`` 403 with 10001. 50006 also stands for "no right to edit" (更新工作项) and for a confirmation already
    given, so its words decide; when they say neither, it is the conditions.
    """
    if code == 20038:
        return "required"
    if code in _NODE_STATE:
        return "node_state"
    if code == 20090:
        return "intercepted"
    if code in NO_PERMISSION:
        return "permission"
    if code == 50006:
        words = message.lower()
        if any(word in words for word in _NO_RIGHT):
            return "permission"
        return "node_state" if _CONFIRMED in words else "conditions"
    return "other"


class MeegoError(Exception):
    """A Meego call failed. ``code`` is safe to return to the plugin."""

    def __init__(self, code: str, *, unknown: bool = False, refusal: str | None = None, platform: int | None = None, fields: Sequence[Mapping[str, str]] = ()):
        super().__init__(code)
        self.code = code
        # True when the request may have reached Meego and its effect is not known.
        self.unknown = unknown
        # How Feishu Project turned the request down, when it answered at all: "permission" (this person may not) or
        # "request" (the request itself was refused: parameters, format, a missing field or work item, a limit). A node
        # operation is told apart further (``MeegoClient.operate_node``): "conditions", "required", "node_state",
        # "intercepted" or "other" besides "permission", never "request".
        self.refusal = refusal or ("permission" if code in {"meego_access_denied", "meego_user_inactive"} else None)
        # Feishu Project's own error code, for telling people why in plain words; never shown as such.
        self.platform = platform
        # The fields Feishu Project named in its refusal (``named_fields``), so people can be told which one: the
        # required field left empty, the field this person may not edit. Field names are the space's own words: they go
        # into what people read on the work item, never into logs.
        self.fields: tuple[dict[str, str], ...] = tuple({"field_key": str(field["field_key"]), "name": str(field.get("name") or "")} for field in fields)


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


# NodeStatus (/b/helpcenter/1p8d7djs/pue9fm91): 1 unreach, 2 reached, 3 passed.
_NODE_STATES = {1: "unreached", 2: "ongoing", 3: "done"}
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


def node_time(value: object) -> datetime | None:
    """A node's begin or finish time (ISO 8601, "" when it has none) as an aware time, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def _flow(data: object) -> dict | None:
    """A node flow as 获取工作流详情 answers it (``MeegoClient.workflow``), or None when it does not read as documented."""
    raw = data.get("workflow_nodes") if isinstance(data, dict) else None
    if not isinstance(raw, list) or not raw:
        return None
    nodes = []
    for row in raw:
        if not isinstance(row, dict) or not isinstance(row.get("state_key"), str) or not row["state_key"] or type(row.get("status")) is not int or row["status"] not in _NODE_STATES:
            return None
        owners = row.get("owners")
        nodes.append(
            {
                "id": str(row.get("id") or row["state_key"]),
                "key": row["state_key"],
                "name": str(row.get("name") or ""),
                "state": _NODE_STATES[row["status"]],
                "owners": [owner for owner in owners if isinstance(owner, str) and owner] if isinstance(owners, list) else [],
                "began_at": node_time(row.get("actual_begin_time")),
                "finished_at": node_time(row.get("actual_finish_time")),
            }
        )
        statuses = row.get("sub_status")
        if statuses not in (None, []):
            entries = statuses if isinstance(statuses, list) else []
            nodes[-1]["sub_status"] = [{key: item.get(key) for key in ("owner", "status", "checked_time")} for item in entries if isinstance(item, dict)]
    links = data.get("connections") if isinstance(data, dict) else None
    connections = None
    if isinstance(links, list) and all(isinstance(link, dict) and isinstance(link.get("source_state_key"), str) and isinstance(link.get("target_state_key"), str) for link in links):
        connections = [(link["source_state_key"], link["target_state_key"]) for link in links]
    return {"nodes": nodes, "connections": connections}


def node(flow: Mapping | None, node_id: str | None) -> dict | None:
    """The one node of a flow an id or a state key names, as the host's context may give either; None when none or several do."""
    found = [row for row in flow["nodes"] if node_id in (row["id"], row["key"])] if flow and node_id else []
    return found[0] if len(found) == 1 else None


def same_node_visit(row: Mapping | None, expected_begin: object) -> bool:
    """A node key can be reused after rollback. Both reads must identify the same actual start."""
    expected = node_time(expected_begin)
    return expected is not None and row is not None and row.get("began_at") == expected


def successors(flow: Mapping | None, key: str) -> list[str] | None:
    """The state keys of the nodes a node leads to directly, in the flow's order; None when the flow's connections could not be read."""
    if not flow or flow.get("connections") is None:
        return None
    return list(dict.fromkeys(target for source, target in flow["connections"] if source == key))


def audit_only(flow: Mapping | None) -> bool:
    """The matched template version explicitly registers an existing source node for audit alone."""
    if not flow or not (path := flow.get("review_path")) or path.review is not None:
        return False
    source = node(flow, path.handin)
    return source is not None and source["key"] == path.handin


def submission_node(flow: Mapping | None, node_id: str | None, handin: str | None = None) -> bool:
    """Only the designated source offers submission for a registered path."""
    current = node(flow, node_id)
    if flow and "review_path" in flow:
        path = flow["review_path"]
        if not path or path.precheck or not current or current["key"] != path.handin:
            return False
        return audit_only(flow) or review_target(flow, path.handin, active=False) is not None
    return not handin or (current["key"] if current else node_id) == handin


def review_target(flow: Mapping | None, handin: str | None, *, active: bool = True) -> dict | None:
    """Only the registered review node on the actual graph."""
    if not flow or not (path := flow.get("review_path")) or path.review is None or path.handin != handin:
        return None
    keys = [path.handin, *([path.precheck] if path.precheck else []), path.review]
    for index, key in enumerate(keys):
        current = node(flow, key)
        if current is None or current["key"] != key:
            return None
        if index and key not in (successors(flow, keys[index - 1]) or ()):
            return None
        if active and current["state"] != ("ongoing" if key == path.review else "done"):
            return None
    return node(flow, path.review)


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


def _detail(payload: dict) -> str:
    """The inner words of an error (``err.msg``), where Feishu Project names the field; the outer ones when it gives no inner."""
    error = next((value for value in (payload.get("error"), payload.get("err")) if isinstance(value, dict)), {})
    return str(error.get("msg") or payload.get("err_msg") or payload.get("msg") or "")


def _pairs(values: Sequence[Mapping]) -> list[dict]:
    """Field writes as Feishu Project takes them (FieldValuePair): the field's key and its new value, nothing else."""
    if any(not isinstance(value, Mapping) or not isinstance(value.get("field_key"), str) or not value["field_key"] or "field_value" not in value for value in values):
        raise ValueError("invalid_field_values")
    return [{"field_key": value["field_key"], "field_value": value["field_value"]} for value in values]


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

    def _json(self, response: httpx.Response, stage: str, *, on_node: bool = False) -> dict:
        """The answer's body, or the failure it tells. ``on_node`` reads it as 节点完成/回滚 answers (``operate_node``)."""
        try:
            payload = response.json()
        except ValueError:
            raise MeegoError(f"meego_{stage}_failed", unknown=response.status_code >= 500) from None
        if not isinstance(payload, dict):
            raise MeegoError(f"meego_{stage}_failed", unknown=on_node and response.status_code >= 500)
        code = _error_code(payload)
        # A node operation Feishu Project refuses may answer 5xx with its own code (transition conditions not met: HTTP
        # 500, 50006): that is a refusal, the node did not move. Only a 5xx without a code leaves the outcome unknown.
        if response.status_code >= 500 and not (on_node and code not in (None, 0)):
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
            named = named_fields(_detail(payload))
            if on_node:
                assert code is not None
                raise MeegoError(f"meego_{stage}_failed", refusal=_node_refusal(code, message), platform=code, fields=named)
            refusal = "permission" if code in NO_PERMISSION or (code == 50006 and any(word in message.lower() for word in _NO_RIGHT)) else "request"
            # Another space, a wrong space key or no rights all read as no access, never as a service fault.
            if code in (10001, 30005, 1000052062, 1000052063, 1000050255):
                raise MeegoError("meego_access_denied", refusal=refusal, platform=code, fields=named)
            raise MeegoError(f"meego_{stage}_failed", refusal=refusal, platform=code, fields=named)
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

    def _post(self, path: str, body: dict, user_key: str, stage: str, *, timeout=TIMEOUT, idempotency: str | None = None, on_node: bool = False) -> dict:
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
        return self._json(response, stage, on_node=on_node)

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
            # A catalogue entry alone does not prove this user can see an empty field.
            "empty_attachments": {key: definitions[key].get("field_name") for key, files_held in held.items() if not files_held and not own(definitions[key])},
            "visible_sources": {(key, str(file["uid"])) for key, values in held.items() for file in values},
            "audit_fields_available": audit_fields_available,
            "others": others,
            "ended": _ended(row.get("work_item_status")),
        }

    def missing_attachments(self, user_key: str, item: WorkItemRef, handin: Mapping, listed: Mapping) -> list[str]:
        """Only name a visible, empty input that this node explicitly assigns to the caller.

        An empty checklist, a task with no assignee or a parallel node cannot tell us that. The
        host still enforces all transition conditions on completion (including its own output fields).
        """
        empty = listed["empty_attachments"]
        # The host can omit every empty attachment value. A confirmed missing bound
        # input still stops submission, but its name must not come from the catalogue alone.
        candidates = set(listed["bound_field_keys"]) - {file["field_key"] for file in listed["files"]}
        if not candidates and not empty:
            return []
        data = self._post(
            "/open_api/work_item/transition_required_info/get",
            {"project_key": item.project_key, "work_item_type_key": item.work_item_type_key, "work_item_id": int(item.work_item_id), "state_key": handin["key"]},
            user_key,
            "work_item",
        ).get("data")
        if not isinstance(data, dict):
            raise MeegoError("meego_work_item_failed")
        named: set[str] = set()
        missing: list[str] = []
        for group, identity in (("form_items", "key"), ("node_fields", "field_key")):
            rows = data.get(group, [])
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise MeegoError("meego_work_item_failed")
            for row in rows:
                key, owners = row.get(identity), row.get("not_finished_owner")
                if (
                    (group != "form_items" or row.get("class") == "field")
                    and row.get("finished") is False
                    and isinstance(key, str)
                    and (key in candidates or key in empty)
                    and (owners in (None, []) or (isinstance(owners, list) and user_key in owners))
                    and key not in missing
                ):
                    if owners and empty.get(key):
                        named.add(key)
                        missing.append(key)
                    elif key in candidates:
                        missing.append(key)
        return [empty[key] if key in named else "" for key in missing]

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
                return since is None or (created_at >= since and self.installed(space))
        return False

    def review_paths(self, item: WorkItemRef) -> list[MeegoReviewPath]:
        """Installed responsibilities are independent of whether the current workflow read succeeds."""
        return [path for space in self.installations() if space.project_key == item.project_key for path in space.review_paths if path.work_item_type_key == item.work_item_type_key]

    def workflow(self, user_key: str, item: WorkItemRef) -> dict | None:
        """Where the nodes of a node-flow work item stand for this person, and how they connect.

        Read with 获取工作流详情 (/b/helpcenter/1p8d7djs/5hcmcl04, flow_type 0 for node flows) as the person, strictly
        (``person_headers``). ``nodes`` holds each node's ``id``, ``key`` (its state key, what node operations take),
        ``name``, ``state`` ("unreached", "ongoing" or "done": ``status`` 1, 2, 3 of NodeStatus,
        /b/helpcenter/1p8d7djs/pue9fm91), ``owners`` (user keys; a node not started yet carries them too) and
        ``began_at`` / ``finished_at`` (aware times, None when it has none). A node with individual signatures includes
        ``sub_status`` with each visible owner's status and native timestamp. ``connections`` are (source key, target
        key) pairs, or None when the answer carries none that read. None altogether whenever the flow cannot be told: no
        rights, the interface not answering or answering otherwise. A missing workflow cannot authorize a handover.
        """
        try:
            payload = self._post(f"/open_api/{item.project_key}/work_item/{item.work_item_type_key}/{item.work_item_id}/workflow/query", {"flow_type": 0}, user_key, "workflow")
        except MeegoError:
            return None
        data = payload.get("data")
        flow = _flow(data)
        if flow is None or not isinstance(data, dict):
            return None
        # The client is scoped to the installation. Never accept a role or path from a control's request.
        if paths := self.review_paths(item):
            template, version = data.get("template_id"), data.get("version")
            matches = [path for path in paths if type(template) is int and template == path.template_id and type(version) is int and version in path.versions]
            flow["review_path"] = matches[0] if len(matches) == 1 else None
            if path := flow["review_path"]:
                flow["review_binding"] = [template, version, path.handin, path.precheck, path.review]
        return flow

    def native_opinion(self, user_key: str, item: WorkItemRef, node_key: str) -> dict[str, str]:
        """The viewer's own native entries, independent of the node's completion."""
        if not item.work_item_id.isdigit():
            return {}
        data = self._post("/open_api/work_item/finished/batch_query", {"project_key": item.project_key, "work_item_id": int(item.work_item_id), "node_ids": [node_key]}, user_key, "workflow").get(
            "data"
        )
        result = {}
        for entry in data.get("finished_infos") or [] if isinstance(data, dict) else []:
            if not isinstance(entry, dict) or entry.get("node_id") != node_key:
                continue
            for kind in ("opinion", "conclusion"):
                section = entry.get(kind)
                key = f"owners_finished_{kind}_result"
                for row in section.get(key) or [] if isinstance(section, dict) else []:
                    if not isinstance(row, dict) or row.get("owner") != user_key:
                        continue
                    value = row.get("finished_opinion_result") if kind == "opinion" else row.get(key)
                    if isinstance(value, dict):
                        value = value.get("label")
                    if isinstance(value, str) and value.strip():
                        result[kind] = value
        return result

    def rollback_reason(self, user_key: str, item: WorkItemRef, node_key: str, since: datetime) -> str | None:
        """Return only a native reason attached to this hand-in, never another branch's note."""
        if not item.work_item_id.isdigit():
            return None
        matches = []
        for record in self._operation_records(user_key, item):
            if not isinstance(record, dict) or str(record.get("work_item_id")) != item.work_item_id or record.get("operation_type") != "rollback":
                continue
            millis = record.get("operation_time")
            if type(millis) is not int or not 0 < millis < 253402300800000:
                continue
            at = datetime.fromtimestamp(millis / 1000, timezone.utc)
            if at < since:
                continue
            for change in record.get("record_contents") or []:
                if not isinstance(change, dict):
                    continue
                obj = change.get("object") or {}
                if isinstance(obj, dict) and obj.get("object_type") == "node" and obj.get("object_value") == node_key:
                    extra = change.get("extra")
                    lines = extra.get("reason_suffix") if isinstance(extra, dict) else None
                    matches.append((at, "\n".join(x for x in lines if isinstance(x, str)) if isinstance(lines, list) else ""))
        return max(matches)[1] if matches else None

    def _operation_records(self, user_key: str, item: WorkItemRef):
        query: dict = {"project_key": item.project_key, "work_item_ids": [int(item.work_item_id)], "page_size": 70}
        cursors: set[str] = set()
        while True:
            data = self._post("/open_api/op_record/work_item/list", query, user_key, "workflow").get("data")
            if not isinstance(data, dict) or not isinstance(data.get("op_records"), list):
                raise MeegoError("meego_workflow_failed")
            yield from data["op_records"]
            if not data.get("has_more"):
                return
            cursor = data.get("start_from")
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise MeegoError("meego_workflow_failed")
            query["start_from"] = cursor
            cursors.add(cursor)

    def operate_node(self, user_key: str, item: WorkItemRef, node_key: str, action: str, *, reason: str | None = None, idempotency: str) -> dict:
        """Complete ("confirm") or roll back ("rollback") one node as this person: /b/helpcenter/1p8d7djs/48ft4i1k.

        ``node_key`` is the node's state key. A rollback needs ``reason`` (20005 without it), which only the work item's
        activity log shows.

        Returns the answer's ``data``. Raises ``MeegoError``: with ``refusal`` when Feishu Project answered that it did
        not do it ("conditions": the node's transition conditions are not met; "required": a required field is empty;
        "permission"; "node_state": the node is not where the action needs it; "intercepted": another plugin stopped it;
        "other"), ``platform`` its code and ``fields`` the fields it named; with ``unknown`` only when nothing tells
        whether it happened (no answer in time, or a 5xx without Feishu Project's own code), which is read back with
        ``workflow`` and never sent again blindly.
        """
        if action not in ("confirm", "rollback") or (action == "rollback" and not (reason or "").strip()) or not _safe_segment(node_key):
            raise ValueError("invalid_node_operation")
        body: dict = {"action": action}
        if action == "rollback":
            body["rollback_reason"] = reason
        path = f"/open_api/{item.project_key}/workflow/{item.work_item_type_key}/{item.work_item_id}/node/{node_key}/operate"
        data = self._post(path, body, user_key, "node", idempotency=idempotency, on_node=True).get("data")
        return data if isinstance(data, dict) else {}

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

    def set_fields(self, user_key: str, item: WorkItemRef, values: Sequence[Mapping], idempotency: str) -> None:
        """Write several fields of this work item in one call: /b/helpcenter/1p8d7djs/3e73r2k5 (``update_fields``).

        Each value is ``{"field_key", "field_value"}`` in the field's own format (/b/helpcenter/1p8d7djs/1tj6ggll): a
        single select or radio takes ``{"label", "value"}`` (a bare option id is refused, 20006 "field is illegal"), a
        date a millisecond timestamp, text a string; None empties a field, an attachment field too (``[]`` is refused
        with 20006). One field this person may not edit refuses the whole call. A value wrapped one level too deep is
        answered 200 and not written (demo space, 2026-12-11): what was written is read back, never assumed.
        """
        self._put(
            f"/open_api/{item.project_key}/work_item/{item.work_item_type_key}/{item.work_item_id}",
            {"update_fields": _pairs(values)},
            user_key,
            "field_update",
            idempotency=idempotency,
        )

    def set_field(self, user_key: str, item: WorkItemRef, field_key: str, option: tuple[str, str] | None, idempotency: str) -> None:
        """Set a single-select field to an option (label, id), or clear it with None."""
        self.set_fields(user_key, item, [{"field_key": field_key, "field_value": {"label": option[0], "value": option[1]} if option else None}], idempotency)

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

    def _comment_object(self, item: WorkItemRef) -> dict:
        return {"type": "WORKITEM", "work_item_type_key": item.work_item_type_key, "work_item_id": item.work_item_id}

    def comment_texts(self, user_key: str, item: WorkItemRef) -> Iterator[str]:
        """Read until the marker is found by the caller or absence is established: each comment's plain text and Markdown."""
        cursor = ""
        seen = {cursor}
        while True:
            payload = self._post(
                "/open_api/comment/query",
                {
                    "object": self._comment_object(item),
                    "project_key": item.project_key,
                    "paginator": {"direction": "DESC", "cursor": cursor, "page_size": 50},
                    "need_rich_text_mark_down": True,
                },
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
                written = rich.get("markdown_content") or {}
                yield "\n".join(str(text) for text in (rich.get("doc_text"), written.get("markdown") if isinstance(written, dict) else None) if text)
            cursor = str(data.get("next_cursor") or "")
            if not cursor:
                return
            if cursor in seen:
                raise MeegoError("meego_unavailable")
            seen.add(cursor)

    def add_comment(self, user_key: str, item: WorkItemRef, markdown: str, idempotency: str) -> str:
        """One Markdown comment on the work item: /b/helpcenter/1p8d7djs/yczge3li; Feishu Project marks it as added by the plugin."""
        payload = self._post(
            "/open_api/comment/create",
            {"object": self._comment_object(item), "project_key": item.project_key, "content": {"type": "RICHTEXT", "markdown": markdown}},
            user_key,
            "comment",
            idempotency=idempotency,
        )
        return str((payload.get("data") or {}).get("comment_id") or "")
