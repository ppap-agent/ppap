"""Read-only check for the Feishu Project FinishNode interception event (2001).

The host can proceed on a callback timeout. Deployment also requires a protected
native completion condition and a lock on the approved inputs.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

from product.identity import PROVIDER_FEISHU
from product.meego import MeegoError, work_item
from product.meego_node import completion, node_inputs, part_class, transition_inputs
from product.meego_writeback import basis_key
from product.store import meego_submissions as submissions
from product.store import meego_writebacks as writes
from product.store.meego_approvals import Space

# Feishu stops waiting after one second. Never allow a stalled read to consume the response budget.
_READS = ThreadPoolExecutor(max_workers=12, thread_name_prefix="meego-finish")


def _reply(message: str = "") -> dict:
    if not message:
        return {"need_intercept": False}
    return {"need_intercept": True, "msg": {"zh": message, "en": "Check the current PPAP audit before completing this node."}, "intercept_options": {"disable_show_plugin": True}}


def check_completion(store, client, installation, data: dict, *, deadline: float) -> dict:
    """Never cache a completion decision by event key. It is reused across edits and repeated attempts."""
    holder, node = data.get("user_info"), data.get("node_info")
    changed = node.get("update_nodes") if isinstance(node, dict) else None
    entries = data.get("work_item_info")
    user = holder.get("user_key") if isinstance(holder, dict) else None
    unknown = "当前无法确认递交条件，请刷新后重试。"
    if not isinstance(user, str) or not user or not isinstance(entries, list) or not entries or not isinstance(changed, list) or not changed:
        return _reply(unknown)
    with store._conn() as conn:
        for entry in entries:
            if not isinstance(entry, dict):
                return _reply(unknown)
            if time.monotonic() >= deadline:
                # No further class can be established within the host deadline.
                break
            kind = entry.get("work_item_type_key") or data.get("work_item_type_key")
            if not isinstance(kind, str) or not installation.allows_type(kind):
                continue
            scopes = conn.execute(
                """SELECT cfg.tenant_id::text,cfg.template_id,cfg.node_id FROM product.meego_space_settings cfg
                   JOIN product.tenants t ON t.id=cfg.tenant_id AND t.provider=%s AND t.external_key=%s
                   WHERE cfg.plugin_id=%s AND cfg.meego_tenant_key=%s AND cfg.project_key=%s AND cfg.work_item_type_key=%s
                     AND cfg.enabled AND cfg.outputs ? 'handoff' AND cfg.node_id=ANY(%s::text[])""",
                (PROVIDER_FEISHU, installation.ppap_tenant_key, client.plugin_id, installation.meego_tenant_key, installation.project_key, kind, [k for k in changed if isinstance(k, str)]),
            ).fetchall()
            if not scopes:
                continue
            try:
                item = work_item(installation.project_key, kind, str(entry.get("work_item_id") or ""))
            except ValueError:
                return _reply(unknown)
            space = Space(scopes[0][0], client.plugin_id, installation.meego_tenant_key, item.project_key)
            node_ids = {row[2] for row in scopes}
            # Overlap platform reads within the callback budget, but only C parts depend on the form.
            current = _READS.submit(client.work_item_row, user, item, workflow=True)
            fields = _READS.submit(client.field_catalog, user, item.project_key, kind)
            node_id = node_ids.pop() if len(node_ids) == 1 else None
            inputs = _READS.submit(transition_inputs, client, user, item, node_id) if node_id else None
            try:
                try:
                    row = current.result(timeout=max(0, deadline - time.monotonic()))
                except (MeegoError, TimeoutError):
                    continue
                if not row.get("template_id"):
                    continue
                config = submissions.space_settings(store, space, kind, str(row["template_id"]))
                if not config or config["scope"].get("node_id") not in changed or not config["outputs"].get("handoff"):
                    continue
                policy = config["outputs"]["handoff"]
                if part_class(policy, row) != "C":
                    continue
                if inputs is None or node_id != config["scope"]["node_id"]:
                    if inputs is not None:
                        inputs.cancel()
                    inputs = _READS.submit(transition_inputs, client, user, item, config["scope"]["node_id"])
                definitions = fields.result(timeout=max(0, deadline - time.monotonic()))
                if part_class(policy, row, definitions) != "C":
                    continue
                listed = client.work_item_files(user, item, submissions.bound_fields(config), scope=config["scope"], row=row, definitions_read=definitions)
                required = inputs.result(timeout=max(0, deadline - time.monotonic()))
                scope = node_inputs(client, user, item, config, row, listed, required=True, requirements=required)
            except (MeegoError, TimeoutError):
                return _reply(unknown)
            finally:
                current.cancel()
                fields.cancel()
                if inputs is not None:
                    inputs.cancel()
            ref = item.object_ref()
            latest = submissions.latest_round(conn, space.tenant_id, ref)
            opinion = None
            if latest and latest["execution"] == "completed" and listed["audit_fields_available"]:
                rid = str(latest["id"])
                kept = writes.kept_materials(conn, rid, tenant_id=space.tenant_id, space=space)
                if kept and not kept["voided"] and basis_key(kept["customer"], kept["materials"], kept["contract"]["scope"]) == basis_key(config["customer"], listed["files"], scope):
                    opinion = writes.stored_opinion(conn, rid)
            if not opinion:
                return _reply("C 类零件须先取得当前资料的整包符合结论。请查看 PPAP 审核。")
            decision = completion(policy, listed, opinion)
            if not decision or decision["state"] != "eligible":
                return _reply(decision["message"] if decision else unknown)
    return _reply()
