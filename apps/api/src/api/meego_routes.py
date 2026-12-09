"""Feishu Project (Meego) plugin host routes.

The plugin page runs on Meego's plugin origin. It exchanges a Meego auth code
for a short Bearer host session once the person has bound their Meego identity
to their PPAP Feishu login in a browser page. All task, file and round reads
then use the ordinary Product API with that Bearer session.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from html import escape
from urllib.parse import quote

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from product.feishu import FeishuError, authorize_url, user_info
from product.files import ObjectMissing
from product.identity import PROVIDER_MEEGO, SESSION_COOKIE, Session, new_token
from product.logs import emit
from product.meego import MAX_DOWNLOAD_BYTES, MeegoClient, MeegoError, WorkItemRef, _safe_segment, work_item, work_item_url
from product.meego_configuration import MeegoConfiguration
from product.meego_writeback import CONCLUSION_LABEL, conclusion_option, legacy_report_names, marker, report_names, summary, task_link
from product.store import meego_writebacks
from product.store.meego import REGISTERED_HOST_PREFIX, MeegoConnectError, MeegoStore
from product.store.meego_approvals import MeegoApprovals, Space, SubmissionGate
from product.store.store import _as_uuid
from product.writeback_targets import MeegoFirstTaskExists

from api.access import object_denied
from api.mcp_auth import page
from api.signing import signing

# In a registered installation only a frozen or resigned account is refused; "initialized" is a profile
# state some signed-in external members keep, not a sign-in failure (apps/meego-plugin/README.md).
TAB_STATUSES = ("activated", "initialized")

CONNECT_MESSAGES = {
    "connect_ticket_invalid": "连接链接无效。请回到飞书项目重新点击“连接 PPAP”。",
    "connect_ticket_used": "这个连接链接已经用过了。请回到飞书项目刷新后查看。",
    "connect_ticket_expired": "连接链接已过期。请回到飞书项目重新点击“连接 PPAP”。",
    "connect_tenant_mismatch": "当前登录的飞书账号不属于这个飞书项目对应的企业。请换用该企业的飞书账号登录后重试。",
    "connect_confirmation_invalid": "确认已失效。请重新打开连接链接。",
    "connect_login_required": "飞书登录已失效。请重新登录后再连接。",
}


def material_changes(files: list[dict], scope: list[tuple[str | None, bool]]) -> bool | None:
    """Compare attachment identities, not filenames. Excluded originals are not required to remain."""
    current = {file["uid"] for file in files}
    intake = {file["uid"] for file in files if file["name"].lower().endswith((".xlsx", ".xls", ".xlsm", ".docx", ".doc", ".pdf"))}
    if any(required and uid is not None and uid not in current for uid, required in scope):
        return True
    if not scope or any(uid is None for uid, _ in scope):
        return None
    return bool(intake - {uid for uid, _ in scope})


def register_meego_routes(
    app: FastAPI, store, meego: MeegoStore, session_of, http, settings, quota_for
) -> tuple[Callable[[Request, str, set[str]], None], Callable[[str, Session, dict], bool], Callable[[Request, object], SubmissionGate | None], Callable[[dict], dict]]:
    ai_client = MeegoClient(http, settings, ai_node=True)
    approvals = MeegoApprovals(store)
    clients: dict[str, MeegoClient] = {}

    def client_of(plugin_id: str) -> MeegoClient:
        """The client of one plugin: a person's codes and calls go through the plugin they use, with its own credentials."""
        if plugin_id not in clients:
            clients[plugin_id] = MeegoClient(http, settings, plugin_id=plugin_id)
        return clients[plugin_id]

    def registered_spaces(plugin_id: str) -> list:
        """The spaces a plugin is registered in; none for a plugin that works wherever it is installed."""
        return settings.meego_configuration_installations.get(plugin_id, [])

    def tab_spaces(plugin_id: str) -> list:
        return [space for space in registered_spaces(plugin_id) if space.allow_initialized_tab]

    def check_tab_identity(binding: dict, enterprise: str, *, registered_only: bool = False) -> frozenset[str] | None:
        """The registered spaces of a plugin open to a person who is not frozen or resigned.

        Being a space administrator is not required (#388): each read and write is checked by
        Feishu Project against this person's own rights on the work item.
        """
        registered = tab_spaces(binding["plugin_id"])
        if not registered:
            if registered_only:
                raise MeegoError("meego_access_denied")
            return None
        spaces = frozenset(space.project_key for space in registered if space.meego_tenant_key == binding["meego_tenant_key"] and space.ppap_tenant_key == enterprise)
        if not spaces or not settings.tenant_allowed(enterprise) or not settings.meego_plugin_secret_for(binding["plugin_id"]):
            raise MeegoError("meego_access_denied")
        client_of(binding["plugin_id"]).user(binding["user_key"], allowed_statuses=TAB_STATUSES)
        return spaces

    def validate_host_session(raw: str, session: Session, binding: dict) -> bool:
        try:
            # Acting with the Feishu Project identity alone exists only under a registration.
            registered_only = raw.startswith(REGISTERED_HOST_PREFIX) or bool(binding.get("member"))
            binding["project_keys"] = check_tab_identity(binding, session.principal.tenant_key, registered_only=registered_only)
        except MeegoError as exc:
            emit("meego_host_access_denied", level=logging.WARNING, code=exc.code)
            return False
        return True

    def require_project(binding: dict, project_key: str) -> None:
        allowed = binding.get("project_keys")
        if allowed is not None and project_key not in allowed:
            raise MeegoError("meego_access_denied")

    api_base = settings.public_api_url.rstrip("/")
    web_base = settings.canonical_web_url()

    def disabled() -> JSONResponse | None:
        if not settings.meego_enabled():
            return JSONResponse({"error": "meego_disabled"}, status_code=409)
        return None

    def host(request: Request):
        session = session_of(request)
        binding = getattr(request.state, "meego_binding", None)
        if session is None or binding is None:
            return None, None, JSONResponse({"error": "unauthenticated"}, status_code=401)
        if not settings.meego_plugin_secret_for(str(binding.get("plugin_id") or "")):
            # The plugin this connection was made through is no longer served.
            return None, None, JSONResponse({"error": "meego_plugin_unknown"}, status_code=403)
        try:
            if "project_key" in request.path_params:
                require_project(binding, request.path_params["project_key"])
        except MeegoError as exc:
            return None, None, meego_failure(exc)
        return session, binding, None

    def meego_failure(exc: MeegoError) -> JSONResponse:
        if exc.code in {"meego_access_denied", "meego_user_inactive"}:
            return JSONResponse({"error": exc.code}, status_code=403)
        if exc.code in {"meego_work_item_not_found", "meego_file_not_found"}:
            return JSONResponse({"error": exc.code}, status_code=404)
        if exc.code == "file_too_large":
            return JSONResponse({"error": exc.code}, status_code=413)
        return JSONResponse({"error": exc.code}, status_code=502)

    def item_of(body_or_path: dict) -> WorkItemRef:
        return work_item(str(body_or_path.get("project_key") or ""), str(body_or_path.get("work_item_type_key") or ""), str(body_or_path.get("work_item_id") or ""))

    @app.post("/integrations/meego/configuration", include_in_schema=False)
    def configure_fields(body: dict) -> JSONResponse:
        """An installation step authenticated by Feishu itself. Never bind a personal PPAP account or accept a task."""
        if (off := disabled()) is not None:
            return off
        plugin = body.get("plugin_id", settings.meego_plugin_id)
        code, project, kind, apply = body.get("code"), body.get("project_key"), body.get("work_item_type_key"), body.get("apply", False)
        if not isinstance(code, str) or not code.strip() or len(code) > 200 or not isinstance(project, str) or not _safe_segment(project):
            return JSONResponse({"error": "invalid_configuration_request"}, status_code=400)
        if type(apply) is not bool or (kind is not None and (not isinstance(kind, str) or not _safe_segment(kind))) or (apply and not kind):
            return JSONResponse({"error": "invalid_work_item_type"}, status_code=400)
        if not isinstance(plugin, str) or not settings.meego_plugin_secret_for(plugin):
            return JSONResponse({"error": "meego_plugin_unknown"}, status_code=403)
        plugin = plugin.strip()
        registered = [space for space in registered_spaces(plugin) if space.project_key == project]
        if registered_spaces(plugin) and not registered:
            return JSONResponse({"error": "meego_access_denied"}, status_code=403)
        client = client_of(plugin)
        try:
            # Some external administrators sign in successfully but still have an initialized vendor profile.
            statuses = ("activated", "initialized") if registered else ("activated",)
            user = client.exchange_code(code, allowed_statuses=statuses)
        except MeegoError as exc:
            return JSONResponse({"error": "meego_auth_failed"}, status_code=502 if exc.code == "meego_unavailable" else 401)
        try:
            if registered:
                installation = next((space for space in registered if space.meego_tenant_key == user.tenant_key), None)
                if installation is None:
                    return JSONResponse({"error": "meego_access_denied"}, status_code=403)
                enterprise = installation.ppap_tenant_key
            else:
                enterprise = settings.meego_tenant_overrides.get(user.tenant_key) or client.feishu_tenant(user.tenant_key)
            if not settings.tenant_allowed(enterprise):
                return JSONResponse({"error": "tenant_not_allowed"}, status_code=403)
            result = MeegoConfiguration(client, user.user_key, project).prepare(kind, apply=apply)
            return JSONResponse(result, headers={"Cache-Control": "no-store"})
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except MeegoError as exc:
            return meego_failure(exc)

    @app.post("/integrations/meego/session", include_in_schema=False)
    def meego_session(body: dict) -> JSONResponse:
        if (off := disabled()) is not None:
            return off
        code = str(body.get("code") or "").strip()
        if not code or len(code) > 200:
            return JSONResponse({"error": "invalid_code"}, status_code=400)
        # The AI node card is the AI node app's page: its code is issued to that app. The person and
        # their PPAP connection are the same as in the plugin, so one connection serves both.
        ai_node = body.get("app") == "ai_node"
        if ai_node and not settings.meego_ai_node_enabled():
            return JSONResponse({"error": "meego_ai_node_disabled"}, status_code=409)
        # Each customer enterprise may run its own copy of the plugin; its codes are issued to that copy.
        plugin_id = str(body.get("plugin_id") or settings.meego_plugin_id).strip()
        if not settings.meego_plugin_secret_for(plugin_id):
            return JSONResponse({"error": "meego_plugin_unknown"}, status_code=403)
        client = client_of(plugin_id)
        registered = tab_spaces(plugin_id) if not ai_node else []
        try:
            if ai_node:
                user = ai_client.exchange_code(code, profile=client)
            else:
                user = client.exchange_code(code, allowed_statuses=TAB_STATUSES if registered else None)
        except MeegoError as exc:
            emit("meego_auth_failed", level=logging.WARNING, code=exc.code)
            return JSONResponse({"error": "meego_auth_failed"}, status_code=502 if exc.code == "meego_unavailable" else 401)
        # Feishu Project says which Feishu enterprise this tenant is; the person must sign in to PPAP in that enterprise.
        try:
            if registered:
                # Settings allow one enterprise per plugin and Feishu Project tenant.
                installation = next((space for space in registered if space.meego_tenant_key == user.tenant_key), None)
                if installation is None:
                    return JSONResponse({"error": "meego_access_denied"}, status_code=403)
                feishu_tenant = installation.ppap_tenant_key
            else:
                feishu_tenant = str(settings.meego_tenant_overrides.get(user.tenant_key) or "").strip() or client.feishu_tenant(user.tenant_key)
        except MeegoError as exc:
            if registered:
                return meego_failure(exc)
            emit("meego_tenant_unknown", level=logging.WARNING, code=exc.code, meego_tenant=user.tenant_key, plugin_id=plugin_id)
            return JSONResponse({"error": "meego_tenant_unknown"}, status_code=502)
        if not settings.tenant_allowed(feishu_tenant):
            # Onboarding reads this line to add the enterprise to the allowlist; both are enterprise identifiers, not secrets.
            emit("meego_tenant_not_allowed", level=logging.WARNING, meego_tenant=user.tenant_key, feishu_tenant=feishu_tenant, plugin_id=plugin_id)
            return JSONResponse({"error": "tenant_not_allowed"}, status_code=403)
        # The AI node card has no plugin of its own: it uses the connection the person made in their plugin.
        plugin_ids = settings.meego_plugin_ids() if ai_node else [plugin_id]
        binding = next((found for pid in plugin_ids if (found := meego.active_binding(pid, user.tenant_key, user.user_key)) is not None), None)
        if binding is not None and binding["feishu_tenant_key"] != feishu_tenant:
            # A connection made into another enterprise's PPAP is not reused; the person connects again.
            binding = None
        if binding is None and registered:
            # In a registered installation a member needs no PPAP account (#388): the Feishu Project identity,
            # in the enterprise the registration names, is enough to see the work item's audits and prepare one.
            try:
                member = store.upsert_meego_member(feishu_tenant, plugin_id, user.user_key, user.name)
                binding = meego.member_binding(member, plugin_id, user.tenant_key, user.user_key, user.name)
            except MeegoConnectError:
                binding = None
        if binding is not None:
            try:
                member_only = binding["provider_authorization_id"] is None
                raw, expires_at = meego.create_host_session(binding, registered_only=member_only or user.status == "initialized")
                loaded = meego.load_host_session(raw)
                if loaded is not None:
                    session, _ = loaded
                    return JSONResponse(
                        {
                            "state": "connected",
                            "token": raw,
                            "expires_at": expires_at.isoformat(),
                            "display_name": session.principal.display_name,
                            "meego_name": user.name,
                            "web_url": web_base,
                            # "meego": the Feishu Project identity alone; "ppap": a connected PPAP account.
                            "identity": "meego" if member_only else "ppap",
                        }
                    )
            except MeegoConnectError:
                pass
        ticket, expires_at = meego.create_ticket(plugin_id, user.tenant_key, user.user_key, user.name, feishu_tenant)
        return JSONResponse(
            {
                "state": "connect_required",
                "connect_url": api_base + "/integrations/meego/connect?ticket=" + quote(ticket, safe=""),
                "expires_at": expires_at.isoformat(),
                "meego_name": user.name,
            }
        )

    def connect_page_url(ticket: str) -> str:
        return api_base + "/integrations/meego/connect?ticket=" + quote(ticket, safe="")

    @app.get("/integrations/meego/connect", include_in_schema=False)
    def meego_connect_get(request: Request, ticket: str = ""):
        if not settings.meego_enabled():
            return page("暂未开放", "<p>飞书项目连接尚未开启。</p>", 409)
        session = session_of(request)
        if session is None or getattr(request.state, "meego_binding", None) is not None:
            if request.query_params.get("auth_error"):
                return page("登录未完成", f'<p>请重新登录后连接。</p><a href="{escape(connect_page_url(ticket), quote=True)}">重新登录</a>', 401)
            state = new_token()
            # Server-built target, like the MCP consent sign-in.
            store.save_state(state, connect_page_url(ticket))
            return RedirectResponse(authorize_url(settings, state), status_code=302)
        try:
            view = meego.connect_view(ticket, request.cookies.get(SESSION_COOKIE, ""), session.principal)
        except MeegoConnectError as exc:
            return page("无法连接", f"<p>{escape(CONNECT_MESSAGES.get(str(exc), '连接失败，请重试。'))}</p>", 400)
        return page(
            "连接飞书项目",
            f"<p>飞书项目账号 <strong>{escape(view['meego_name'] or '（未显示姓名）')}</strong> 将使用你的 PPAP 身份发起审核、查看结果。</p>"
            f"<p>当前 PPAP 用户：<strong>{escape(session.principal.display_name)}</strong>。审核会按你的权限和额度执行，可随时在插件中断开连接。</p>"
            "<p><small>如果这不是你本人在飞书项目里发起的连接，请直接关闭本页。</small></p>"
            f'<form method="post"><input type="hidden" name="ticket" value="{escape(ticket, quote=True)}">'
            f'<input type="hidden" name="csrf" value="{escape(view["csrf"], quote=True)}">'
            '<button name="decision" value="approve">确认连接</button></form>',
        )

    @app.post("/integrations/meego/connect", include_in_schema=False)
    async def meego_connect_post(request: Request):
        if not settings.meego_enabled():
            return page("暂未开放", "<p>飞书项目连接尚未开启。</p>", 409)
        session = await asyncio.to_thread(session_of, request)
        if session is None or getattr(request.state, "meego_binding", None) is not None:
            return page("请重新登录", "<p>登录已过期，未建立连接。请重新打开连接链接。</p>", 401)
        if len(await request.body()) > 8192:
            return page("请求过大", "<p>未建立连接。</p>", 413)
        form = await request.form()
        if form.get("decision") != "approve":
            return page("已取消", "<p>未建立连接。</p>")
        try:
            await asyncio.to_thread(meego.confirm, str(form.get("ticket", "")), request.cookies.get(SESSION_COOKIE, ""), str(form.get("csrf", "")), session)
        except MeegoConnectError as exc:
            return page("无法连接", f"<p>{escape(CONNECT_MESSAGES.get(str(exc), '连接失败，请重试。'))}</p>", 400)
        return page("连接成功", "<p>已连接。请回到飞书项目，点击“我已完成连接”。</p>")

    @app.get("/integrations/meego/me", include_in_schema=False)
    def meego_me(request: Request) -> JSONResponse:
        session, binding, denied = host(request)
        if denied:
            return denied
        identity = "meego" if binding.get("member") else "ppap"
        return JSONResponse({"display_name": session.principal.display_name, "meego_name": binding["meego_name"], "web_url": web_base, "identity": identity})

    @app.post("/integrations/meego/connect-link", include_in_schema=False)
    def meego_connect_link(request: Request) -> JSONResponse:
        """A member acting with the Feishu Project identity asks to connect a PPAP account of the same enterprise."""
        session, binding, denied = host(request)
        if denied:
            return denied
        if not binding.get("member"):
            return JSONResponse({"error": "already_connected"}, status_code=409)
        ticket, expires_at = meego.create_ticket(binding["plugin_id"], binding["meego_tenant_key"], binding["user_key"], binding["meego_name"], session.principal.tenant_key)
        return JSONResponse({"connect_url": connect_page_url(ticket), "expires_at": expires_at.isoformat()}, headers={"Cache-Control": "no-store"})

    @app.delete("/integrations/meego/connection", include_in_schema=False)
    def meego_disconnect(request: Request) -> JSONResponse:
        session, binding, denied = host(request)
        if denied:
            return denied
        if binding.get("member"):
            return JSONResponse({"error": "not_connected"}, status_code=409)
        meego.revoke_binding(binding["id"], session.principal.user_id)
        return JSONResponse({"disconnected": True})

    # Submissions and approvals (#388) ----------------------------------------

    def submission_gate(request: Request, principal) -> SubmissionGate | None:
        """A member acting with the Feishu Project identity alone submits; the enterprise's approvals decide acceptance."""
        binding = getattr(request.state, "meego_binding", None)
        if principal.provider != PROVIDER_MEEGO or not binding or not binding.get("member"):
            return None
        gate = SubmissionGate(binding["plugin_id"], binding["meego_tenant_key"], binding["user_key"])
        # The work item is read as this person while its attachments are checked; the gate keeps its name.
        request.state.meego_gate = gate
        return gate

    def linked(approval: dict) -> dict:
        approval["work_item_url"] = work_item_url(settings, WorkItemRef.parse(approval["work_item"])) if approval["work_item"] else None
        return approval

    def approval_plan(principal, space: Space) -> dict:
        """What the enterprise decides on, in the terms of the page: each work item with its link and how its last audit ended."""
        plan = approvals.listing(principal, space)
        with store.task_snapshot() as snapshot:
            for row in plan["waiting"]:
                item = WorkItemRef.parse(row["work_item"])
                row["work_item_url"] = work_item_url(settings, item)
                row["previous_conclusion"] = None
                try:
                    if head := latest_completed(store.list_audit_tasks(principal, target=item_target(item), projection="item_head", snapshot=snapshot)):
                        row["previous_conclusion"] = meego.task_standing(snapshot, principal, item, head)[0]["conclusion"]
                except (KeyError, ValueError):
                    pass  # The plan still says what is asked; how the last round ended is on the work item.
        plan["approvals"] = [linked(row) for row in plan["approvals"]]
        return plan

    def approval_space(request: Request, project_key: str):
        """The space whose spending the caller decides on: a person of the registered enterprise with their own PPAP account."""
        session, binding, denied = host(request)
        if denied:
            return denied
        registered = any((space.meego_tenant_key, space.project_key) == (binding["meego_tenant_key"], project_key) for space in tab_spaces(binding["plugin_id"]))
        if binding.get("member") or not registered:
            # Whoever cannot approve sees no submission either.
            return JSONResponse({"error": "access_denied"}, status_code=403)
        return session.principal, Space(session.principal.tenant_id, binding["plugin_id"], binding["meego_tenant_key"], project_key)

    def settle(space: Space) -> None:
        """Accept what the space's approvals now cover, each as its submitter left it.

        The submitter is not present: their files are checked against the work item as that person, through the plugin.
        A submission that can no longer be accepted as submitted is closed with the reason; the person submits again.
        """
        for row, submitter in approvals.waiting(space):

            def unchanged(target: str, source_refs: set[str], row=row) -> None:
                try:
                    listed = client_of(row["plugin_id"]).work_item_files(row["user_key"], WorkItemRef.parse(target))
                except (MeegoError, ValueError):
                    raise ValueError("meego_material_unavailable") from None
                if not source_refs <= {f"{target}/{file['uid']}" for file in listed["files"]}:
                    raise ValueError("meego_material_changed")

            try:
                store.confirm_audit_task(
                    submitter,
                    str(row["draft_id"]),
                    str(row["id"]),
                    row["input_revision"],
                    expected_confirmation_basis_digest=row["confirmation_basis_digest"],
                    require_confirmation_basis=True,
                    check_meego_materials=unchanged,
                    approval=SubmissionGate(row["plugin_id"], row["meego_tenant_key"], row["user_key"]),
                )
            except (KeyError, ValueError) as exc:
                approvals.reject(str(row["id"]), str(exc) if isinstance(exc, ValueError) else "access_denied")

    approvals_path = "/integrations/meego/spaces/{project_key}/approvals"

    @app.get(approvals_path, include_in_schema=False)
    def meego_approvals(project_key: str, request: Request) -> JSONResponse:
        context = approval_space(request, project_key)
        if isinstance(context, JSONResponse):
            return context
        return JSONResponse(approval_plan(*context), headers={"Cache-Control": "no-store"})

    @app.post(approvals_path, include_in_schema=False, dependencies=[Depends(signing)])
    def meego_approve(project_key: str, body: dict, request: Request) -> JSONResponse:
        """Approve as the enterprise: one submission, one work item or the whole space, optionally up to a number of audits."""
        context = approval_space(request, project_key)
        if isinstance(context, JSONResponse):
            return context
        principal, space = context
        if not set(body) <= {"scope", "target", "max_audits"}:
            return JSONResponse({"error": "invalid_approval"}, status_code=400)
        try:
            approved = approvals.approve(principal, space, str(body.get("scope") or ""), str(body.get("target") or ""), body.get("max_audits"), usage_policy=lambda actor: quota_for(request, actor))
        except KeyError:
            return JSONResponse({"error": "access_denied"}, status_code=403)
        except ValueError as exc:
            code = str(exc)
            return JSONResponse({"error": code}, status_code=400 if code == "invalid_approval" else 409)
        settle(space)
        # As it stands once what waited was accepted under it; an approval of one submission is then spent and no longer listed.
        approved = linked(approvals.read(principal, space, approved["id"]))
        return JSONResponse({"approval": approved, **approval_plan(principal, space)}, status_code=201, headers={"Cache-Control": "no-store"})

    @app.delete(approvals_path + "/{approval_id}", include_in_schema=False, dependencies=[Depends(signing)])
    def meego_withdraw_approval(project_key: str, approval_id: str, request: Request) -> JSONResponse:
        """Withdraw an approval of the enterprise, whoever gave it; what was accepted under it stands."""
        context = approval_space(request, project_key)
        if isinstance(context, JSONResponse):
            return context
        principal, space = context
        try:
            withdrawn = approvals.withdraw(principal, space, approval_id)
        except KeyError:
            return JSONResponse({"error": "access_denied"}, status_code=403)
        return JSONResponse({"approval": withdrawn, **approval_plan(principal, space)}, headers={"Cache-Control": "no-store"})

    @app.get("/integrations/meego/work-items/{project_key}/{work_item_type_key}/{work_item_id}/files", include_in_schema=False)
    def meego_files(project_key: str, work_item_type_key: str, work_item_id: str, request: Request) -> JSONResponse:
        _, binding, denied = host(request)
        if denied:
            return denied
        try:
            item = work_item(project_key, work_item_type_key, work_item_id)
            return JSONResponse(client_of(binding["plugin_id"]).work_item_files(binding["user_key"], item))
        except ValueError:
            return JSONResponse({"error": "invalid_work_item"}, status_code=400)
        except MeegoError as exc:
            return meego_failure(exc)

    @app.post("/integrations/meego/work-items/{project_key}/{work_item_type_key}/{work_item_id}/files", include_in_schema=False)
    async def meego_file_add(project_key: str, work_item_type_key: str, work_item_id: str, request: Request, name: str = "") -> JSONResponse:
        """Add one file to the work item's PPAP package (its material attachment field) with the person's own Meego identity.

        The body is the file's bytes. A name the field already holds is not sent again, and an upload
        with an unknown outcome is settled by reading the field back, never by sending again.
        """
        _, binding, denied = host(request)
        if denied:
            return denied
        name = name.strip()
        if not name or len(name) > 255 or "/" in name or "\\" in name:
            return JSONResponse({"error": "invalid_file_name"}, status_code=400)
        try:
            item = work_item(project_key, work_item_type_key, work_item_id)
            if binding.get("project_keys"):
                client_of(binding["plugin_id"]).work_item_files(binding["user_key"], item)
        except ValueError:
            return JSONResponse({"error": "invalid_work_item"}, status_code=400)
        except MeegoError as exc:
            return meego_failure(exc)
        chunks, total = [], 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_DOWNLOAD_BYTES:
                return JSONResponse({"error": "file_too_large"}, status_code=413)
            chunks.append(chunk)
        if not total:
            return JSONResponse({"error": "empty_file"}, status_code=400)
        content = b"".join(chunks)
        content_type = request.headers.get("content-type") or "application/octet-stream"
        return await asyncio.to_thread(add_material, client_of(binding["plugin_id"]), binding["user_key"], item, name, content, content_type)

    def add_material(client: MeegoClient, user_key: str, item: WorkItemRef, name: str, content: bytes, content_type: str) -> JSONResponse:
        try:
            field_key = client.material_field(user_key, item)
            if field_key is None:
                return JSONResponse({"error": "material_field_missing"}, status_code=409)
            if name in client.field_file_names(user_key, item, field_key):
                return JSONResponse({"state": "exists"})
            try:
                client.upload_file(user_key, item, field_key, name, content, content_type)
            except MeegoError as exc:
                if not exc.unknown or name not in client.field_file_names(user_key, item, field_key):
                    raise
            return JSONResponse({"state": "uploaded"}, status_code=201)
        except MeegoError as exc:
            return meego_failure(exc)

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

    def item_target(item):
        return {"provider": "meego", "object_kind": "work_item", "object_ref": item.object_ref()}

    def latest_completed(tasks):
        return next((row for row in tasks if row["state"] == "completed" and row.get("round_id")), None)

    def node_status(item):
        nodes = meego.ai_nodes(item)
        node = next((row for row in nodes if row["status"] in {"running", "done"}), nodes[0] if nodes else None)
        return {"status": node["status"], "outside": bool(node.get("completed_outside"))} if node else None

    def release(principal, item, rid):
        row = meego.round_release(principal.tenant_id, rid) if rid else None
        if row and row["object_ref"] == item.object_ref():
            return {"by": row["released_by_name"], "reason": row["reason"], "at": row["created_at"].isoformat()}
        return None

    def browser_session(request: Request):
        if (off := disabled()) is not None:
            return off
        # A work-item URL is a pointer, not authority. Require the actual browser
        # login and never let plugin origins use a signed-in person's cookie to write.
        if request.headers.get("authorization") or not request.cookies.get(SESSION_COOKIE):
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        if request.method == "POST" and request.headers.get("origin") not in settings.web_origins():
            return JSONResponse({"error": "access_denied"}, status_code=403)
        session = session_of(request)
        if session is None or session.principal.provider != "feishu":
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        if not settings.tenant_allowed(session.principal.tenant_key):
            return JSONResponse({"error": "tenant_not_allowed"}, status_code=403)
        return session

    def browser_identity(session):
        principal = session.principal
        installations = [row for row in meego.web_installations(principal) if settings.meego_plugin_secret_for(row["plugin_id"])]
        if not installations or not session.access_token:
            return JSONResponse({"error": "meego_connection_required"}, status_code=403)
        try:
            identity = user_info(http, session.access_token)
        except FeishuError:
            return JSONResponse({"error": "meego_identity_unavailable"}, status_code=502)
        union = identity.get("union_id")
        if identity["tenant_key"] != principal.tenant_key or identity["subject"] != principal.subject or not union:
            return JSONResponse({"error": "meego_connection_required"}, status_code=403)
        # This is not a new plugin binding or a host token. Every request proves
        # the same Feishu subject, real enterprise, exact active Meego user and
        # (below) its own work-item access. Demo overrides never stand in for proof.
        actors: dict[tuple[str, str], list[dict[str, str]]] = {}
        unavailable = False
        for row in installations:
            plugin, tenant = row["plugin_id"], row["meego_tenant_key"]
            client = client_of(plugin)
            try:
                if client.feishu_tenant(tenant, verify=True) != principal.tenant_key:
                    continue
                key = client.user_by_union_id(tenant, union)
            except MeegoError as err:
                unavailable |= err.unknown or err.code in {"meego_unavailable", "meego_tenant_failed", "meego_plugin_token_failed"}
                continue
            if key:
                actors.setdefault((tenant, key), []).append({"plugin_id": plugin, "user_key": key, "meego_tenant_key": tenant})
        if len(actors) == 1:
            return next(iter(actors.values()))
        if unavailable:
            return JSONResponse({"error": "meego_identity_unavailable"}, status_code=502)
        return JSONResponse({"error": "meego_connection_required"}, status_code=403)

    def browser_work_item(session, item: WorkItemRef):
        links = [b for b in meego.web_bindings(session) if settings.meego_plugin_secret_for(b["plugin_id"])]
        if not links:
            links = browser_identity(session)
            if isinstance(links, JSONResponse):
                return links
        failure = MeegoError("meego_access_denied")
        for binding in links:
            try:
                binding["project_keys"] = check_tab_identity(binding, session.principal.tenant_key)
                require_project(binding, item.project_key)
                listed = client_of(binding["plugin_id"]).work_item_files(binding["user_key"], item)
            except MeegoError as exc:
                if exc.code not in {"meego_access_denied", "meego_work_item_not_found", "meego_user_inactive"}:
                    failure = exc
            else:
                return binding, listed
        return meego_failure(failure)

    def check_materials(request: Request, target: str, source_refs: set[str]) -> None:
        """Verify the work-item authorization and live identities, not filenames."""
        item = WorkItemRef.parse(target)
        if getattr(request.state, "meego_binding", None) is not None:
            access = read_item(request, item.project_key, item.work_item_type_key, item.work_item_id)
            if isinstance(access, JSONResponse):
                raise ValueError("meego_material_unavailable")
            listed = access[4]
            if (gate := getattr(request.state, "meego_gate", None)) is not None:
                gate.work_item_name = str(listed.get("name") or "")
        else:
            session = browser_session(request)
            if isinstance(session, JSONResponse):
                raise ValueError("meego_material_unavailable")
            browser_access = browser_work_item(session, item)
            if isinstance(browser_access, JSONResponse):
                raise ValueError("meego_material_unavailable")
            _, listed = browser_access
        current = {f"{target}/{row['uid']}" for row in listed["files"]}
        if not source_refs <= current:
            raise ValueError("meego_material_changed")

    def web_item(project_key: str, work_item_type_key: str, work_item_id: str, request: Request):
        session = browser_session(request)
        if isinstance(session, JSONResponse):
            return session
        try:
            item = work_item(project_key, work_item_type_key, work_item_id)
        except ValueError:
            return JSONResponse({"error": "invalid_work_item"}, status_code=400)
        allowed = browser_work_item(session, item)
        if isinstance(allowed, JSONResponse):
            return allowed
        binding, listed = allowed
        return session.principal, client_of(binding["plugin_id"]), binding["user_key"], item, listed

    def current_item_task(tasks: list[dict]) -> dict | None:
        return next((row for row in tasks if row["state"] != "completed"), tasks[0] if tasks else None)

    @app.get(item_base + "/web-intake", include_in_schema=False)
    def meego_web_intake(project_key: str, work_item_type_key: str, work_item_id: str, request: Request) -> JSONResponse:
        context = web_item(project_key, work_item_type_key, work_item_id, request)
        if isinstance(context, JSONResponse):
            return context
        principal, _, _, item, listed = context
        try:
            task = current_item_task(store.list_audit_tasks(principal, target=item_target(item), projection="item_head"))
        except (KeyError, ValueError):
            return JSONResponse({"error": "access_denied"}, status_code=403)
        return JSONResponse(
            {"name": listed["name"], "work_item_url": work_item_url(settings, item), "files": listed["files"], "task_id": task["id"] if task else None},
            headers={"Cache-Control": "private, no-store"},
        )

    def import_web_material(context, body: dict) -> JSONResponse:
        if isinstance(context, JSONResponse):
            return context
        principal, client, user_key, item, listed = context
        uid = body.get("uid")
        if not isinstance(uid, str) or not uid or len(uid) > 1024:
            return JSONResponse({"error": "invalid_import_request"}, status_code=400)
        file = next((row for row in listed["files"] if row["uid"] == uid), None)
        if file is None:
            return JSONResponse({"error": "meego_file_not_found"}, status_code=404)
        # The vendor's immutable attachment identity, not its filename, deduplicates
        # retries and double clicks for this browser actor. ACL is still checked on retry.
        key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"ppap:meego-web:{principal.tenant_id}:{principal.user_id}:{item.object_ref()}/{uid}"))
        try:
            version = import_item_file(principal, client, user_key, item, file, key)
        except MeegoError as exc:
            return meego_failure(exc)
        except (KeyError, ValueError) as exc:
            return JSONResponse({"error": str(exc) if isinstance(exc, ValueError) else "access_denied"}, status_code=409 if isinstance(exc, ValueError) else 403)
        return JSONResponse(version.public(), status_code=202 if version.status == "staging" else 201, headers={"Cache-Control": "private, no-store"})

    @app.post(item_base + "/web-intake", include_in_schema=False)
    def meego_web_import(project_key: str, work_item_type_key: str, work_item_id: str, body: dict, request: Request) -> JSONResponse:
        return import_web_material(web_item(project_key, work_item_type_key, work_item_id, request), body)

    def task_materials(task_id: str, request: Request):
        session = browser_session(request)
        if isinstance(session, JSONResponse):
            return session
        principal = session.principal
        try:
            with store._conn() as conn:
                store._task_draft(conn, principal, task_id, modify=True)
                target = store.draft_writeback(conn, task_id)
            if not target or target["provider"] != "meego":
                raise KeyError("missing")
            task = store.get_audit_task(principal, task_id)
            if task["state"] != "pending_confirm" or task.get("acceptance", {}).get("state") == "pending":
                return JSONResponse({"error": "task_input_locked"}, status_code=409)
            item = WorkItemRef.parse(target["object_ref"])
        except (KeyError, ValueError):
            return JSONResponse({"error": "access_denied"}, status_code=403)
        access = browser_work_item(session, item)
        if isinstance(access, JSONResponse):
            return access
        binding, listed = access
        return (principal, client_of(binding["plugin_id"]), binding["user_key"], item, listed), task

    def material_package(context, version_ids, task_id=None):
        _, _, _, item, listed = context
        versions = store.file_sources(version_ids, "meego")
        prefix = item.object_ref() + "/"
        return JSONResponse(
            {
                "name": listed["name"],
                "work_item_url": work_item_url(settings, item),
                "files": listed["files"],
                "task_id": task_id,
                "saved_versions": {vid: ref.removeprefix(prefix) for vid, ref in versions.items() if ref.startswith(prefix)},
            },
            headers={"Cache-Control": "private, no-store"},
        )

    @app.get("/integrations/meego/tasks/{task_id}/web-materials", include_in_schema=False)
    def meego_task_materials(task_id: str, request: Request) -> JSONResponse:
        scoped = task_materials(task_id, request)
        if isinstance(scoped, JSONResponse):
            return scoped
        context, task = scoped
        return material_package(context, [row["file"]["id"] for row in task["files"]], task_id)

    def reaudit_materials(round_id: str, request: Request):
        session = browser_session(request)
        if isinstance(session, JSONResponse):
            return session
        try:
            object_ref, versions = store.reaudit_meego_scope(session.principal, round_id)
            item = WorkItemRef.parse(object_ref)
        except (KeyError, ValueError):
            return JSONResponse({"error": "access_denied"}, status_code=403)
        access = browser_work_item(session, item)
        if isinstance(access, JSONResponse):
            return access
        binding, listed = access
        return (session.principal, client_of(binding["plugin_id"]), binding["user_key"], item, listed), versions

    @app.get("/integrations/meego/rounds/{round_id}/web-materials", include_in_schema=False)
    def meego_reaudit_materials(round_id: str, request: Request) -> JSONResponse:
        scoped = reaudit_materials(round_id, request)
        return scoped if isinstance(scoped, JSONResponse) else material_package(*scoped)

    @app.post("/integrations/meego/rounds/{round_id}/web-materials", include_in_schema=False)
    def meego_reaudit_import(round_id: str, body: dict, request: Request) -> JSONResponse:
        scoped = reaudit_materials(round_id, request)
        return import_web_material(scoped if isinstance(scoped, JSONResponse) else scoped[0], body)

    @app.post("/integrations/meego/tasks/{task_id}/web-materials", include_in_schema=False)
    def meego_task_import(task_id: str, body: dict, request: Request) -> JSONResponse:
        scoped = task_materials(task_id, request)
        if isinstance(scoped, JSONResponse):
            return scoped
        context, _ = scoped
        return import_web_material(context, body)

    def start_item_audit(context, body: dict, request: Request) -> JSONResponse:
        """The first task and its work-item binding are one command, regardless of entry point."""
        if isinstance(context, JSONResponse):
            return context
        principal, _, _, item, listed = context
        files = body.get("files")
        required = {"request_id", "customer_preference", "files"}
        if set(body) not in (required, required | {"source_draft_id", "expected_draft_revision"}) or not isinstance(files, list) or not files:
            return JSONResponse({"error": "invalid_task_request"}, status_code=400)
        ids = [_as_uuid(row.get("file_version_id", "")) if isinstance(row, dict) and isinstance(row.get("file_version_id"), str) else None for row in files]
        if not all(ids):
            return JSONResponse({"error": "invalid_task_request"}, status_code=400)
        current = {item.object_ref() + "/" + row["uid"] for row in listed["files"]}
        sources = store.file_sources([vid for vid in ids if vid], "meego")
        if not all(sources.get(vid or "") in current for vid in ids):
            # No client-supplied target or cross-work-item attachment in a first task.
            return JSONResponse({"error": "meego_material_changed"}, status_code=409)
        try:
            task = store.create_audit_task(principal, body, usage_policy=lambda actor: quota_for(request, actor), meego_first_target=item.object_ref())
        except MeegoFirstTaskExists as exc:
            return JSONResponse({"error": "meego_task_exists", "task_id": exc.task_id}, status_code=409)
        except KeyError:
            return JSONResponse({"error": "access_denied"}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": str(exc) or "invalid_task_request"}, status_code=409)
        return JSONResponse(task, status_code=202, headers={"Cache-Control": "private, no-store"})

    @app.post(item_base + "/web-intake/tasks", include_in_schema=False)
    def meego_web_task(project_key: str, work_item_type_key: str, work_item_id: str, body: dict, request: Request) -> JSONResponse:
        return start_item_audit(web_item(project_key, work_item_type_key, work_item_id, request), body, request)

    @app.post(item_base + "/tasks", include_in_schema=False)
    def meego_host_first_task(project_key: str, work_item_type_key: str, work_item_id: str, body: dict, request: Request) -> JSONResponse:
        return start_item_audit(read_item(request, project_key, work_item_type_key, work_item_id), body, request)

    @app.get(item_base + "/summary", include_in_schema=False)
    def meego_summary(project_key: str, work_item_type_key: str, work_item_id: str, request: Request) -> JSONResponse:
        context = read_item(request, project_key, work_item_type_key, work_item_id)
        if isinstance(context, JSONResponse):
            return context
        principal, client, user_key, item, material = context
        active = last = changed = written = None
        try:
            with store.task_snapshot() as snapshot:
                tasks = store.list_audit_tasks(principal, target=item_target(item), projection="item_head", snapshot=snapshot)
                if flight := next((row for row in tasks if row["state"] != "completed"), None):
                    active, _ = meego.task_standing(snapshot, principal, item, flight)
                    if not active["round_id"]:
                        # Submitted and waiting for the enterprise's approval, or closed without being accepted (#388).
                        active["submission"] = approvals.task_submission(principal.tenant_id, active["id"])
                if head := latest_completed(tasks):
                    last, sources = meego.task_standing(snapshot, principal, item, head)
                    changed = material_changes(material["files"], sources)
        except (ValueError, KeyError):
            return JSONResponse({"error": "access_denied"}, status_code=403)
        if last is not None:
            # A writeback that found nobody able to write is taken up again as this person, if the enterprise's own.
            meego_writebacks.nudge(store, principal, item.object_ref())
            try:
                written = any(marker(last["round_id"]) in text for text in client.comment_texts(user_key, item))
            except MeegoError as exc:
                if exc.code in {"meego_access_denied", "meego_user_inactive", "meego_work_item_not_found"}:
                    return meego_failure(exc)
                # Access was verified; failure reading comments leaves that receipt unknown.
        return JSONResponse(
            {
                "work_item_url": work_item_url(settings, item),
                "active": active,
                "last": last,
                "materials_changed": changed,
                "comment_written": written,
                "attachment_count": len(material["files"]),
                "attachment_field_keys": material["attachment_field_keys"],
                "last_release": release(principal, item, last["round_id"]) if last else None,
                "ai_node": node_status(item),
            }
        )

    @app.get(item_base + "/history", include_in_schema=False)
    def meego_history(project_key: str, work_item_type_key: str, work_item_id: str, request: Request, offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=50)) -> JSONResponse:
        context = read_item(request, project_key, work_item_type_key, work_item_id)
        if isinstance(context, JSONResponse):
            return context
        principal, _, _, item, _ = context
        try:
            rows = store.list_audit_tasks(principal, limit + 1, offset, target=item_target(item), projection="item_history")
        except (ValueError, KeyError):
            return JSONResponse({"error": "access_denied"}, status_code=403)
        return JSONResponse({"audits": rows[:limit], "next_offset": offset + limit if len(rows) > limit else None})

    @app.get(item_base + "/tasks/{task_id}", include_in_schema=False)
    def meego_item_task(project_key: str, work_item_type_key: str, work_item_id: str, task_id: str, request: Request) -> JSONResponse:
        context = read_item(request, project_key, work_item_type_key, work_item_id)
        if isinstance(context, JSONResponse):
            return context
        principal, _, _, item, _ = context
        try:
            # Target bindings cannot be changed once assigned. Reading another task from the
            # same enterprise is not enough to admit it through this item's plugin.
            with store._conn() as conn:
                store._task_draft(conn, principal, task_id, modify=False)
                if store.draft_writeback(conn, task_id) != item_target(item):
                    raise KeyError("missing")
            task = store.get_audit_task(principal, task_id)
        except (ValueError, KeyError):
            return JSONResponse({"error": "access_denied"}, status_code=403)
        prefix = item.object_ref() + "/"
        sources = store.file_sources([row["file"]["id"] for row in task["files"]], "meego")
        return JSONResponse(
            {
                "task": task,
                "sources": {vid: ref[len(prefix) :] for vid, ref in sources.items() if ref.startswith(prefix)},
                "release": release(principal, item, task.get("round_id")),
            }
        )

    @app.get("/integrations/meego/work-items/{project_key}/{work_item_type_key}/{work_item_id}/audits", include_in_schema=False)
    def meego_audits(project_key: str, work_item_type_key: str, work_item_id: str, request: Request) -> JSONResponse:
        """The enterprise's audits of one work item, newest first, and which of them the work item already shows."""
        session, binding, denied = host(request)
        if denied:
            return denied
        try:
            item = work_item(project_key, work_item_type_key, work_item_id)
        except ValueError:
            return JSONResponse({"error": "invalid_work_item"}, status_code=400)
        # Reading the comments is also the Meego access check for this person.
        texts: list[str] | None = None
        try:
            texts = list(client_of(binding["plugin_id"]).comment_texts(binding["user_key"], item))
        except MeegoError as exc:
            if exc.code in {"meego_access_denied", "meego_user_inactive", "meego_work_item_not_found"}:
                return meego_failure(exc)
            # A transient receipt failure doesn't prove access to this object.
            try:
                client_of(binding["plugin_id"]).work_item_files(binding["user_key"], item)
            except MeegoError as access:
                return meego_failure(access)
        try:
            tasks = item_tasks(session.principal, item)
        except (KeyError, ValueError):
            return JSONResponse({"error": "access_denied"}, status_code=403)
        # None means the comments could not be read; the plugin must not show that as "not written".
        written = None if texts is None else [task["round_id"] for task in tasks if task.get("round_id") and any(marker(task["round_id"]) in text for text in texts)]
        # Which attachment of this work item each audited file was imported from, so the plugin can
        # place every result next to the attachment it judged. Only tasks this enterprise can read are used.
        prefix = item.object_ref() + "/"
        versions = [row["file"]["id"] for task in tasks for row in task.get("files") or []]
        sources = {vid: ref[len(prefix) :] for vid, ref in store.file_sources(versions, "meego").items() if ref.startswith(prefix)}
        # The work item's PPAP AI node, when its flow has one: the plugin prepares the first audit on its own
        # while the node waits, and tells the person the node completes once a conforming round is written back.
        ai_node = node_status(item)
        # People's releases of these rounds, kept apart from the rounds' own conclusions.
        rounds = [str(task["round_id"]) for task in tasks if task.get("round_id")]
        releases = {
            rid: {"by": row["released_by_name"], "reason": row["reason"], "at": row["created_at"].isoformat()} for rid, row in meego.round_releases(session.principal.tenant_id, rounds).items()
        }
        return JSONResponse({"audits": tasks, "written_round_ids": written, "sources": sources, "ai_node": ai_node, "releases": releases})

    def import_item_file(principal, client: MeegoClient, user_key: str, item: WorkItemRef, file: dict, request_id: str):
        return store.receive_meego_upload(
            principal,
            request_id,
            item.object_ref(),
            file["uid"],
            file["name"],
            lambda: (client.download(user_key, item, file["uid"]), file["content_type"] or "application/octet-stream"),
        )

    @app.post("/integrations/meego/files/import", status_code=201, include_in_schema=False)
    def meego_import(body: dict, request: Request) -> JSONResponse:
        session, binding, denied = host(request)
        if denied:
            return denied
        request_id = _as_uuid(str(body.get("request_id") or ""))
        uid = str(body.get("uid") or "").strip()
        if not request_id or not uid or len(uid) > 1024:
            return JSONResponse({"error": "invalid_import_request"}, status_code=400)
        client = client_of(binding["plugin_id"])
        try:
            item = item_of(body)
            require_project(binding, item.project_key)
            listed = client.work_item_files(binding["user_key"], item)
            match = next((f for f in listed["files"] if f["uid"] == uid), None)
            if match is None:
                return JSONResponse({"error": "meego_file_not_found"}, status_code=404)
            version = import_item_file(session.principal, client, binding["user_key"], item, match, request_id)
        except MeegoError as exc:
            return meego_failure(exc)
        except ValueError as exc:
            code = str(exc)
            return JSONResponse({"error": code or "invalid_import_request"}, status_code=409 if "conflict" in code else 400)
        return JSONResponse(version.public(), status_code=201)

    @app.put("/integrations/meego/tasks/{task_id}/work-item", include_in_schema=False)
    def meego_task_target(task_id: str, body: dict, request: Request) -> JSONResponse:
        session, binding, denied = host(request)
        if denied:
            return denied
        try:
            item = item_of(body)
            require_project(binding, item.project_key)
            client_of(binding["plugin_id"]).work_item_files(binding["user_key"], item)
            meego.set_task_target(session.principal, task_id, item)
        except MeegoError as exc:
            return meego_failure(exc)
        except KeyError:
            return JSONResponse({"error": "access_denied"}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": str(exc) or "invalid_work_item"}, status_code=409 if str(exc) in {"task_input_locked", "writeback_target_conflict"} else 400)
        return JSONResponse({"work_item": item.object_ref()})

    @app.post("/integrations/meego/ai-node/events", include_in_schema=False)
    async def meego_ai_node_event(request: Request) -> JSONResponse:
        """AI node lifecycle events (8001-8006), signed by the AI node app.

        They only keep the node's status. Nothing is imported, accepted or charged here: the
        audit starts when a person opens the work item's PPAP tab, and is charged when that
        person confirms it. Events PPAP caused itself (source ``openapi``) are kept the same way.
        Meego expects a reply within one second, so nothing here calls out.
        """
        plugin_id, token = settings.meego_ai_node_plugin_id.strip(), settings.meego_ai_node_token.strip()
        if not plugin_id or not token:
            return JSONResponse({"error": "meego_ai_node_disabled"}, status_code=409)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "invalid_event"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "invalid_event"}, status_code=400)
        expected = hashlib.sha256((plugin_id + str(body.get("request_time") or "") + token).encode()).hexdigest()
        if not hmac.compare_digest(expected, str(body.get("signature") or "")):
            return JSONResponse({"error": "invalid_signature"}, status_code=401)
        if body.get("source_plugin_id") not in (None, "", plugin_id):
            return JSONResponse({"error": "invalid_event"}, status_code=400)

        def obj(value) -> dict:
            return value if isinstance(value, dict) else {}

        data = obj(body.get("data"))
        change, node = obj(data.get("change_ai_node_info")), obj(data.get("ai_node_info"))
        items = data.get("work_item_info")
        first = obj(items[0]) if isinstance(items, list) and items else {}
        event_type, after = data.get("event_type"), str(obj(change.get("after")).get("status") or "")
        emit(
            "meego_ai_node_event",
            event_type=event_type,
            source=body.get("source"),
            project_key=data.get("project_key"),
            work_item_id=first.get("work_item_id"),
            state_key=node.get("state_key"),
            node_state=node.get("node_state"),
            before=obj(change.get("before")).get("status"),
            after=after,
        )
        # 8001/8002 carry the new AI status; 8003 completes the node; 8005 removes it; a frozen node (8006)
        # keeps its last status. A rollback (8004) brings the flow back to the node while Meego leaves its AI
        # status at done, so the node is recorded as waiting on PPAP again; completing it later still reads
        # Meego's own state first.
        fixed = {8003: "completed", 8004: "running", 8005: "removed"}
        status = (fixed.get(event_type) if isinstance(event_type, int) else None) or after or str(obj(node.get("ai_info")).get("status") or "")
        if event_type == 8006 or status not in {"idle", "running", "done", "stopped", "completed", "removed"}:
            return JSONResponse({})
        state_key = str(node.get("state_key") or "")
        if not state_key:
            # A removed node may arrive without its node key; there is nothing of ours to update.
            return JSONResponse({})
        try:
            item = work_item(str(data.get("project_key") or ""), str(data.get("work_item_type_key") or first.get("work_item_type_key") or ""), str(first.get("work_item_id") or ""))
            if len(state_key) > 128:
                raise ValueError("invalid_event")
        except ValueError:
            return JSONResponse({"error": "invalid_event"}, status_code=400)
        # PPAP completes nodes only through the open API; a completion from anywhere else is a person
        # finishing the node in Feishu Project, past PPAP. It cannot be stopped, so it is recorded.
        outside = event_type == 8003 and body.get("source") != "openapi"
        await asyncio.to_thread(meego.record_ai_node, item, state_key, status, outside=outside)
        return JSONResponse({})

    def round_context(round_id: str, request: Request, *, modify: bool = True, browser: bool = False, shared: bool = False):
        """The caller, finished task and its exact work item.

        A round from a work item follows the work item and the enterprise (#388): writing it back (``shared``) is open
        to any person of the enterprise, since the server writes it anyway; releasing stays with the round's creator.
        A member acting with the Feishu Project identity alone does neither.
        """
        if browser:
            session = browser_session(request)
            if isinstance(session, JSONResponse):
                return session
            binding = None
        else:
            session, binding, denied = host(request)
            if denied:
                return denied
        if denied := object_denied(store, session.principal, round_id, modify=modify and not shared):
            return denied
        if modify and session.principal.provider == PROVIDER_MEEGO:
            return JSONResponse({"error": "access_denied"}, status_code=403)
        round_body = store.get_round(round_id)
        if round_body is None:
            return JSONResponse({"error": "access_denied"}, status_code=403)
        target = store.round_writeback(round_id) or {}
        if target.get("provider") != "meego" or target.get("object_kind") != "work_item" or not round_body.get("source_draft_id"):
            return JSONResponse({"error": "writeback_target_missing"}, status_code=404 if browser else 409)
        try:
            item = WorkItemRef.parse(str(target.get("object_ref") or ""))
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        if browser:
            access = browser_work_item(session, item)
            if isinstance(access, JSONResponse):
                return access
            binding, _ = access
        elif binding is not None:
            try:
                require_project(binding, item.project_key)
                if binding.get("project_keys"):
                    client_of(binding["plugin_id"]).work_item_files(binding["user_key"], item)
            except MeegoError as exc:
                return meego_failure(exc)
        try:
            # Both clients write the same frozen conclusion displayed by the Web task.
            task = store.get_audit_task(session.principal, str(round_body["source_draft_id"]))
        except KeyError:
            return JSONResponse({"error": "access_denied"}, status_code=403)
        if str(task.get("round_id") or "") != str(round_body["id"]):
            return JSONResponse({"error": "writeback_target_missing"}, status_code=404 if browser else 409)
        try:
            summary(task, web_base)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        return session, binding, str(round_body["id"]), task, item

    @app.get("/integrations/meego/rounds/{round_id}/writeback", include_in_schema=False)
    def meego_writeback_receipt(round_id: str, request: Request) -> JSONResponse:
        return read_writeback_receipt(round_id, request, browser=False)

    @app.get("/integrations/meego/rounds/{round_id}/web-writeback", include_in_schema=False)
    def meego_web_writeback_receipt(round_id: str, request: Request) -> JSONResponse:
        return read_writeback_receipt(round_id, request, browser=True)

    def read_writeback_receipt(round_id: str, request: Request, *, browser: bool) -> JSONResponse:
        """Read the three destinations without resending a write or advancing a node."""
        context = round_context(round_id, request, modify=False, browser=browser)
        if isinstance(context, JSONResponse):
            return context
        session, binding, identity, task, item = context
        client, user_key = client_of(binding["plugin_id"]), binding["user_key"]
        if not browser:
            try:
                client.work_item_files(user_key, item)
            except MeegoError as exc:
                return meego_failure(exc)

        comment = "unknown"
        try:
            comment = "present" if any(marker(identity) in text for text in client.comment_texts(user_key, item)) else "not_observed"
        except MeegoError:
            pass  # A failed read is not proof that the comment is absent.

        field = "unknown"
        try:
            found = client.conclusion_field(user_key, item)
            option = conclusion_option(found[1], task["conclusion"]) if found else None
            if found and option:
                field = "matches" if client.field_option(user_key, item, found[0]) == option[1] else "different_or_empty"
            else:
                field = "not_configured"
        except MeegoError:
            pass

        rows = [row for row in task.get("files") or [] if row.get("selection") == "selected" and row.get("audit")]
        reports: dict = {"state": "unknown", "found": None, "total": len(rows)}
        try:
            field_key = client.report_field(user_key, item)
            if field_key is None:
                reports["state"] = "not_configured"
            else:
                filenames = [row["file"]["original_filename"] for row in rows]
                start = task.get("round_started_at")
                names = report_names(filenames, start, identity)
                present = client.field_file_names(user_key, item, field_key)
                legacy = legacy_report_names(filenames, start)
                unattributed = any(name not in present and old in present for name, old in zip(names, legacy))
                reports.update(state="legacy_unattributed" if unattributed else "observed", found=sum(name in present for name in names))
        except (MeegoError, KeyError, ValueError):
            pass
        receipt = {"round_id": identity, "comment": comment, "field": field, "reports": reports}
        if browser:
            receipt["work_item_url"] = work_item_url(settings, item)
            latest = is_latest(session.principal, item, task)
            receipt["can_write"] = latest and session.principal.provider != PROVIDER_MEEGO
            released = meego.round_release(session.principal.tenant_id, identity) is not None
            receipt["node_pending"] = read_node_pending(user_key, item) if latest and node_completion_block(task, released) is None else False
        return JSONResponse(receipt, headers={"Cache-Control": "private, no-store"})

    @contextmanager
    def item_lock(item: WorkItemRef):
        """One writer per work item: writeback and release both change what the work item shows."""
        lock_key = "meego-writeback:" + item.object_ref()
        with store._conn() as guard:
            row = guard.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", (lock_key,)).fetchone()
            locked = bool(row and row[0])
            try:
                yield locked
            finally:
                if locked:
                    guard.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (lock_key,))

    @app.post("/integrations/meego/rounds/{round_id}/writeback", include_in_schema=False)
    def meego_writeback(round_id: str, request: Request) -> JSONResponse:
        return writeback_round(round_id, request, browser=False)

    @app.post("/integrations/meego/rounds/{round_id}/web-writeback", include_in_schema=False)
    def meego_web_writeback(round_id: str, request: Request) -> JSONResponse:
        return writeback_round(round_id, request, browser=True)

    def writeback_round(round_id: str, request: Request, *, browser: bool) -> JSONResponse:
        """Write the round to its work item: comment, conclusion field, reports and the waiting PPAP node.

        Only the work item's latest finished round speaks for it, so an older round is never written,
        whoever started it.
        """
        context = round_context(round_id, request, browser=browser, shared=True)
        if isinstance(context, JSONResponse):
            return context
        session, binding, round_id, task, item = context
        lines = summary(task, web_base)
        link = task_link(web_base, str(task["id"]))
        released = meego.round_release(session.principal.tenant_id, round_id) is not None
        with item_lock(item) as locked:
            if not locked:
                return JSONResponse({"error": "writeback_in_progress"}, status_code=409)
            if not is_latest(session.principal, item, task):
                return JSONResponse({"error": "writeback_older_round"}, status_code=409)
            client = client_of(binding["plugin_id"])
            try:
                state = write_comment(client, binding["user_key"], item, lines, marker(round_id))
                if isinstance(state, JSONResponse):
                    return state
                field = write_field(client, binding["user_key"], item, task)
                reports = write_reports(client, session.principal, binding["user_key"], item, task)
                node = complete_ai_nodes(binding["user_key"], item, task, released=released)
            except MeegoError as exc:
                return meego_failure(exc)
        return JSONResponse({"state": state, "field": field, "reports": reports, "node": node, "round_id": round_id, "link": link})

    def write_round_back(job: dict) -> dict:
        """The server writes a finished round to its work item: comment, conclusion field and reports (#388).

        Feishu Project takes a write only in a person's name and judges that person's rights itself, so each of the
        round's writers is tried in order until one can write all of it. The PPAP node is never completed here:
        whoever may complete it in Feishu Project does so by the conclusion.
        """
        round_id = job["round_id"]
        plan = meego_writebacks.plan(store, job["tenant_id"], round_id, job.get("preferred"))
        try:
            item = WorkItemRef.parse(job["object_ref"])
        except ValueError:
            plan = None
        if plan is None:
            return {"state": "not_writable", "reason": "writeback_target_missing"}
        if not any(space.project_key == item.project_key for spaces in settings.meego_configuration_installations.values() for space in spaces):
            # Registering an installation is what lets the server write in its space; elsewhere a person writes the round back.
            return {"state": "not_writable", "reason": "installation_not_registered"}
        note = "由 PPAP 写回。" + (
            f"提交人：{plan['submitter'] or '（未显示姓名）'}；批准人：{plan['approver'] or '（未显示姓名）'}。"
            if plan["approver"] is not None
            else f"发起人：{plan['submitter'] or '（未显示姓名）'}。"
        )
        outcome: dict = {"state": "waiting_writer", "reason": "no_writer"}
        for writer in plan["writers"]:
            principal, plugin_id, user_key = writer["principal"], writer["plugin_id"], writer["user_key"]
            spaces = registered_spaces(plugin_id)
            if not settings.meego_plugin_secret_for(plugin_id) or (spaces and not any(space.project_key == item.project_key for space in spaces)):
                continue
            try:
                task = store.get_audit_task(principal, plan["task_id"])
                if str(task.get("round_id") or "") != round_id:
                    return {"state": "not_writable", "reason": "writeback_target_missing"}
                lines = [*summary(task, web_base), note]
            except ValueError as exc:
                # Unfinished or with technical errors: there is no conclusion to write.
                return {"state": "not_writable", "reason": str(exc) or "round_incomplete"}
            except KeyError:
                continue
            who = {"written_as": principal.user_id, "user_key": user_key, "plugin_id": plugin_id}
            with item_lock(item) as locked:
                if not locked:
                    return {"state": "retry", "reason": "writeback_in_progress"}
                if not is_latest(principal, item, task):
                    # Only the work item's latest finished round speaks for it.
                    return {"state": "not_writable", "reason": "writeback_older_round"}
                client = client_of(plugin_id)
                try:
                    comment = write_comment(client, user_key, item, lines, marker(round_id))
                    if isinstance(comment, JSONResponse):
                        return {"state": "unknown", "reason": "meego_writeback_unknown", **who}
                    field = write_field(client, user_key, item, task)
                    reports = write_reports(client, principal, user_key, item, task)
                except MeegoError as exc:
                    if exc.unknown:
                        return {"state": "unknown", "reason": exc.code, **who}
                    # This person cannot write here; Feishu Project decides that, the next one is tried.
                    emit("meego_server_writeback_refused", level=logging.WARNING, code=exc.code)
                    continue
            wrote = {**who, "comment": comment, "field": field, "reports": reports}
            if field == "unknown" or reports["state"] == "unknown":
                return {"state": "unknown", "reason": "meego_writeback_unknown", **wrote}
            if field == "failed" or reports["state"] == "failed":
                # The comment stands; what this person could not write is left to the next.
                outcome = {"state": "waiting_writer", "reason": "partly_written", "partial": True, **wrote}
                continue
            return {"state": "written", "reason": None, **wrote}
        return outcome

    @app.post("/integrations/meego/rounds/{round_id}/release", include_in_schema=False)
    def meego_release(round_id: str, body: dict, request: Request) -> JSONResponse:
        """A person lets the flow pass the PPAP node although the latest round did not conform.

        The round's conclusion stays as the machine found it; the release is its own record and its
        own comment. Only the round's creator may release, only the work item's latest round,
        and only while a PPAP node waits on it.
        """
        reason = str(body.get("reason") or "").strip()
        if not reason or len(reason) > 500:
            return JSONResponse({"error": "invalid_release"}, status_code=400)
        context = round_context(round_id, request)
        if isinstance(context, JSONResponse):
            return context
        session, binding, round_id, task, item = context
        if task["conclusion"] not in CONCLUSION_LABEL:
            # A round with technical errors (or unfinished) has no conclusion to release; it is re-audited.
            return JSONResponse({"error": "release_round_incomplete"}, status_code=409)
        if task["conclusion"] == "PASS" and not task["objection"]:
            return JSONResponse({"error": "release_not_needed"}, status_code=409)
        if not is_latest(session.principal, item, task):
            return JSONResponse({"error": "release_older_round"}, status_code=409)
        # A repeated request finishes the first release (its comment, its node) instead of failing.
        repeated = meego.round_release(session.principal.tenant_id, round_id) is not None
        if not repeated and not any(row["status"] in {"running", "done"} for row in meego.ai_nodes(item)):
            return JSONResponse({"error": "release_no_waiting_node"}, status_code=409)
        if not settings.meego_ai_node_enabled():
            return JSONResponse({"error": "meego_ai_node_disabled"}, status_code=409)
        with item_lock(item) as locked:
            if not locked:
                return JSONResponse({"error": "writeback_in_progress"}, status_code=409)
            release = meego.release_round(session.principal, round_id, item, reason)
            lines = [
                f"PPAP 人工放行（{release_marker(round_id)}）",
                f"放行人：{release['released_by_name'] or '（未显示姓名）'}",
                f"理由：{release['reason']}",
                "审核结论为“符合”，复核人有异议，由人工放行。" if task["conclusion"] == "PASS" else f"审核结论保持为“{CONCLUSION_LABEL[task['conclusion']]}”，未改为“符合”。",
                "查看详情：" + task_link(web_base, str(task["id"])),
            ]
            try:
                state = write_comment(client_of(binding["plugin_id"]), binding["user_key"], item, lines, release_marker(round_id))
                if isinstance(state, JSONResponse):
                    return state
                node = complete_ai_nodes(binding["user_key"], item, task, released=True)
            except MeegoError as exc:
                return meego_failure(exc)
        released_at = release["created_at"].isoformat() if release.get("created_at") else None
        return JSONResponse({"state": state, "node": node, "release": {"by": release["released_by_name"], "reason": release["reason"], "at": released_at}})

    def release_marker(round_id: str) -> str:
        # Distinct from the writeback marker, so a release comment never reads as the round's own writeback.
        return f"放行记录 {round_id}"

    def item_tasks(principal, item: WorkItemRef) -> list[dict]:
        """Compatibility view for older installed plugins; new readers use summary or history."""
        target = {"provider": "meego", "object_kind": "work_item", "object_ref": item.object_ref()}
        return sorted(store.list_audit_tasks(principal, 50, 0, target=target), key=lambda t: t["created_at"], reverse=True)

    def is_latest(principal, item: WorkItemRef, task: dict) -> bool:
        """Only the work item's latest finished round speaks for it, whoever started it."""
        latest = latest_completed(store.list_audit_tasks(principal, 2, 0, target=item_target(item), projection="item_head"))
        return latest is not None and latest["id"] == task["id"]

    def waiting_ai_nodes(item: WorkItemRef) -> list[str]:
        return [row["state_key"] for row in meego.ai_nodes(item) if row["status"] in {"running", "done"}]

    def node_completion_block(task: dict, released: bool) -> str | None:
        # Both writers and their Web readback use the current result and separate
        # human release. A conforming result with an objection does not pass by itself.
        if task["conclusion"] != "PASS" and not released:
            return "not_passed"
        if not released and task["objection"]:
            return "review_objection"
        if not settings.meego_ai_node_enabled():
            return "not_configured"
        return None

    def read_node_pending(user_key: str, item: WorkItemRef) -> bool | None:
        pending: bool | None = False
        for key in waiting_ai_nodes(item):
            try:
                flow, status = ai_client.ai_node_state(user_key, item, key)
            except MeegoError:
                pending = None
                continue
            if flow != "PASSED" and status in {"running", "done"}:
                return True
            if not flow and not status:
                pending = None
        return pending

    def complete_ai_nodes(user_key: str, item: WorkItemRef, task: dict, *, released: bool = False) -> str:
        """Complete the work item's waiting PPAP AI nodes once its latest round conforms, or a person released it.

        Each step reads the node first, so a step that already landed is not sent again.
        """
        waiting = waiting_ai_nodes(item)
        if not waiting:
            return "none"
        if blocked := node_completion_block(task, released):
            return blocked
        outcomes = {complete_ai_node(user_key, item, key) for key in waiting}
        return next((state for state in ("unknown", "failed") if state in outcomes), "completed")

    def complete_ai_node(user_key: str, item: WorkItemRef, state_key: str) -> str:
        try:
            node_state, status = ai_client.ai_node_state(user_key, item, state_key)
            if node_state != "PASSED":
                if status == "running":
                    try:
                        ai_client.ai_node_done(user_key, item, state_key)
                    except MeegoError as exc:
                        if not exc.unknown:
                            raise
                    node_state, status = ai_client.ai_node_state(user_key, item, state_key)
                if status != "done":
                    # Stopped by a person, or no longer this app's node: leave it to them.
                    emit("meego_ai_node_not_completed", level=logging.WARNING, status=status, node_state=node_state)
                    return "failed"
                try:
                    ai_client.ai_node_complete(user_key, item, state_key)
                except MeegoError as exc:
                    if not exc.unknown or ai_client.ai_node_state(user_key, item, state_key)[0] != "PASSED":
                        return "unknown" if exc.unknown else "failed"
        except MeegoError as exc:
            emit("meego_ai_node_complete_failed", level=logging.WARNING, code=exc.code)
            return "failed"
        meego.record_ai_node(item, state_key, "completed")
        return "completed"

    def write_comment(client: MeegoClient, user_key: str, item: WorkItemRef, lines: list[str], mark: str):
        # Read before writing: an earlier attempt may already have landed.
        if any(mark in text for text in client.comment_texts(user_key, item)):
            return "already_written"
        try:
            client.add_comment(user_key, item, lines)
        except MeegoError as exc:
            if not exc.unknown:
                raise
            # Unknown outcome: read back once, never write blindly again.
            if any(mark in text for text in client.comment_texts(user_key, item)):
                return "written"
            return JSONResponse({"error": "meego_writeback_unknown"}, status_code=502)
        return "written"

    def write_reports(client: MeegoClient, principal, user_key: str, item: WorkItemRef, task: dict) -> dict:
        """Append each audited file's report PDF to the space's report field, once per round.

        Names carry the exact round and frozen file position, not just the time. Re-audits and
        explicit writeback of historical rounds append rather than replace old untagged attachments.
        An upload with an unknown outcome is read back once, never resent blindly.
        """
        rows = [row for row in task.get("files") or [] if row.get("selection") == "selected" and row.get("audit")]
        try:
            field_key = client.report_field(user_key, item)
            if field_key is None:
                return {"state": "not_configured", "written": 0, "total": len(rows)}
            present = client.field_file_names(user_key, item, field_key)
            names = report_names([str(row["file"]["original_filename"]) for row in rows], task.get("round_started_at"), task["round_id"])
            written = pending = 0
            for row, name in zip(rows, names):
                audit, report = row["audit"], row["audit"].get("report") or {}
                artifact = report.get("artifact") or {}
                if report.get("state") != "ready" or not report.get("report_id") or not artifact.get("artifact_id"):
                    pending += 1
                    continue
                if name in present:
                    written += 1
                    continue
                reference = {"task_id": task["id"], "report_id": report["report_id"], "round_id": audit["round_id"], "file_version_id": row["file"]["id"], "result_attempt": audit["result_attempt"]}
                _, content = store.audit_report_pdf(principal, reference, artifact["artifact_id"])
                try:
                    client.upload_file(user_key, item, field_key, name, content, "application/pdf")
                except MeegoError as exc:
                    if not exc.unknown or name not in client.field_file_names(user_key, item, field_key):
                        return {"state": "unknown" if exc.unknown else "failed", "written": written, "total": len(rows)}
                written += 1
            return {"state": "pending" if pending else "written", "written": written, "total": len(rows)}
        except (MeegoError, KeyError, ValueError, ObjectMissing) as exc:
            # The comment already landed; a report that cannot be attached does not undo it.
            emit("meego_report_writeback_failed", level=logging.WARNING, code=getattr(exc, "code", type(exc).__name__))
            return {"state": "failed", "written": 0, "total": len(rows)}

    def write_field(client: MeegoClient, user_key: str, item: WorkItemRef, task: dict) -> str:
        """Set the work item's conclusion field when the space has one; flow conditions and views read it.

        The field holds the latest round's own overall conclusion; writeback already refused older rounds.
        """
        try:
            found = client.conclusion_field(user_key, item)
            if found is None:
                return "not_configured"
            field_key, options = found
            chosen = conclusion_option(options, task["conclusion"])
            if not chosen:
                return "not_configured"
            label, option = chosen
            if client.field_option(user_key, item, field_key) == option:
                return "unchanged"
            try:
                client.set_field(user_key, item, field_key, option, label)
            except MeegoError as exc:
                if not exc.unknown:
                    raise
                # Setting a value is idempotent, but an unknown result is still read back, not resent.
                return "written" if client.field_option(user_key, item, field_key) == option else "unknown"
            return "written"
        except MeegoError as exc:
            # The comment already landed; a field the person cannot edit does not undo it.
            emit("meego_field_writeback_failed", level=logging.WARNING, code=exc.code)
            return "failed"

    return check_materials, validate_host_session, submission_gate, write_round_back
