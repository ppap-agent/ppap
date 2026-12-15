"""Native node data needed for an audit. Feishu owns the workflow and the field values."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping

from product.meego import MeegoClient, MeegoError, WorkItemRef
from product.meego_fields import active_options


def output_keys(outputs: Mapping) -> set[str]:
    return {outputs["conclusion"]["field_key"], outputs["opinion"], outputs["checks"], *outputs["feedback"].values()}


def transition_inputs(client: MeegoClient, user_key: str, item: WorkItemRef, node_id: str) -> dict:
    data = client._post(
        "/open_api/work_item/transition_required_info/get",
        {"project_key": item.project_key, "work_item_type_key": item.work_item_type_key, "work_item_id": int(item.work_item_id), "state_key": node_id},
        user_key,
        "work_item",
    ).get("data")
    if not isinstance(data, dict):
        raise MeegoError("meego_work_item_failed")
    return data


def _required(data: dict, user_key: str, outputs: Mapping, visible: dict, catalog: dict) -> tuple[list[str], bool]:
    """Only native inputs matter here. A missing audit output cannot prevent the first audit."""
    missing: dict[str, str] = {}
    unknown = False
    excluded = output_keys(outputs)
    for group, identity in (("form_items", "key"), ("node_fields", "field_key")):
        rows = data.get(group) or []
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise MeegoError("meego_work_item_failed")
        for row in rows:
            if group == "form_items" and row.get("class") != "field":
                continue
            key, owners = row.get(identity), row.get("not_finished_owner")
            if row.get("finished") is True or (isinstance(key, str) and key in excluded):
                continue
            if owners and isinstance(owners, list) and user_key not in owners:
                continue
            if row.get("finished") is not False or not isinstance(key, str) or key not in visible or not catalog.get(key, {}).get("field_name") or (owners and not isinstance(owners, list)):
                unknown = True
                continue
            missing[key] = catalog[key]["field_name"]
    return list(missing.values()), unknown


def part_class(policy: Mapping, row: dict, definitions: Iterable[dict] | None = None) -> str | None:
    """Match only the configured upstream option. A retired option no longer identifies a class."""
    key = policy["class_field"]
    value = next((f.get("field_value") for f in row["fields"] if isinstance(f, dict) and f.get("field_key") == key), None)
    option = value.get("value") if isinstance(value, dict) else value
    if definitions is not None:
        field = next((f for f in definitions if f.get("field_key") == key and not f.get("is_obsoleted")), {})
        if option not in active_options(field).values():
            return None
    return next((name for name, assigned in policy["class_options"].items() if assigned == option), None)


def node_inputs(client: MeegoClient, user_key: str, item: WorkItemRef, settings: Mapping, row: dict, listed: dict, *, required: bool, requirements: dict | None = None) -> dict:
    """Resolve the current node under one identity. Keep only a digest of business inputs in the audit contract."""
    scope = settings["scope"]
    if scope["kind"] != "node":
        return dict(scope)
    catalog = listed.pop("catalog")
    visible = listed.pop("node_fields")
    outputs = settings["outputs"]
    policy = outputs.get("handoff")
    watch = set(visible) - output_keys(outputs)
    fields = {f.get("field_key"): f.get("field_value") for f in row["fields"] if isinstance(f, dict)}
    if policy:
        key = policy["class_field"]
        listed["part_class"] = part_class(policy, row, catalog.values())
        roles = fields.get("role_owners")
        listed["reviewer"] = isinstance(roles, list) and any(
            isinstance(role, dict) and role.get("role") == policy["sqe_role"] and isinstance(role.get("owners"), list) and user_key in role["owners"] for role in roles
        )
        keys = policy["basis_fields"]
        watch.update([key, *keys])
        if any(k not in fields or k not in catalog for k in keys) or fields.get(keys[0]) in (None, ""):
            listed["audit_fields_available"] = False
            listed["basis_unavailable"] = True
        else:
            values = {k: fields[k] for k in keys}
            digest = hashlib.sha256(json.dumps([policy, values], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            scope = {**scope, "basis_digest": digest}
    listed["watch_fields"] = [{"key": k, "type": entry["field_type_key"]} for k, entry in catalog.items() if k in watch]
    if required:
        try:
            if requirements is None:
                requirements = transition_inputs(client, user_key, item, scope["node_id"])
            listed["required_missing"], listed["required_unknown"] = _required(requirements, user_key, outputs, visible, catalog)
        except MeegoError:
            listed["required_unknown"] = True
    return dict(scope)


def completion(policy: dict | None, listed: dict, opinion: dict | None, *, changed: bool = False, processing: bool = False) -> dict | None:
    """This condition is additional to Feishu's own transition checks. It never completes a node."""
    if not policy:
        return None
    grade = listed.get("part_class")
    if grade in ("A", "B"):
        return {"state": "unchanged", "message": f"{grade} 类零件，按飞书项目原流程递交。"}
    if grade != "C":
        return {"state": "unknown", "message": "无法确认零件分级，未应用 C 类限制。请核对上游分级，按原流程办理。"}
    if listed.get("required_unknown") or listed.get("required_missing") or not listed["audit_fields_available"]:
        reason = "请先确认本节点必填资料和审核依据。"
    elif changed:
        reason = "无法确认当前资料的有效结论，请核对资料并重新审核。"
    elif processing:
        reason = "请等待本轮审核完成。"
    elif not opinion or opinion["conclusion"] == "INCOMPLETE":
        reason = "尚无有效审核结论，请完成本轮审核。"
    elif opinion["conclusion"] == "NG":
        reason = "本轮不符合，请按意见整改后重审。"
    elif opinion["counts"]["customer"] or opinion["counts"]["technical"] or opinion["conclusion"] != "PASS":
        reason = "请由本工作项的 SQE 复核待核实项。"
    else:
        return {"state": "eligible", "message": "C 类零件审核符合。递交仍须满足飞书项目的完成条件。"}
    return {"state": "blocked", "message": "C 类零件暂不能递交。" + reason}
