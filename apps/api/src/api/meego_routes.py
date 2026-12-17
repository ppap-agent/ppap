"""Native Feishu forms own reviews. PPAP audits the submitted files and delivers the result."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from product.customers import find, input_type
from product.files import ObjectMissing
from product.identity import Principal, Session
from product.logs import emit
from product.meego import MeegoClient, MeegoError, WorkItemRef, _safe_segment, work_item
from product.meego_configuration import MeegoConfiguration
from product.meego_feedback import CONCLUSION_LABELS, attachment_entries, attachment_notes, attachment_notices, check_groups, checks_summary, file_counts, opinion_summary, text_digest
from product.meego_spaces import Registration, record_removal, registrations
from product.meego_writeback import (
    Steps,
    basis_key,
    open_text,
    run,
)
from product.opinion_sheet import incomplete_markdown, sheet_from_json, sheet_json
from product.store import meego_submissions as submissions
from product.store import meego_writebacks
from product.store.durations import audit_duration_estimate
from product.store.meego import MeegoStore
from product.store.meego_submissions import Space
from product.store.store import _as_uuid
from psycopg.rows import dict_row

from api import meego_reports
from api.meego_submit import SubmissionPreparer, unsupported_attachments

# A Feishu Project host session is good for these routes only.
MEEGO_ROUTES = "/integrations/meego/"
# Only a frozen or resigned account is refused; "initialized" is a profile state some signed-in external members keep,
# not a sign-in failure (apps/meego-plugin/README.md).
TAB_STATUSES = ("activated", "initialized")
# An event's signature covers its plugin, its time and the callback token, not its body: one older than this is refused.
# Feishu Project tries a failed delivery again after 1, 2 and 7 minutes (/b/helpcenter/1p8d7djs/lvojfwht).
EVENT_WINDOW_SECONDS = 20 * 60
FIELD_CHANGED = 1009
# A person's click waits this long for an active writeback.
CLICK_WAIT_SECONDS = 8.0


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

    @property
    def visible_scope(self) -> dict | None:
        """A stale node tab can still explain missing fields, but a shared reference grants no receipt."""
        scope = (self.settings or {}).get("scope")
        if scope and scope["kind"] == "node" and not any(node["node_id"] == scope["node_id"] for node in self.listed["nodes"]):
            return None
        return scope


def refuse(code: str, status: int, message: str | None = None) -> JSONResponse:
    """A refusal the plugin words: its code, and a sentence when PPAP has one for people."""
    return JSONResponse({"error": code, **({"message": message} if message else {})}, status_code=status)


def register_meego_routes(app: FastAPI, store, meego: MeegoStore, session_of, http, settings) -> tuple[Callable[[Session, dict], bool], Callable[[dict], dict], SubmissionPreparer]:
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
        return registrations(store, plugin_id)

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
            # The back office lists this tenant's installed spaces for registration, checked as this person.
            meego.record_entry_attempt(plugin_id, user.tenant_key, user.user_key)
            return refuse("meego_space_not_registered", 403)
        if not settings.tenant_allowed(installation.ppap_tenant_key):
            # Onboarding reads this line to add the enterprise to the allowlist; both are enterprise identifiers, not secrets.
            emit("meego_tenant_not_allowed", level=logging.WARNING, meego_tenant=user.tenant_key, feishu_tenant=installation.ppap_tenant_key, plugin_id=plugin_id)
            return refuse("meego_tenant_not_allowed", 403)
        return user, installation

    @app.post("/integrations/meego/configuration", include_in_schema=False)
    def configure_fields(body: dict) -> JSONResponse:
        """Validate administrator access and map native attachments to the selected standard."""

        if (off := disabled()) is not None:
            return off
        plugin = str(body.get("plugin_id") or settings.meego_plugin_id).strip()
        code, project, kind = body.get("code"), body.get("project_key"), body.get("work_item_type_key")
        op, scope, chosen = body.get("operation"), body.get("scope"), body.get("settings")
        if not isinstance(code, str) or not code.strip() or len(code) > 200 or not isinstance(project, str) or not _safe_segment(project):
            return refuse("invalid_configuration_request", 400)
        deliver = body.get("confirm_delivery", False)
        if type(deliver) is not bool or ("confirm_delivery" in body and op != "save"):
            return refuse("invalid_configuration_request", 400)
        if op not in ("read", "save", "disable") or "apply" in body or (op == "save") != (chosen is not None):
            return refuse("invalid_configuration_request", 400)
        if (kind is not None and (not isinstance(kind, str) or not _safe_segment(kind))) or (op != "read" and not kind):
            return refuse("invalid_work_item_type", 400)
        entered = enter(plugin, code)
        if isinstance(entered, JSONResponse):
            return entered
        user, installation = entered
        installation = next((entry for entry in registered_spaces(plugin) if entry.meego_tenant_key == user.tenant_key and entry.project_key == project), None)
        client = client_of(plugin)
        try:
            if not installation or (installation.enabled_at and not client.installed(installation)):
                return refuse("meego_space_not_registered", 403)
            if kind and not installation.allows_type(kind):
                return refuse("invalid_work_item_type", 403)
            # Feishu Project confirms the person administers this space before anything is read or changed.
            result = MeegoConfiguration(client, user.user_key, project).prepare(kind, scope=None if op == "disable" else scope)
            admin = store.upsert_meego_member(installation.ppap_tenant_key, plugin, user.user_key, user.name)
            space = Space(admin.tenant_id, plugin, user.tenant_key, project)
            saved: dict | None = None
            if kind and op in ("save", "disable"):
                revision = body.get("expected_revision")
                if not isinstance(scope, dict) or type(revision) is not int:
                    return refuse("invalid_space_settings", 400)
                saved = submissions.save_space_settings(
                    store,
                    admin,
                    space,
                    kind,
                    chosen,
                    result["catalog"],
                    result["output_catalog"],
                    scope=scope,
                    expected_revision=revision,
                    confirm_delivery=deliver,
                )
            elif kind and scope and (scope["kind"] == "work_item" or scope.get("node_id")):
                current = submissions.space_settings(store, space, kind, scope.get("template_id", ""), scope.get("node_id"))
                if current and current["scope"] == scope:
                    saved = current
            meego_writebacks.record_admin(store, space, admin.user_id, user.user_key)
            configured = submissions.configured_scopes(store, space, kind) if kind else []
        except submissions.SettingsRefused as exc:
            return refuse(exc.code, exc.status, exc.message)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except MeegoError as exc:
            if exc.code == "meego_access_denied":
                return refuse("meego_space_admin_required", 403)
            return meego_failure(exc)
        customers = submissions.offered_customers()
        return JSONResponse(
            {
                "space": {"name": result["project_name"], "points": store.ppap_points(admin.tenant_id)},
                "work_item_types": [t for t in result["types"] if installation.allows_type(t["key"])],
                "work_item_type_key": result["work_item_type_key"],
                "customers": customers,
                **{key: result[key] for key in ("catalog", "templates", "nodes", "output_catalog")},
                "settings": saved,
                "configured_scopes": configured,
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
        """Attachment changes schedule a read. Events never start an audit."""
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
        if kind in ("6001", "6002") and spaces:
            # Events are hints, never authority to enable a space or reset its permissions.
            try:
                client_of(plugin_id).installed(spaces[0])
            except MeegoError as exc:
                return meego_failure(exc)
            return JSONResponse({})
        if kind != str(FIELD_CHANGED) or not spaces:
            return JSONResponse({})
        # A work item is named by its space and its number: events may give its type by another key than the plugin's.
        # Documented as a list; a single object, or the work item's number beside it, is taken as well.
        named_items = [obj(data.get("work_item_info"))] if isinstance(data.get("work_item_info"), dict) else listed(data.get("work_item_info"))
        numbers = sorted({str(entry.get("work_item_id") or "") for entry in [*named_items[:50], data]} - {""})
        numbers = [number for number in numbers if number.isdigit() and len(number) <= 32]
        queued = 0
        if numbers:
            # Which fields changed; an event that names none is checked whichever they were.
            fields = [str(field["field_key"]) for field in listed(data.get("field_info"))[:200] if isinstance(field.get("field_key"), str) and field["field_key"]]
            queued = meego_writebacks.materials_changed(store, plugin_id, key, spaces[0], numbers, fields or None)
        emit("meego_event", event_type=kind, project_key=project, work_items=len(numbers), queued=queued)
        return JSONResponse({})

    # Work item audits ------------------------------------------------------

    item_base = "/integrations/meego/work-items/{project_key}/{work_item_type_key}/{work_item_id}"

    def read_item(request, project_key, work_item_type_key, work_item_id, *, summary=False) -> Seen | JSONResponse:
        session, binding, denied = host(request)
        if denied:
            return denied
        try:
            item = work_item(project_key, work_item_type_key, work_item_id)
        except ValueError:
            return JSONResponse({"error": "invalid_work_item"}, status_code=400)
        node_id = request.query_params.get("node_id")
        return read_as(session.principal, binding, item, node_id if summary else node_id or None)

    def read_as(principal, binding, item: WorkItemRef, node_id: str | None) -> Seen | JSONResponse:
        try:
            client = client_of(binding["plugin_id"])
            if not any(
                entry.project_key == item.project_key
                and entry.meego_tenant_key == binding["meego_tenant_key"]
                and entry.ppap_tenant_key == principal.tenant_key
                and entry.allows_type(item.work_item_type_key)
                for entry in registered_spaces(binding["plugin_id"])
            ):
                raise MeegoError("meego_space_not_registered")
            space = Space(principal.tenant_id, binding["plugin_id"], binding["meego_tenant_key"], item.project_key)
            chosen, listed = submissions.read_current(store, space, item, client, binding["user_key"], node_id=node_id)
        except ValueError as exc:
            if str(exc) == "meego_node_required":
                return refuse("meego_node_required", 409, "此流程有多个送审节点，请更新 PPAP 插件并选择本次送审节点。")
            return JSONResponse({"error": "invalid_work_item"}, status_code=400)
        except MeegoError as exc:
            return meego_failure(exc)
        return Seen(principal, client, binding["user_key"], item, space, chosen, listed)

    def audit_state(seen: Seen) -> tuple[dict, str | None]:
        """Only evidence visible to this person may be presented or used to authorize a new request."""
        tenant, ref, listed = seen.principal.tenant_id, seen.item.object_ref(), seen.listed
        files, visible = listed["files"], listed["visible_sources"]
        customer = (seen.settings or {}).get("customer")
        scope = (seen.settings or {}).get("scope")
        basis = basis_key(customer, files, scope)
        standard = find(customer) if customer else None
        format_problem = unsupported_attachments(standard.key, files) if standard else ""
        with store._conn() as conn, conn.transaction():
            submission = submissions.latest(conn, seen.space, ref, visible, scope=seen.visible_scope)
            latest, facts = submissions.round_summary(conn, tenant, ref, space=seen.space, visible=visible, basis=basis, scope=seen.visible_scope)
            accepted = facts["accepted"]
            preparing = (submission or {}).get("state") == "preparing"
            running = (latest or {}).get("state") == "running"
            same = (accepted or {}).get("round_id") == (latest or {}).get("id")
            limited = not same or not facts["sources_visible"]
            voided = bool(same and accepted and accepted["voided"])
            checking = False
            if same and accepted and not voided and facts["changed"]:
                meego_writebacks.queue_void(conn, tenant, accepted["round_id"], asked=basis)
                if limited:
                    checking = (
                        conn.execute(
                            "SELECT 1 FROM engine.jobs WHERE id = %s AND status IN ('queued', 'leased')",
                            (meego_writebacks.job_id(accepted["round_id"], meego_writebacks.MATERIALS),),
                        ).fetchone()
                        is not None
                    )
            opinion = facts["opinion"] if not limited else None
            current = bool(latest and latest["outcome"] == "complete" and not voided and not facts["changed"])
            count = sum(not f["reference"] for f in files)
            reasons = [
                (listed["ended"], "work_item_ended"),
                (seen.settings is None, "meego_space_not_configured"),
                (bool(format_problem), "unsupported_attachment_format"),
                (not listed["audit_fields_available"], "audit_fields_unavailable"),
                (limited and not voided, "meego_evidence_unavailable"),
                (not listed["bound_field_keys"], "no_bound_fields"),
                (bool(listed.get("missing_reference")), "missing_reference"),
                (not count, "materials_empty"),
                (preparing, "submission_preparing"),
                (running, "audit_in_progress"),
                (current, "audit_current"),
            ]
            code = next((name for active, name in reasons if active), None)
            specific = {"unsupported_attachment_format": format_problem, "missing_reference": listed.get("missing_reference")}
            message = (specific.get(code) or submissions.reason_for(code)) if code else None
            request_basis = [ref, seen.user_key, basis, (seen.settings or {}).get("revision"), (latest or {}).get("id"), (submission or {}).get("request_id")]
            frozen = latest.pop("materials") if latest else None
            submitted = accepted["materials"] if accepted and not (limited or voided or facts["changed"]) else None
            recorded = bool(latest and latest["state"] == "completed" and submitted and opinion and (current or facts["has_sheet"]))
            reports = current_reports(conn, seen, latest, facts) if recorded and latest else None
            entries = []
            if standard:
                entries = attachment_entries(files, submitted, standard, inputs=facts["inputs"] if submitted else None, per_version=reports.per_version if reports else None)
            result = {
                "node_id": (scope or {}).get("node_id"),
                "available_nodes": listed.get("nodes", []),
                "standard": standard.name if standard else None,
                "watch_field_keys": listed["watch_field_keys"],
                "report_available": bool(reports and reports.package),
                "report_pending": bool(reports and reports.package_pending),
                "bundle_available": bool(reports and reports.bundle_available),
                "work_item": {"ended": listed["ended"]},
                "materials": {
                    "entries": entries,
                    "count": count,
                    "references": len(files) - count,
                    "changed": None if limited else facts["changed"],
                },
                "unaudited_fields": [{"name": f["name"] or "未命名附件栏", "count": f["count"]} for f in listed["others"]],
                "submission": submission,
                "submission_basis": hashlib.sha256(json.dumps(request_basis, separators=(",", ":")).encode()).hexdigest(),
                "audit_points": sum(entry["max_points"] for entry in entries),
                "can_submit": code is None,
                "block": {"code": code, "message": message} if code else None,
                "evidence_limited": limited,
                "checking_materials": checking,
                "voided": {"cause": "materials"} if voided else None,
                "round": None if limited else latest,
                "items_round": None,
            }
            if limited:
                return result, (latest or {}).get("id")
            result["writeback"] = facts["writeback"]
            if submitted and frozen:
                result.update(audited_count=frozen["count"], reference_count=frozen["references"])
                charges = facts["charges"]
                if charges and {item for item, _ in charges} == {store.settings.feishu_ai_item_id.strip()}:
                    result["charged_points"] = sum(points for _, points in charges)
            if preparing or running:
                estimate = audit_duration_estimate(conn, tenant)
                if estimate and estimate["per_file_seconds"]:
                    result["estimate"] = estimate
            if recorded and opinion and latest and frozen:
                counts = opinion["counts"]
                customer_pending, technical_pending = int(counts.get("customer", 0)), int(counts.get("technical", 0))
                result.update(
                    audit_conclusion=CONCLUSION_LABELS.get(opinion["conclusion"]),
                    pending=customer_pending + technical_pending,
                    customer_pending=customer_pending,
                    technical_pending=technical_pending,
                    items_round=latest["id"] if facts["has_sheet"] else None,
                )
                if reports:
                    result["file_counts"] = file_counts(reports.per_version)
            return result, (latest or {}).get("id")

    def visible_checks(seen: Seen, receipt: dict | None) -> str:
        """Read only the current viewer's native field after verifying the delivery destination."""
        if not seen.settings or not receipt:
            return ""
        key = seen.settings["outputs"]["checks"]
        if key != receipt["field"]:
            return ""
        try:
            return seen.client.field_text(seen.user_key, seen.item, key)
        except MeegoError:
            return ""

    def current_reports(conn, seen: Seen, latest: dict, facts: dict) -> meego_reports.Reports | None:
        """The summary and every download use the same authorized round and result attempt."""
        accepted = facts["accepted"]
        if not accepted or accepted["voided"] or facts["changed"] or not facts["sources_visible"] or not seen.settings:
            return None
        with conn.cursor(row_factory=dict_row) as cur:
            jobs = cur.execute(
                """SELECT r.source_draft_id::text AS task_id, r.result_attempt, j.id::text AS report_id, j.kind, j.status,
                          j.result #>> '{artifact,artifact_id}' AS artifact_id, j.payload->>'source_file_version_id' AS version,
                          j.payload #> '{package_input,files}' AS files, jsonb_array_length(j.payload #> '{package_input,checks}') > 0 AS has_checks
                   FROM product.audit_rounds r JOIN engine.jobs j ON j.audit_round_id=r.id AND j.tenant_id=r.tenant_id
                   JOIN product.meego_submissions s ON s.round_id=r.id AND s.tenant_id=r.tenant_id
                   WHERE r.tenant_id=%s AND r.id=%s AND s.plugin_id=%s AND s.meego_tenant_key=%s AND s.object_ref=%s AND s.voided_at IS NULL
                     AND j.kind IN ('package_report_pdf','report_pdf') AND j.payload->>'task_id'=r.source_draft_id::text
                     AND j.payload->>'source_round_id'=r.id::text AND j.payload->>'result_attempt'=r.result_attempt::text""",
                (seen.principal.tenant_id, latest["id"], seen.space.plugin_id, seen.space.meego_tenant_key, seen.item.object_ref()),
            ).fetchall()
        package = next((job for job in jobs if job["kind"] == "package_report_pdf"), None)
        if not package or not package["files"]:
            return None
        if package["has_checks"]:
            receipt = facts["checks_receipt"]
            native = visible_checks(seen, receipt)
            if not native or text_digest(native) != receipt["digest"]:
                return None
        return meego_reports.reports_for(latest, accepted["materials"], package, jobs)

    def admin_guidance(seen: Seen, result: dict) -> None:
        block = result["block"] or {}
        unavailable = block.get("code") == "audit_fields_unavailable"
        blocked = result.get("submission") or {}
        needed = blocked.get("required_points")
        show_shortfall = needed and store.settings.usage_charge_enabled and store.settings.feishu_ai_item_id.strip()
        if not (unavailable or show_shortfall):
            return
        try:
            seen.client.administered_space(seen.user_key, seen.item.project_key)
        except MeegoError:
            return
        if unavailable and seen.settings and (standard := find(seen.settings["customer"])):
            present = seen.listed["bound_field_keys"]
            missing = [f"「{input_type(standard, row['type_code'])['name']}」" for row in seen.settings["type_fields"] if not row["reference"] and row["field_key"] not in present]
            block["message"] = f"无法读取{'、'.join(missing)}对应的送审附件栏。请核对工作项表单是否已升级、附件栏映射和查看权限。无需删除已有附件。"
        if show_shortfall:
            remaining = store.ppap_points(seen.principal.tenant_id)["remaining"]
            if remaining is not None:
                short = needed - remaining
                next_step = f"按上次范围还差 {short:,} 点，请补足后重新提交。" if short > 0 else "按上次范围点数已足够，请核对后重新提交。"
                blocked["reason"] = f"上次需 {needed:,} 点，企业点数不足。未开始审核，未扣点。{next_step}"

    @app.get(item_base + "/summary", include_in_schema=False)
    def meego_summary(project_key: str, work_item_type_key: str, work_item_id: str, request: Request) -> JSONResponse:
        seen = read_item(request, project_key, work_item_type_key, work_item_id, summary=True)
        if isinstance(seen, JSONResponse):
            return seen
        emit("meego_item_read", read="summary", work_item=seen.item.object_ref())
        result, _ = audit_state(seen)
        admin_guidance(seen, result)
        return JSONResponse(result, headers={"Cache-Control": "private, no-store"})

    @app.get(item_base + "/items", include_in_schema=False)
    def meego_items(project_key: str, work_item_type_key: str, work_item_id: str, request: Request) -> JSONResponse:
        """The latest round's supplier items as its records were written from them: grouped by file and numbered.
        Only shown while the viewer can still see the source attachments, including references; nothing is computed again."""
        seen = read_item(request, project_key, work_item_type_key, work_item_id)
        if isinstance(seen, JSONResponse):
            return seen
        requested = request.query_params.get("round_id")
        if not requested:
            return refuse("missing_round_id", 400)
        tenant, ref = seen.principal.tenant_id, seen.item.object_ref()
        chosen = seen.settings or {}
        with store._conn() as conn:
            listed = submissions.round_items(conn, tenant, ref, seen.listed["visible_sources"], seen.listed["files"], customer=chosen.get("customer"), scope=seen.visible_scope, space=seen.space)
            if listed["round"] and listed["round"]["id"] != requested:
                return refuse("submission_changed", 409)
            listed["checks_state"] = "none"
            if listed["state"] == "shown":
                receipt, sheet, counts, materials = listed.pop("_checks")
                if sheet.get("checks"):
                    listed["checks_state"] = "unavailable"
                    native = visible_checks(seen, receipt)
                    if native:
                        groups = check_groups(
                            sheet_from_json(sheet),
                            native,
                            counts=counts,
                            digest=receipt["digest"],
                            materials=materials,
                            files=seen.listed["files"],
                        )
                        if groups:
                            listed.update(checks_state="shown", check_groups=groups)
                        else:
                            listed.update(checks_state="native", checks=native)
                latest = submissions.latest_round(conn, tenant, ref, scope=seen.visible_scope)
                if not latest or str(latest["id"]) != requested:
                    return refuse("submission_changed", 409)
        return JSONResponse(listed, headers={"Cache-Control": "private, no-store"})

    @contextmanager
    def item_lock(item: WorkItemRef, *, reading: bool = False):
        """Only native field writes need exclusive access. File reads and submissions can overlap."""
        lock_key = "meego-writeback:" + item.object_ref()
        suffix = "_shared" if reading else ""
        until = time.monotonic() + (CLICK_WAIT_SECONDS if reading else 0)
        with store._conn() as guard:
            while True:
                row = guard.execute(f"SELECT pg_try_advisory_lock{suffix}(hashtextextended(%s, 0))", (lock_key,)).fetchone()
                locked = bool(row and row[0])
                if locked or time.monotonic() >= until:
                    break
                time.sleep(0.2)
            try:
                yield locked
            finally:
                if locked:
                    guard.execute(f"SELECT pg_advisory_unlock{suffix}(hashtextextended(%s, 0))", (lock_key,))

    @contextmanager
    def submission_item(request, project_key, work_item_type_key, work_item_id):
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
        with item_lock(item, reading=True) as locked:
            if locked:
                yield read_as(session.principal, binding, item, request.query_params.get("node_id") or None)
            else:
                yield refuse("work_item_busy", 409, "这个工作项正在写入，请稍后再试。")

    @app.get(item_base + "/report", include_in_schema=False)
    def meego_report(project_key: str, work_item_type_key: str, work_item_id: str, request: Request, round_id: str, report_id: str | None = None) -> Response:
        with submission_item(request, project_key, work_item_type_key, work_item_id) as seen:
            if isinstance(seen, JSONResponse):
                return seen
            settings = seen.settings
            if not settings or not seen.visible_scope:
                return refuse("report_unavailable", 403, "当前账号不能读取本轮报告。")
            with store._conn() as conn:
                basis = basis_key(settings["customer"], seen.listed["files"], settings["scope"])
                latest, facts = submissions.round_summary(
                    conn, seen.principal.tenant_id, seen.item.object_ref(), space=seen.space, visible=seen.listed["visible_sources"], basis=basis, scope=settings["scope"]
                )
                if not latest or latest["id"] != round_id or latest["outcome"] != "complete":
                    return refuse("submission_changed", 409, "请刷新后查看当前轮次。")
                reports = current_reports(conn, seen, latest, facts)
            try:
                response = meego_reports.download(store, seen.principal, reports, report_id) if reports else None
            except (ValueError, KeyError, ObjectMissing, OSError):
                return refuse("report_unavailable", 409, "报告不可用，请刷新后查看。")
            if response is None:
                return refuse("report_unavailable", 403, "报告尚未生成，或当前资料和权限不允许读取本轮报告。")
            return response

    @app.post(item_base + "/submissions", include_in_schema=False)
    def meego_submit(project_key: str, work_item_type_key: str, work_item_id: str, body: dict, request: Request) -> JSONResponse:
        """Accept only an explicit audit request for exactly the displayed material selection."""
        request_id = _as_uuid(str(body.get("request_id") or ""))
        if not request_id or set(body) != {"request_id", "expected_basis"} or not isinstance(body["expected_basis"], str) or not body["expected_basis"]:
            return JSONResponse({"error": "invalid_submission_request"}, status_code=400)
        with submission_item(request, project_key, work_item_type_key, work_item_id) as seen:
            if isinstance(seen, JSONResponse):
                return seen
            return submit_seen(seen, request_id, body["expected_basis"])

    def submit_seen(seen: Seen, request_id: str, expected_basis: str) -> JSONResponse:
        principal, item = seen.principal, seen.item
        try:
            known = submissions.read(store, seen.space, item.object_ref(), request_id, seen.listed["visible_sources"], scope=seen.visible_scope, replay_by=principal.user_id)
        except ValueError as exc:
            return refuse(str(exc), 409)
        if known:
            return JSONResponse({"submission": known}, headers={"Cache-Control": "no-store"})
        found, expected_round_id = audit_state(seen)
        if expected_basis != found["submission_basis"]:
            return refuse("submission_changed", 409, submissions.reason_for("submission_changed"))
        block = found["block"]
        if block or seen.settings is None:
            code = block["code"] if block else "meego_space_not_configured"
            return refuse(code, 409, block["message"] if block else submissions.reason_for(code))
        try:
            submission, created = submissions.submit(
                store,
                principal,
                seen.space,
                seen.user_key,
                item.object_ref(),
                request_id,
                seen.settings,
                seen.listed["files"],
                expected_round_id,
                seen.listed["visible_sources"],
                node_name=next((node["name"] for node in found["available_nodes"] if node["node_id"] == found["node_id"]), None),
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
        sid = _as_uuid(request_id)
        known = submissions.read(store, seen.space, seen.item.object_ref(), sid, seen.listed["visible_sources"], scope=seen.visible_scope) if sid else None
        if known is None:
            return JSONResponse({"error": "submission_not_found"}, status_code=404)
        return JSONResponse({"submission": known}, headers={"Cache-Control": "no-store"})

    # Writebacks: what the server writes to a work item with nobody there --------------------------

    def write_round_back(job: dict) -> dict:
        """Publish only the current result, using the authorized writers."""
        round_id, tenant_id, phase = job["round_id"], job["tenant_id"], job["phase"]
        try:
            item = WorkItemRef.parse(job["object_ref"])
        except ValueError:
            return {"state": "not_writable", "reason": "writeback_target_missing"}
        plan = meego_writebacks.plan(store, tenant_id, round_id)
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
            if state is None or state["object_ref"] != item.object_ref() or not state["latest"]:
                return {"state": "not_writable", "reason": "writeback_older_round"}
            if phase == meego_writebacks.OPEN and state["finished"]:
                return {"state": "not_writable", "reason": "round_finished"}
            if phase == meego_writebacks.RESULT:
                if not state["finished"]:
                    return {"state": "not_writable", "reason": "round_unfinished"}
                freeze_result(job, plan, state)
            with meego_writebacks.delivery_lock(store, round_id) as (voided, delivery, enabled):
                return deliver(job, client, item, plan, state["number"], voided, delivery, enabled)

    def freeze_result(job: dict, plan: dict, state: dict) -> None:
        """The result belongs to the round, even when its native delivery must wait."""
        if "opinion" in job:
            return
        number = state["number"]
        try:
            opinion, facts = meego_writebacks.round_opinion(store, job["round_id"], plan, number)
        except psycopg.Error:
            raise
        except Exception:
            if state["execution"] != "failed":
                raise
            # A failed audit may have stopped before producing any file records.
            facts = {"number": number, "conclusion": "INCOMPLETE", "counts": {"supplier": 0, "customer": 0, "technical": 0, "files": 0}}
            payload: dict = {"incomplete": incomplete_markdown(number)}
        else:
            payload = {"sheet": sheet_json(opinion.sheet)} if opinion.sheet is not None else {"incomplete": opinion.markdown}
        meego_writebacks.note(store, job, {"opinion": facts, **payload})

    def deliver(job: dict, client: MeegoClient, item: WorkItemRef, plan: dict, number: int, voided: bool, delivery: dict | None, enabled: bool) -> dict:
        round_id, tenant_id, phase = job["round_id"], job["tenant_id"], job["phase"]
        contract = plan["contract"]
        space = Space(tenant_id, plan["plugin_id"], plan["meego_tenant_key"], item.project_key)

        def remember_text(key: str, digest: str) -> str:
            original = job.get("text_before", {})
            if key not in original:
                meego_writebacks.note(store, job, {"text_before": {**original, key: digest}})
                return digest
            return original[key]

        steps = Steps(client, item, round_id, phase, contract, delivery, remember_text=remember_text)
        confirmation = job.get("pending_delivery")
        receipts = dict(job.get("steps") or {})

        def save(done: dict) -> None:
            meego_writebacks.note(store, job, {"steps": done})

        def recheck(user_key: str) -> dict:
            if not enabled:
                return steps.materials(plan["materials"], None, {})
            current, listed = submissions.read_current(store, space, item, client, user_key, node_id=contract["scope"].get("node_id"))
            if current and current["scope"] != contract["scope"]:
                current = None
            read = steps.materials(plan["materials"], current, listed)
            if current and confirmation:
                read["confirmed"] = confirmation["revision"] == current["revision"] and confirmation["outputs"] == current["outputs"]
            return read

        checked = run([("materials", recheck)], plan["writers"], receipts, save)
        if checked["state"] != "written":
            return checked
        read = receipts["materials"]
        if read["changed"] or voided:
            with store._conn() as conn, conn.transaction():
                submissions.void(conn, round_id)
                if phase != meego_writebacks.MATERIALS:
                    meego_writebacks.queue_void(conn, tenant_id, round_id, asked=read["basis"])
                    return {"state": "not_writable", "reason": "round_voided"}
                delivered = meego_writebacks.delivered(conn, round_id, steps.outputs)
            if job.get("cleared") == read["basis"]:
                return {"state": "written", "reason": "conclusion_cleared"}
            result = run(withdrawal_steps(job, steps, number, read["basis"], delivered), plan["writers"], receipts, save)
            if result["state"] == "written":
                meego_writebacks.note(store, job, {"cleared": read["basis"]})
            return result
        if phase == meego_writebacks.MATERIALS:
            return {"state": "written", "reason": "materials_unchanged"}
        if read["paused"]:
            if not confirmation or not read.get("confirmed") or phase != meego_writebacks.RESULT:
                return {"state": "failed", "reason": "writeback_outputs_changed", "message": "结果字段已变更。请恢复原输出配置，或确认将有效结果补写到新字段。"}
            with store._conn() as conn:
                previous = meego_writebacks.delivered(conn, round_id, steps.outputs)
            approved = confirmation
            retired = run([("retire", lambda user: steps.retire(user, previous, approved))], plan["writers"], {}, lambda done: None)
            if retired["state"] != "written":
                return retired
            # Preserve untouched receipts. A change of checks field must not overwrite a manual opinion.
            receipts = steps.rebind_receipts(receipts, confirmation["outputs"])
            meego_writebacks.note(store, job, {"delivery": confirmation, "pending_delivery": None, "steps": receipts, "baseline": None})
            steps = Steps(client, item, round_id, phase, contract, confirmation, remember_text=remember_text)
        actions = opening_steps(job, steps, number) if phase == meego_writebacks.OPEN else result_steps(job, steps, number, plan, recheck)
        return run(actions, plan["writers"], receipts, save)

    def opening_steps(job: dict, steps: Steps, number: int) -> list:
        def remember(value: str | None) -> str | None:
            if "before" not in job:
                meego_writebacks.note(store, job, {"before": value})
            return job["before"]

        return [
            ("clear", lambda user_key: steps.clear(user_key, remember)),
            ("opinion", lambda user_key: steps.text(user_key, open_text(number))),
            ("checks", lambda user_key: steps.text(user_key, open_text(number), "checks")),
        ]

    def withdrawal_steps(job: dict, steps: Steps, number: int, seen: str, delivered: dict) -> list:
        def remember_notice(step: str, digest: str) -> str:
            key = f"{step}_digest"
            if key not in job:
                meego_writebacks.note(store, job, {key: digest})
            return job[key]

        return [
            ("clear_conclusion", lambda user_key: steps.clear_conclusion(user_key, seen, delivered.get("conclusion"))),
            ("notice", lambda user_key: steps.notice(user_key, number, seen, delivered=delivered.get("opinion", {}), remember=remember_notice)),
            ("checks_notice", lambda user_key: steps.notice(user_key, number, seen, "checks_notice", delivered=delivered.get("checks", {}), remember=remember_notice)),
        ]

    def result_steps(job: dict, steps: Steps, number: int, plan: dict, recheck: Callable[[str], dict]) -> list:
        opened = meego_writebacks.close_open(store, job["round_id"])
        facts, materials = job["opinion"], plan["materials"]
        conclusion = facts["conclusion"]
        sheet = sheet_from_json(job["sheet"]) if "sheet" in job else None
        markdown = opinion_summary(facts, sheet) if sheet else job["incomplete"]
        checks = checks_summary(number, facts["counts"]) if sheet else incomplete_markdown(number)

        def baseline(current: str | None) -> str | None:
            if steps.delivery:
                if current is None:
                    return None
                with store._conn() as conn:
                    return meego_writebacks.rebind_baseline(conn, job["round_id"], steps.outputs["conclusion"]["field_key"])
            if opened.get("steps", {}).get("clear", {}).get("state") in {"written", "unchanged"}:
                return None
            if "before" in opened:
                return opened["before"]
            if "baseline" not in job:
                meego_writebacks.note(store, job, {"baseline": current})
            return job["baseline"]

        def opinion_text(user_key: str) -> dict:
            return steps.text(
                user_key,
                markdown,
                notes=attachment_notes(number, materials, sheet=sheet),
                note_notices=attachment_notices(number, materials, sheet),
                reader_key=plan["submitter_key"],
                materials=materials,
            )

        def checks_text(user_key: str) -> dict:
            return steps.text(user_key, checks, "checks")

        def conclude(user_key: str) -> dict:
            if conclusion == "INCOMPLETE":
                return steps.withhold(user_key, baseline)
            # Attachments may change while the opinion and checks are being delivered.
            current = recheck(user_key)
            if current["changed"]:
                with store._conn() as conn, conn.transaction():
                    submissions.void(conn, job["round_id"])
                    meego_writebacks.queue_void(conn, job["tenant_id"], job["round_id"], asked=current["basis"])
                return {"state": "unknown"}
            return steps.conclusion(user_key, conclusion, baseline)

        return [("opinion", opinion_text), ("checks", checks_text), ("conclusion", conclude)]

    return validate_host_session, write_round_back, preparer
