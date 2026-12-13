"""Feishu Project (Meego) plugin host routes (ADR 0003).

Only registered spaces use PPAP from Feishu Project. Everyone there acts
with their own Feishu Project identity: the plugin exchanges a Meego auth code for a short Bearer host session in the
enterprise the space is registered to, and Feishu Project checks each read and write against that person's rights.

A space says which attachment field holds which document type. A supplier submits from the node the control sits in;
the server prepares and confirms the submission, and a space administrator's approval, optionally up to a number of
PPAP points, decides whether it is accepted. Nothing is submitted while that node has not started, once it is done or
once the work item has ended. Each round's opinion, conclusion (none for a round that did not run to its end), what
the SQE takes a stance on and one comment are written back to the work item; a round that passed has its node
completed in its submitter's name, and one that did not can be released by an owner of the designated review node. The owner
of that node then confirms the round once, item by item, in the same control: approved or conditionally approved
completes their node, rejected rolls the hand-in node back. Every node is moved and every review field written as the
person who clicked, never as someone else.

A round's conclusion stops standing when the files in the bound fields are no longer those it read, when its hand-in
node is under way again by other means, or when its reviewer returned it. Feishu Project's own events (a field
changed, a node rolled back) set off a check that needs nobody to open anything; every read that has the workflow at
hand settles the same on the spot.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import psycopg
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response
from product import meego_review
from product.feishu_usage import AUDIT_COST_PER_FILE
from product.identity import Principal, Session
from product.logs import emit
from product.meego import MeegoClient, MeegoError, WorkItemRef, _safe_segment, node_time, personal_signature, review_target, same_node_visit, work_item
from product.meego import node as flow_node
from product.meego_configuration import REFERENCE_KINDS, REVIEW_FIELDS, MeegoConfiguration, catalog, suggest
from product.meego_feedback import attachment_notes
from product.meego_fields import CHECKS, CONCLUSION, LEGACY_UNKNOWN_OPTION, active_options, option_color
from product.meego_installations import Registration, record_removal, registrations
from product.meego_writeback import (
    DONE,
    RELEASE_LABEL,
    Steps,
    changed_since,
    comment_marks,
    comment_text,
    handed_marks,
    handed_text,
    held_marks,
    held_text,
    mention,
    node_refusal_text,
    open_text,
    refusal_of,
    refused_reason,
    returned_marks,
    returned_text,
    run,
    seen_key,
    void_comment,
    void_marks,
    void_text,
)
from product.opinion_sheet import CONCLUSION_LABELS, incomplete_markdown, inert, render, render_checks, sheet_from_json, sheet_json
from product.store import meego_reviews, meego_writebacks
from product.store import meego_submissions as submissions
from product.store.durations import audit_duration_estimate
from product.store.meego import MeegoStore
from product.store.meego_approvals import SUGGESTED_MAX_POINTS, MeegoApprovals, Space, in_flight
from product.store.store import _as_uuid

from api.meego_submit import SubmissionPreparer, current_visit
from api.signing import signing

# A Feishu Project host session is good for these routes only.
MEEGO_ROUTES = "/integrations/meego/"
# Only a frozen or resigned account is refused; "initialized" is a profile state some signed-in external members keep,
# not a sign-in failure (apps/meego-plugin/README.md).
TAB_STATUSES = ("activated", "initialized")
# An event's signature covers its plugin, its time and the callback token, not its body: one older than this is refused.
# Feishu Project tries a failed delivery again after 1, 2 and 7 minutes (/b/helpcenter/1p8d7djs/lvojfwht).
EVENT_WINDOW_SECONDS = 20 * 60
# 修改字段 and 回滚节点 (/b/helpcenter/1p8d7djs/lvojfwht).
FIELD_CHANGED = 1009
NODE_ROLLED_BACK = 2004
# A person's click waits this long for the work item's other writer (a writeback under way) before it is turned away.
CLICK_WAIT_SECONDS = 8.0
# Dates go to Feishu Project as the millisecond the day begins, in the time its spaces here keep.
SPACE_TIME = timezone(timedelta(hours=8))
# Whose name the steps of a person's own click carry, beside the writebacks' phases (``Steps``'s idempotency keys).
HANDIN, RELEASE, REVIEW = "handin", "release", "review"
MAX_MENTIONS = 8
# What a person reads when their click cannot be taken.
# Why nothing is submitted for now though nothing is wrong with the work item: Feishu Project did not answer for what
# decides it. Answered 502, to be asked again.
ASK_AGAIN = frozenset({"meego_unreadable", "node_not_recognized"})
# How many more times a rollback Feishu Project told of is looked for in the workflow before the check ends: the
# event may come before the workflow shows it.
REOPEN_LOOKS = 4
# How often the server carries on what is left of a rejection before it gives up: a rollback never answered for is
# then given back to its reviewer, with the round standing again.
REVIEW_TRIES = 24
# What follows a rejection's rollback, each on its own.
REJECTION_REST = ("release", "fields", "checks", "opinion", "comment")
SAID = {
    "submission_intent_required": "当前控件没有提供本次提交的用途和资料范围。请更新插件并重新打开节点。",
    "decision_round_required": "当前控件没有提供资料轮次。这次操作没有执行，请更新插件并重新打开节点。",
    "decision_round_changed": "无法确认你查看的是当前轮次。这次操作没有执行，请重新打开节点查看当前资料后再决定。",
    "invalid_review_request": "这次确认的内容不完整，请刷新后重新填写。",
    "review_not_owner": "只有本节点的负责人可以确认。",
    "review_not_open": "这一轮现在不能确认，请刷新后看最新状态。",
    "review_items_changed": "要表态的项有变化，请刷新后重新表态。",
    "review_words_required": "不认可的项要写一句给供应商的话。",
    "review_materials_changed": "递交后资料已更改，本轮预审已失效，不能签字。",
    "release_not_allowed": "只有指定的资料评审负责人可以人工放行。",
    "handin_reopened": "递交节点已重新开始，上一轮结论已失效。请重新提交资料。",
    "release_changed": "无法确认当前递交节点和资料与放行前一致。这次没有放行，请重新打开节点后再决定。",
    "release_not_open": "这一轮现在不能人工放行，请刷新后看最新状态。",
    "not_hand_in_node": "这个节点不提交资料，请到递交资料的节点里提交。",
    "work_item_busy": "这个工作项正在写入，请稍后再试。",
}


@dataclass(frozen=True)
class Seen:
    """One work item as the caller may read it now: who they are, the space's settings for its type and the files its
    bound fields hold (``MeegoClient.work_item_files``)."""

    principal: Principal
    client: MeegoClient
    user_key: str
    item: WorkItemRef
    space: Space
    settings: dict | None
    listed: dict


def refuse(code: str, status: int, message: str | None = None) -> JSONResponse:
    """A refusal the plugin words: its code, and a sentence when PPAP has one for people."""
    return JSONResponse({"error": code, **({"message": message} if message else {})}, status_code=status)


def register_meego_routes(app: FastAPI, store, meego: MeegoStore, session_of, http, settings) -> tuple[Callable[[Session, dict], bool], Callable[[dict], dict], SubmissionPreparer]:
    approvals = MeegoApprovals(store)
    clients: dict[str, MeegoClient] = {}
    clients_lock = threading.Lock()

    def client_of(plugin_id: str) -> MeegoClient:
        """The client of one plugin: a person's codes and calls go through the plugin they use, with its own credentials."""
        with clients_lock:
            if plugin_id not in clients:
                clients[plugin_id] = MeegoClient(
                    http, settings, plugin_id=plugin_id, installations=lambda: registered_spaces(plugin_id), on_removed=lambda space: record_removal(store, plugin_id, space)
                )
            return clients[plugin_id]

    preparer = SubmissionPreparer(store, client_of)

    def registered_spaces(plugin_id: str) -> list[Registration]:
        """The spaces a plugin is registered in, each with the enterprise that pays for it."""
        return registrations(store, settings, plugin_id)

    def check_tab_identity(binding: dict, enterprise: str) -> frozenset[str]:
        """The registered spaces this person may use: their Feishu Project tenant's spaces registered to this enterprise.

        Being a space administrator is not required: each read and write is checked by Feishu Project against
        this person's own rights on the work item. A frozen or resigned account is refused.
        """
        spaces = frozenset(
            space.project_key
            for space in registered_spaces(binding["plugin_id"])
            if space.meego_tenant_key == binding["meego_tenant_key"] and space.ppap_tenant_key == enterprise and (space.enabled_at is None or binding["created_at"] >= space.enabled_at)
        )
        if not spaces or not settings.tenant_allowed(enterprise) or not settings.meego_plugin_secret_for(binding["plugin_id"]):
            raise MeegoError("meego_space_not_registered")
        client_of(binding["plugin_id"]).user(binding["user_key"], allowed_statuses=TAB_STATUSES)
        return spaces

    def validate_host_session(session: Session, binding: dict) -> bool:
        """Each request: the registration still names this enterprise, and the person may still use Feishu Project."""
        try:
            binding["payer"] = session.principal.tenant_key
            binding["project_keys"] = check_tab_identity(binding, session.principal.tenant_key)
        except MeegoError as exc:
            emit("meego_host_access_denied", level=logging.WARNING, code=exc.code)
            return False
        return True

    def require_project(binding: dict, project_key: str) -> None:
        if project_key in binding.get("project_keys", frozenset()):
            for space in registered_spaces(binding["plugin_id"]):
                if space.project_key == project_key and space.meego_tenant_key == binding["meego_tenant_key"] and space.ppap_tenant_key == binding["payer"]:
                    if space.enabled_at is None or (binding["created_at"] >= space.enabled_at and client_of(binding["plugin_id"]).installed(space)):
                        return
        raise MeegoError("meego_space_not_registered")

    def disabled() -> JSONResponse | None:
        if not settings.meego_enabled():
            return JSONResponse({"error": "meego_disabled"}, status_code=409)
        return None

    def host(request: Request):
        session = session_of(request)
        binding = getattr(request.state, "meego_binding", None)
        if session is None or binding is None:
            return None, None, JSONResponse({"error": "unauthenticated"}, status_code=401)
        try:
            if "project_key" in request.path_params:
                require_project(binding, request.path_params["project_key"])
        except MeegoError as exc:
            return None, None, meego_failure(exc)
        return session, binding, None

    def meego_failure(exc: MeegoError) -> JSONResponse:
        if exc.code == "review_scope_changed":
            return refuse(exc.code, 409, "评审流程或写入目标已改变，原决定已保留。请空间管理员核对配置。")
        if exc.code in {"meego_access_denied", "meego_user_inactive", "meego_space_not_registered"}:
            return JSONResponse({"error": "meego_access_denied" if exc.code == "meego_user_inactive" else exc.code}, status_code=403)
        if exc.code == "meego_work_item_not_found":
            return JSONResponse({"error": exc.code}, status_code=404)
        return JSONResponse({"error": exc.code}, status_code=502)

    def enter(plugin_id: str, code: str):
        """Who the auth code is, in the registered space's enterprise: (person, installation) or a refusal."""
        if not settings.meego_plugin_secret_for(plugin_id):
            return refuse("meego_plugin_unknown", 403)
        registered = registered_spaces(plugin_id)
        if not registered:
            return refuse("meego_space_not_registered", 403)
        try:
            user = client_of(plugin_id).exchange_code(code, allowed_statuses=TAB_STATUSES)
        except MeegoError as exc:
            emit("meego_auth_failed", level=logging.WARNING, code=exc.code)
            if exc.code == "meego_user_inactive":
                return refuse("meego_access_denied", 403)
            return refuse("meego_auth_failed", 502 if exc.code == "meego_unavailable" else 401)
        # Settings allow one enterprise per plugin and Feishu Project tenant.
        installation = next((space for space in registered if space.meego_tenant_key == user.tenant_key), None)
        if installation is None:
            return refuse("meego_space_not_registered", 403)
        if not settings.tenant_allowed(installation.ppap_tenant_key):
            # Onboarding reads this line to add the enterprise to the allowlist; both are enterprise identifiers, not secrets.
            emit("meego_tenant_not_allowed", level=logging.WARNING, meego_tenant=user.tenant_key, feishu_tenant=installation.ppap_tenant_key, plugin_id=plugin_id)
            return refuse("meego_tenant_not_allowed", 403)
        return user, installation

    @app.post("/integrations/meego/configuration", include_in_schema=False)
    def configure_fields(body: dict) -> JSONResponse:
        """A space administrator's configuration page, authenticated by Feishu Project itself with a fresh auth code.

        It prepares the PPAP fields of a work item type and saves what the space chose for it: the customer, which
        attachment field holds which document type or is only compared against, and where a review's result goes in
        the customer's own fields. What it pre-fills is a suggestion only. It never accepts a task.
        """
        if (off := disabled()) is not None:
            return off
        plugin = str(body.get("plugin_id") or settings.meego_plugin_id).strip()
        code, project, kind, apply, chosen = body.get("code"), body.get("project_key"), body.get("work_item_type_key"), body.get("apply", False), body.get("settings")
        if not isinstance(code, str) or not code.strip() or len(code) > 200 or not isinstance(project, str) or not _safe_segment(project):
            return JSONResponse({"error": "invalid_configuration_request"}, status_code=400)
        if type(apply) is not bool or (kind is not None and (not isinstance(kind, str) or not _safe_segment(kind))) or ((apply or chosen is not None) and not kind):
            return JSONResponse({"error": "invalid_work_item_type"}, status_code=400)
        entered = enter(plugin, code)
        if isinstance(entered, JSONResponse):
            return entered
        user, installation = entered
        installation = next((entry for entry in registered_spaces(plugin) if entry.meego_tenant_key == user.tenant_key and entry.project_key == project), None)
        client = client_of(plugin)
        try:
            if not installation or (installation.enabled_at and not client.installed(installation)):
                return refuse("meego_space_not_registered", 403)
            # Feishu Project confirms the person administers this space before anything is read or changed.
            result = MeegoConfiguration(client, user.user_key, project).prepare(kind, apply=apply)
            admin = store.upsert_meego_member(installation.ppap_tenant_key, plugin, user.user_key, user.name)
            space = Space(admin.tenant_id, plugin, user.tenant_key, project)
            saved: dict | None = None
            if kind and chosen is not None:
                # Checked against the type's fields as just read: a field gone or of another kind is not saved.
                saved = submissions.save_space_settings(store, admin, space, kind, chosen, result["catalog"])
            elif kind:
                saved = submissions.space_settings(store, space, kind)
        except submissions.SettingsRefused as exc:
            return refuse(exc.code, exc.status, exc.message)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except MeegoError as exc:
            if exc.code == "meego_access_denied":
                return refuse("meego_space_admin_required", 403)
            return meego_failure(exc)
        customers = submissions.offered_customers()
        paths = {
            "precheck" if path.precheck else "direct"
            for registered in registered_spaces(plugin)
            if (registered.meego_tenant_key, registered.project_key) == (user.tenant_key, project)
            for path in registered.review_paths
            if path.work_item_type_key == result["work_item_type_key"]
        }
        return JSONResponse(
            {
                "space": {"name": result["project_name"], **({"allowance": approvals.space_allowance(admin, space)} if kind else {})},
                "work_item_types": result["types"],
                "work_item_type_key": result["work_item_type_key"],
                "fields": result["fields"],
                "customers": customers,
                "reference_kinds": [{"code": code, "name": name} for code, name in REFERENCE_KINDS.items()],
                # Only eligible fields of this work item type can be suggested.
                "catalog": result["catalog"],
                "suggested": suggest(result["catalog"], customers),
                "settings": saved,
                # The types settings were chosen for, so the page opens on one of them.
                "configured_types": submissions.configured_types(store, space),
                "review_paths": sorted(paths),
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/integrations/meego/session", include_in_schema=False)
    def meego_session(body: dict) -> JSONResponse:
        """Enter a registered space with the Feishu Project identity, as a member of the enterprise it is registered to."""
        if (off := disabled()) is not None:
            return off
        code = str(body.get("code") or "").strip()
        if not code or len(code) > 200:
            return JSONResponse({"error": "invalid_code"}, status_code=400)
        plugin_id = str(body.get("plugin_id") or settings.meego_plugin_id).strip()
        entered = enter(plugin_id, code)
        if isinstance(entered, JSONResponse):
            return entered
        user, installation = entered
        # The enterprise is created on first entry. A binding made through a connected PPAP account, or into the
        # enterprise an earlier registration named, is revoked and the person continues in this one.
        member = store.upsert_meego_member(installation.ppap_tenant_key, plugin_id, user.user_key, user.name)
        binding = meego.member_binding(member, plugin_id, user.tenant_key, user.user_key, user.name)
        raw, expires_at = meego.create_host_session(binding)
        return JSONResponse(
            {"status": "connected", "token": raw, "expires_at": expires_at.isoformat(), "identity": "meego", "user": {"name": user.name or member.display_name}},
            headers={"Cache-Control": "no-store"},
        )

    # Events ----------------------------------------------------------------

    def signed_by(body: dict) -> str | None:
        """The plugin whose callback token signed this event: sha256(plugin ID + request_time + token), compared in full
        (/b/helpcenter/1p8d7djs/kztn7qno). None when no plugin of ours did."""
        signature, request_time = str(body.get("signature") or ""), str(body.get("request_time") or "")
        for plugin_id, token in settings.meego_event_tokens.items():
            if token.strip() and settings.meego_plugin_secret_for(plugin_id):
                expected = hashlib.sha256((plugin_id.strip() + request_time + token.strip()).encode()).hexdigest()
                # As bytes: whatever was sent (not hex, not ASCII) is a wrong signature, never an error.
                if hmac.compare_digest(expected.encode(), signature.encode()):
                    return plugin_id.strip()
        return None

    def recent(request_time: object) -> bool:
        """The event was signed a short while ago: seconds or milliseconds since the epoch, as Feishu Project sends either."""
        try:
            seconds = float(str(request_time))
        except ValueError:
            return False
        seconds = seconds / 1000 if seconds > 1e11 else seconds
        return abs(time.time() - seconds) <= EVENT_WINDOW_SECONDS

    @app.post("/integrations/meego/events", include_in_schema=False)
    def meego_events(body: dict) -> JSONResponse:
        """Feishu Project's events for our plugins (插件功能 → 监听事件): a work item's field changed (1009), or one of
        its nodes was rolled back (2004).

        The signature covers the plugin, the time and the callback token, not the body, so the body only says where to
        look: the latest round of each work item named is checked by reading the work item (``write_void``), which
        needs nobody to open it. A changed field counts when the space bound it for the work item's type; a rollback
        counts for a round that is handed in and still stands. An event is taken once (``idempotent_key``) and never
        once its time is past the window. Only an installation change triggers a provider lookup here.

        Who caused an event is not read from it. What PPAP itself does is told apart by what PPAP recorded before doing
        it: a reviewer's rejection marks its round returned before the node is rolled back, so the rollback's own event
        finds nothing left to check, and the fields PPAP writes are never bound ones.
        """
        if (off := disabled()) is not None:
            return off
        plugin_id = signed_by(body)
        if plugin_id is None or not recent(body.get("request_time")):
            emit("meego_event_refused", level=logging.WARNING, signed=plugin_id is not None)
            return refuse("invalid_signature", 401)

        def obj(value) -> dict:
            return value if isinstance(value, dict) else {}

        data = obj(body.get("data"))
        key = str(data.get("idempotent_key") or body.get("idempotent_key") or "").strip()
        if not key or len(key) > 200:
            return refuse("invalid_event", 400)

        def listed(value) -> list[dict]:
            return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []

        kind, project = str(data.get("event_type")), str(data.get("project_key") or "")
        spaces = [space for space in registered_spaces(plugin_id) if space.project_key == project]
        if kind in ("6001", "6002") and spaces and spaces[0].enabled_at:
            # Events are hints, never authority to enable a space or reset its permissions.
            try:
                client_of(plugin_id).installed(spaces[0])
            except MeegoError as exc:
                return meego_failure(exc)
            return JSONResponse({})
        if kind not in (str(FIELD_CHANGED), str(NODE_ROLLED_BACK)) or not spaces:
            return JSONResponse({})
        # A work item is named by its space and its number: events may give its type by another key than the plugin's.
        # Documented as a list; a single object, or the work item's number beside it, is taken as well.
        named_items = [obj(data.get("work_item_info"))] if isinstance(data.get("work_item_info"), dict) else listed(data.get("work_item_info"))
        numbers = sorted({str(entry.get("work_item_id") or "") for entry in [*named_items[:50], data]} - {""})
        numbers = [number for number in numbers if number.isdigit() and len(number) <= 32]
        queued = 0
        if numbers and kind == str(FIELD_CHANGED):
            # Which fields changed; an event that names none is checked whichever they were.
            fields = [str(field["field_key"]) for field in listed(data.get("field_info"))[:200] if isinstance(field.get("field_key"), str) and field["field_key"]]
            queued = meego_writebacks.materials_changed(store, plugin_id, key, spaces[0], numbers, fields or None)
        elif numbers:
            # Which node it was is not taken from the event: reading the workflow says whether the hand-in node is under way again.
            queued = meego_writebacks.node_rolled_back(store, plugin_id, key, spaces[0], numbers)
        emit("meego_event", event_type=kind, project_key=project, work_items=len(numbers), queued=queued)
        return JSONResponse({})

    # Approvals -----------------------------------------------------------

    def approval_plan(principal, space: Space) -> dict:
        """What the space's administrators decide on, with the enterprise's PPAP points and what a file costs."""
        plan = approvals.listing(principal, space)
        plan["points"] = store.ppap_points(principal.tenant_id)
        plan["points_per_file"] = AUDIT_COST_PER_FILE
        plan["suggested_max_points"] = SUGGESTED_MAX_POINTS
        # Results not yet in the space's work items: waiting for someone Feishu Project lets write, or refused as asked.
        plan["writebacks"] = meego_writebacks.unfinished(store, space)
        return plan

    def approval_space(request: Request, project_key: str):
        """The space whose spending the caller decides on: Feishu Project confirms, now and as this person, that they administer it."""
        session, binding, denied = host(request)
        if denied:
            return denied
        principal = session.principal
        try:
            client_of(binding["plugin_id"]).administered_space(binding["user_key"], project_key)
        except MeegoError as exc:
            # Whoever cannot approve sees no submission either.
            return refuse("meego_space_admin_required", 403) if exc.code == "meego_access_denied" else meego_failure(exc)
        space = Space(principal.tenant_id, binding["plugin_id"], binding["meego_tenant_key"], project_key)
        approvals.record_admin(principal, space, binding["user_key"])
        return principal, space

    def settle(space: Space) -> None:
        """Accept what the space's approvals now cover, each as its submitter left it (``SubmissionPreparer.accept_waiting``).

        Only what an approval covers is touched; one submission's fault never stops the others, and what is not seen
        through here is taken up again by its preparation job, which the approval set off.
        """
        for row, _ in approvals.waiting(space):
            try:
                preparer.accept_waiting(row)
            except Exception as exc:  # noqa: BLE001 - one submission never stops the others
                emit("meego_settle_deferred", level=logging.WARNING, code=type(exc).__name__)

    approvals_path = "/integrations/meego/spaces/{project_key}/approvals"

    @app.get(approvals_path, include_in_schema=False)
    def meego_approvals(project_key: str, request: Request) -> JSONResponse:
        context = approval_space(request, project_key)
        if isinstance(context, JSONResponse):
            return context
        principal, space = context
        # What waits to be written to the space's work items because nobody could write it is tried now, as this
        # administrator first.
        meego_writebacks.nudge_space(store, space.tenant_id, space.plugin_id, space.meego_tenant_key, space.project_key, request.state.meego_binding["user_key"])
        return JSONResponse(approval_plan(principal, space), headers={"Cache-Control": "no-store"})

    @app.post(approvals_path, include_in_schema=False, dependencies=[Depends(signing)])
    def meego_approve(project_key: str, body: dict, request: Request) -> JSONResponse:
        """Approve for the space: one submission, one work item or the whole space, optionally up to a number of PPAP
        points (a whole number of files' cost). Approving the same scope again changes its limit; what was used under it
        still counts. What waits and is now covered is accepted."""
        context = approval_space(request, project_key)
        if isinstance(context, JSONResponse):
            return context
        principal, space = context
        if not set(body) <= {"scope", "target", "max_points"}:
            return JSONResponse({"error": "invalid_approval"}, status_code=400)
        try:
            approved = approvals.approve(principal, space, str(body.get("scope") or ""), str(body.get("target") or ""), body.get("max_points"))
        except KeyError:
            return refuse("meego_space_admin_required", 403)
        except ValueError as exc:
            code = str(exc)
            return JSONResponse({"error": code}, status_code=400 if code == "invalid_approval" else 409)
        # What waited and falls within this approval, before it is taken up: where each ends in this request.
        scope, target = approved["scope"], approved["target"]
        covered = [
            row["submission_id"]
            for row in approvals.listing(principal, space)["waiting"]
            if scope == "space" or (scope == "work_item" and row["work_item"]["ref"] == target) or (scope == "submission" and row["submission_id"] == target)
        ]
        settle(space)
        states = [(submissions.load(store, submission_id) or {}).get("state") for submission_id in covered]
        settled = {"accepted": states.count("accepted"), "waiting": states.count("waiting"), "not_accepted": sum(state in {"blocked", "replaced"} for state in states)}
        # As it stands once what waited was accepted under it; an approval of one submission is then spent and no longer listed.
        plan = approval_plan(principal, space)
        return JSONResponse({"approval": approvals.read(principal, space, approved["id"]), "settled": settled, **plan}, status_code=201, headers={"Cache-Control": "no-store"})

    @app.delete(approvals_path + "/{approval_id}", include_in_schema=False, dependencies=[Depends(signing)])
    def meego_withdraw_approval(project_key: str, approval_id: str, request: Request) -> Response:
        """Withdraw an approval of the space, whoever gave it; what was accepted under it stands."""
        context = approval_space(request, project_key)
        if isinstance(context, JSONResponse):
            return context
        principal, space = context
        try:
            approvals.withdraw(principal, space, approval_id)
        except KeyError:
            return JSONResponse({"error": "approval_not_found"}, status_code=404)
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    item_base = "/integrations/meego/work-items/{project_key}/{work_item_type_key}/{work_item_id}"

    def read_item(request, project_key, work_item_type_key, work_item_id) -> Seen | JSONResponse:
        session, binding, denied = host(request)
        if denied:
            return denied
        try:
            item = work_item(project_key, work_item_type_key, work_item_id)
        except ValueError:
            return JSONResponse({"error": "invalid_work_item"}, status_code=400)
        return read_as(session.principal, binding, item)

    def read_as(principal, binding, item: WorkItemRef) -> Seen | JSONResponse:
        try:
            client = client_of(binding["plugin_id"])
            if not any(
                entry.project_key == item.project_key and (entry.enabled_at is None or any(path.work_item_type_key == item.work_item_type_key for path in entry.review_paths))
                for entry in registered_spaces(binding["plugin_id"])
            ):
                raise MeegoError("meego_space_not_registered")
            space = Space(principal.tenant_id, binding["plugin_id"], binding["meego_tenant_key"], item.project_key)
            chosen = submissions.space_settings(store, space, item.work_item_type_key)
            # Recheck THIS person's access to THIS host object before exposing any PPAP facts. Only the fields the
            # space bound are read; the others are counted.
            listed = client.work_item_files(binding["user_key"], item, submissions.bound_fields(chosen))
        except ValueError:
            return JSONResponse({"error": "invalid_work_item"}, status_code=400)
        except MeegoError as exc:
            return meego_failure(exc)
        return Seen(principal, client, binding["user_key"], item, space, chosen, listed)

    def conclusion_of(client: MeegoClient, user_key: str, item: WorkItemRef) -> tuple[dict | None, str | None, str | None, bool]:
        """「PPAP 审核结论」 as the viewer reads it now: the field, the label it holds, that option's colour as the
        field defines it, and whether it could be read at all. No label when it is empty; no field when the type has
        none. Not read (Feishu Project did not answer for it just now) is not empty: nothing that depends on what the
        field holds is decided then."""
        try:
            field = client.standard_field(user_key, item, CONCLUSION)
            if field is None:
                return None, None, None, True
            value = client.field_option(user_key, item, str(field["field_key"]))
        except MeegoError:
            return None, None, None, False
        label = next((label for label, option in active_options(field).items() if option == value), None) if value else None
        # A space not yet given the renamed option still shows its older name for 待审核.
        return field, ("待审核" if label == LEGACY_UNKNOWN_OPTION else label), option_color(field, value) if label else None, True

    def as_node(value: object) -> str | None:
        """The node as the host's context names it (its id or state key); only ever compared, never put in a path. Anything
        else counts as no node: the control then works without one."""
        return value if isinstance(value, str) and 0 < len(value) <= 256 else None

    def named(client: MeegoClient, user_key: str, name: str | None, fallback: str) -> str:
        """A mention of one person; named without one when Feishu Project does not say who they are."""
        try:
            person = client.user(user_key)
        except MeegoError:
            return inert(name or "") or fallback
        return mention(user_key, person["name"] or name or fallback, person["email"], fallback)

    def reviewers_of(client: MeegoClient, readers: tuple[str, ...], item: WorkItemRef, node_key: str) -> str:
        """Mention only owners of the active review. An unresolved handover cannot be announced."""
        for reader in dict.fromkeys(readers):
            flow = client.workflow(reader, item)
            if flow is None:
                continue
            review = review_target(flow, node_key)
            if not review or not review["owners"]:
                break
            owners = dict.fromkeys(review["owners"])
            return " ".join(named(client, owner, None, "评审人") for owner in list(owners)[:MAX_MENTIONS])
        raise MeegoError("meego_unreadable")

    def to_sqe(counts: Mapping | None, released: bool) -> int:
        """How many items a round leaves to its reviewer: what it could not decide, and for one released by hand what
        it found to fix as well."""
        counts = counts or {}
        return int(counts.get("customer", 0)) + int(counts.get("technical", 0)) + (int(counts.get("supplier", 0)) if released else 0)

    def situation(seen: Seen, node_id: str | None, *, item_locked: bool = False) -> dict:
        """Where the work item's PPAP stands for this person in the node the control sits in, read once.

        Every read settles what the workflow shows on the way, so nothing waits for an event: a round whose hand-in
        node someone completed while its conclusion stood is handed in; one whose hand-in node is under way again is
        void ("reopened"), and the writeback that clears the conclusion is queued. Files this person reads changed
        decide nothing (who reads may not see every field the round's writers do): one check of the work item is
        queued, and the server's own reading says whether the round is void.

        What Feishu Project did not answer for is never read as its absence: while the round could be handed in as it
        stands and 「PPAP 审核结论」 cannot be read, or the node the control names cannot be told, nothing is submitted
        (``block``), so a click that should only complete the node never becomes a new round.
        """
        # The round's hand-in as it stood before the workflow was read: a workflow read while PPAP was completing the
        # node may still show it under way, and that says nothing about a hand-in recorded after the read began.
        with store._conn() as conn:
            before = submissions.handoff(conn, seen.principal.tenant_id, seen.item.object_ref())
        if before and before["review_state"] in meego_reviews.IN_HAND and not item_locked:
            # A read may settle the last step of a review, but never races another writer or waits for it.
            with item_lock(seen.item) as locked:
                return read_situation(seen, node_id, before, locked)
        return read_situation(seen, node_id, before, item_locked)

    def read_situation(seen: Seen, node_id: str | None, before: dict | None, item_locked: bool) -> dict:
        principal, client, user_key, item, listed = seen.principal, seen.client, seen.user_key, seen.item, seen.listed
        tenant_id, object_ref = principal.tenant_id, item.object_ref()
        flow = client.workflow(user_key, item)
        me = flow_node(flow, node_id) if node_id else None
        field, label, color, concluded = conclusion_of(client, user_key, item)
        covered = listed["bound_field_keys"]
        with store._conn() as conn, conn.transaction():
            handed = submissions.handoff(conn, tenant_id, object_ref)
            review_state = meego_reviews.visit_status(handed, flow)
            submission = submissions.latest(conn, store, tenant_id, object_ref, listed["visible_sources"])
            round = submissions.round_summary(store, conn, tenant_id, object_ref)
            running = in_flight(conn, tenant_id, object_ref)
            # The bound fields against what the latest round read; completes the round with whether it is settled.
            facts = submissions.materials_standing(conn, round, listed["files"], covered, listed["visible_sources"])
            rounds_match = (handed or {}).get("round_id") == (round or {}).get("id")
            if not rounds_match:
                # A new acceptance landed between reads. No facts from two different rounds are shown together.
                facts["sources_visible"] = False
            opinion = meego_writebacks.stored_opinion(conn, round["id"]) if round else None
            reviewing = meego_reviews.read(conn, tenant_id, handed["round_id"]) if handed is not None and handed["review_state"] in meego_reviews.IN_HAND else None
            checking_materials = False
            release_valid = False
            if handed is not None and rounds_match:
                hand_in = flow_node(flow, handed["node_key"]) if handed["node_key"] else None
                authorized = review_target(flow, handed["node_key"], active=False)
                release = handed.get("release") or {}
                release_valid = label != RELEASE_LABEL or (
                    authorized is not None and bool(release.get("by")) and release.get("binding") == (flow or {}).get("review_binding") and same_node_visit(hand_in, release.get("began_at"))
                )
                if (
                    facts["sources_visible"]
                    and handed["handin"] != "done"
                    and hand_in is not None
                    and hand_in["state"] == "done"
                    and release_valid
                    and review_target(flow, handed["node_key"]) is not None
                    and submissions.conclusion_stands(handed, round, listed["files"], label, covered)
                ):
                    # Completed in Feishu Project itself (by the node's owner, say) while the conclusion let it be: handed in.
                    if submissions.mark_handin(conn, handed["round_id"], "done", at=hand_in["finished_at"], release=release):
                        handed.update(handin="done", handin_reason=None, handed_at=hand_in["finished_at"] or datetime.now(timezone.utc))
                if before is not None and (before["round_id"], before["handin"]) == (handed["round_id"], handed["handin"]):
                    # Only a workflow read after this round was handed in can say its node began again; otherwise
                    # the next read settles it.
                    submissions.void_if_reopened(conn, tenant_id, handed, flow)
                if handed["handin"] == "done" and not handed["voided"] and handed["review_state"] is None and hand_in and hand_in["state"] == "done" and authorized and authorized["state"] == "done":
                    review_state = "native_completed_only"
                if (
                    item_locked
                    and reviewing
                    and authorized
                    and authorized["key"] == reviewing["node_key"]
                    and (not handed["review_binding"] or handed["review_binding"] == (flow or {}).get("review_binding"))
                    and before
                    and before["round_id"] == handed["round_id"]
                    and hand_in
                    and hand_in["state"] == "done"
                    and handed["handin"] == "done"
                    and not handed["voided"]
                    and listed["audit_fields_available"]
                    and facts["sources_visible"]
                    and not facts["changed"]
                ):
                    observed = meego_reviews.observe_node(conn, reviewing, authorized)
                    if observed == "done":
                        handed["review_state"] = "done"
                        reviewing = None
                        review_state = None
                    elif observed:
                        review_state = observed
                if facts["changed"] and handed["voided"] is None and handed["review_state"] != "done":
                    # No event told of it (or none came yet): the check it would have queued is queued here, once for
                    # what this person read. The check reads the work item as the round's writers and decides.
                    meego_writebacks.queue_void(conn, tenant_id, handed["round_id"], meego_writebacks.MATERIALS, asked=seen_key(facts["current"]))
                    if not facts["sources_visible"]:
                        checking_materials = (
                            conn.execute(
                                "SELECT 1 FROM engine.jobs WHERE id = %s AND status IN ('queued', 'leased')",
                                (meego_writebacks.job_id(handed["round_id"], meego_writebacks.MATERIALS),),
                            ).fetchone()
                            is not None
                        )
        missing_flow = flow is None and bool(client.review_paths(item))
        mode = "readonly" if missing_flow else meego_review.mode(flow, node_id, user_key, handed)
        if reviewing and not review_state and ((reviewing["steps"] or {}).get("personal_confirmation") or {}).get("state") == "observed":
            # A read that could not reconcile the current signature still cannot ask for the recorded signature again.
            review_state = "signature_unverified"
        if reviewing and not review_state:
            last_node = (reviewing["steps"] or {}).get("node") or {}
            if last_node.get("state") == "unknown" and not last_node.get("attempt_id"):
                review_state = "command_unverified"
        changed_files = facts["changed"] or (handed or {}).get("voided") == meego_writebacks.MATERIALS
        if mode == "confirm" and changed_files and not (reviewing and reviewing["decision"] == "rejected" and reviewing["state"] == "writing"):
            mode = "readonly"
        if mode == "confirm" and reviewing is None and me and me["began_at"] and "sub_status" in me:
            signed = personal_signature(me, user_key, me["began_at"])
            if signed and signed["state"] != "pending":
                mode = "readonly"
                review_state = "native_signed_first" if signed["state"] == "observed" else "native_signature_unavailable"
        if reviewing and mode == "confirm" and (me is None or review_state or reviewing["reviewer_key"] != user_key or reviewing["node_key"] != me["key"]):
            mode = "readonly"
        limited = not facts["sources_visible"]
        if limited and mode == "confirm":
            mode = "readonly"
        state = (me or {}).get("state")
        audited = [file for file in listed["files"] if not file["reference"]]
        key = (handed or {}).get("node_key")
        missing_visit = me is not None and state == "ongoing" and me["began_at"] is None
        here = bool(key and me is not None and me["key"] == key and state == "ongoing" and not missing_visit)
        # The latest round, audited to its end, stands unhanded for these very files: 「提交」 here may only complete the node.
        waiting = bool(
            here and handed is not None and round is not None and round["id"] == handed["round_id"] and round["outcome"] == "complete" and round["settled"]
            and handed["voided"] is None and handed["handin"] != "done" and handed["materials"] is not None and not facts["changed"]
        )  # fmt: skip
        reasons = [
            # The node handed the files on, or the work item is over: nothing is submitted from it any more.
            (state == "done", "node_done"),
            (listed["ended"], "work_item_ended"),
            # Not before the node has started: files put in it then are not kept.
            (state == "unreached", "node_not_started"),
            (seen.settings is None, "meego_space_not_configured"),
            (not listed["audit_fields_available"], "audit_fields_unavailable"),
            (limited and not (rounds_match and handed and (handed["materials"] is None or handed["voided"])), "meego_evidence_unavailable"),
            (not listed["bound_field_keys"], "no_bound_fields"),
            (not audited, "materials_empty"),
            (running, "work_item_audit_in_progress"),
            # Feishu Project did not answer just now, and the answer decides between completing the node and a new
            # round: neither is done. Nor from a node the control names that the workflow does not tell.
            (waiting and not concluded, "meego_unreadable"),
            (missing_flow or missing_visit or (node_id is not None and flow is None), "meego_unreadable"),
            (waiting and not release_valid, "release_unverified"),
            (node_id is not None and me is None, "node_not_recognized"),
            ((submission or {}).get("state") == "preparing", "submission_preparing"),
        ]
        code = next((code for found, code in reasons if found), None)
        conclusion = (opinion or {}).get("conclusion")
        # The round passed (or was released) and still speaks for these files, yet its node is not handed in:
        # submitting again only completes the node.
        can_complete = (
            mode == "submit"
            and not limited
            and here
            and listed["audit_fields_available"]
            and handed is not None
            and handed["handin"] != "done"
            and rounds_match
            and release_valid
            and submissions.conclusion_stands(handed, round, listed["files"], label, covered)
        )
        target = review_target(flow, me["key"], active=False) if me else None
        releaser = target is not None and user_key in target["owners"] and mode == "submit"
        releasable = bool(
            here
            and not limited
            and listed["audit_fields_available"]
            and handed is not None
            and round is not None
            and conclusion == "NG"
            and round["outcome"] == "complete"
            and round["settled"]
            and handed["voided"] is None
            and handed["handin"] != "done"
            and not facts["changed"]
        )
        return {
            "flow": flow,
            "me": me,
            "field": field,
            "label": label,
            "color": color,
            "handed": handed,
            "submission": submission,
            "round": round,
            "facts": facts,
            "opinion": opinion,
            "conclusion": conclusion,
            "mode": mode,
            "review_state": review_state,
            "audited": audited,
            "block": {"code": code, "message": submissions.reason_for(code)} if code else None,
            "can_complete": bool(can_complete),
            "releaser": releaser,
            "releasable": releasable,
            "checking_materials": checking_materials,
        }

    def submission_basis(seen: Seen, found: dict, node_id: str | None) -> str:
        # The same number of files may be a different selection. Use host identities and the audited type,
        # independent of display order. This comparison supplements the live permission and workflow checks.
        basis = [
            seen.item.object_ref(),
            seen.user_key,
            node_id,
            current_visit(found["flow"], found["me"]),
            (seen.settings or {}).get("customer"),
            (found["round"] or {}).get("id"),
            (found["submission"] or {}).get("request_id"),
            submissions.material_selection(seen.listed["files"]),
        ]
        return hashlib.sha256(json.dumps(basis, separators=(",", ":")).encode()).hexdigest()

    @app.get(item_base + "/summary", include_in_schema=False)
    def meego_summary(project_key: str, work_item_type_key: str, work_item_id: str, request: Request, node_id: str | None = None) -> JSONResponse:
        """What the work item's PPAP control shows in the node it sits in: which face it is for this person (``mode``),
        the latest submission and round, the conclusion field, whether to submit, what became of handing the node in,
        whether the conclusion still stands and what a reviewer returned. What waits for the SQE is only counted here."""
        seen = read_item(request, project_key, work_item_type_key, work_item_id)
        if isinstance(seen, JSONResponse):
            return seen
        principal, item, listed = seen.principal, seen.item, seen.listed
        # One line per read, to count them by: the work item and the kind of read, never what was read or by whom.
        emit("meego_item_read", read="summary", work_item=item.object_ref())
        node = as_node(node_id)
        found = situation(seen, node)
        round, submission, handed, facts, me = found["round"], found["submission"], found["handed"], found["facts"], found["me"]
        headers = {"Cache-Control": "private, no-store"}
        with store._conn() as conn:
            submission_changed = submissions.in_hand_changed(conn, principal.tenant_id, item.object_ref(), listed["files"], listed["bound_field_keys"])
            # Current host state and the action on the caller's own visible files. All historical evidence is
            # added below, only after checking the source attachments of that exact round.
            standing = {
                "configured": seen.settings is not None,
                "mode": found["mode"],
                "node": {"id": node, "state": me["state"]} if me else None,
                "work_item": {"ended": listed["ended"]},
                "materials": {
                    "count": len(found["audited"]),
                    "references": len(listed["files"]) - len(found["audited"]),
                    "changed": facts["changed"] if facts["sources_visible"] else None,
                    "submission_changed": submission_changed,
                },
                "submission": submission,
                "submission_basis": submission_basis(seen, found, node),
                "audit_points": len(found["audited"]) * AUDIT_COST_PER_FILE,
                "can_submit": found["block"] is None and found["mode"] == "submit",
                "block": found["block"],
                "can_complete": found["can_complete"],
                "can_release": found["releaser"] and found["releasable"],
            }
            if not facts["sources_visible"]:
                return JSONResponse(
                    {
                        **standing,
                        "evidence_limited": True,
                        "checking_materials": found["checking_materials"],
                        "round": None,
                        "items_round": None,
                        "returned": None,
                        "review": None,
                        "handin": None,
                        "voided": None,
                        "field_conclusion": None,
                        "field_conclusion_color": None,
                        "field_stale": False,
                    },
                    headers=headers,
                )
            writeback = submissions.writeback_state(conn, round)
            items_round = submissions.items_round(conn, round)
            on_its_way = (round or {}).get("state") == "running" or (submission or {}).get("state") == "preparing"
            measured = audit_duration_estimate(conn, principal.tenant_id) if on_its_way else None
            returned = meego_reviews.returned(conn, principal.tenant_id, item.object_ref(), round["id"]) if round else None
            if found["mode"] == "confirm" and handed:
                standing["has_previous_rejections"] = bool(
                    meego_reviews.previous_rejected(conn, principal.tenant_id, item.object_ref(), seen.user_key, listed["visible_sources"], before_round=handed["round_id"])
                )
        shown = found["label"]
        released = found["conclusion"] == "NG" and handed is not None and (handed["handin"] == "done" or shown == RELEASE_LABEL)
        ended = round is not None and round["outcome"] == "complete" and found["opinion"] is not None
        standing.update(
            round=round,
            handin=submissions.handin_shown(handed, found["flow"]),
            voided={"cause": "returned" if returned is not None else handed["voided"]} if handed is not None and handed["voided"] else None,
            returned={"items": returned} if returned is not None else None,
            review={
                "pending": to_sqe(found["opinion"]["counts"], released),
                "decision": handed["review_decision"],
                "state": found["review_state"] or handed["review_state"],
            }
            if ended and handed is not None
            else None,
            writeback=writeback,
            items_round=items_round,
            estimate=measured if measured and measured["per_file_seconds"] else None,
            field_conclusion=shown,
            field_conclusion_color=found["color"],
            field_stale=bool(shown is not None and round is not None and (not facts["established"] or (facts["changed"] and not facts["cleared_for_current"]))),
        )
        return JSONResponse(standing, headers=headers)

    @app.get(item_base + "/items", include_in_schema=False)
    def meego_items(project_key: str, work_item_type_key: str, work_item_id: str, request: Request) -> JSONResponse:
        """The latest round's supplier items as its records were written from them: grouped by file and numbered.
        Only shown while the viewer can still see the source attachments, including references; nothing is computed again."""
        seen = read_item(request, project_key, work_item_type_key, work_item_id)
        if isinstance(seen, JSONResponse):
            return seen
        with store._conn() as conn:
            listed = submissions.round_items(conn, seen.principal.tenant_id, seen.item.object_ref(), seen.listed["visible_sources"], seen.listed["files"])
        return JSONResponse(listed, headers={"Cache-Control": "private, no-store"})

    @contextmanager
    def item_lock(item: WorkItemRef, wait: float = 0.0):
        """One writer per work item: a round's writebacks, handing its node in and its review all change what the work
        item shows. A person's click waits ``wait`` seconds for the lock; a writeback does not wait at all."""
        lock_key = "meego-writeback:" + item.object_ref()
        until = time.monotonic() + wait
        with store._conn() as guard:
            while True:
                row = guard.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", (lock_key,)).fetchone()
                locked = bool(row and row[0])
                if locked or time.monotonic() >= until:
                    break
                time.sleep(0.2)
            try:
                yield locked
            finally:
                if locked:
                    guard.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (lock_key,))

    @contextmanager
    def decision_item(request, project_key, work_item_type_key, work_item_id):
        session, binding, denied = host(request)
        if denied:
            yield denied
            return
        try:
            item = work_item(project_key, work_item_type_key, work_item_id)
        except ValueError:
            yield JSONResponse({"error": "invalid_work_item"}, status_code=400)
            return
        # The viewer's files and settings can change while a preceding write holds the lock.
        with item_lock(item, CLICK_WAIT_SECONDS) as locked:
            if locked:
                yield read_as(session.principal, binding, item)
            else:
                yield refuse("work_item_busy", 409, SAID["work_item_busy"])

    def record_handin(tenant_id: str, object_ref: str, round_id: str, receipt: dict, by: str, release: Mapping | None = None) -> dict | None:
        """Keep what became of completing the round's hand-in node (``Steps.node``'s receipt, tried as ``by``); the
        work item's latest round as it then stands is returned (``handoff``)."""
        with store._conn() as conn, conn.transaction():
            if receipt["state"] == "reopened":
                # Do not let a partially written release become a free completion on the new visit.
                if submissions.void(conn, round_id, meego_writebacks.REOPENED):
                    meego_writebacks.queue_void(conn, tenant_id, round_id, meego_writebacks.REOPENED)
            elif receipt["state"] in {"written", "unchanged"}:
                submissions.mark_handin(conn, round_id, "done", by=by, release=release, at=datetime.fromisoformat(receipt["at"]) if receipt.get("at") else None)
            elif receipt["state"] == "refused":
                # Told as it is; nothing is sent again for it until a person asks.
                submissions.mark_handin(conn, round_id, "refused", reason=refusal_of(receipt), by=by, release=release)
            else:
                submissions.mark_handin(conn, round_id, "unknown", by=by, release=release)
            return submissions.handoff(conn, tenant_id, object_ref)

    def tell_reviewers(seen: Seen, found: dict) -> None:
        """A person's click handed the round in: the owners of the node that follows are told once, as the round's
        result writeback tells them when it hands in itself. Never the reason the click fails."""
        handed, round = found["handed"], found["round"]
        try:
            who = reviewers_of(seen.client, (seen.user_key,), seen.item, handed["node_key"])
            pending = to_sqe((found["opinion"] or {}).get("counts"), found["conclusion"] == "NG")
            Steps(seen.client, seen.item, handed["round_id"], HANDIN).comment(seen.user_key, handed_text(round["number"], who, pending), handed_marks(round["number"]), "handed")
        except MeegoError as exc:
            emit("meego_handin_comment_failed", level=logging.WARNING, code=exc.code)

    def hand_in(seen: Seen, found: dict, request_id: str) -> JSONResponse:
        """Complete the latest round's hand-in node as the person who clicked, and answer what became of it."""
        handed = found["handed"]
        release = handed.get("release") if found["label"] == RELEASE_LABEL else None
        try:
            # Each click is its own attempt: one refused before is not taken for this one.
            receipt = Steps(seen.client, seen.item, handed["round_id"], HANDIN).node(
                seen.user_key,
                handed["node_key"],
                "confirm",
                attempt=request_id,
                handin_visit=found["me"]["began_at"],
                expected_binding=found["flow"].get("review_binding"),
            )
        except MeegoError as exc:
            return meego_failure(exc)
        now = record_handin(seen.principal.tenant_id, seen.item.object_ref(), handed["round_id"], receipt, seen.user_key, release)
        if receipt["state"] == "reopened":
            return refuse("handin_reopened", 409, SAID["handin_reopened"])
        if receipt["state"] in {"written", "unchanged"}:
            tell_reviewers(seen, found)
        return JSONResponse({"handin": submissions.handin_shown(now, found["flow"])}, headers={"Cache-Control": "no-store"})

    @app.post(item_base + "/submissions", include_in_schema=False)
    def meego_submit(project_key: str, work_item_type_key: str, work_item_id: str, body: dict, request: Request) -> JSONResponse:
        """Submit the files in the work item's bound fields for a pre-audit, from the node the control sits in
        (``node_id``, when the host gives one): once the round passes, that node is the one handed in. The server
        prepares and confirms it; the same request is taken once.

        While the latest round's conclusion still lets its node be handed in and the node is not, submitting only
        completes the node as this person: no submission is made and nothing is charged."""
        node_id = as_node(body.get("node_id"))
        request_id = _as_uuid(str(body.get("request_id") or ""))
        if not request_id or set(body) - {"request_id", "node_id", "intent", "expected_basis"} or ("node_id" in body and node_id is None):
            return JSONResponse({"error": "invalid_submission_request"}, status_code=400)
        with decision_item(request, project_key, work_item_type_key, work_item_id) as seen:
            if isinstance(seen, JSONResponse):
                return seen
            return submit_seen(seen, request_id, node_id, body)

    def submit_seen(seen: Seen, request_id: str, node_id: str | None, body: dict) -> JSONResponse:
        principal, item = seen.principal, seen.item
        # The same request again is answered with what became of it, whatever the work item shows now.
        if known := submissions.read(store, principal.tenant_id, item.object_ref(), request_id, seen.listed["visible_sources"]):
            if body.get("intent") == "complete_node":
                return refuse("submission_changed", 409, submissions.reason_for("submission_changed"))
            return JSONResponse({"submission": known}, headers={"Cache-Control": "no-store"})
        intent = body.get("intent")
        if intent not in ("audit", "complete_node") or not isinstance(body.get("expected_basis"), str) or not body["expected_basis"]:
            return refuse("submission_intent_required", 409, SAID["submission_intent_required"])
        found = situation(seen, node_id)
        block = found["block"]
        basis_changed = body["expected_basis"] != submission_basis(seen, found, node_id)
        if block and block["code"] == "meego_evidence_unavailable" and basis_changed:
            return refuse("submission_changed", 409, submissions.reason_for("submission_changed"))
        if (block and block["code"] != "submission_preparing") or seen.settings is None:
            code = block["code"] if block else "meego_space_not_configured"
            return refuse(code, 502 if code in ASK_AGAIN else 409, submissions.reason_for(code))
        if found["mode"] != "submit":
            return refuse("not_hand_in_node", 409, SAID["not_hand_in_node"])
        if basis_changed or (intent == "complete_node") != found["can_complete"]:
            return refuse("submission_changed", 409, submissions.reason_for("submission_changed"))
        if intent == "complete_node":
            return hand_in(seen, found, request_id)
        # The node it is asked from, by its state key: what node operations take. Not told, the round names none.
        node_key = found["me"]["key"] if found["me"] else None
        if found["me"]:
            try:
                missing = seen.client.missing_attachments(seen.user_key, item, found["me"], seen.listed, seen.settings["review_fields"].get("list_field_key"))
            except MeegoError as exc:
                if exc.code in ASK_AGAIN or exc.code == "meego_work_item_failed":
                    return refuse("meego_unreadable", 502, "暂时无法核对原生必填项，请稍后再提交。本次未计点。")
                return meego_failure(exc)
            if missing:
                names = "、".join(f"「{name}」" for name in missing if name)
                if not names:
                    return refuse("required_attachments", 409, submissions.reason_for("required_attachments"))
                return refuse("required_attachments", 409, f"请补齐{names}后提交。本次未开始审核，未计点。")
        try:
            submission, created = submissions.submit(
                store,
                principal,
                seen.space,
                seen.user_key,
                item.object_ref(),
                request_id,
                seen.settings,
                seen.listed["name"],
                node_key,
                current_visit(found["flow"], found["me"]),
                seen.listed["files"],
                (found["round"] or {}).get("id"),
                seen.listed["visible_sources"],
            )
        except ValueError as exc:
            code = str(exc)
            return refuse(code, 409, submissions.REASONS.get(code))
        return JSONResponse({"submission": submission}, status_code=202 if created else 200, headers={"Cache-Control": "no-store"})

    @app.get(item_base + "/submissions/{request_id}", include_in_schema=False)
    def meego_submission(project_key: str, work_item_type_key: str, work_item_id: str, request_id: str, request: Request) -> JSONResponse:
        """One submission of the work item, read back by its request: a lost reply is settled here, never by sending again."""
        seen = read_item(request, project_key, work_item_type_key, work_item_id)
        if isinstance(seen, JSONResponse):
            return seen
        known = submissions.read(store, seen.principal.tenant_id, seen.item.object_ref(), _as_uuid(request_id) or "", seen.listed["visible_sources"]) if _as_uuid(request_id) else None
        if known is None:
            return JSONResponse({"error": "submission_not_found"}, status_code=404)
        return JSONResponse({"submission": known}, headers={"Cache-Control": "no-store"})

    def decision_round(body: dict, round_id: str) -> JSONResponse | None:
        if not body.get("expected_round_id"):
            return refuse("decision_round_required", 409, SAID["decision_round_required"])
        if body["expected_round_id"] != round_id:
            return refuse("decision_round_changed", 409, SAID["decision_round_changed"])
        return None

    @app.post(item_base + "/release", include_in_schema=False)
    def meego_release(project_key: str, work_item_type_key: str, work_item_id: str, body: dict, request: Request) -> JSONResponse:
        """Let a round that did not pass through (人工放行), from the hand-in node's control (``node_id``): an owner of the
        designated review node takes on what the round found, and takes a stance on each item when confirming.

        As the person who clicked, 「PPAP 审核结论」 is set to 人工放行 and the hand-in node is completed. When Feishu
        Project does not complete it, the conclusion stays 人工放行 and the answer says why; submitting then only
        completes the node. Whether this person may is read from the workflow now: unreadable, it is refused."""
        node_id = as_node(body.get("node_id"))
        request_id = _as_uuid(str(body.get("request_id") or "")) if set(body) <= {"request_id", "node_id", "expected_round_id", "expected_basis"} else None
        if not request_id or not node_id:
            return JSONResponse({"error": "invalid_release_request"}, status_code=400)
        with decision_item(request, project_key, work_item_type_key, work_item_id) as seen:
            if isinstance(seen, JSONResponse):
                return seen
            found = situation(seen, node_id)
            if not found["releaser"]:
                return refuse("release_not_allowed", 403, SAID["release_not_allowed"])
            field, handed = found["field"], found["handed"]
            option = active_options(field).get(RELEASE_LABEL) if field else None
            if not found["releasable"] or not option:
                return refuse("release_not_open", 409, SAID["release_not_open"])
            if denied := decision_round(body, handed["round_id"]):
                return denied
            if body.get("expected_basis") != submission_basis(seen, found, node_id):
                return refuse("release_changed", 409, SAID["release_changed"])
            steps = Steps(seen.client, seen.item, handed["round_id"], RELEASE)
            try:
                written = steps.fields(seen.user_key, [{"field_key": str(field["field_key"]), "field_value": {"label": RELEASE_LABEL, "value": option}}], "conclusion")
                if written["state"] == "unknown":
                    return refuse("meego_field_update_failed", 502)
                receipt = steps.node(seen.user_key, handed["node_key"], "confirm", attempt=request_id, handin_visit=found["me"]["began_at"], expected_binding=found["flow"]["review_binding"])
            except MeegoError as exc:
                if exc.code == "meego_unreadable":
                    return refuse("release_changed", 409, "放行字段已写入，评审流程无法核实，PPAP 没有执行递交。")
                if exc.refusal == "permission":
                    return refuse("release_not_allowed", 403, "你不能修改「PPAP 审核结论」，这一轮没有放行。")
                return meego_failure(exc)
            release = {"by": seen.user_key, "binding": found["flow"]["review_binding"], "began_at": found["me"]["began_at"].isoformat()}
            now = record_handin(seen.principal.tenant_id, seen.item.object_ref(), handed["round_id"], receipt, seen.user_key, release)
            if receipt["state"] == "reopened":
                return refuse("handin_reopened", 409, SAID["handin_reopened"])
            if receipt["state"] in {"written", "unchanged"}:
                tell_reviewers(seen, found)
        return JSONResponse({"handin": submissions.handin_shown(now, found["flow"])}, headers={"Cache-Control": "no-store"})

    # The review: the owner of the node that follows confirms a round once (ADR 0003) --------------------

    def review_reason(row: dict) -> dict | None:
        """Why a review is not done, as its reviewer reads it; None for one that is, or that is still being written."""
        if row["state"] not in {"failed", "node_pending"} or not row["reason_code"]:
            return None
        return {"code": row["reason_code"], "message": str(((row["steps"] or {}).get("stopped") or {}).get("message") or "")}

    def review_shown(row: dict | None, state: str | None = None) -> dict | None:
        return {"decision": row["decision"], "state": state or row["state"], "reason": None if state in {"awaiting_node", "signature_unverified"} else review_reason(row)} if row else None

    def review_setup(client: MeegoClient, user_key: str, item: WorkItemRef, chosen_for: Mapping | None) -> dict:
        """Where a review's result goes in the customer's own fields, as the space chose (``chosen_for``: its
        settings) and as the type's fields are now, read as ``user_key``: the fields by key, the space's choice, and
        what a conditional approval is asked for (``category``, ``deadline``, ``list``)."""
        fields = {field["field_key"]: field for field in catalog(client.field_catalog(user_key, item.project_key, item.work_item_type_key))}
        chosen = (chosen_for or {}).get("review_fields") or dict.fromkeys(REVIEW_FIELDS)

        def kind(name: str) -> str | None:
            return (fields.get(chosen.get(name) or "") or {}).get("type")

        category = fields.get(chosen.get("category_field_key") or "")
        asked = category["type"] if category and category["type"] in {"select", "text"} else None
        return {
            "fields": fields,
            "chosen": chosen,
            "category": {"type": asked, "options": category["options"] if category and asked == "select" else []},
            "deadline": kind("deadline_field_key") == "date",
            "list": kind("list_field_key") == "attachment",
        }

    def review_left(row: Mapping | None) -> bool:
        """Something of a rejection is left for the server to carry on as its reviewer: its rollback's outcome is not
        known, or the rollback happened and a step after it is neither done nor refused."""
        if row is None or row["decision"] != "rejected":
            return False
        steps = row["steps"] or {}
        return row["state"] == "writing" or (row["state"] == "returned" and any((steps.get(name) or {}).get("state") not in DONE | {"refused"} for name in REJECTION_REST))

    def review_of(seen: Seen, node_id: str | None, *, item_locked: bool = False) -> dict | JSONResponse:
        """The latest round as the owner of the node ``node_id`` reviews it, or the refusal to answer: only an owner
        of that node reads what waits for the SQE, and only for a round handed in to them."""
        principal, client, user_key, item, listed = seen.principal, seen.client, seen.user_key, seen.item, seen.listed
        found = situation(seen, node_id, item_locked=item_locked)
        me, handed, round = found["me"], found["handed"], found["round"]
        if me is None or (found["mode"] != "confirm" and user_key not in me["owners"]):
            return refuse("review_not_owner", 403, SAID["review_not_owner"])
        row = kept = None
        if handed is not None:
            with store._conn() as conn:
                row = meego_reviews.read(conn, principal.tenant_id, handed["round_id"])
                # The round's items as kept once computed: its node may be handed in before its last comment is written.
                kept = meego_writebacks.kept_items(conn, handed["round_id"], written=False)
                earlier = (
                    meego_reviews.previous_rejected(conn, principal.tenant_id, item.object_ref(), user_key, listed["visible_sources"], before_round=handed["round_id"])
                    if found["facts"]["sources_visible"]
                    else []
                )
        if handed and review_target(found["flow"], handed["node_key"], active=False) is not me:
            return refuse("review_not_open", 409, SAID["review_not_open"])
        mine = row is not None and row["node_key"] == me["key"] and row["reviewer_key"] == user_key
        if not found["facts"]["sources_visible"]:
            return refuse("meego_evidence_unavailable", 403, submissions.reason_for("meego_evidence_unavailable"))
        if row is None and handed and (handed["voided"] == meego_writebacks.MATERIALS or found["facts"]["changed"]):
            return refuse("review_materials_changed", 409, SAID["review_materials_changed"])
        if row is not None and row["state"] in meego_reviews.IN_HAND and not mine:
            return refuse("review_not_open", 409, SAID["review_not_open"])
        if handed is None or round is None or kept is None or not (found["mode"] == "confirm" or mine):
            return refuse("review_not_open", 409, SAID["review_not_open"])
        sheet, number = kept
        released = found["conclusion"] == "NG"
        setup = review_setup(client, user_key, item, seen.settings)
        fields, chosen = setup["fields"], setup["chosen"]
        form = {
            "category": setup["category"],
            "deadline": setup["deadline"],
            "list": setup["list"],
            # Where an item the SQE adds may belong: the fields the space bound that this work item has.
            "fields": [{"field_key": key, "name": fields[key]["name"]} for key in listed["bound_field_keys"] if key in fields],
        }
        materials = handed["materials"]
        return {
            "found": found,
            "handed": handed,
            "row": row,
            "number": number if number is not None else round["number"],
            "released": released,
            "items": meego_review.pending_items(sheet, materials, released),
            "form": form,
            "fields": fields,
            "chosen": chosen,
            # The audited files changed after the round was handed in, as this reviewer reads them now: its conclusion
            # no longer speaks for them.
            "stale": handed["voided"] == meego_writebacks.MATERIALS or changed_since(materials, listed["files"], listed["bound_field_keys"]),
            "earlier": earlier,
        }

    @app.get(item_base + "/review", include_in_schema=False)
    def meego_review_read(project_key: str, work_item_type_key: str, work_item_id: str, request: Request, node_id: str | None = None) -> JSONResponse:
        """What the owner of the node the control sits in confirms: the items of the latest round that wait for their
        stance (for a round released by hand, everything it found to fix as well), the fields nobody audited, what
        they rejected the last time, and what the space configured for a conditional approval."""
        seen = read_item(request, project_key, work_item_type_key, work_item_id)
        if isinstance(seen, JSONResponse):
            return seen
        emit("meego_item_read", read="review", work_item=seen.item.object_ref())
        try:
            view = review_of(seen, as_node(node_id))
        except MeegoError as exc:
            return meego_failure(exc)
        if isinstance(view, JSONResponse):
            return view
        me = view["found"]["me"]
        began = me["began_at"]
        visit = began.isoformat() if began else None
        # A signer may still read the outcome of their decision without reopening the previous review.
        if view["found"]["mode"] != "confirm" or view["stale"]:
            return JSONResponse(
                {
                    "round": {"id": view["handed"]["round_id"]},
                    "node_began_at": visit,
                    "items": [],
                    "previous_rejected": [],
                    "unaudited_fields": [],
                    "form": {"category": {"type": None, "options": []}, "deadline": False, "list": False, "fields": []},
                    "review": review_shown(view["row"], view["found"]["review_state"]),
                    "stale": True,
                },
                headers={"Cache-Control": "private, no-store"},
            )
        own_list = view["chosen"].get("list_field_key")
        # The files the round audited: one left out of it (the same content twice in a field) is not counted.
        with store._conn() as conn:
            inputs = meego_reviews.input_files(conn, seen.principal.tenant_id, view["handed"]["round_id"])
        if not inputs["audited"]:
            return refuse("review_not_open", 409, SAID["review_not_open"])
        return JSONResponse(
            {
                "round": {"id": view["handed"]["round_id"], "number": view["number"], "conclusion": CONCLUSION_LABELS.get(view["found"]["conclusion"]), "released": view["released"]},
                "node_began_at": visit,
                "overview": {"audited": len(inputs["audited"]), "pending": len(view["items"])},
                "personal_confirmation": "sub_status" in me,
                "review_scope": meego_review.review_scope(seen.listed, view, seen.user_key),
                "input_files": inputs,
                # Attachment fields holding files that no rule was bound to; the list PPAP itself uploads is not one.
                "unaudited_fields": [{"name": other["name"], "count": other["count"]} for other in seen.listed["others"] if other["field_key"] != own_list],
                "items": view["items"],
                "previous_rejected": view["earlier"],
                "form": view["form"],
                "review": review_shown(view["row"], view["found"]["review_state"]),
                "stale": False,
            },
            headers={"Cache-Control": "private, no-store"},
        )

    @app.post(item_base + "/review", include_in_schema=False)
    def meego_review_confirm(project_key: str, work_item_type_key: str, work_item_id: str, body: dict, request: Request) -> JSONResponse:
        """The owner of the node the control sits in confirms the latest round: a stance on every item, the strictest
        of which is the decision. Approved or conditionally approved writes the review's result and completes their
        node; rejected rolls the hand-in node back with their words. Every step is this person's own act in Feishu
        Project and is recorded once done.

        A review still being carried out is only carried on, whatever the body says; one that failed is given anew;
        the request that gave a review that ended is answered with what became of it."""
        node_id = as_node(body.get("node_id"))
        request_id = (
            _as_uuid(str(body.get("request_id") or ""))
            if set(body) <= {"request_id", "node_id", "expected_round_id", "expected_node_began_at", "expected_review_scope", "items", "added", "category", "deadline"}
            else None
        )
        if not request_id or not node_id:
            return refuse("invalid_review_request", 400, SAID["invalid_review_request"])
        with decision_item(request, project_key, work_item_type_key, work_item_id) as seen:
            if isinstance(seen, JSONResponse):
                return seen
            try:
                return confirm_review(seen, node_id, request_id, body)
            except MeegoError as exc:
                return meego_failure(exc)

    def confirm_review(seen: Seen, node_id: str, request_id: str, body: dict) -> JSONResponse:
        view = review_of(seen, node_id, item_locked=True)
        if isinstance(view, JSONResponse):
            return view
        principal, handed, row = seen.principal, view["handed"], view["row"]
        round_id, me = handed["round_id"], view["found"]["me"]

        if denied := decision_round(body, round_id):
            return denied

        def answer(row: dict, state: str | None = None) -> JSONResponse:
            return JSONResponse({"review": review_shown(row, state)}, headers={"Cache-Control": "no-store"})

        if row is not None and row["state"] in {"done", "returned"}:
            # The request that gave it, sent again after a lost reply, reads what became of it; any other is too late.
            return answer(row, view["found"]["review_state"]) if row["id"] == request_id else refuse("review_not_open", 409, SAID["review_not_open"])
        if row is not None and row["state"] in meego_reviews.IN_HAND and body.keys() & {"items", "added", "category", "deadline"}:
            # A replay reads its receipt. A fresh decision from an older form must not execute the saved one.
            # The control sends no new decision when its reviewer explicitly resumes an incomplete operation.
            return answer(row, view["found"]["review_state"]) if row["id"] == request_id else refuse("review_not_open", 409, SAID["review_not_open"])
        if row is not None and row["state"] in meego_reviews.IN_HAND and row["decision"] != "rejected":
            # Resuming authorizes only the original approval. A later visit to the same named node needs its own decision.
            visit = ((row["steps"] or {}).get("node") or {}).get("began_at")
            if handed["voided"] or view["found"]["facts"]["changed"] or not seen.listed["audit_fields_available"]:
                return refuse("review_not_open", 409, "原决定对应的资料已变化或无法核对。这次没有继续执行，请刷新查看本轮状态。")
            if review_target(view["found"]["flow"], handed["node_key"]) is not me or not same_node_visit(me, visit):
                return refuse("review_not_open", 409, "无法核对原决定对应的这次节点。这次没有继续执行，请刷新查看节点状态。")
            if row["state"] == "node_pending" or view["found"]["review_state"] in {"awaiting_node", "signature_unverified", "command_unverified"}:
                return answer(row, view["found"]["review_state"])
        try:
            submissions.check_review_fields(view["chosen"], view["fields"])
        except submissions.SettingsRefused as exc:
            return refuse(exc.code, exc.status, "评审结果无法完整写入，请空间管理员核对原生栏和选项。")
        if row is None or row["state"] not in meego_reviews.IN_HAND:
            if view["found"]["mode"] != "confirm":
                return refuse("review_not_open", 409, SAID["review_not_open"])
            if "expected_node_began_at" not in body:
                return refuse("review_visit_changed", 409, "当前插件版本无法核对本次评审节点。请让空间管理员更新 PPAP 插件，再打开评审表。")
            if not same_node_visit(me, body.get("expected_node_began_at")):
                return refuse("review_visit_changed", 409, "评审表对应的节点已变化或无法核对。请刷新评审表，核对后再决定。")
            if view["stale"]:
                return refuse("review_materials_changed", 409, SAID["review_materials_changed"])
            try:
                content = meego_review.validate(body, view["items"], view["form"])
            except meego_review.Refused as exc:
                return refuse(exc.code, 400 if exc.code == meego_review.INVALID else 409, SAID.get(exc.code))
            if body.get("expected_review_scope") != meego_review.review_scope(seen.listed, view, seen.user_key):
                return refuse("review_scope_changed", 409, "资料或评审流程已变化，请重新打开评审表核对。本次未保存决定。")
            try:
                with store._conn() as conn, conn.transaction():
                    row, created = meego_reviews.open(
                        conn,
                        review_id=request_id,
                        tenant_id=principal.tenant_id,
                        round_id=round_id,
                        object_ref=seen.item.object_ref(),
                        node_key=me["key"],
                        node_began_at=me["began_at"],
                        expects_signature="sub_status" in me,
                        reviewer_user_id=principal.user_id,
                        reviewer_key=seen.user_key,
                        content=content,
                        destinations=view["chosen"],
                        binding=view["found"]["flow"]["review_binding"],
                    )
                    if created and row["decision"] == "rejected":
                        # Commit the decision, invalidate the old result and arrange recovery before any native write.
                        meego_writebacks.queue_review(conn, principal.tenant_id, round_id)
                        submissions.void(conn, round_id, "returned")
            except ValueError:
                return refuse("invalid_review_request", 400, SAID["invalid_review_request"])
            except KeyError:
                return refuse("review_not_open", 409, SAID["review_not_open"])
        row, unknown = carry_review(principal.tenant_id, seen.client, seen.user_key, seen.item, view, row)
        return answer(row, unknown)

    def carry_review(
        tenant_id: str,
        client: MeegoClient,
        user_key: str,
        item: WorkItemRef,
        view: dict,
        row: dict,
        *,
        observe_rollback: bool = False,
        on_unknown_rollback: Callable[[], None] | None = None,
    ) -> tuple[dict, str | None]:
        """Do what is left of a review, each step as its reviewer (``user_key``); the review as it then stands is
        returned, with "unknown" when a step's outcome is not known yet (it stays to be carried on). ``view`` holds
        the round (``handed``, ``number``), where the result goes (``fields``, ``chosen``, ``form``) and
        「PPAP 审核结论」 (``found.field``)."""
        handed, number, fields, chosen = view["handed"], view["number"], view["fields"], view["chosen"]
        round_id, decision, items = handed["round_id"], row["decision"], row["items"]
        steps = Steps(client, item, round_id, REVIEW)
        receipts = dict(row["steps"] or {})
        target = receipts.get("target")
        if target and (target["fields"] != chosen or target["binding"] != view["found"]["flow"].get("review_binding")):
            raise MeegoError("review_scope_changed")
        if decision == "conditional" and row["category"] and view["form"]["category"]["type"] == "select":
            if not any(option["value"] == row["category"] for option in view["form"]["category"]["options"]):
                raise MeegoError("review_scope_changed")

        def keep(name: str, receipt: dict) -> None:
            receipts[name] = receipt
            with store._conn() as conn, conn.transaction():
                meego_reviews.note(conn, round_id, name, receipt)

        def close(state: str, reason: str | None = None, *, unvoid: bool = False) -> dict:
            with store._conn() as conn, conn.transaction():
                meego_reviews.close(conn, round_id, state, reason)
                if unvoid:
                    submissions.unvoid(conn, round_id, "returned")
                return meego_reviews.read(conn, tenant_id, round_id) or row

        def stop(name: str, state: str, code: str, message: str, **more) -> dict:
            keep("stopped", {"state": "refused", "step": name, "message": message})
            return close(state, code, **more)

        def option(field_key: str | None, value: str | None) -> dict | None:
            """A single select's option as Feishu Project takes it, by its value; None when the space chose none or it is gone."""
            found = next((entry for entry in (fields.get(field_key or "") or {}).get("options", []) if entry["value"] == value), None) if value else None
            return {"field_key": field_key, "field_value": {"label": found["label"], "value": found["value"]}} if found else None

        def result_fields() -> list[dict]:
            """Where the review's result goes in the customer's own fields: only those the space chose."""
            wanted = [option(chosen.get("approval_field_key"), chosen.get({"approved": "approved_option", "conditional": "conditional_option", "rejected": "rejected_option"}[decision]))]
            if decision == "conditional":
                category = fields.get(chosen.get("category_field_key") or "")
                if category and row["category"]:
                    wanted.append(option(category["field_key"], row["category"]) if category["type"] == "select" else {"field_key": category["field_key"], "field_value": row["category"]})
                if view["form"]["deadline"] and row["deadline"]:
                    day = date.fromisoformat(row["deadline"])
                    wanted.append({"field_key": chosen["deadline_field_key"], "field_value": int(datetime(day.year, day.month, day.day, tzinfo=SPACE_TIME).timestamp() * 1000)})
            return [value for value in wanted if value]

        def write_result_fields() -> dict:
            wanted = result_fields()
            return steps.fields(user_key, wanted) if wanted else {"state": "not_configured"}

        def upload_list() -> dict:
            if not view["form"]["list"]:
                return {"state": "not_configured"}
            return steps.upload(user_key, chosen["list_field_key"], meego_review.list_name(number), meego_review.list_workbook(number, items))

        def write_stances() -> dict:
            receipt = steps.text(user_key, meego_review.checks_markdown(number, items), number, CHECKS, "checks", rejecting=decision == "rejected")
            if items and receipt["state"] not in {"written", "unchanged"}:
                return {"state": "unknown"}
            return receipt

        def refused_text(name: str, exc: MeegoError) -> str:
            if exc.refusal == "permission":
                held = "".join(f"「{inert(field['name'])}」" for field in exc.fields if field["name"])
                return f"你不能修改{held}，评审结果没有写完。" if held else "你没有修改评审结果这些栏的权限，评审结果没有写完。"
            return refused_reason(name, exc.platform)

        if decision == "rejected":
            if receipts.get("rollback", {}).get("state") not in DONE:
                conclusion = view["found"]["field"]
                # Only 「PPAP 审核结论」 goes with the rollback: one field this person may not edit would refuse it whole.
                cleared = [{"field_key": str(conclusion["field_key"]), "field_value": None}] if conclusion else None
                # A review carried on asks under the key it first asked with.
                try:
                    receipt = steps.node(
                        user_key,
                        handed["node_key"],
                        "rollback",
                        reason=meego_review.rollback_reason(items),
                        fields=cleared,
                        attempt=None if observe_rollback else row["id"],
                        rollback_from=(row["node_key"], receipts.get("node", {}).get("began_at")),
                        expected_binding=view["found"]["flow"]["review_binding"],
                    )
                except MeegoError as exc:
                    # A connection failure leaves the saved decision pending. Only an explicit native refusal releases it.
                    receipt = {"state": "unknown" if exc.unknown else "unavailable", "reason": exc.code}
                if receipt["state"] == "command_unverified":
                    return row, "unknown"
                keep("rollback", {**receipt, "by": user_key})
                if receipt["state"] == "refused":
                    # The hand-in node stands: the round is as it was, and the reviewer may confirm again.
                    names = [field.get("name") or "" for field in receipt.get("fields") or ()]
                    return stop("rollback", "failed", receipt["reason"], f"资料没有退回：{node_refusal_text(receipt['reason'], names, 'rollback')}。", unvoid=True), None
                if receipt["state"] in {"unavailable", "unknown"}:
                    if receipt["state"] == "unknown" and on_unknown_rollback:
                        on_unknown_rollback()
                    return row, "unknown"
            # Returned from here on, whatever becomes of the rest: the supplier reads what came back at once. A step
            # of the rest that Feishu Project did not answer for stays to be carried on (``review_left``); one it
            # turned down is not asked again.
            if row["state"] != "returned":
                row = close("returned")
            returned = meego_review.returned_items(items, include_target=True)

            def notify_return() -> dict:
                native = receipts["opinion"]["state"] in {"written", "unchanged"}
                who = named(client, handed["submitter_key"], None, "提交人")
                return steps.comment(user_key, returned_text(number, who, len(returned), native=native), returned_marks(number), "returned")

            rest = [
                ("release", lambda: steps.release(user_key, "returned")),
                # After the rollback, on its own: the node's form may lock it, and that must not undo the return.
                ("fields", write_result_fields),
                ("checks", write_stances),
                (
                    "opinion",
                    lambda: steps.returned_opinion(
                        user_key,
                        number,
                        meego_review.returned_markdown(number, returned),
                        notes=attachment_notes(number, handed["materials"], returned=returned),
                        reader_key=handed["submitter_key"],
                        materials=handed["materials"],
                    ),
                ),
                ("comment", notify_return),
            ]
            for name, step in rest:
                if name == "comment" and receipts.get("opinion", {}).get("state") not in {"written", "unchanged"}:
                    break
                # A return can unlock the attachment before its feedback becomes writable.
                delivered = {"written", "unchanged"} if name == "opinion" else DONE | {"refused"}
                if receipts.get(name, {}).get("state") in delivered:
                    continue
                try:
                    keep(name, {**step(), "by": user_key})
                except MeegoError as exc:
                    emit("meego_review_step_failed", level=logging.WARNING, step=name, code=exc.code, platform=exc.platform)
                    turned_down = not exc.unknown and exc.refusal in {"permission", "request"}
                    keep(name, {"state": "refused" if turned_down else "unknown", "reason": exc.code, "by": user_key})
            with store._conn() as conn:
                return meego_reviews.read(conn, tenant_id, round_id) or row, None

        plan = [("fields", write_result_fields), *([("upload", upload_list)] if decision == "conditional" else []), ("checks", write_stances)]
        for name, step in plan:
            if receipts.get(name, {}).get("state") in DONE:
                continue
            try:
                receipt = step()
            except MeegoError as exc:
                if exc.unknown or exc.refusal not in {"permission", "request"}:
                    emit("meego_review_step_failed", level=logging.WARNING, step=name, code=exc.code, platform=exc.platform)
                    return row, "unknown"
                # Feishu Project turned this person's write down: nothing after it is done, and they confirm again.
                keep(name, {"state": "refused", "reason": exc.refusal, "platform": exc.platform, "by": user_key})
                return stop(name, "failed", "write_refused", refused_text(name, exc)), None
            keep(name, {**receipt, "by": user_key})
            if receipt["state"] == "unknown":
                return row, "unknown"
        node_attempt = receipts.get("node") or {}
        visit = node_attempt.get("began_at")
        # Feishu owns completion after a refusal. Only an uncertain command may continue under its original key.
        attempt = node_attempt.get("attempt_id")
        if node_attempt.get("state") == "refused":
            return close("node_pending"), None
        if not attempt and node_attempt.get("state") != "unknown":
            attempt = row["id"]

        def sending() -> None:
            keep("node", {"state": "attempting", "began_at": visit, "by": user_key, "attempt_id": attempt})

        receipt = steps.node(
            user_key,
            row["node_key"],
            "confirm",
            attempt=attempt,
            review_visit=(visit, row["created_at"]),
            review_from=handed["node_key"],
            expected_binding=view["found"]["flow"]["review_binding"],
            signature=receipts.get("personal_confirmation"),
            before_send=sending,
        )
        if signed := receipt.pop("signature", None):
            if signed != receipts.get("personal_confirmation"):
                keep("personal_confirmation", signed)
        if receipt["state"] in {"awaiting_node", "signature_unverified", "completion_unverified"}:
            if "personal_confirmation" not in receipts:
                keep("personal_confirmation", {"state": "pending"})
            return row, receipt["state"]
        if receipt["state"] == "unchanged":
            keep("observed_completion", {"state": "observed", "began_at": visit, "at": receipt["at"]})
            return close("done"), None
        if receipt["state"] == "unverified":
            keep("unverified_node", receipt)
            return row, "visit_unverified"
        if receipt["state"] == "command_unverified":
            return row, "command_unverified"
        keep("node", {**receipt, "by": user_key, "attempt_id": attempt, **({"began_at": visit} if visit else {})})
        if receipt["state"] == "refused":
            names = [field.get("name") or "" for field in receipt.get("fields") or ()]
            return stop("node", "node_pending", receipt["reason"], f"{node_refusal_text(receipt['reason'], names)}。"), None
        if receipt["state"] == "unknown":
            return row, "unknown"
        return close("done"), None

    # Writebacks: what the server writes to a work item with nobody there --------------------------

    def write_round_back(job: dict) -> dict:
        """The server writes a round to its work item: as it is accepted ("open"), as it ends ("result"), and when
        something says its conclusion may no longer stand ("materials": a bound field changed; "reopened": a node was
        rolled back).

        Feishu Project takes a write only in a person's name and judges that person's rights itself, so each step is
        tried as the round's writers in turn (``product.meego_writeback``). Only the work item's latest round speaks for
        its fields; an earlier one ending later only adds its comment. A round that passed has its hand-in node
        completed here, in its submitter's name alone.
        """
        round_id, tenant_id, phase = job["round_id"], job["tenant_id"], job["phase"]
        try:
            item = WorkItemRef.parse(job["object_ref"])
        except ValueError:
            return {"state": "not_writable", "reason": "writeback_target_missing"}
        plan = meego_writebacks.plan(store, tenant_id, round_id, job.get("preferred"))
        if plan is None or plan["reader"] is None:
            # Not from an accepted submission: there is nobody the server may write as.
            return {"state": "not_writable", "reason": "writeback_target_missing"}
        client = client_of(plan["plugin_id"])
        try:
            if not client.registered_for(item, plan["meego_tenant_key"], plan["reader"].tenant_key, plan["submitted_at"]):
                return {"state": "not_writable", "reason": "installation_not_registered"}
        except MeegoError:
            return {"state": "retry", "reason": "meego_unavailable"}
        with item_lock(item) as locked:
            if not locked:
                return {"state": "retry", "reason": "writeback_in_progress"}
            state = meego_writebacks.round_state(store, tenant_id, round_id)
            if state is None or (not state["latest"] and phase != meego_writebacks.RESULT):
                return {"state": "not_writable", "reason": "writeback_older_round"}
            if phase == meego_writebacks.OPEN:
                if state["finished"]:
                    return {"state": "not_writable", "reason": "round_finished"}
                return write_open(job, client, item, plan, state)
            if phase in meego_writebacks.VOIDS:
                return write_void(job, client, item, plan, state)
            if phase == meego_writebacks.REVIEW:
                return write_review(job, client, item, plan, state)
            if not state["finished"]:
                return {"state": "not_writable", "reason": "round_unfinished"}
            return write_result(job, client, item, plan, state)

    def write_open(job: dict, client: MeegoClient, item: WorkItemRef, plan: dict, state: dict) -> dict:
        """The round is under way: the conclusion is cleared, so nobody moves the work item on with the last round's."""
        steps = Steps(client, item, job["round_id"], meego_writebacks.OPEN)

        def remember(value: str | None) -> str | None:
            # What the field held as the round began, kept once: a person's later change is told from it.
            if "before" not in job:
                meego_writebacks.note(store, job, {"before": value})
            return job["before"]

        number = state["number"]
        receipts = dict(job.get("steps") or {})
        return run(
            [
                ("clear", lambda user_key: steps.clear(user_key, remember)),
                ("opinion", lambda user_key: steps.text(user_key, open_text(number), number)),
                ("checks", lambda user_key: steps.text(user_key, open_text(number), number, CHECKS, "checks")),
            ],
            plan["writers"],
            receipts,
            lambda done: meego_writebacks.note(store, job, {"steps": done}),
        )

    def write_review(job: dict, client: MeegoClient, item: WorkItemRef, plan: dict, state: dict) -> dict:
        """What is left of a rejection its reviewer gave (``review_left``), carried on as that reviewer and nobody
        else: a rollback nobody answered for is read back and, not there, asked again under the same key; once the
        node is back, the customer's status field, the stances in 「PPAP 核对项」 and the comment to the submitter are
        each written until done or turned down. Tried again later for as long as something is left; nothing of it is
        written once a later round stands on the work item."""
        round_id, tenant_id = job["round_id"], job["tenant_id"]
        with store._conn() as conn:
            row = meego_reviews.read(conn, tenant_id, round_id)
            handed = submissions.handoff(conn, tenant_id, job["object_ref"])
        if row is None or handed is None or handed["round_id"] != round_id or not review_left(row):
            return {"state": "written", "reason": "nothing_left"}

        # Once automatic sends reach the limit, continue reading the native node for a late receipt.
        tried = int(job.get("tried") or 0)
        observe_rollback = tried >= REVIEW_TRIES

        def count_unknown() -> None:
            meego_writebacks.note(store, job, {"tried": tried + 1})

        reviewer = row["reviewer_key"]
        space = Space(tenant_id, plan["plugin_id"], plan["meego_tenant_key"], item.project_key)
        try:
            flow = client.workflow(reviewer, item)
            target = review_target(flow, handed["node_key"], active=False)
            if not flow or not target or target["key"] != row["node_key"]:
                return {"state": "unavailable", "reason": "meego_unreadable", "step": "review"}
            setup = review_setup(client, reviewer, item, submissions.space_settings(store, space, item.work_item_type_key))
            try:
                submissions.check_review_fields(setup["chosen"], setup["fields"])
            except submissions.SettingsRefused as exc:
                return {"state": "unavailable", "reason": exc.code, "step": "review"}
            field, _label, _color, concluded = conclusion_of(client, reviewer, item)
            if not concluded:
                return {"state": "unavailable", "reason": "meego_field_failed", "step": "review"}
            view = {"handed": handed, "number": state["number"], "fields": setup["fields"], "chosen": setup["chosen"], "form": setup, "found": {"field": field, "flow": flow}}
            row, _unknown = carry_review(tenant_id, client, reviewer, item, view, row, observe_rollback=observe_rollback, on_unknown_rollback=count_unknown)
        except MeegoError as exc:
            return {"state": "unknown" if exc.unknown else "unavailable", "reason": exc.code, "step": "review"}
        return {"state": "unknown", "reason": "review_steps_left", "step": "review"} if review_left(row) else {"state": "written", "reason": None}

    def write_void(job: dict, client: MeegoClient, item: WorkItemRef, plan: dict, state: dict) -> dict:
        """Something said the round's conclusion may no longer stand, for the cause the job is named by. Read the work
        item as the round's writers: when the bound fields no longer hold the files the round read ("materials"), or
        its hand-in node is under way again though the round was handed in ("reopened"), the round is void:
        「PPAP 审核结论」 is cleared, 人工放行 too (it was given for those files and that hand-in), 「PPAP 审核意见」 and
        「PPAP 核对项」 open by saying why, and one comment tells the round's submitter. A changed hand-in awaiting review is withdrawn as the submitter.
        A round already void for another cause is left alone.
        A round reviewed to its end is not voided for its files any more; its node begun again still voids it.

        The files are judged by what the round's writers read here, never by what whoever asked read: only the
        audited files count, in the fields the round read them from. A rollback Feishu Project told of may not show
        in the workflow yet: it is looked for a few more times before the check ends."""
        round_id, tenant_id, cause, number = job["round_id"], job["tenant_id"], job["phase"], state["number"]
        steps = Steps(client, item, round_id, cause)
        receipts = dict(job.get("steps") or {})

        def save(done: dict) -> None:
            meego_writebacks.note(store, job, {"steps": done})

        with store._conn() as conn:
            handed = submissions.handoff(conn, tenant_id, job["object_ref"])
        if cause == meego_writebacks.MATERIALS and handed is not None and handed["round_id"] == round_id and handed["review_state"] == "done":
            return {"state": "written", "reason": "review_done"}
        if cause == meego_writebacks.MATERIALS:
            checked = run([("materials", lambda user_key: steps.materials(user_key, plan["materials"], plan["bound"]))], plan["writers"], receipts, save)
            if checked["state"] != "written":
                return checked
            # A read that found them changed already made the round void and queued this to say so on the work item.
            if not receipts["materials"]["changed"] and plan["voided"] != cause:
                return {"state": "written", "reason": "materials_unchanged"}
            cleared: object = receipts["materials"]["files"]
            seen = seen_key(receipts["materials"]["files"])
        else:
            # Whoever may read the workflow says where the hand-in node stands: the writers, then the submitter.
            flow = next((flow for flow in (client.workflow(reader, item) for reader in dict.fromkeys([*plan["writers"], plan["submitter_key"]])) if flow is not None), None)
            if flow is None:
                return {"state": "unavailable", "reason": "meego_workflow_failed", "step": "workflow"}
            if plan["voided"] != cause and not (handed is not None and handed["round_id"] == round_id and submissions.reopened(handed, flow)):
                looked = int(job.get("looked") or 0)
                standing = handed is not None and handed["round_id"] == round_id and handed["handin"] == "done" and handed["voided"] is None
                if standing and looked < REOPEN_LOOKS:
                    # The event may come before the workflow shows the rollback: looked for again shortly.
                    meego_writebacks.note(store, job, {"looked": looked + 1})
                    return {"state": "retry", "reason": "not_reopened_yet"}
                return {"state": "written", "reason": "not_reopened"}
            cleared = seen = cause
        with store._conn() as conn, conn.transaction():
            fresh = submissions.void(conn, round_id, cause)
        if not fresh and plan["voided"] != cause:
            return {"state": "written", "reason": "already_void"}
        if job.get("cleared") == cleared:
            # Cleared for exactly this already: whatever the field holds now a person set since.
            return {"state": "written", "reason": "conclusion_cleared"}

        def comment(user_key: str) -> dict:
            who = named(client, plan["submitter_key"], plan["submitter"], "提交人")
            # A result that found the files changed already told the submitter so: that comment is the one.
            return steps.comment(user_key, void_comment(number, who, cause), (*void_marks(number), f"第 {number} 轮：文件在审核期间改过", f"第 {number} 轮：资料在审核期间改过"), "void")

        def remember_notice(step: str, digest: str) -> str:
            key = f"{step}_digest"
            if key not in job:
                meego_writebacks.note(store, job, {key: digest})
            return job[key]

        done = run(
            [
                ("release", lambda user_key: steps.release(user_key, seen)),
                ("notice", lambda user_key: steps.notice(user_key, number, seen, cause=cause, remember=remember_notice)),
                ("checks_notice", lambda user_key: steps.notice(user_key, number, seen, CHECKS, "checks_notice", cause, remember=remember_notice)),
                # A round still being audited says so in the comment its result ends with.
                *([("comment", comment)] if state["finished"] else []),
            ],
            plan["writers"],
            receipts,
            save,
        )
        if done["state"] != "written":
            return done
        if cause == meego_writebacks.MATERIALS and plan["handin"] == "done" and plan["handed_at"] and plan["node_key"]:
            with store._conn() as conn:
                current = submissions.handoff(conn, tenant_id, job["object_ref"])
            visit = submissions.submission_visit(store, plan["submission_id"])
            if current and current["round_id"] == round_id and current["review_state"] is None and visit and visit.get("binding"):
                withdrawal = steps.node(
                    plan["submitter_key"],
                    plan["node_key"],
                    "rollback",
                    reason=void_text(number, cause),
                    expected_binding=visit["binding"],
                    withdraw_visit=(visit["began_at"], plan["handed_at"]),
                    attempt=cause,
                )
                receipts["withdrawal"] = withdrawal
                save(receipts)
                if withdrawal["state"] == "unknown":
                    return {"state": "unknown", "reason": "meego_workflow_failed", "step": "withdrawal"}
        meego_writebacks.note(store, job, {"cleared": cleared})
        return done

    def write_result(job: dict, client: MeegoClient, item: WorkItemRef, plan: dict, state: dict) -> dict:
        """The round ended: its record and what the SQE takes a stance on, its conclusion (none for a round that did
        not run to its end), its hand-in node completed when it passed, then one comment telling the submitter.

        The round's items are computed once and kept with its facts (``payload.sheet``); every later attempt renders the
        records from them, so what is written, and what the node control lists, never changes with a release.

        Handing in: the latest round, its files unchanged, concluding 符合 or 待审核 and submitted from a node, has that
        node completed as its submitter and nobody else. Done, the owners of the node that follows are told how many
        items wait for them. Refused, it is not tried again: the submitter is told which required field is empty or
        that they may not complete the node, and submits again once that is put right. Not known, the writeback is
        taken up again later and reads the workflow first."""
        round_id, tenant_id, number = job["round_id"], job["tenant_id"], state["number"]
        opened = meego_writebacks.close_open(store, round_id)
        kept = job.get("opinion")
        sheet = None
        conclusion, markdown, checks, counts = "INCOMPLETE", incomplete_markdown(number), incomplete_markdown(number), {}
        if kept and isinstance(job.get("sheet"), dict) and not kept.get("unavailable"):
            sheet = sheet_from_json(job["sheet"])
            conclusion, markdown, checks, counts = kept["conclusion"], render(sheet, kept["summary"]), render_checks(number, sheet), kept["counts"]
        elif not (kept or {}).get("unavailable"):
            # First computed here, or kept before its items were (then computed again from the kept facts).
            try:
                opinion, facts = meego_writebacks.round_opinion(store, tenant_id, round_id, plan, number, kept)
                sheet = opinion.sheet
                conclusion, markdown, checks, counts = opinion.conclusion, opinion.markdown, opinion.checks_markdown, opinion.counts
            except psycopg.Error:
                raise
            except Exception:
                # A round whose opinion cannot be built (one that failed may leave nothing to read) did not run to its
                # end as far as the work item is concerned: no conclusion, and the supplier submits again. Kept as
                # such, so a later attempt writes the same and the control reads the same.
                emit("meego_opinion_unavailable", level=logging.WARNING, execution=state["execution"])
                opinion, facts = None, {"number": number, "conclusion": "INCOMPLETE", "counts": {"supplier": 0, "customer": 0, "technical": 0, "files": 0}, "unavailable": True}
            if "opinion" not in job:
                sheet_kept = {"sheet": sheet_json(opinion.sheet)} if opinion is not None and opinion.sheet is not None else {}
                meego_writebacks.note(store, job, {"opinion": facts, **sheet_kept})
            elif kept and opinion is not None and opinion.sheet is not None:
                # Its facts were kept by an earlier release, its items were not: they are kept now, beside the facts
                # (left as they are), and this attempt renders as every later one will.
                meego_writebacks.note(store, job, {"sheet": sheet_json(opinion.sheet)})
                sheet = sheet_from_json(job["sheet"])
                conclusion, markdown, checks, counts = kept["conclusion"], render(sheet, kept["summary"]), render_checks(number, sheet), kept["counts"]
        fixes = int(counts.get("supplier", 0))
        steps = Steps(client, item, round_id, meego_writebacks.RESULT)
        receipts = dict(job.get("steps") or {})
        latest = state["latest"]

        def save(done: dict) -> None:
            meego_writebacks.note(store, job, {"steps": done})

        def changed() -> bool:
            # Read again on every attempt, as the first step: the files as they are when this round is written.
            return bool((receipts.get("materials") or {}).get("changed"))

        def baseline(current: str | None) -> str | None:
            # Cleared when the round began: anything there now was set by a person since.
            if ((opened.get("steps") or {}).get("clear") or {}).get("state") in {"written", "unchanged"}:
                return None
            if "before" in opened:
                return opened["before"]
            # Never cleared: what the field holds the first time this writeback reads it stands for the round's start.
            if "baseline" not in job:
                meego_writebacks.note(store, job, {"baseline": current})
            return job["baseline"]

        def submitter() -> str:
            return named(client, plan["submitter_key"], plan["submitter"], "提交人")

        def comment(user_key: str) -> dict:
            case = "later" if not latest else "changed" if changed() else "incomplete" if conclusion == "INCOMPLETE" else "result"
            native = (receipts.get("opinion") or {}).get("state") in {"written", "unchanged"}
            return steps.comment(user_key, comment_text(number, submitter() if case != "later" else "", case, fixes, native=native), comment_marks(number))

        def opinion_text(user_key: str) -> dict:
            text = f"**{void_text(number, meego_writebacks.MATERIALS)}**" if changed() else markdown
            notes = attachment_notes(number, plan["materials"], sheet=sheet) if not changed() else {}
            return steps.text(user_key, text, number, notes=notes, reader_key=None if changed() else plan["submitter_key"], materials=plan["materials"])

        def checks_text(user_key: str) -> dict:
            # A work item without 「PPAP 核对项」 (「补齐字段」 adds it) gets nothing here: the step counts as done and
            # 「PPAP 审核意见」 stays the supplier's record.
            text = f"**{void_text(number, meego_writebacks.MATERIALS)}**" if changed() else checks
            return steps.text(user_key, text, number, CHECKS, "checks")

        def conclude(user_key: str) -> dict:
            # A conclusion speaks for the files the round read, and only once it ran to its end.
            return steps.withhold(user_key, baseline) if changed() or conclusion == "INCOMPLETE" else steps.conclusion(user_key, conclusion, baseline)

        if not latest:
            # A round that ends after a later one was accepted adds its comment as the record, and touches nothing else.
            return run([("comment", comment)], plan["writers"], receipts, save)
        visit = submissions.submission_visit(store, plan["submission_id"]) if plan["node_key"] else None
        if plan["voided"]:
            return {"state": "not_writable", "reason": "round_voided"}
        if plan["node_key"] and plan["handin"] != "done":
            # The audit may have finished after the supplier's node reopened, even with identical files.
            flow = client.workflow(plan["submitter_key"], item)
            source = flow_node(flow, plan["node_key"])
            if not visit or not source or not source.get("began_at"):
                return {"state": "unavailable", "reason": "meego_unreadable", "step": "workflow"}
            if not same_node_visit(source, visit.get("began_at")):
                record_handin(tenant_id, job["object_ref"], round_id, {"state": "reopened"}, plan["submitter_key"])
                return {"state": "written", "reason": "reopened"}
            if current_visit(flow, source) != visit or (visit.get("binding") and not review_target(flow, plan["node_key"], active=False)):
                return {"state": "unavailable", "reason": "meego_unreadable", "step": "workflow"}
        written = run(
            [
                ("materials", lambda user_key: steps.materials(user_key, plan["materials"], plan["bound"])),
                ("opinion", opinion_text),
                ("checks", checks_text),
                ("conclusion", conclude),
            ],
            plan["writers"],
            receipts,
            save,
        )
        if written["state"] != "written":
            return written
        if changed():
            # Its conclusion never stood for these files: the control says so until the supplier submits again.
            with store._conn() as conn, conn.transaction():
                submissions.void(conn, round_id, meego_writebacks.MATERIALS)
        tail = [("comment", comment)]
        passed = conclusion in {"PASS", "UNKNOWN"} and not changed() and (receipts.get("conclusion") or {}).get("state") in {"written", "unchanged"}
        if passed and plan["node_key"]:
            with store._conn() as conn:
                handed = submissions.handoff(conn, tenant_id, job["object_ref"])
            if handed is not None and handed["round_id"] == round_id and handed["voided"] is None:
                # What became of the node is kept with the round, not with this writeback: one refused before (here or
                # at a person's click) is not asked again, whatever this attempt remembers.
                if handed["handin"] not in {"done", "refused"}:
                    try:
                        # As the submitter and nobody else: Feishu Project refusing them is an answer, not a reason to ask as another.
                        receipt = steps.node(
                            plan["submitter_key"],
                            plan["node_key"],
                            "confirm",
                            handin_visit=node_time((visit or {}).get("began_at")),
                            expected_binding=(visit or {}).get("binding"),
                        )
                    except MeegoError as exc:
                        return {"state": "unknown" if exc.unknown else "unavailable", "reason": exc.code, "step": "handin"}
                    receipts["handin"] = {**receipt, "by": plan["submitter_key"]}
                    save(receipts)
                    handed = record_handin(tenant_id, job["object_ref"], round_id, receipt, plan["submitter_key"]) or handed
                    if receipt["state"] == "reopened":
                        return {"state": "written", "reason": "reopened"}
                    if receipt["state"] == "unknown":
                        return {"state": "unknown", "reason": "meego_writeback_unknown", "step": "handin"}
                # These two comments have their own keys: Feishu Project takes one comment per key.
                told = Steps(client, item, round_id, HANDIN)
                if handed["handin"] == "done" and handed["review_state"] not in {"done", "returned"}:

                    def handed_over(user_key: str) -> dict:
                        who = reviewers_of(client, (plan["submitter_key"], user_key), item, plan["node_key"])
                        return told.comment(user_key, handed_text(number, who, to_sqe(counts, False)), handed_marks(number), "handed")

                    tail.append(("handed", handed_over))
                elif handed["handin"] == "refused":
                    why = handed["handin_reason"] or {"code": "other", "fields": []}
                    tail.append(("held", lambda user_key: told.comment(user_key, held_text(number, submitter(), why["code"], why["fields"]), held_marks(number), "held")))
        return run(tail, plan["writers"], receipts, save)

    return validate_host_session, write_round_back, preparer
