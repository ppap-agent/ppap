"""Feishu Project (Meego) plugin host routes.

Only spaces registered in `PPAP_MEEGO_CONFIGURATION_INSTALLATIONS` use PPAP from Feishu Project. Everyone there acts
with their own Feishu Project identity: the plugin exchanges a Meego auth code for a short Bearer host session in the
enterprise the space is registered to, and Feishu Project checks each read and write against that person's rights.
A supplier asks for a pre-audit with one command; the server prepares and confirms it, and a space administrator's
approval, optionally up to a number of PPAP points, decides whether it is accepted. Nothing is submitted while the
node the control sits in has not started (files put in it then are not kept), once it is done or once the work item has
ended; when the node's state cannot be read, nothing is held up for it. Each round's opinion, conclusion (none for a
round that did not run to its end), what the SQE checks at approval and one comment are written back to the work item,
and the node control lists the round's items as they were written. Feishu Project's own events tell the server
when a work item's 「PPAP 资料」 changed, so a conclusion that no longer speaks for them is cleared.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager

import psycopg
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response
from product.customers import type_names
from product.feishu_usage import AUDIT_COST_PER_FILE
from product.identity import Session
from product.logs import emit
from product.meego import MeegoClient, MeegoError, WorkItemRef, _safe_segment, work_item
from product.meego_configuration import MeegoConfiguration
from product.meego_fields import CHECKS, CONCLUSION, LEGACY_UNKNOWN_OPTION, MATERIAL, RESERVED, active_options, option_color
from product.meego_writeback import Steps, checks_marks, comment_marks, comment_text, materials_text, mention, open_mark, open_text, opinion_marks, run
from product.opinion_sheet import incomplete_markdown, inert, render, render_checks, sheet_from_json, sheet_json
from product.store import meego_submissions as submissions
from product.store import meego_writebacks
from product.store.durations import audit_duration_estimate
from product.store.meego import MeegoStore
from product.store.meego_approvals import SUGGESTED_MAX_POINTS, MeegoApprovals, Space, in_flight
from product.store.store import _as_uuid

from api.meego_submit import SubmissionPreparer
from api.signing import signing

# A Feishu Project host session is good for these routes only (#388).
MEEGO_ROUTES = "/integrations/meego/"
# Only a frozen or resigned account is refused; "initialized" is a profile state some signed-in external members keep,
# not a sign-in failure (apps/meego-plugin/README.md).
TAB_STATUSES = ("activated", "initialized")
# An event's signature covers its plugin, its time and the callback token, not its body: one older than this is refused.
# Feishu Project tries a failed delivery again after 1, 2 and 7 minutes (/b/helpcenter/1p8d7djs/lvojfwht).
EVENT_WINDOW_SECONDS = 20 * 60
# 修改字段 (/b/helpcenter/1p8d7djs/lvojfwht); attachment fields are "multi-file" in events (/b/helpcenter/1p8d7djs/1tj6ggll).
FIELD_CHANGED = 1009
ATTACHMENT_EVENT_TYPES = ("multi-file", "multi_file")
# Attachment fields that are never 「PPAP 资料」, those of earlier versions included (``StandardField.resolve``,
# ``MeegoClient.material_field``).
NOT_MATERIALS = frozenset(standard.alias for standard in RESERVED if standard != MATERIAL)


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
                clients[plugin_id] = MeegoClient(http, settings, plugin_id=plugin_id)
            return clients[plugin_id]

    preparer = SubmissionPreparer(store, client_of)

    def registered_spaces(plugin_id: str) -> list:
        """The spaces a plugin is registered in, each with the enterprise that pays for it."""
        return settings.meego_configuration_installations.get(plugin_id, [])

    def check_tab_identity(binding: dict, enterprise: str) -> frozenset[str]:
        """The registered spaces this person may use: their Feishu Project tenant's spaces registered to this enterprise.

        Being a space administrator is not required (#388): each read and write is checked by Feishu Project against
        this person's own rights on the work item. A frozen or resigned account is refused.
        """
        spaces = frozenset(space.project_key for space in registered_spaces(binding["plugin_id"]) if space.meego_tenant_key == binding["meego_tenant_key"] and space.ppap_tenant_key == enterprise)
        if not spaces or not settings.tenant_allowed(enterprise) or not settings.meego_plugin_secret_for(binding["plugin_id"]):
            raise MeegoError("meego_space_not_registered")
        client_of(binding["plugin_id"]).user(binding["user_key"], allowed_statuses=TAB_STATUSES)
        return spaces

    def validate_host_session(session: Session, binding: dict) -> bool:
        """Each request: the registration still names this enterprise, and the person may still use Feishu Project."""
        try:
            binding["project_keys"] = check_tab_identity(binding, session.principal.tenant_key)
        except MeegoError as exc:
            emit("meego_host_access_denied", level=logging.WARNING, code=exc.code)
            return False
        return True

    def require_project(binding: dict, project_key: str) -> None:
        if project_key not in binding.get("project_keys", frozenset()):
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

        It prepares the PPAP fields of a work item type and saves what the space chose for it: the customer and the
        document types a supplier must hand in. It never accepts a task.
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
        if not any((space.meego_tenant_key, space.project_key) == (user.tenant_key, project) for space in registered_spaces(plugin)):
            return refuse("meego_space_not_registered", 403)
        client = client_of(plugin)
        try:
            # Feishu Project confirms the person administers this space before anything is read or changed.
            result = MeegoConfiguration(client, user.user_key, project).prepare(kind, apply=apply)
            admin = store.upsert_meego_member(installation.ppap_tenant_key, plugin, user.user_key, user.name)
            space = Space(admin.tenant_id, plugin, user.tenant_key, project)
            saved: dict | None = None
            if kind and chosen is not None:
                saved = submissions.save_space_settings(store, admin, space, kind, chosen)
            elif kind:
                saved = submissions.space_settings(store, space, kind)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except MeegoError as exc:
            if exc.code == "meego_access_denied":
                return refuse("meego_space_admin_required", 403)
            return meego_failure(exc)
        return JSONResponse(
            {
                "space": {"name": result["project_name"]},
                "work_item_types": result["types"],
                "work_item_type_key": result["work_item_type_key"],
                "fields": result["fields"],
                "customers": submissions.offered_customers(),
                "settings": saved,
                # The types settings were chosen for, so the page opens on one of them.
                "configured_types": submissions.configured_types(store, space),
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

    # Events (#388) ----------------------------------------------------------------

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
        """Feishu Project's events for our plugins (插件功能 → 监听事件): a work item's 「PPAP 资料」 changed (#388).

        The signature covers the plugin, the time and the callback token, not the body, so the body only says where to
        look: the latest round of each work item named is checked by reading its attachments as a space administrator
        (``write_materials``). Only 修改字段 events of attachment fields in registered spaces are taken, never those of
        PPAP's own attachment fields; an event is taken once (``idempotent_key``) and never once its time is past the
        window. Nothing calls out here.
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

        fields = listed(data.get("field_info"))
        # Which attachment field it was is settled by reading the work item; any other kind of field is not ours to look
        # at, nor the attachment fields of earlier PPAP versions, which always carry their alias.
        attachments = any(field.get("alias") == MATERIAL.alias or (field.get("field_type") in ATTACHMENT_EVENT_TYPES and field.get("alias") not in NOT_MATERIALS) for field in fields)
        project = str(data.get("project_key") or "")
        spaces = [space for space in registered_spaces(plugin_id) if space.project_key == project]
        if str(data.get("event_type")) != str(FIELD_CHANGED) or not attachments or not spaces:
            return JSONResponse({})
        # A work item is named by its space and its number: events may give its type by another key than the plugin's.
        numbers = sorted({str(entry.get("work_item_id") or "") for entry in listed(data.get("work_item_info"))[:50]} - {""})
        numbers = [number for number in numbers if number.isdigit() and len(number) <= 32]
        queued = meego_writebacks.materials_changed(store, plugin_id, key, spaces[0], numbers) if numbers else 0
        emit("meego_materials_event", project_key=project, work_items=len(numbers), queued=queued)
        return JSONResponse({})

    # Approvals (#388) -----------------------------------------------------------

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

    def read_item(request, project_key, work_item_type_key, work_item_id):
        session, binding, denied = host(request)
        if denied:
            return denied
        try:
            item = work_item(project_key, work_item_type_key, work_item_id)
            client = client_of(binding["plugin_id"])
            # Recheck THIS person's access to THIS host object before exposing any PPAP facts.
            material = client.work_item_files(binding["user_key"], item)
        except ValueError:
            return JSONResponse({"error": "invalid_work_item"}, status_code=400)
        except MeegoError as exc:
            return meego_failure(exc)
        return session.principal, client, binding["user_key"], item, material

    def field_conclusion(client: MeegoClient, user_key: str, item: WorkItemRef) -> tuple[str | None, str | None]:
        """What 「PPAP 审核结论」 holds now, read as the viewer, and that option's colour as the field defines it; None
        when it cannot be read or is empty."""
        try:
            field = client.standard_field(user_key, item, CONCLUSION)
            if field is None:
                return None, None
            value = client.field_option(user_key, item, str(field["field_key"]))
        except MeegoError:
            return None, None
        label = next((label for label, option in active_options(field).items() if option == value), None) if value else None
        # A space not yet given the renamed option still shows its older name for 待审核.
        return ("待审核" if label == LEGACY_UNKNOWN_OPTION else label), option_color(field, value) if label else None

    def node_of(client: MeegoClient, user_key: str, item: WorkItemRef, node_id: str | None) -> dict | None:
        """The node the PPAP control sits in, as this person may see it; None without one or when it cannot be read."""
        state = client.node_state(user_key, item, node_id) if node_id else None
        return {"id": node_id, "state": state} if state else None

    def item_standing(principal, binding: dict, item: WorkItemRef, material: dict, node: dict | None) -> dict:
        """The work item's PPAP standing, and whether a pre-audit can be asked for now and if not, why."""
        space = Space(principal.tenant_id, binding["plugin_id"], binding["meego_tenant_key"], item.project_key)
        object_ref = item.object_ref()
        with store._conn() as conn:
            configured = submissions.space_settings(store, space, item.work_item_type_key)
            submission = submissions.latest(conn, store, principal.tenant_id, object_ref)
            round = submissions.round_summary(store, conn, principal.tenant_id, object_ref)
            running = in_flight(conn, principal.tenant_id, object_ref)
        reasons = [
            # The node handed the materials on, or the work item is over: nothing is submitted from it any more.
            ((node or {}).get("state") == "done", "node_done"),
            (material["ended"], "work_item_ended"),
            # Not before the node has started: files put in it then are not kept. Unknown, nothing is held up.
            ((node or {}).get("state") == "unreached", "node_not_started"),
            (configured is None, "meego_space_not_configured"),
            (not material["attachment_field_keys"], "material_field_missing"),
            (not material["files"], "materials_empty"),
            (running, "work_item_audit_in_progress"),
            ((submission or {}).get("state") == "preparing", "submission_preparing"),
        ]
        code = next((code for found, code in reasons if found), None)
        return {
            "configured": configured is not None,
            "settings": configured,
            "materials": {"count": len(material["files"])},
            "submission": submission,
            "round": round,
            "node": node,
            "work_item": {"ended": material["ended"]},
            "can_submit": code is None,
            "block": {"code": code, "message": submissions.reason_for(code)} if code else None,
        }

    def as_node(value: object) -> str | None:
        """The node as the host's context names it (its id or state key); only ever compared, never put in a path. Anything
        else counts as no node: the control then works without one."""
        return value if isinstance(value, str) and 0 < len(value) <= 256 else None

    @app.get(item_base + "/summary", include_in_schema=False)
    def meego_summary(project_key: str, work_item_type_key: str, work_item_id: str, request: Request, node_id: str | None = None) -> JSONResponse:
        """What the work item's PPAP control shows: the latest submission and round, the node it sits in, the conclusion
        field and whether to submit; the document types to hand in, and which round's items it can list (``/items``)."""
        context = read_item(request, project_key, work_item_type_key, work_item_id)
        if isinstance(context, JSONResponse):
            return context
        principal, client, user_key, item, material = context
        standing = item_standing(principal, request.state.meego_binding, item, material, node_of(client, user_key, item, as_node(node_id)))
        settings = standing.pop("settings")
        # Their names only, in the order the customer's type set lists them (as they were saved).
        names = type_names()
        standing["required_documents"] = [names.get(code, code) for code in (settings or {}).get("required_types", ())]
        uids = [file["uid"] for file in material["files"]]
        round, submission = standing["round"], standing["submission"]
        with store._conn() as conn:
            # 「PPAP 资料」 against what the latest round audited; completes the round with whether it is settled.
            facts = submissions.materials_standing(conn, round, uids)
            # A submission preparing or waiting whose files changed since it read them will not be accepted as it is.
            standing["materials"]["submission_changed"] = submissions.in_hand_changed(conn, principal.tenant_id, item.object_ref(), uids)
            standing["writeback"] = submissions.writeback_state(conn, round)
            standing["items_round"] = submissions.items_round(conn, round)
            # How long an audit takes here, only while one is on its way.
            on_its_way = (round or {}).get("state") == "running" or (submission or {}).get("state") == "preparing"
            measured = audit_duration_estimate(conn, principal.tenant_id) if on_its_way else None
        standing["estimate"] = measured if measured and measured["per_file_seconds"] else None
        standing["materials"]["changed"] = facts["changed"]
        shown, standing["field_conclusion_color"] = field_conclusion(client, user_key, item)
        standing["field_conclusion"] = shown
        # What the field holds is not the latest round's for these materials: the round never cleared it as it began
        # (nor wrote its own), or the materials changed since and nothing cleared it for them.
        standing["field_stale"] = bool(shown is not None and standing["round"] is not None and (not facts["established"] or (facts["changed"] and not facts["cleared_for_current"])))
        return JSONResponse(standing, headers={"Cache-Control": "private, no-store"})

    @app.get(item_base + "/items", include_in_schema=False)
    def meego_items(project_key: str, work_item_type_key: str, work_item_id: str, request: Request) -> JSONResponse:
        """The latest round's supplier items as its records were written from them: grouped by file and numbered.
        Whoever may read the work item reads them, as for ``/summary``; nothing is computed again."""
        context = read_item(request, project_key, work_item_type_key, work_item_id)
        if isinstance(context, JSONResponse):
            return context
        principal, _, _, item, _ = context
        with store._conn() as conn:
            listed = submissions.round_items(conn, principal.tenant_id, item.object_ref())
        return JSONResponse(listed, headers={"Cache-Control": "private, no-store"})

    @app.post(item_base + "/submissions", include_in_schema=False)
    def meego_submit(project_key: str, work_item_type_key: str, work_item_id: str, body: dict, request: Request) -> JSONResponse:
        """Ask for a pre-audit of the work item's PPAP 资料, from the node the control sits in (``node_id``, when the host
        gives one). The server prepares and confirms it; the same request is taken once."""
        node_id = as_node(body.get("node_id"))
        request_id = _as_uuid(str(body.get("request_id") or "")) if set(body) <= {"request_id", "node_id"} else None
        if not request_id:
            return JSONResponse({"error": "invalid_submission_request"}, status_code=400)
        context = read_item(request, project_key, work_item_type_key, work_item_id)
        if isinstance(context, JSONResponse):
            return context
        principal, client, user_key, item, material = context
        binding = request.state.meego_binding
        # The same request again is answered with what became of it, whatever the work item shows now.
        if known := submissions.read(store, principal.tenant_id, item.object_ref(), request_id):
            return JSONResponse({"submission": known}, headers={"Cache-Control": "no-store"})
        standing = item_standing(principal, binding, item, material, node_of(client, user_key, item, node_id))
        block = standing["block"]
        # A submission preparing or waiting is replaced by this one; anything else holds it.
        if block and block["code"] != "submission_preparing":
            return refuse(block["code"], 409, block["message"])
        space = Space(principal.tenant_id, binding["plugin_id"], binding["meego_tenant_key"], item.project_key)
        try:
            submission, created = submissions.submit(store, principal, space, user_key, item.object_ref(), request_id, standing["settings"], material["name"])
        except ValueError as exc:
            code = str(exc)
            return refuse(code, 409, submissions.REASONS.get(code))
        return JSONResponse({"submission": submission}, status_code=202 if created else 200, headers={"Cache-Control": "no-store"})

    @app.get(item_base + "/submissions/{request_id}", include_in_schema=False)
    def meego_submission(project_key: str, work_item_type_key: str, work_item_id: str, request_id: str, request: Request) -> JSONResponse:
        """One submission of the work item, read back by its request: a lost reply is settled here, never by sending again."""
        context = read_item(request, project_key, work_item_type_key, work_item_id)
        if isinstance(context, JSONResponse):
            return context
        principal, _, _, item, _ = context
        known = submissions.read(store, principal.tenant_id, item.object_ref(), _as_uuid(request_id) or "") if _as_uuid(request_id) else None
        if known is None:
            return JSONResponse({"error": "submission_not_found"}, status_code=404)
        return JSONResponse({"submission": known}, headers={"Cache-Control": "no-store"})

    @contextmanager
    def item_lock(item: WorkItemRef):
        """One writer per work item: a round's open and result writebacks both change what the work item shows."""
        lock_key = "meego-writeback:" + item.object_ref()
        with store._conn() as guard:
            row = guard.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", (lock_key,)).fetchone()
            locked = bool(row and row[0])
            try:
                yield locked
            finally:
                if locked:
                    guard.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (lock_key,))

    def write_round_back(job: dict) -> dict:
        """The server writes a round to its work item: as it is accepted ("open"), as it ends ("result") and when its
        「PPAP 资料」 changed afterwards ("materials") (#389).

        Feishu Project takes a write only in a person's name and judges that person's rights itself, so each step is
        tried as the round's writers in turn (``product.meego_writeback``). Only the work item's latest round speaks for
        its fields; an earlier one ending later only adds its comment. The PPAP node is never completed here: whoever
        may move the work item on does so by the conclusion.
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
        registered = any((space.meego_tenant_key, space.project_key) == (plan["meego_tenant_key"], item.project_key) for space in registered_spaces(plan["plugin_id"]))
        if not registered or not settings.meego_plugin_secret_for(plan["plugin_id"]):
            # Registering an installation is what lets the server write in its space.
            return {"state": "not_writable", "reason": "installation_not_registered"}
        with item_lock(item) as locked:
            if not locked:
                return {"state": "retry", "reason": "writeback_in_progress"}
            state = meego_writebacks.round_state(store, tenant_id, round_id)
            if state is None or (not state["latest"] and phase != meego_writebacks.RESULT):
                return {"state": "not_writable", "reason": "writeback_older_round"}
            client = client_of(plan["plugin_id"])
            if phase == meego_writebacks.OPEN:
                if state["finished"]:
                    return {"state": "not_writable", "reason": "round_finished"}
                return write_open(job, client, item, plan, state)
            if phase == meego_writebacks.MATERIALS:
                return write_materials(job, client, item, plan, state)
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
                ("opinion", lambda user_key: steps.text(user_key, open_text(number), [open_mark(number)])),
                ("checks", lambda user_key: steps.text(user_key, open_text(number), [open_mark(number)], CHECKS, "checks")),
            ],
            plan["writers"],
            receipts,
            lambda done: meego_writebacks.note(store, job, {"steps": done}),
        )

    def write_materials(job: dict, client: MeegoClient, item: WorkItemRef, plan: dict, state: dict) -> dict:
        """Feishu Project said 「PPAP 资料」 changed. Read them as a space administrator: when they are no longer the files
        the round audited, 「PPAP 审核结论」 is cleared, 人工放行 too (it was given for those files), and 「PPAP 审核意见」
        and 「PPAP 核对项」 open by saying the materials changed after the round. Nothing else is written."""
        steps = Steps(client, item, job["round_id"], meego_writebacks.MATERIALS)
        receipts = dict(job.get("steps") or {})

        def save(done: dict) -> None:
            meego_writebacks.note(store, job, {"steps": done})

        checked = run([("materials", lambda user_key: steps.materials(user_key, plan["audited"]))], plan["writers"], receipts, save)
        if checked["state"] != "written" or not receipts["materials"]["changed"]:
            return checked if checked["state"] != "written" else {"state": "written", "reason": "materials_unchanged"}
        current = receipts["materials"]["uids"]
        if job.get("cleared") == current:
            # Cleared for exactly these files already: whatever the field holds now a person set since.
            return {"state": "written", "reason": "materials_cleared"}
        number, seen = state["number"], hashlib.sha256("\n".join(current).encode()).hexdigest()[:32]
        done = run(
            [
                ("release", lambda user_key: steps.release(user_key, seen)),
                ("notice", lambda user_key: steps.notice(user_key, number, seen)),
                ("checks_notice", lambda user_key: steps.notice(user_key, number, seen, CHECKS, "checks_notice")),
            ],
            plan["writers"],
            receipts,
            save,
        )
        if done["state"] == "written":
            meego_writebacks.note(store, job, {"cleared": current})
        return done

    def write_result(job: dict, client: MeegoClient, item: WorkItemRef, plan: dict, state: dict) -> dict:
        """The round ended: its record and what the SQE checks, its conclusion (none for a round that did not run to its
        end), then one comment telling the submitter.

        The round's items are computed once and kept with its facts (``payload.sheet``); every later attempt renders the
        records from them, so what is written, and what the node control lists, never changes with a release."""
        round_id, number = job["round_id"], state["number"]
        opened = meego_writebacks.close_open(store, round_id)
        kept = job.get("opinion")
        conclusion, markdown, checks, fixes = "INCOMPLETE", incomplete_markdown(number), incomplete_markdown(number), 0
        if kept and isinstance(job.get("sheet"), dict) and not kept.get("unavailable"):
            sheet = sheet_from_json(job["sheet"])
            conclusion, markdown, checks, fixes = kept["conclusion"], render(sheet, kept["summary"]), render_checks(number, sheet), kept["counts"]["supplier"]
        elif not (kept or {}).get("unavailable"):
            # First computed here, or kept before its items were (then computed again from the kept facts).
            try:
                opinion, facts = meego_writebacks.round_opinion(store, job["tenant_id"], round_id, plan, number, kept)
                conclusion, markdown, checks, fixes = opinion.conclusion, opinion.markdown, opinion.checks_markdown, opinion.counts["supplier"]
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
                conclusion, markdown, checks, fixes = kept["conclusion"], render(sheet, kept["summary"]), render_checks(number, sheet), kept["counts"]["supplier"]
        steps = Steps(client, item, round_id, meego_writebacks.RESULT)
        receipts = dict(job.get("steps") or {})
        latest = state["latest"]

        def changed() -> bool:
            # Read again on every attempt, as the first step: the materials as they are when this round is written.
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

        def comment(user_key: str) -> dict:
            case = "later" if not latest else "changed" if changed() else "incomplete" if conclusion == "INCOMPLETE" else "result"
            who = ""
            if case != "later":
                try:
                    person = client.user(plan["submitter_key"])
                    who = mention(plan["submitter_key"], person["name"] or plan["submitter"] or "提交人", person["email"])
                except MeegoError:
                    # Named without a mention: the comment still records the round.
                    who = inert(plan["submitter"]) or "提交人"
            return steps.comment(user_key, comment_text(number, who, case, fixes), comment_marks(number))

        def opinion_text(user_key: str) -> dict:
            text = (f"**{materials_text(number)}**\n\n" if changed() else "") + markdown
            return steps.text(user_key, text, opinion_marks(number))

        def checks_text(user_key: str) -> dict:
            # A work item without 「PPAP 核对项」 (「补齐字段」 adds it) gets nothing here: the step counts as done and
            # 「PPAP 审核意见」 stays the supplier's record.
            text = (f"**{materials_text(number)}**\n\n" if changed() else "") + checks
            return steps.text(user_key, text, checks_marks(number), CHECKS, "checks")

        def conclude(user_key: str) -> dict:
            # A conclusion speaks for the files the round audited, and only once it ran to its end.
            return steps.withhold(user_key, baseline) if changed() or conclusion == "INCOMPLETE" else steps.conclusion(user_key, conclusion, baseline)

        # A round that ends after a later one was accepted adds its comment as the record, and touches nothing else.
        plan_steps = (
            [
                ("materials", lambda user_key: steps.materials(user_key, plan["audited"])),
                ("opinion", opinion_text),
                ("checks", checks_text),
                ("conclusion", conclude),
                ("comment", comment),
            ]
            if latest
            else [("comment", comment)]
        )
        return run(plan_steps, plan["writers"], receipts, lambda done: meego_writebacks.note(store, job, {"steps": done}))

    return validate_host_session, write_round_back, preparer
