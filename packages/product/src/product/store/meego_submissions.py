"""Batch audit submissions and attachment settings for registered Feishu Project work items.

A submission freezes a customer standard and the files in the configured attachment fields. It prepares the
audit task as the submitter and waits for a points approval when needed. A new request may replace a preparation
or a waiting submission. A running audit must finish before another can be accepted. Repeating a request reads
its recorded state.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from product.customers import CUSTOMERS, find, input_type
from product.files import FileVersion
from product.identity import PROVIDER_MEEGO, Principal
from product.meego import MeegoClient, MeegoError, WorkItemRef, sources_visible
from product.meego_feedback import attachment_names, identify_originals
from product.meego_node import node_inputs, output_keys
from product.meego_writeback import basis_key
from product.store.meego_approvals import Space, close_other_drafts, in_flight, lock_space
from product.store.meego_writebacks import (
    RESULT,
    bound_of,
    conclusion_standing,
    jobs_of,
    kept_items,
    kept_materials,
    queue_settings_changed,
    stored_opinion,
    work_item_rounds,
)

KIND = "meego_submission"
# A submission still preparing after this long is ended: something it waits for is not coming.
PREPARATION_LIMIT = timedelta(hours=6)
# What a submission keeps of each file it read (``meego_submissions.materials``).
MATERIAL_KEYS = ("field_key", "field_name", "uid", "name", "type_code", "reference")

# What a person reads when a submission cannot be made or ends without its audit starting: what happened, and what to
# do or whom to ask.
REASONS = {
    "meego_contract_inactive": "当前没有生效的年度总包，请联系管理员确认。不会自动按次扣点。",
    "meego_contract_changed": "送审费用依据已变化，本次未受理。请核对后重新提交。",
    "node_input_missing": "请在节点表单补齐必填资料并保存。",
    "node_input_unknown": "暂时无法确认本节点的必填资料，请保存后刷新或联系空间管理员核对权限。",
    "basis_unavailable": "无法确认零件号或审核范围，请核对上游信息及读取权限。",
    "meego_space_not_configured": "请联系空间管理员为这类工作项配置 PPAP 审核。",
    "no_bound_fields": "空间管理员还没有选定从哪些栏读文件，请联系空间管理员。",
    "audit_fields_unavailable": "审核所需的附件栏当前不可用，请联系空间管理员核对附件栏映射。",
    "submission_changed": "审核申请或资料已变更。本次未提交，请刷新后重试。",
    "submission_not_accepted": "上次申请未受理，未计点。",
    "meego_evidence_unavailable": "当前账号无法核对这份意见所依据的全部资料。",
    "materials_empty": "要审的栏里还没有文件，请先上传文件。",
    "work_item_ended": "工作项已结束，不能再提交。",
    "work_item_audit_in_progress": "这个工作项正在审核，请等结果出来后再提交。",
    "submission_preparing": "上一次提交正在准备，请稍等片刻。",
    "meego_unreadable": "暂时读不到飞书项目，请稍后再点。",
    "points_insufficient": "企业的 PPAP 点数不足，这次没有开始审核，请联系空间管理员。",
    "attachment_unreadable": "有附件读不到，这次没有开始审核，请检查附件后重新提交。",
    "audit_current": "这组资料已审核。更新文件后可重新审核。",
    "no_auditable_files": "要审的栏里没有可以审核的文件，请检查文件后重新提交。",
    "file_not_auditable": "要审的栏里有一份文件不能审核，这次没有开始审核，也没有计点，请换一份能打开的文件后重新提交。",
    "file_in_two_fields": "同一份文件放进了两个栏，这次没有开始审核，也没有计点，请只在对的那个栏里留一份后重新提交。",
    "precheck_blocked": "预检没有通过，请按提示修改文件后重新提交。",
    "meego_access_denied": "提交人已不能查看这个工作项，请联系空间管理员。",
    "meego_unavailable": "暂时连不上飞书项目，请稍后重新提交。",
    "meego_material_changed": "提交后文件改过，请重新提交。",
    "meego_material_unavailable": "暂时读不到工作项里的文件，请稍后重新提交。",
    "intake_paused": "平台正在切换模型，暂停受理新的审核。本次未开始审核，未计点。请稍后重新提交。",
    "preparation_timeout": "准备时间过长，请重新提交。",
    "recognition_failed": "已收到文件，系统暂时无法完成资料识别。本次未开始审核，未计点。请稍后重新提交。",
    "declared_type_unavailable": "有一个栏对应的文件类型现在没有可用的规则，这次没有开始审核，请联系空间管理员。",
}
FALLBACK_REASON = "提交没有完成，请重新提交。"
# Reasons whose own sentence, kept with the submission, names the file (and the field) it is about: the person reads
# that sentence, not the general one above.
NAMED_REASONS = frozenset({"precheck_blocked", "attachment_unreadable", "file_not_auditable", "file_in_two_fields"})


def reason_for(code: str) -> str:
    return REASONS.get(code, FALLBACK_REASON)


# Space settings ----------------------------------------------------------------


class SettingsRefused(ValueError):
    """Space settings PPAP does not save. ``code`` is the error the route answers with and ``message`` what the
    administrator reads; ``status`` 400 for a body of another shape (``invalid_space_settings``), 409 for a choice that
    cannot stand (``customer_not_offered``, ``type_not_in_customer``, ``field_bound_twice``, ``field_not_attachment``)."""

    def __init__(self, code: str, message: str):
        super().__init__(code)
        self.code, self.message = code, message
        self.status = 400 if code == "invalid_space_settings" else 409


_INVALID = "设置的内容不完整，请刷新页面后重新保存。"
_GONE = "有一个选中的栏在飞书项目里找不到了，请刷新页面后重新选择。"


def offered_customers() -> list[dict]:
    return [
        {
            "code": customer.id,
            "name": customer.name,
            "types": [input_type(customer, code) for code in customer.type_set.types],
            "reference_kinds": [input_type(customer, code) for code in customer.references],
        }
        for customer in CUSTOMERS
        if customer.type_set
    ]


def _ordered(customer_id: str, rows: Sequence[Mapping]) -> list[dict]:
    """Bound fields in the order they are read and shown: the audited ones as the customer's type set lists their
    types, then those only compared against, kind by kind."""
    customer = find(customer_id)
    types = list(customer.type_set.types) if customer and customer.type_set else []
    kinds = list(customer.references) if customer else []

    def place(row: Mapping) -> tuple:
        order = kinds if row["reference"] else types
        return bool(row["reference"]), order.index(row["type_code"]) if row["type_code"] in order else len(order), row["type_code"], row["field_key"]

    return [{"field_key": row["field_key"], "type_code": row["type_code"], "reference": bool(row["reference"])} for row in sorted(rows, key=place)]


def _scope(template: str, node: str | None) -> dict:
    return {"kind": "node", "template_id": template, "node_id": node} if template else {"kind": "work_item"}


def _space_settings(conn, space: Space, type_key: str, template_id: str = "") -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """SELECT cfg.customer, cfg.node_id, cfg.revision, cfg.outputs, f.field_key, f.type_code, f.reference
               FROM product.meego_space_settings cfg
               LEFT JOIN product.meego_type_fields f
                 USING (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, template_id)
               WHERE cfg.tenant_id = %s AND cfg.plugin_id = %s AND cfg.meego_tenant_key = %s
                 AND cfg.project_key = %s AND cfg.work_item_type_key = %s AND cfg.template_id = %s AND cfg.enabled""",
            (*space.key, type_key, template_id),
        )
        rows = cur.fetchall()
    if not rows:
        return None
    cfg = rows[0]
    return {
        "customer": cfg["customer"],
        "scope": _scope(template_id, cfg["node_id"]),
        "revision": cfg["revision"],
        "outputs": cfg["outputs"],
        "type_fields": _ordered(cfg["customer"], [row for row in rows if row["field_key"] is not None]),
    }


def space_settings(product, space: Space, type_key: str, template_id: str = "") -> dict | None:
    """An exact lookup. Unknown templates never inherit work-item bindings."""
    with product._conn() as conn:
        return _space_settings(conn, space, type_key, template_id)


def bound_fields(settings: Mapping | None) -> dict[str, dict]:
    """The fields a space's settings bind, as ``MeegoClient.work_item_files`` takes them: ``{field_key: {"type_code",
    "reference"}}`` in the order they are read. Empty without settings."""
    return bound_of((settings or {}).get("type_fields") or [])


def configured_scopes(product, space: Space, type_key: str) -> list[dict]:
    with product._conn() as conn:
        rows = conn.execute(
            """SELECT template_id, node_id, customer, revision FROM product.meego_space_settings
               WHERE tenant_id = %s AND plugin_id = %s AND meego_tenant_key = %s AND project_key = %s AND work_item_type_key = %s
                 AND enabled ORDER BY template_id""",
            (*space.key, type_key),
        ).fetchall()
    return [{"scope": _scope(template, node), "customer": customer, "revision": revision} for template, node, customer, revision in rows]


def _identifier(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 200 and value.strip() == value and chr(0) not in value


def _check_outputs(outputs: object, fields: Sequence[Mapping], sources: set[str]) -> None:
    if not isinstance(outputs, dict) or (set(outputs) - {"handoff"}) != {"conclusion", "opinion", "checks", "feedback"}:
        raise SettingsRefused("invalid_space_settings", _INVALID)
    conclusion, feedback = outputs["conclusion"], outputs["feedback"]
    if not isinstance(conclusion, dict) or set(conclusion) != {"field_key", "options"} or not isinstance(feedback, dict):
        raise SettingsRefused("invalid_space_settings", _INVALID)
    options = conclusion["options"]
    if not isinstance(options, dict) or set(options) != {"PASS", "NG", "UNKNOWN"} or not all(_identifier(v) for v in options.values()):
        raise SettingsRefused("invalid_space_settings", "请为每种审核结论选择对应的选项。")
    if feedback.keys() - sources:
        raise SettingsRefused("invalid_feedback_source", "只能给已绑定的送审栏配置整改意见。")
    text = [outputs["opinion"], outputs["checks"], *feedback.values()]
    destinations = [conclusion["field_key"], *text]
    if not all(_identifier(key) for key in destinations):
        raise SettingsRefused("invalid_space_settings", "请选齐结果字段。")
    if len(set(destinations)) != len(destinations):
        raise SettingsRefused("field_bound_twice", "每个结果字段只能对应一种用途。")
    available = {field["field_key"]: field for field in fields}
    choice = available.get(conclusion["field_key"], {})
    if choice.get("type") != "select" or any(available.get(key, {}).get("type") != "multi_text" for key in text):
        raise SettingsRefused("invalid_output_field", "结果字段已停用、已删除或类型不符，请重新选择。")
    if len(set(options.values())) != 3 or set(options.values()) - {o["key"] for o in choice.get("options", [])}:
        raise SettingsRefused("invalid_conclusion_options", "请为三种审核结论分别选择不同的有效选项。")


def _check_handoff(outputs: dict, node: str | None, choices: Sequence[Mapping], basis_catalog: Sequence[Mapping]) -> None:
    if "handoff" not in outputs:
        return
    policy = outputs["handoff"]
    if not node or not isinstance(policy, dict) or set(policy) != {"class_field", "class_options", "basis_fields", "sqe_role"}:
        raise SettingsRefused("invalid_space_settings", "请在递交节点配置分级和复核角色。")
    key, options, inputs = policy["class_field"], policy["class_options"], policy["basis_fields"]
    if not _identifier(key) or not _identifier(policy["sqe_role"]) or key in output_keys(outputs):
        raise SettingsRefused("invalid_space_settings", "请独立指定上游分级字段和工作项复核角色。")
    available = {o["key"] for f in choices if f["field_key"] == key and f["type"] == "select" for o in f["options"]}
    if not isinstance(options, dict) or set(options) != {"A", "B", "C"} or not all(_identifier(v) for v in options.values()) or len(set(options.values())) != 3 or set(options.values()) - available:
        raise SettingsRefused("invalid_space_settings", "请给三种分级分别绑定不同的有效选项。")
    allowed = {f["key"] for f in basis_catalog} - output_keys(outputs) - {key}
    if not isinstance(inputs, list) or not inputs or not all(_identifier(v) and v in allowed for v in inputs) or len(inputs) != len(set(inputs)):
        raise SettingsRefused("invalid_space_settings", "请选择零件号和影响审核范围的字段，不能重复使用分级或输出字段。")


def _checked_settings(settings: object, catalog: Sequence[Mapping], output_catalog: Sequence[Mapping]) -> tuple[str, list[dict], dict]:
    """Accept only native fields inside the selected form and explicit, usable destinations."""
    if not isinstance(settings, dict) or set(settings) != {"customer", "type_fields", "outputs"} or not isinstance(settings["type_fields"], list):
        raise SettingsRefused("invalid_space_settings", _INVALID)
    customer = find(settings["customer"]) if isinstance(settings["customer"], str) else None
    if customer is None or customer.type_set is None:
        raise SettingsRefused("customer_not_offered", "所选审核标准不可用，请重新选择。")
    known = {field["field_key"]: field for field in catalog if field.get("type") == "attachment"}
    rows = settings["type_fields"]
    sources: set[str] = set()
    audited: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"field_key", "type_code", "reference"} or type(row["reference"]) is not bool:
            raise SettingsRefused("invalid_space_settings", _INVALID)
        key, code = row["field_key"], row["type_code"]
        if not _identifier(key) or not _identifier(code):
            raise SettingsRefused("invalid_space_settings", _INVALID)
        if key not in known:
            raise SettingsRefused("field_not_attachment", _GONE)
        if key in sources:
            raise SettingsRefused("field_bound_twice", f"「{known[key].get('name') or key}」选了不止一次，一个附件栏只能对应一种用途。")
        sources.add(key)
        if code not in (customer.references if row["reference"] else customer.type_set.types):
            raise SettingsRefused("type_not_in_customer", f"{customer.name}不支持所选资料用途，请重新选择。")
        if not row["reference"]:
            if code in audited:
                raise SettingsRefused("invalid_space_settings", f"「{input_type(customer, code)['name']}」只能选一个附件栏。")
            audited[code] = key
    if not audited:
        raise SettingsRefused("invalid_space_settings", "请至少选择一个送审栏。")
    _check_outputs(settings["outputs"], output_catalog, set(audited.values()))
    return customer.id, rows, settings["outputs"]


def save_space_settings(
    product,
    principal: Principal,
    space: Space,
    type_key: str,
    settings: object,
    catalog: Sequence[Mapping],
    output_catalog: Sequence[Mapping],
    *,
    scope: dict,
    expected_revision: int,
    confirm_delivery: bool = False,
    basis_catalog: Sequence[Mapping] = (),
) -> dict | None:
    """Serialize scope changes, revision checks and the delivery recheck in one transaction."""
    if principal.provider != PROVIDER_MEEGO or principal.tenant_id != space.tenant_id:
        raise KeyError("missing")
    if not isinstance(scope, dict) or type(expected_revision) is not int or expected_revision < 0:
        raise SettingsRefused("invalid_space_settings", _INVALID)
    template, node = scope.get("template_id", ""), scope.get("node_id")
    if scope == {"kind": "work_item"}:
        template, node = "", None
    elif not _identifier(template) or not _identifier(node) or scope != _scope(template, node):
        raise SettingsRefused("invalid_scope", "请选择资料所在的模板和节点。")
    key = (*space.key, type_key, template)
    with product._conn() as conn, conn.transaction():
        lock_space(conn, space)
        current = _space_settings(conn, space, type_key, template)
        if expected_revision != (current["revision"] if current else 0):
            raise SettingsRefused("settings_changed", "配置已被修改，请刷新后核对再保存。")
        if settings is None:
            if not current or current["scope"] != scope:
                raise SettingsRefused("settings_changed", "配置已变化，请刷新后核对要停用的范围。")
            conn.execute(
                """UPDATE product.meego_space_settings SET enabled = false, revision = revision + 1, updated_by = %s, updated_at = now()
                   WHERE tenant_id = %s AND plugin_id = %s AND meego_tenant_key = %s AND project_key = %s AND work_item_type_key = %s AND template_id = %s""",
                (principal.user_id, *key),
            )
        else:
            customer, rows, outputs = _checked_settings(settings, catalog, output_catalog)
            _check_handoff(outputs, node, output_catalog, basis_catalog)
            if current and (previous := current["outputs"].get("handoff")) and (policy := outputs.get("handoff")):
                # Only the first field identifies the part. Keep the frozen order for equivalent selections.
                old, new = previous["basis_fields"], policy["basis_fields"]
                if old[0] == new[0] and set(old[1:]) == set(new[1:]):
                    outputs = {**outputs, "handoff": {**policy, "basis_fields": old}}
            if conn.execute(
                """SELECT 1 FROM product.meego_space_settings
                   WHERE tenant_id = %s AND plugin_id = %s AND meego_tenant_key = %s AND project_key = %s AND work_item_type_key = %s
                     AND enabled AND (template_id = '') <> %s LIMIT 1""",
                (*space.key, type_key, template == ""),
            ).fetchone():
                raise SettingsRefused("scope_conflict", "工作项表单与节点表单不能同时启用。请先停用另一种范围。")
            conn.execute(
                """INSERT INTO product.meego_space_settings AS cfg
                   (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, template_id, node_id, customer, outputs, revision, enabled, updated_by)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 1, true, %s)
                   ON CONFLICT (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, template_id)
                   DO UPDATE SET node_id = EXCLUDED.node_id, customer = EXCLUDED.customer, outputs = EXCLUDED.outputs, revision = cfg.revision + 1,
                                 enabled = true, updated_by = EXCLUDED.updated_by, updated_at = now()""",
                (*key, node, customer, Jsonb(outputs), principal.user_id),
            )
            conn.execute(
                """DELETE FROM product.meego_type_fields
                   WHERE tenant_id = %s AND plugin_id = %s AND meego_tenant_key = %s AND project_key = %s AND work_item_type_key = %s AND template_id = %s""",
                key,
            )
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO product.meego_type_fields (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, template_id, field_key, type_code, reference, updated_by)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    [(*key, row["field_key"], row["type_code"], row["reference"], principal.user_id) for row in rows],
                )
        saved = _space_settings(conn, space, type_key, template)
        confirmation = None
        if confirm_delivery:
            if (
                confirm_delivery is not True
                or not saved
                or not current
                or saved["outputs"].get("handoff") != current["outputs"].get("handoff")
                or any(saved[key] != current[key] for key in ("scope", "customer", "type_fields"))
            ):
                raise SettingsRefused("invalid_space_settings", "仅可为相同范围、标准和资料用途补写结果。")
            confirmation = {"revision": saved["revision"], "outputs": saved["outputs"], "confirmed_by": str(principal.user_id)}
        queue_settings_changed(conn, space, type_key, template, confirmation)
        return saved


def read_current(product, space: Space, item: WorkItemRef, client: MeegoClient, user_key: str, *, required: bool = False) -> tuple[dict | None, dict]:
    """Resolve the actual template as the viewer, never from a control's location or request."""
    kind = item.work_item_type_key
    scopes = configured_scopes(product, space, kind)
    workflow = any(row["scope"]["kind"] == "node" for row in scopes)
    row = client.work_item_row(user_key, item, workflow=workflow)
    if workflow and not row.get("template_id"):
        raise MeegoError("meego_work_item_failed")
    template = str(row["template_id"]) if workflow else ""
    chosen = space_settings(product, space, kind, template) if scopes else None
    if chosen is None:
        return None, {"name": "", "files": [], "visible_sources": set(), "bound_field_keys": [], "watch_field_keys": [], "others": [], "ended": False, "audit_fields_available": False}
    return read_bound(client, user_key, item, chosen, row=row, required=required)


def read_bound(client: MeegoClient, user_key: str, item: WorkItemRef, chosen: dict, *, row: dict | None = None, required: bool = True) -> tuple[dict, dict]:
    scope = chosen["scope"]
    if row is None:
        row = client.work_item_row(user_key, item, workflow=scope["kind"] == "node")
    listed = client.work_item_files(user_key, item, bound_fields(chosen), scope=scope, row=row)
    if scope["kind"] == "node":
        actual = node_inputs(client, user_key, item, chosen, row, listed, required=required)
        chosen = {**chosen, "scope": actual}
    return chosen, listed


def bindings(contract: dict) -> dict:
    """Compare the configuration separately from the work item's frozen input values."""
    return {**contract, "scope": {key: value for key, value in contract["scope"].items() if key != "basis_digest"}}


# Submissions -------------------------------------------------------------------


def _job_id(submission_id: str) -> str:
    return str(uuid.uuid5(uuid.UUID(submission_id), KIND))


def public(conn, product, row: dict, visible: set[tuple[str, str]]) -> dict:
    reason = row["reason_code"]
    if reason and not sources_visible(row["materials"], visible):
        # Replacement and lost visibility look alike. Neither proves why the original is absent.
        reason = "submission_not_accepted"
    return {
        "request_id": str(row["id"]),
        "state": row["state"],
        "reason_code": reason,
        # Only a precheck keeps its own words (which files, what); any other reason reads as it is worded now.
        "reason": (row["reason"] if reason in NAMED_REASONS else None) or (reason_for(reason) if reason else None),
        "submitted_at": row["created_at"].isoformat(),
        "submitted_by": product._display_name(conn, str(row["tenant_id"]), str(row["submitted_by"])) or None,
    }


def _row(conn, submission_id: str, *, lock: bool = False) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM product.meego_submissions WHERE id = %s" + (" FOR UPDATE" if lock else ""), (submission_id,))
        return cur.fetchone()


def submit(
    product,
    submitter: Principal,
    space: Space,
    user_key: str,
    object_ref: str,
    request_id: str,
    settings: dict,
    work_item_name: str,
    files: Sequence[Mapping],
    expected_round_id: str | None,
    visible: set[tuple[str, str]],
    intended_contract_id: str | None = None,
) -> tuple[dict, bool]:
    """Take one submission of a work item, or return the one this request already made."""
    with product._conn() as conn, conn.transaction():
        lock_space(conn, space)
        known = _row(conn, request_id, lock=True)
        if known is not None:
            if (str(known["tenant_id"]), known["plugin_id"], known["meego_tenant_key"], known["object_ref"], str(known["submitted_by"])) != (*space.key[:3], object_ref, submitter.user_id):
                raise ValueError("idempotency_conflict")
            return public(conn, product, known, visible), False
        kind = WorkItemRef.parse(object_ref).work_item_type_key
        if _space_settings(conn, space, kind, settings["scope"].get("template_id", "")) != bindings(settings):
            raise ValueError("submission_changed")
        if conn.execute("SELECT 1 FROM engine.jobs WHERE id = %s OR id = %s", (request_id, _job_id(request_id))).fetchone():
            raise ValueError("idempotency_conflict")
        if in_flight(conn, submitter.tenant_id, object_ref):
            raise ValueError("work_item_audit_in_progress")
        # Acceptance also holds the space lock. A waiting submission may have become another round
        # since the route read the work item. The click cannot replace that round.
        current = latest_round(conn, submitter.tenant_id, object_ref)
        if (str(current["id"]) if current else None) != expected_round_id:
            raise ValueError("submission_changed")
        # The one preparing or waiting is replaced: never accepted, never charged. So is any task prepared for it.
        conn.execute(
            "UPDATE product.meego_submissions SET state = 'replaced', closed_at = now() WHERE tenant_id = %s AND object_ref = %s AND state IN ('preparing', 'waiting')",
            (submitter.tenant_id, object_ref),
        )
        close_other_drafts(conn, submitter.tenant_id, object_ref, None)
        conn.execute(
            """INSERT INTO product.meego_submissions
               (id, tenant_id, submitted_by, plugin_id, meego_tenant_key, user_key, object_ref, state, work_item_name, customer, materials, contract,intended_contract_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s, 'preparing', %s, %s, %s, %s, %s)""",
            (
                request_id,
                submitter.tenant_id,
                submitter.user_id,
                space.plugin_id,
                space.meego_tenant_key,
                user_key,
                object_ref,
                work_item_name[:500],
                settings["customer"],
                Jsonb([{key: file[key] for key in MATERIAL_KEYS} for file in files]),
                Jsonb(settings),
                intended_contract_id,
            ),
        )
        conn.execute(
            """INSERT INTO engine.jobs (id, tenant_id, kind, payload, status, result)
               VALUES (%s, %s, %s, %s, 'queued', '{"state":"queued","reason":null}'::jsonb)""",
            (_job_id(request_id), submitter.tenant_id, KIND, Jsonb({"submission_id": request_id})),
        )
        return public(conn, product, _row(conn, request_id) or {}, visible), True


def read(product, space: Space, object_ref: str, request_id: str, visible: set[tuple[str, str]]) -> dict | None:
    """One submission of this work item, as it stands."""
    with product._conn() as conn:
        row = _row(conn, request_id)
        if row is None or (str(row["tenant_id"]), row["plugin_id"], row["meego_tenant_key"], row["object_ref"]) != (*space.key[:3], object_ref):
            return None
        return public(conn, product, row, visible)


def latest(conn, product, space: Space, object_ref: str, visible: set[tuple[str, str]]) -> dict | None:
    """The work item's latest submission, whatever became of it."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """SELECT * FROM product.meego_submissions WHERE tenant_id = %s AND plugin_id=%s AND meego_tenant_key=%s AND object_ref = %s
               AND contract IS NOT NULL ORDER BY created_at DESC, id DESC LIMIT 1""",
            (*space.key[:3], object_ref),
        )
        row = cur.fetchone()
    return public(conn, product, row, visible) if row else None


def load(product, submission_id: str) -> dict | None:
    with product._conn() as conn:
        return _row(conn, submission_id)


def submitter_of(conn, row: dict) -> Principal | None:
    """The person who submitted, acting with their Feishu Project identity in the enterprise."""
    found = conn.execute(
        """SELECT i.app_id, i.tenant_key, i.subject, i.display_name, m.role FROM product.identities i
           JOIN product.memberships m ON m.user_id = i.user_id AND m.tenant_id = %s
           WHERE i.user_id = %s AND i.provider = %s AND i.app_id = %s AND i.subject = %s""",
        (row["tenant_id"], row["submitted_by"], PROVIDER_MEEGO, row["plugin_id"], row["user_key"]),
    ).fetchone()
    if found is None:
        return None
    return Principal(str(row["submitted_by"]), str(row["tenant_id"]), PROVIDER_MEEGO, found[0], found[1], found[2], found[4], found[3] or "")


def record(product, submission_id: str, *, versions: Mapping[str, FileVersion] | None = None, **values) -> bool:
    """Record what preparing learned while the submission is still preparing: the work item's name
    (``work_item_name``), all files in bound fields (``materials``) and the task (``draft_id``)."""
    allowed = {"work_item_name", "materials", "draft_id"}
    if not values or not set(values) <= allowed:
        raise ValueError("invalid_submission_update")
    if "materials" in values:
        materials = [{key: file[key] for key in MATERIAL_KEYS} for file in values["materials"]]
        if versions:
            identify_originals(materials, versions)
        values["materials"] = Jsonb(materials)
    columns = ", ".join(f"{name} = %s" for name in values)
    with product._conn() as conn, conn.transaction():
        return bool(
            conn.execute(
                f"UPDATE product.meego_submissions SET {columns} WHERE id = %s AND state = 'preparing' RETURNING id",
                (*values.values(), submission_id),
            ).fetchone()
        )


def block(product, submission_id: str, code: str, reason: str | None = None, *, states: tuple[str, ...] = ("preparing",)) -> bool:
    """End a submission without accepting it. Its task, if one was prepared, is closed with it."""
    with product._conn() as conn, conn.transaction():
        row = conn.execute(
            """UPDATE product.meego_submissions SET state = 'blocked', reason_code = %s, reason = %s, closed_at = now()
               WHERE id = %s AND state = ANY(%s) RETURNING tenant_id, draft_id""",
            (code, reason[:1000] if reason else None, submission_id, list(states)),
        ).fetchone()
        if row and row[1]:
            close_draft(conn, str(row[0]), str(row[1]))
        return row is not None


def close_draft(conn, tenant_id: str, task_id: str) -> None:
    """Close a task a submission prepared and that was never accepted."""
    conn.execute(
        """UPDATE product.audit_drafts d SET task_completion_reason = 'replaced', updated_at = now()
           WHERE d.id = %s AND d.tenant_id = %s AND d.task_completion_reason IS NULL AND d.status = 'open'
             AND NOT EXISTS (SELECT 1 FROM product.audit_rounds r WHERE r.source_draft_id = d.id)""",
        (task_id, tenant_id),
    )


def overdue(row: dict) -> bool:
    return datetime.now(timezone.utc) - row["created_at"] > PREPARATION_LIMIT


# The preparing job ---------------------------------------------------------------


def claim(product, worker_ident: str) -> dict | None:
    """One due preparation. One whose process was lost is taken again: every step is idempotent."""
    with product._conn() as conn, conn.transaction():
        row = conn.execute(
            f"""SELECT id, tenant_id, payload, attempt FROM engine.jobs WHERE kind = '{KIND}' AND status IN ('queued', 'leased')
               AND (lease_until IS NULL OR lease_until < now()) ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT 1""",
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            """UPDATE engine.jobs SET status = 'leased', attempt = attempt + 1, lease_owner = %s, lease_until = now() + interval '10 minutes',
               result = '{"state":"preparing","reason":null}'::jsonb, updated_at = now() WHERE id = %s""",
            (worker_ident, row[0]),
        )
        return {"id": str(row[0]), "tenant_id": str(row[1]), "worker": worker_ident, "attempt": row[3] + 1, **row[2]}


def note(product, claimed: dict, patch: dict) -> None:
    """Keep what a preparation decided on its job at once, while this worker holds it: taken up again, it decides the same."""
    with product._conn() as conn, conn.transaction():
        conn.execute(
            f"UPDATE engine.jobs SET payload = payload || %s, updated_at = now() WHERE id = %s AND kind = '{KIND}' AND lease_owner = %s AND status = 'leased'",
            (Jsonb(patch), claimed["id"], claimed["worker"]),
        )
    claimed.update(patch)


def release(product, claimed: dict, *, done: bool = False, delay: timedelta = timedelta(seconds=3), payload: dict | None = None) -> None:
    """Put the preparation back to be taken up after ``delay``, or end it."""
    with product._conn() as conn, conn.transaction():
        conn.execute(
            f"""UPDATE engine.jobs SET status = %s, lease_owner = NULL, lease_until = {"NULL" if done else "now() + %s"}, payload = payload || %s,
               result = %s, updated_at = now() WHERE id = %s AND kind = '{KIND}' AND lease_owner = %s AND status = 'leased'""",
            (
                "succeeded" if done else "queued",
                *([] if done else [delay]),
                Jsonb(payload or {}),
                Jsonb({"state": "done" if done else "preparing", "reason": None}),
                claimed["id"],
                claimed["worker"],
            ),
        )


# What a work item shows ---------------------------------------------------------------


def latest_round(conn, tenant_id: str, object_ref: str, *, finished: bool = False) -> dict | None:
    """The work item's latest accepted round and which round of the work item it is."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""SELECT r.id, r.execution, r.created_at,
                       (SELECT COUNT(*) FROM {work_item_rounds("r.tenant_id", "s.meego_tenant_key", "w.object_ref")} AND (p.created_at, p.id) <= (r.created_at, r.id)) AS number
                FROM product.audit_rounds r JOIN product.round_writeback_targets w ON w.round_id = r.id
                     JOIN product.meego_submissions s ON s.round_id = r.id AND s.state = 'accepted' AND s.contract IS NOT NULL
                WHERE r.tenant_id = %s AND w.provider = 'meego' AND w.object_kind = 'work_item' AND w.object_ref = %s
                  {"AND r.execution IN ('completed', 'failed')" if finished else ""}
                ORDER BY r.created_at DESC, r.id DESC LIMIT 1""",
            (tenant_id, object_ref),
        )
        return cur.fetchone()


def round_outcome(product, conn, tenant_id: str, round_id: str) -> dict:
    """A finished round in the work item's terms: as its opinion decided once the server computed it for the work item
    (``meego_writebacks``), else from the audit results alone.

    A round that did not run to its end is INCOMPLETE. Otherwise supplier items are the clauses found not met, and any
    makes 不符合; else a clause the audit could not decide, does not cover or did not finish leaves it 待审核; else 符合.
    """
    history = product._round_histories(conn, [round_id])[0]
    if opinion := stored_opinion(conn, round_id):
        counts = opinion["counts"]
        # A round that did not run to its end lists no checks, whatever its checks counted.
        checks = 0 if opinion["conclusion"] == "INCOMPLETE" else counts.get("customer", 0) + counts.get("technical", 0)
        return {"conclusion": opinion["conclusion"], "supplier_items": counts["supplier"], "check_items": checks, "finished_at": history["updated_at"]}
    counts = history["result_counts"]
    supplier = counts["NG"]
    undecided = counts["UNABLE"] + history["uncovered_count"] or history["has_execution_error"] or counts["ERR"] > 0
    conclusion = "INCOMPLETE" if history["execution"] == "failed" else "NG" if supplier else "UNKNOWN" if undecided else "PASS"
    # The frozen opinion determines the number of items that need human judgment.
    return {"conclusion": conclusion, "supplier_items": supplier, "check_items": None, "finished_at": history["updated_at"]}


def round_summary(product, conn, tenant_id: str, object_ref: str) -> dict | None:
    """The work item's latest accepted round as its PPAP control reads it. ``outcome``: "incomplete" for a finished round
    that did not run to its end (no conclusion is written for it), "complete" for any other finished one. ``settled``:
    what the round decided is kept, or its result writeback ended; until then a finished round's figures may change.
    ``check_items``: how many items need human judgment, once the round's opinion is kept. ``materials`` counts
    the frozen audit targets and references."""
    row = latest_round(conn, tenant_id, object_ref)
    if row is None:
        return None
    count, references = conn.execute(
        """SELECT count(*) FILTER (WHERE role = 'target'), count(*) FILTER (WHERE role = 'reference')
           FROM product.round_inputs WHERE round_id = %s""",
        (row["id"],),
    ).fetchone()
    state = {"completed": "completed", "failed": "failed"}.get(row["execution"], "running")
    summary = {"id": str(row["id"]), "number": row["number"], "state": state, "outcome": None, "supplier_items": None, "check_items": None, "finished_at": None, "settled": False}
    summary["materials"] = {"count": count, "references": references}
    if state != "running":
        outcome = round_outcome(product, conn, tenant_id, str(row["id"]))
        # A round that failed is incomplete also when an earlier version kept another conclusion for it.
        incomplete = outcome["conclusion"] == "INCOMPLETE" or state == "failed"
        checks = 0 if incomplete and outcome["check_items"] is not None else outcome["check_items"]
        summary.update(outcome=("incomplete" if incomplete else "complete"), supplier_items=outcome["supplier_items"], check_items=checks, finished_at=outcome["finished_at"])
    return summary


def items_round(conn, round: dict | None) -> str | None:
    """The latest finished round whose items have been stored."""
    if round is None or round["state"] == "running":
        return None
    round_id = round["id"]
    return round_id if kept_items(conn, round_id) is not None else None


def round_items(
    conn, tenant_id: str, object_ref: str, visible: set[tuple[str, str]], files: Sequence[Mapping], *, customer: str | None, scope: Mapping | None = None, space: Space | None = None
) -> dict:
    """List frozen supplier items for the current inputs if the caller can see every original."""
    empty: dict = {"state": "none", "round": None, "groups": []}
    row = latest_round(conn, tenant_id, object_ref)
    if row is None or row["execution"] not in {"completed", "failed"}:
        return empty
    round_id = str(row["id"])
    accepted = accepted_materials(conn, tenant_id, object_ref, space=space)
    if accepted is None or accepted["round_id"] != round_id or accepted["voided"]:
        return empty
    kept = kept_items(conn, round_id)
    if kept is None:
        return empty
    materials = accepted["materials"]
    if not sources_visible(materials, visible):
        return {**empty, "state": "unavailable"}
    if basis_key(accepted["customer"], materials, accepted["contract"]["scope"]) != basis_key(customer, files, scope):
        return empty
    sheet, number = kept
    names = attachment_names(materials, files)
    groups = []
    for group in sheet["groups"]:
        row = dict(group)
        version = row.pop("file_version_id")
        if row["kind"] == "file" and (field := names.get(version)):
            row["field_name"] = field
        groups.append(row)
    return {"state": "shown", "round": {"id": round_id, "number": number}, "groups": groups}


def writeback_state(conn, round: dict | None) -> str | None:
    """Where writing the latest round's result into its work item stands: "done", "pending", or "failed" once Feishu
    Project refused it or nobody it lets write was found (the approval plan lists those, for a space administrator to
    act on); None before the round ends, and for one the server gave up as never writable (no space administrator can
    help with that)."""
    job = jobs_of(conn, round["id"])[RESULT] if round and round["state"] != "running" else None
    if job is None or job["status"] == "cancelled":
        return None
    if job["status"] == "succeeded":
        return "done"
    if job["status"] == "failed" or job["result"].get("state") in {"failed", "waiting_writer"}:
        return "failed"
    return "pending"


def materials_standing(conn, round: dict | None, visible: set[tuple[str, str]], *, basis: str) -> dict:
    """Check original visibility and compare the current standard and all files with the accepted audit basis."""
    if round is None:
        return {"sources_visible": True, "changed": False, "established": True, "cleared_for_current": False}
    accepted = kept_materials(conn, round["id"])
    materials = accepted["materials"] if accepted else None
    frozen_customer = accepted["customer"] if accepted else None
    standing = conclusion_standing(conn, round["id"], round["state"] != "running", basis)
    round["settled"] = standing.pop("settled")
    return {
        "sources_visible": sources_visible(materials, visible),
        "changed": accepted is not None and materials is not None and frozen_customer is not None and basis_key(frozen_customer, materials, accepted["contract"]["scope"]) != basis,
        **standing,
    }


def in_hand_changed(conn, tenant_id: str, object_ref: str, files: Sequence[Mapping], *, customer: str | None, scope: Mapping | None) -> bool:
    """Whether a preparing or waiting submission used another standard or selection."""
    row = conn.execute(
        "SELECT customer, materials, contract FROM product.meego_submissions WHERE contract IS NOT NULL AND tenant_id = %s AND object_ref = %s AND state IN ('preparing', 'waiting')",
        (tenant_id, object_ref),
    ).fetchone()
    return bool(row and isinstance(row[1], list) and basis_key(row[0], row[1], row[2]["scope"]) != basis_key(customer, files, scope))


def accepted_materials(conn, tenant_id: str, object_ref: str, *, space: Space | None = None) -> dict | None:
    """The latest accepted round, its standard, its original attachments and whether it is void."""
    latest = latest_round(conn, tenant_id, object_ref)
    if latest is None:
        return None
    return kept_materials(conn, str(latest["id"]), tenant_id=tenant_id, space=space)


def void(conn, round_id: str) -> bool:
    """Record the first verified change to the round's input basis."""
    return bool(
        conn.execute(
            """UPDATE product.meego_submissions SET voided_at = now(), void_cause = 'materials'
               WHERE round_id = %s AND state = 'accepted' AND voided_at IS NULL RETURNING 1""",
            (round_id,),
        ).fetchone()
    )
