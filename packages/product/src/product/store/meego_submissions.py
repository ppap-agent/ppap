"""Batch audit submissions and attachment settings for registered Feishu Project work items.

A submission freezes the chosen standard and bound attachments. Accepting it as the submitter starts
one audit and records its cost against the enterprise balance in the same transaction. Replays read the recorded state.
Each scope has at most one preparation or running audit.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from time import monotonic

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from product import runtime_config
from product.customers import CUSTOMERS, find, input_type, required_references, select_references
from product.feishu_usage import audit_usage_points
from product.files import FileVersion
from product.identity import PROVIDER_MEEGO, Principal
from product.meego import MeegoClient, MeegoError, WorkItemRef, sources_visible
from product.meego_feedback import attachment_names, identify_originals, source_keys
from product.meego_writeback import basis_key, remaining_materials
from product.store.meego_writebacks import (
    RESULT,
    bound_of,
    checks_receipt,
    input_versions,
    jobs_of,
    kept_materials,
    queue_open,
    queue_settings_changed,
)

KIND = "meego_submission"
OUTPUT_KEYS = ("conclusion", "opinion", "checks", "feedback")
# Only time spent on preparation consumes its budget. Registration still uses the original submission time.
PREPARATION_LIMIT = timedelta(hours=6)
PREPARATION_LEASE = timedelta(minutes=10)
# What a submission keeps of each file it read (``meego_submissions.materials``).
MATERIAL_KEYS = ("field_key", "field_name", "uid", "name", "type_code", "reference")

# What a person reads when a submission cannot be made or ends without its audit starting: what happened, and what to
# do or whom to ask.
REASONS = {
    "meego_space_not_configured": "请联系空间管理员为这类工作项配置 PPAP 审核。",
    "no_bound_fields": "空间管理员还没有选定从哪些栏读文件，请联系空间管理员。",
    "audit_fields_unavailable": "暂时无法读取部分送审附件栏，请联系空间管理员。无需删除已有附件。",
    "submission_changed": "送审范围或资料已变更。本次未提交，请刷新后重试。",
    "submission_not_accepted": "上次提交未受理，未计点。",
    "meego_evidence_unavailable": "当前账号无法核对这份意见所依据的全部资料。",
    "materials_empty": "要审的栏里还没有文件，请先上传文件。",
    "work_item_ended": "工作项已结束，不能再提交。",
    "audit_in_progress": "这组资料正在审核，请等待本轮结果。",
    "submission_preparing": "上一次提交正在准备，请稍等片刻。",
    "usage_quota_unavailable": "暂时无法核实企业可用点数。本次未受理，未计点。请稍后重新提交。",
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
NAMED_REASONS = frozenset({"precheck_blocked", "attachment_unreadable", "file_not_auditable", "file_in_two_fields", "points_insufficient"})


def reason_for(code: str) -> str:
    return REASONS.get(code, FALLBACK_REASON)


@dataclass(frozen=True)
class Space:
    """One space of one installation, in the enterprise its audits belong to."""

    tenant_id: str
    plugin_id: str
    meego_tenant_key: str
    project_key: str

    @property
    def key(self) -> tuple[str, str, str, str]:
        return self.tenant_id, self.plugin_id, self.meego_tenant_key, self.project_key


def lock_space(conn, space: Space, *, editing: bool = False) -> None:
    """Submissions share the settings lock. Only configuration changes require exclusive access."""
    lock = "pg_advisory_xact_lock" if editing else "pg_advisory_xact_lock_shared"
    conn.execute(f"SELECT {lock}(hashtextextended(%s, 0))", ("meego-space:" + ":".join(space.key),))


def _check_previous(conn, tenant_id: str, object_ref: str, scope: Mapping, expected: str | None) -> None:
    current = latest_round(conn, tenant_id, object_ref, scope=scope)
    if current and current["execution"] not in {"completed", "failed"}:
        raise ValueError("audit_in_progress")
    if (str(current["id"]) if current else None) != expected:
        raise ValueError("submission_changed")


def reserve_number(conn, space: Space, submitter: Principal, request_id: str, task_id: str, object_ref: str, predecessor_id: str | None) -> int:
    """Validate the saved binding after all external reads. Hold only this scope and the number until commit."""
    row = conn.execute(
        """SELECT s.contract->'scope' FROM product.meego_submissions s
           JOIN product.meego_space_settings cfg
             ON cfg.tenant_id=s.tenant_id AND cfg.plugin_id=s.plugin_id AND cfg.meego_tenant_key=s.meego_tenant_key
            AND cfg.project_key=split_part(s.object_ref, '/', 1) AND cfg.work_item_type_key=split_part(s.object_ref, '/', 2)
            AND cfg.template_id=COALESCE(s.contract #>> '{scope,template_id}', '')
            AND cfg.node_id=COALESCE(s.contract #>> '{scope,node_id}', '')
           WHERE s.id=%s AND s.tenant_id=%s AND s.submitted_by=%s AND s.object_ref=%s AND s.draft_id=%s
             AND s.state='preparing' AND cfg.enabled AND cfg.revision::text=s.contract->>'revision'
           FOR SHARE OF cfg""",
        (request_id, submitter.tenant_id, submitter.user_id, object_ref, task_id),
    ).fetchone()
    if not row:
        raise ValueError("submission_changed")
    _check_previous(conn, submitter.tenant_id, object_ref, row[0], predecessor_id)
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"meego-number:{object_ref}",))
    return conn.execute(
        """SELECT COALESCE(max(w.display_number), 0) + 1
           FROM product.round_writeback_targets w JOIN product.audit_rounds r ON r.id = w.round_id
           LEFT JOIN product.meego_submissions s ON s.round_id = w.round_id
           WHERE w.provider = 'meego' AND w.object_kind = 'work_item' AND w.object_ref = %s
             AND (r.tenant_id = %s OR s.meego_tenant_key = %s)""",
        (object_ref, submitter.tenant_id, space.meego_tenant_key),
    ).fetchone()[0]


def accept(conn, space: Space, submitter: Principal, request_id: str, task_id: str, revision: int, digest: str, object_ref: str, target_count: int, round_id: str) -> None:
    """Bind the round to its live submission in the same transaction as the charge."""
    saved = conn.execute(
        """UPDATE product.meego_submissions s
           SET state = 'accepted', round_id = %s, closed_at = statement_timestamp(),
               input_revision = %s, confirmation_basis_digest = %s, target_count = %s
           FROM product.meego_spaces i JOIN product.tenants t ON t.provider = 'feishu' AND t.external_key = i.ppap_tenant_key
           WHERE s.id = %s AND s.tenant_id = %s AND s.object_ref = %s AND s.submitted_by = %s
             AND s.state = 'preparing' AND s.draft_id = %s
             AND s.plugin_id = %s AND s.meego_tenant_key = %s AND i.project_key = %s
             AND t.id = s.tenant_id AND i.plugin_id = s.plugin_id AND i.meego_tenant_key = s.meego_tenant_key
             AND i.disabled_at IS NULL AND (i.enabled_at IS NULL OR i.enabled_at <= s.created_at)
           RETURNING s.id""",
        (round_id, revision, digest, target_count, request_id, submitter.tenant_id, object_ref, submitter.user_id, task_id, space.plugin_id, space.meego_tenant_key, space.project_key),
    ).fetchone()
    if not saved:
        raise ValueError("submission_changed")
    queue_open(conn, submitter.tenant_id, round_id, object_ref)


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


def _scope(template: str, node: str) -> dict:
    return {"kind": "node", "template_id": template, "node_id": node} if template else {"kind": "work_item"}


def _bindings(conn, space: Space, type_key: str) -> dict[tuple[str, str], dict]:
    """Read a consistent set of enabled forms. The empty pair denotes the work-item form."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """SELECT cfg.template_id, cfg.node_id, cfg.customer, cfg.revision, cfg.outputs, f.field_key, f.type_code, f.reference
               FROM product.meego_space_settings cfg
               LEFT JOIN product.meego_type_fields f
                 USING (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, template_id, node_id)
               WHERE cfg.tenant_id = %s AND cfg.plugin_id = %s AND cfg.meego_tenant_key = %s
                 AND cfg.project_key = %s AND cfg.work_item_type_key = %s AND cfg.enabled
               ORDER BY cfg.template_id, cfg.node_id""",
            (*space.key, type_key),
        )
        forms: dict[tuple[str, str], dict] = {}
        for row in cur:
            key = row["template_id"], row["node_id"]
            if key not in forms:
                forms[key] = {
                    "customer": row["customer"],
                    "scope": _scope(*key),
                    "revision": row["revision"],
                    "outputs": {k: row["outputs"][k] for k in OUTPUT_KEYS},
                    "type_fields": [],
                }
            if row["field_key"] is not None:
                forms[key]["type_fields"].append(row)
    for form in forms.values():
        form["type_fields"] = _ordered(form["customer"], form["type_fields"])
    return forms


def space_settings(product, space: Space, type_key: str, template_id: str = "", node_id: str | None = None) -> dict | None:
    with product._conn() as conn:
        return _bindings(conn, space, type_key).get((template_id, node_id or ""))


def configured_scopes(product, space: Space, type_key: str) -> list[dict]:
    with product._conn() as conn:
        return [{k: form[k] for k in ("scope", "customer", "revision")} for form in _bindings(conn, space, type_key).values()]


def _identifier(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 200 and value.strip() == value and chr(0) not in value


def _destinations(outputs: dict) -> list:
    return [outputs["conclusion"]["field_key"], outputs["opinion"], outputs["checks"], *outputs["feedback"].values()]


def _check_outputs(outputs: object, fields: Sequence[Mapping], sources: set[str]) -> None:
    if not isinstance(outputs, dict) or set(outputs) != set(OUTPUT_KEYS):
        raise SettingsRefused("invalid_space_settings", _INVALID)
    conclusion, feedback = outputs["conclusion"], outputs["feedback"]
    if not isinstance(conclusion, dict) or set(conclusion) != {"field_key", "options"} or not isinstance(feedback, dict):
        raise SettingsRefused("invalid_space_settings", _INVALID)
    options = conclusion["options"]
    if not isinstance(options, dict) or set(options) != {"PASS", "NG", "UNKNOWN"} or not all(_identifier(v) for v in options.values()):
        raise SettingsRefused("invalid_space_settings", "请为每种审核结论选择对应的选项。")
    if feedback.keys() - sources:
        raise SettingsRefused("invalid_feedback_source", "只能给已绑定的送审栏配置整改意见。")
    destinations = _destinations(outputs)
    if not all(_identifier(key) for key in destinations):
        raise SettingsRefused("invalid_space_settings", "请选齐结果字段。")
    if len(set(destinations)) != len(destinations):
        raise SettingsRefused("field_bound_twice", "每个结果字段只能对应一种用途。")
    available = {field["field_key"]: field for field in fields}
    choice = available.get(conclusion["field_key"], {})
    if choice.get("type") != "select" or any(available.get(key, {}).get("type") != "multi_text" for key in destinations[1:]):
        raise SettingsRefused("invalid_output_field", "结果字段已停用、已删除或类型不符，请重新选择。")
    if len(set(options.values())) != 3 or set(options.values()) - {o["key"] for o in choice.get("options", [])}:
        raise SettingsRefused("invalid_conclusion_options", "请为三种审核结论分别选择不同的有效选项。")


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
    compared = {row["type_code"] for row in rows if row["reference"]}
    for target, reference in required_references(customer.id).items():
        purpose, original = input_type(customer, target)["name"], input_type(customer, reference)["name"]
        if target in audited and reference not in audited and reference not in compared:
            raise SettingsRefused("reference_required", f"送审「{purpose}」时还需要绑定「{original}」用于比对。")
        if reference in compared and target not in audited:
            raise SettingsRefused("unused_reference", f"当前节点未送审「{purpose}」，请移除仅比对的「{original}」。")
        if reference in compared and reference in audited:
            raise SettingsRefused("duplicate_reference", f"本节点已送审「{original}」，可直接用于比对。请移除仅比对的重复绑定。")
    _check_outputs(settings["outputs"], output_catalog, set(audited.values()))
    return customer.id, rows, settings["outputs"]


def _target_fields(rows: list[dict]) -> set[str]:
    return {row["field_key"] for row in rows if not row["reference"]}


def _check_siblings(forms: dict[tuple[str, str], dict], template: str, node: str, rows: list[dict], outputs: dict) -> None:
    """One auditor per input field and one writer per result field in each template."""
    targets, destinations = _target_fields(rows), set(_destinations(outputs))
    for (other_template, other_node), other in forms.items():
        if bool(template) != bool(other_template):
            raise SettingsRefused("scope_conflict", "工作项表单与节点表单不能同时启用。请先停用另一种范围。")
        if template != other_template or node == other_node:
            continue
        if targets & _target_fields(other["type_fields"]):
            raise SettingsRefused("field_bound_twice", "该附件栏已在同一模板的其他节点送审。如需复用原件，请仅用于比对。")
        if destinations.intersection(_destinations(other["outputs"])):
            raise SettingsRefused("field_bound_twice", "结果字段已用于同一模板的其他节点。请为当前节点单独选择结果字段。")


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
) -> dict | None:
    """Serialize scope changes, revision checks and the delivery recheck in one transaction."""
    if principal.provider != PROVIDER_MEEGO or principal.tenant_id != space.tenant_id:
        raise KeyError("missing")
    if not isinstance(scope, dict) or type(expected_revision) is not int or expected_revision < 0:
        raise SettingsRefused("invalid_space_settings", _INVALID)
    template, node = scope.get("template_id", ""), scope.get("node_id", "")
    if scope != {"kind": "work_item"} and (not _identifier(template) or not _identifier(node) or scope != _scope(template, node)):
        raise SettingsRefused("invalid_scope", "请选择资料所在的模板和节点。")
    key = (*space.key, type_key, template, node)
    with product._conn() as conn, conn.transaction():
        lock_space(conn, space, editing=True)
        forms = _bindings(conn, space, type_key)
        current = forms.get((template, node))
        if expected_revision != (current["revision"] if current else 0):
            raise SettingsRefused("settings_changed", "配置已被修改，请刷新后核对再保存。")
        conn.execute(
            """DELETE FROM product.meego_type_fields
               WHERE tenant_id = %s AND plugin_id = %s AND meego_tenant_key = %s AND project_key = %s
                 AND work_item_type_key = %s AND template_id = %s AND node_id = %s""",
            key,
        )
        if settings is None:
            if not current or current["scope"] != scope:
                raise SettingsRefused("settings_changed", "配置已变化，请刷新后核对要停用的范围。")
            conn.execute(
                """UPDATE product.meego_space_settings SET enabled = false, revision = revision + 1, updated_by = %s, updated_at = now()
                   WHERE tenant_id = %s AND plugin_id = %s AND meego_tenant_key = %s AND project_key = %s
                     AND work_item_type_key = %s AND template_id = %s AND node_id = %s""",
                (principal.user_id, *key),
            )
        else:
            customer, rows, outputs = _checked_settings(settings, catalog, output_catalog)
            _check_siblings(forms, template, node, rows, outputs)
            # Changing modes requires disabling the old bindings first. Submissions can outlive them.
            if (
                not forms
                and conn.execute(
                    """SELECT 1 FROM product.meego_submissions s LEFT JOIN product.audit_rounds r ON r.id = s.round_id
                       WHERE s.tenant_id = %s AND s.plugin_id = %s AND s.meego_tenant_key = %s
                         AND split_part(s.object_ref, '/', 1) = %s AND split_part(s.object_ref, '/', 2) = %s
                         AND s.contract #>> '{scope,kind}' <> %s
                         AND (s.state = 'preparing' OR (s.state = 'accepted' AND r.execution IN ('queued', 'running'))) LIMIT 1""",
                    (*space.key, type_key, scope["kind"]),
                ).fetchone()
            ):
                raise SettingsRefused("scope_conflict", "原范围有正在准备或审核的资料，请等审核结束后再切换表单范围。")
            conn.execute(
                """INSERT INTO product.meego_space_settings AS cfg
                   (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, template_id, node_id, customer, outputs, revision, enabled, updated_by)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 1, true, %s)
                   ON CONFLICT (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, template_id, node_id)
                   DO UPDATE SET customer = EXCLUDED.customer, outputs = EXCLUDED.outputs, revision = cfg.revision + 1,
                                 enabled = true, updated_by = EXCLUDED.updated_by, updated_at = now()""",
                (*key, customer, Jsonb(outputs), principal.user_id),
            )
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO product.meego_type_fields
                       (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, template_id, node_id, field_key, type_code, reference, updated_by)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    [(*key, row["field_key"], row["type_code"], row["reference"], principal.user_id) for row in rows],
                )
        saved = _bindings(conn, space, type_key).get((template, node))
        queue_settings_changed(conn, space, type_key, template, node_id=node, outputs=saved["outputs"] if saved else None)
        return saved


def read_current(product, space: Space, item: WorkItemRef, client: MeegoClient, user_key: str, *, node_id: str | None = None) -> tuple[dict | None, dict]:
    """Resolve the template as the viewer. Only the work-item tab ('') can choose the first visible node."""
    kind = item.work_item_type_key
    with product._conn() as conn:
        forms = _bindings(conn, space, kind)
    chosen = forms.get(("", ""))
    workflow = bool(forms) and chosen is None
    row = client.work_item_row(user_key, item, workflow=workflow)
    nodes = []
    if workflow:
        if not row.get("template_id"):
            raise MeegoError("meego_work_item_failed")
        configured = {node: form for (template, node), form in forms.items() if template == str(row["template_id"])}
        if node_id is None:
            if len(configured) > 1:
                raise ValueError("meego_node_required")
            node_id = next(iter(configured), "")
        if configured:
            info = row.get("workflow_infos")
            native = info.get("workflow_nodes") if isinstance(info, dict) else None
            if not isinstance(native, list):
                raise MeegoError("meego_work_item_failed")
            for node in native:
                if not isinstance(node, dict) or not isinstance(node.get("fields"), list):
                    continue
                key = str(node.get("id"))
                # A shared reference alone must not reveal another team's audit entry.
                if key not in configured:
                    continue
                targets = _target_fields(configured[key]["type_fields"])
                if any(isinstance(field, dict) and field.get("field_key") in targets for field in node["fields"]):
                    nodes.append({"node_id": key, "name": str(node.get("name") or key)})
            if node_id == "" and nodes:
                node_id = nodes[0]["node_id"]
            chosen = configured.get(node_id)
    if chosen is None:
        return None, {"nodes": nodes, "name": "", "files": [], "visible_sources": set(), "bound_field_keys": [], "watch_field_keys": [], "others": [], "ended": False, "audit_fields_available": False}
    listed = read_bound(client, user_key, item, chosen, row=row)
    listed["nodes"] = nodes
    return chosen, listed


def read_bound(client: MeegoClient, user_key: str, item: WorkItemRef, chosen: dict, *, row: dict | None = None) -> dict:
    listed = client.work_item_files(user_key, item, bound_of(chosen["type_fields"]), scope=chosen["scope"], row=row)
    select_references(chosen, listed)
    return listed


# Submissions -------------------------------------------------------------------


def part_id(submission_id: str, *parts: str) -> str:
    """The same import, check or draft must be identifiable before it is linked to the submission."""
    return str(uuid.uuid5(uuid.UUID(submission_id), ":".join(parts)))


def public(row: dict, visible: set[tuple[str, str]]) -> dict:
    reason = row["reason_code"]
    if reason and not sources_visible(row["materials"], visible):
        # Replacement and lost visibility look alike. Neither proves why the original is absent.
        reason = "submission_not_accepted"
    return {
        "request_id": str(row["id"]),
        "state": row["state"],
        "reason_code": reason,
        **({"required_points": audit_usage_points(row["target_count"])} if reason == "points_insufficient" and row["target_count"] else {}),
        # Keep the submitted files and actual cost in their own context. Other reasons use the current wording.
        "reason": (row["reason"] if reason in NAMED_REASONS else None) or (reason_for(reason) if reason else None),
    }


def _row(conn, submission_id: str) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM product.meego_submissions WHERE id = %s", (submission_id,))
        return cur.fetchone()


def submit(
    product,
    submitter: Principal,
    space: Space,
    user_key: str,
    object_ref: str,
    request_id: str,
    settings: dict,
    files: Sequence[Mapping],
    expected_round_id: str | None,
    visible: set[tuple[str, str]],
    *,
    expected_basis: str,
    node_name: str | None = None,
) -> tuple[dict, bool]:
    """Take one submission of a work item, or return the one this request already made."""
    scope = settings["scope"]
    with product._conn() as conn, conn.transaction():
        lock_space(conn, space)
        kind = WorkItemRef.parse(object_ref).work_item_type_key
        if _bindings(conn, space, kind).get((scope.get("template_id", ""), scope.get("node_id", ""))) != settings:
            raise ValueError("submission_changed")
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """INSERT INTO product.meego_submissions
                   (id, tenant_id, submitted_by, plugin_id, meego_tenant_key, user_key, object_ref, state, customer, materials, contract, node_name)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, 'preparing', %s, %s, %s, %s)
                   ON CONFLICT DO NOTHING
                   RETURNING id, state, reason_code, reason, materials, target_count""",
                (
                    request_id,
                    submitter.tenant_id,
                    submitter.user_id,
                    space.plugin_id,
                    space.meego_tenant_key,
                    user_key,
                    object_ref,
                    settings["customer"],
                    Jsonb([{key: file[key] for key in MATERIAL_KEYS} for file in files]),
                    Jsonb({**settings, "expected_basis": expected_basis, "expected_round_id": expected_round_id}),
                    node_name,
                ),
            )
            created = cur.fetchone()
        if created is None:
            # A concurrent replay conflicts on request ID. A different request can only conflict on the open scope.
            known = _row(conn, request_id)
            if known is None:
                raise ValueError("submission_preparing")
            return _replay(known, space, object_ref, scope, visible, submitter.user_id, expected_basis), False
        job_id = part_id(request_id, KIND)
        if conn.execute("SELECT 1 FROM engine.jobs WHERE id = %s OR id = %s", (request_id, job_id)).fetchone():
            raise ValueError("idempotency_conflict")
        # An earlier request may have been accepted while the unique insert was waiting.
        _check_previous(conn, submitter.tenant_id, object_ref, scope, expected_round_id)
        conn.execute(
            """INSERT INTO engine.jobs (id, tenant_id, kind, payload, status, result)
               VALUES (%s, %s, %s, %s, 'queued', '{"state":"queued","reason":null}'::jsonb)""",
            (job_id, submitter.tenant_id, KIND, Jsonb({"submission_id": request_id})),
        )
        return public(created, visible), True


def _matches(row: dict, space: Space, object_ref: str, scope: Mapping | None) -> bool:
    return scope is not None and (row["contract"] or {}).get("scope") == scope and (str(row["tenant_id"]), row["plugin_id"], row["meego_tenant_key"], row["object_ref"]) == (*space.key[:3], object_ref)


def _replay(row: dict, space: Space, object_ref: str, scope: Mapping | None, visible: set[tuple[str, str]], submitter_id: str, expected_basis: str) -> dict:
    if not _matches(row, space, object_ref, scope) or str(row["submitted_by"]) != submitter_id or row["contract"].get("expected_basis") != expected_basis:
        raise ValueError("idempotency_conflict")
    return public(row, visible)


def read(product, space: Space, object_ref: str, request_id: str, visible: set[tuple[str, str]], *, scope: Mapping | None, replay: tuple[str, str] | None = None) -> dict | None:
    """Viewers can read a receipt. Replaying a command requires its original submitter and basis."""
    with product._conn() as conn:
        row = _row(conn, request_id)
        if row is None:
            return None
        if replay is not None:
            return _replay(row, space, object_ref, scope, visible, *replay)
        return public(row, visible) if _matches(row, space, object_ref, scope) else None


def latest(conn, space: Space, object_ref: str, visible: set[tuple[str, str]], *, scope: Mapping | None) -> dict | None:
    """The scope's latest submission, whatever became of it."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """SELECT id, state, reason_code, reason, materials, target_count FROM product.meego_submissions
               WHERE tenant_id = %s AND plugin_id=%s AND meego_tenant_key=%s AND object_ref = %s
               AND contract->'scope' = %s ORDER BY created_at DESC, id DESC LIMIT 1""",
            (*space.key[:3], object_ref, Jsonb(scope) if scope else None),
        )
        row = cur.fetchone()
    return public(row, visible) if row else None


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


def record(product, submission_id: str, *, draft_id: str, materials: Sequence[Mapping], versions: Mapping[str, FileVersion]) -> bool:
    """Record the imported attachments and task only while this submission is preparing."""
    frozen = [{key: file[key] for key in MATERIAL_KEYS} for file in materials]
    identify_originals(frozen, versions)
    with product._conn() as conn, conn.transaction():
        return bool(
            conn.execute(
                """UPDATE product.meego_submissions SET draft_id = %s, materials = %s
                   WHERE id = %s AND state = 'preparing' RETURNING id""",
                (draft_id, Jsonb(frozen), submission_id),
            ).fetchone()
        )


def block(product, submission_id: str, code: str, reason: str | None = None, *, target_count: int | None = None) -> bool:
    """End a submission without accepting it. Its task, if one was prepared, is closed with it."""
    with product._conn() as conn, conn.transaction():
        row = conn.execute(
            """UPDATE product.meego_submissions SET state = 'blocked', reason_code = %s, reason = %s, target_count = COALESCE(%s, target_count), closed_at = now()
               WHERE id = %s AND state = 'preparing' RETURNING tenant_id, submitted_by, object_ref""",
            (code, reason[:1000] if reason else None, target_count, submission_id),
        ).fetchone()
        if row:
            close_draft(conn, str(row[0]), str(row[1]), row[2], submission_id)
        return row is not None


def close_draft(conn, tenant_id: str, owner: str, object_ref: str, submission_id: str) -> None:
    """Creation can succeed before the request records its draft ID."""
    conn.execute(
        """UPDATE product.audit_drafts d SET task_completion_reason = 'replaced', updated_at = now()
           FROM product.draft_writeback_targets w
           WHERE d.id = %s AND d.tenant_id = %s AND d.created_by = %s AND d.task_completion_reason IS NULL AND d.status = 'open'
             AND w.draft_id = d.id AND w.provider = 'meego' AND w.object_kind = 'work_item' AND w.object_ref = %s
             AND NOT EXISTS (SELECT 1 FROM product.audit_rounds r WHERE r.source_draft_id = d.id)""",
        (part_id(submission_id, "task"), tenant_id, owner, object_ref),
    )


def _processing_seconds(claimed: dict) -> float:
    return claimed.get("processing_seconds", 0) + (monotonic() - claimed["started"])


def overdue(claimed: dict) -> bool:
    return _processing_seconds(claimed) >= PREPARATION_LIMIT.total_seconds()


# The preparing job ---------------------------------------------------------------


def claim(product, worker_ident: str) -> dict | None:
    """One due preparation. One whose process was lost is taken again: every step is idempotent."""
    with product._conn() as conn, conn.transaction():
        row = conn.execute(
            f"""SELECT id, tenant_id, payload, attempt FROM engine.jobs WHERE kind = '{KIND}' AND status IN ('queued', 'leased')
               AND (lease_until IS NULL OR lease_until < now()) ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT 1""",
        ).fetchone()
        if row is None or runtime_config.intake_paused(conn):
            return None
        # Reserve one lease until release records the measured duration. A lost
        # worker consumes at most its lease, never the time waiting for a successor.
        reserved = row[2].get("processing_seconds", 0) + PREPARATION_LEASE.total_seconds()
        conn.execute(
            """UPDATE engine.jobs SET status = 'leased', attempt = attempt + 1, lease_owner = %s, lease_until = now() + %s, payload = payload || %s,
               result = '{"state":"preparing","reason":null}'::jsonb, updated_at = now() WHERE id = %s""",
            (worker_ident, PREPARATION_LEASE, Jsonb({"processing_seconds": reserved}), row[0]),
        )
        return {"id": str(row[0]), "tenant_id": str(row[1]), "worker": worker_ident, "attempt": row[3] + 1, **row[2], "started": monotonic()}


def note(product, claimed: dict, patch: dict) -> None:
    """Keep what a preparation decided on its job at once, while this worker holds it: taken up again, it decides the same."""
    with product._conn() as conn, conn.transaction():
        conn.execute(
            f"UPDATE engine.jobs SET payload = payload || %s, updated_at = now() WHERE id = %s AND kind = '{KIND}' AND lease_owner = %s AND attempt = %s AND status = 'leased'",
            (Jsonb(patch), claimed["id"], claimed["worker"], claimed["attempt"]),
        )
    claimed.update(patch)


def release(product, claimed: dict, *, done: bool = False, delay: timedelta = timedelta(seconds=3), payload: dict | None = None) -> None:
    """Put the preparation back to be taken up after ``delay``, or end it."""
    with product._conn() as conn, conn.transaction():
        conn.execute(
            f"""UPDATE engine.jobs SET status = %s, lease_owner = NULL, lease_until = {"NULL" if done else "now() + %s"}, payload = payload || %s,
               result = %s, updated_at = now() WHERE id = %s AND kind = '{KIND}' AND lease_owner = %s AND attempt = %s AND status = 'leased'""",
            (
                "succeeded" if done else "queued",
                *([] if done else [delay]),
                Jsonb({**(payload or {}), "processing_seconds": _processing_seconds(claimed)}),
                Jsonb({"state": "done" if done else "preparing", "reason": None}),
                claimed["id"],
                claimed["worker"],
                claimed["attempt"],
            ),
        )


# What a work item shows ---------------------------------------------------------------


def latest_round(conn, tenant_id: str, object_ref: str, *, scope: Mapping | None) -> dict | None:
    """The latest acceptance in this scope, numbered across the work item."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """SELECT r.id, r.execution, r.created_at, w.display_number AS number
               FROM product.meego_submissions s JOIN product.audit_rounds r ON r.id = s.round_id AND r.tenant_id = s.tenant_id
               JOIN product.round_writeback_targets w ON w.round_id = r.id AND w.object_ref = s.object_ref AND w.provider = 'meego' AND w.object_kind = 'work_item'
               WHERE s.tenant_id = %s AND s.object_ref = %s AND s.state = 'accepted' AND s.contract->'scope' = %s
               ORDER BY w.display_number DESC LIMIT 1""",
            (tenant_id, object_ref, Jsonb(scope) if scope else None),
        )
        return cur.fetchone()


def round_summary(conn, tenant_id: str, object_ref: str, *, space: Space, listed: Mapping, basis: str, scope: Mapping | None) -> tuple[dict | None, dict]:
    """Return a public summary and separate private facts for the caller's visibility and delivery checks."""
    row = latest_round(conn, tenant_id, object_ref, scope=scope)
    if row is None:
        return None, {"accepted": None, "opinion": None, "has_sheet": False, "writeback": None, "sources_visible": True, "changed": False}
    round_id = str(row["id"])
    # Keep unmatched ledger rows too. A partial, aggregate or external charge cannot prove an enterprise debit.
    rows = conn.execute(
        """SELECT i.file_version_id::text, i.role, u.ai_item_id, u.consumed_points, u.is_free_trial
           FROM (SELECT file_version_id, role FROM product.round_inputs WHERE round_id = %(round)s) i
           FULL JOIN (SELECT file_version_id, ai_item_id, consumed_points, is_free_trial FROM product.usage_events
                      WHERE round_id = %(round)s AND tenant_id = %(tenant)s) u USING (file_version_id)""",
        {"round": round_id, "tenant": tenant_id},
    ).fetchall()
    inputs = {role: {version for version, kind, *_ in rows if kind == role} for role in ("target", "reference")}
    reconciled = all((role == "target" and trial and points == audit_usage_points(1)) or (role == "reference" and points is None) for _, role, _, points, trial in rows)
    accepted = kept_materials(conn, round_id, tenant_id=tenant_id, space=space)
    materials = accepted["materials"] if accepted else None
    if materials:
        materials = remaining_materials(materials, listed, inputs["target"] | inputs["reference"])
    finished = row["execution"] in {"completed", "failed"}
    result = jobs_of(conn, round_id)[RESULT] if finished else None
    payload = result["payload"] if result else {}
    opinion = payload.get("opinion")
    incomplete = row["execution"] == "failed" or (opinion and opinion["conclusion"] == "INCOMPLETE")
    summary = {
        "id": round_id,
        "number": row["number"],
        "state": row["execution"] if finished else "running",
        "outcome": ("incomplete" if incomplete else "complete") if finished else None,
        "supplier_items": opinion["counts"]["supplier"] if opinion else None,
        "missing_items": opinion.get("missing_items") if opinion else None,
        "settled": finished and (isinstance(opinion, dict) or (result is not None and result["status"] in {"succeeded", "cancelled", "failed"})),
        "materials": {"count": len(inputs["target"]), "references": len(inputs["reference"])},
    }
    return summary, {
        "accepted": accepted,
        "inputs": inputs,
        "charges": [(item, points) for _, role, item, points, _ in rows if role == "target"] if reconciled else [],
        "opinion": opinion,
        "has_sheet": bool(result and result["has_sheet"]),
        "writeback": _writeback_state(result),
        "sources_visible": sources_visible(materials, listed["visible_sources"]),
        "changed": accepted is not None and materials is not None and basis_key(accepted["customer"], materials, accepted["contract"]["scope"]) != basis,
        "checks_receipt": checks_receipt(payload, accepted, row["number"]),
    }


def round_items(conn, tenant_id: str, object_ref: str, listed: Mapping, *, customer: str | None, scope: Mapping | None = None, space: Space | None = None) -> dict:
    """List frozen supplier items for the current inputs if the caller can see every original."""
    empty: dict = {"state": "none", "round": None, "groups": []}
    row = latest_round(conn, tenant_id, object_ref, scope=scope)
    if row is None or row["execution"] not in {"completed", "failed"}:
        return empty
    round_id = str(row["id"])
    accepted = kept_materials(conn, round_id, tenant_id=tenant_id, space=space)
    if accepted is None or accepted["voided"]:
        return empty
    materials = accepted["materials"]
    files = listed["files"]
    kept = remaining_materials(materials, listed, input_versions(conn, round_id)) if materials else None
    if not kept or not sources_visible(kept, listed["visible_sources"]):
        return {**empty, "state": "unavailable"}
    if basis_key(accepted["customer"], kept, accepted["contract"]["scope"]) != basis_key(customer, files, scope):
        return empty
    result = jobs_of(conn, round_id, with_sheet=True)[RESULT]
    payload = result["payload"] if result else {}
    sheet = payload.get("sheet")
    number = payload.get("opinion", {}).get("number")
    if not isinstance(sheet, dict) or number != row["number"]:
        return empty
    keys = source_keys(materials)
    names = attachment_names(materials, files)
    groups = []
    for group in sheet["groups"]:
        row = dict(group)
        version = row.pop("file_version_id")
        if row["kind"] == "file" and (field := names.get(version)):
            row["field_name"] = field
        if row["kind"] == "file" and version in keys:
            row["source_key"] = keys[version]
        groups.append(row)
    return {
        "state": "shown",
        "round": {"id": round_id, "number": number},
        "groups": groups,
        "_checks": (checks_receipt(payload, accepted, number), sheet, payload["opinion"]["counts"], materials),
    }


def _writeback_state(job: dict | None) -> str | None:
    if job is None or job["status"] == "cancelled":
        return None
    if job["status"] == "succeeded":
        return "done"
    result = job["result"]
    failed = job["status"] == "failed"
    if failed and result.get("reason") == "writeback_outputs_changed":
        return "configuration"
    # Checking the materials alone is not delivery. Count only confirmed output fields.
    steps = job["payload"].get("steps", {})
    if any((step := steps.get(role)) and step.get("digest") and step.get("state") in {"written", "unchanged"} for role in ("opinion", "checks")):
        return "partial_failed" if failed else "partial"
    if failed:
        return "failed"
    if result.get("state") in {"waiting_writer", "unknown", "unavailable", "retry", "failed"}:
        return "recovering"
    return "pending"


def void(conn, round_id: str) -> bool:
    """Record the first verified change to the round's input basis."""
    return bool(
        conn.execute(
            """UPDATE product.meego_submissions SET voided_at = now()
               WHERE round_id = %s AND state = 'accepted' AND voided_at IS NULL RETURNING 1""",
            (round_id,),
        ).fetchone()
    )
