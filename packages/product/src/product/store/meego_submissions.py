"""Submissions from a Feishu Project space, the space settings they follow, and what a work item shows (ADR 0003).

A space says, per work item type, whose rules apply (the customer), which attachment field holds which document type
or is only compared against, and where a review's result is written in the customer's own fields. A supplier only
submits. The submission is 'preparing' while the server, as that supplier, reads the bound fields, prepares the task
and confirms it through the space's approvals; it then waits for approval, is accepted, or is blocked with the reason.
A work item has one submission in hand at a time: a new one replaces the one preparing or waiting, and none is taken
while a round of the work item is being audited. The same request is taken once; asking again returns what became of
it.

An accepted submission remembers the files it read and the node it was asked from, what became of handing that node
in (``mark_handin``), and whether its round's conclusion still stands (``void``).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from product.customers import CUSTOMERS, find, type_names
from product.identity import PROVIDER_MEEGO, Principal
from product.meego import node as flow_node
from product.meego import sources_visible
from product.meego_configuration import REFERENCE_KINDS, REVIEW_FIELDS
from product.meego_writeback import changed_since, current_pairs, node_refusal_text
from product.opinion_sheet import _clean
from product.store.meego_approvals import Space, close_other_drafts, in_flight, lock_space
from product.store.meego_writebacks import (
    REOPENED,
    RESULT,
    bound_of,
    conclusion_standing,
    items_kept,
    jobs_of,
    kept_items,
    kept_materials,
    queue_void,
    stored_opinion,
    type_fields,
    work_item_rounds,
)

KIND = "meego_submission"
# A submission still preparing after this long is ended: something it waits for is not coming.
PREPARATION_LIMIT = timedelta(hours=6)
# What a submission keeps of each file it read (``meego_submissions.materials``).
MATERIAL_KEYS = ("field_key", "field_name", "uid", "name", "type_code", "reference")
# Why a round's conclusion stops standing: its files changed, the node it was handed in from is under way again by
# other means, or its reviewer returned it.
VOID_CAUSES = ("materials", "reopened", "returned")
HANDIN_STATES = ("done", "refused", "unknown")
# What 「PPAP 审核结论」 must hold for the hand-in node to be completed (ADR 0003, ruling 3).
PASSING = frozenset({"符合", "待审核", "人工放行"})

# What a person reads when a submission cannot be made or ends without its audit starting: what happened, and what to
# do or whom to ask.
REASONS = {
    "meego_space_not_configured": "空间管理员还没有为这类工作项设置 PPAP 预审，请联系空间管理员。",
    "no_bound_fields": "空间管理员还没有选定从哪些栏读文件，请联系空间管理员。",
    "audit_fields_unavailable": "有用于预审的附件栏当前不可用，请联系空间管理员核对「客户与对照表」后再提交。",
    "submission_changed": "递交状态或资料已有变化。这次操作没有执行，请核对最新状态后再决定。",
    "required_attachments": "飞书项目显示本节点还有必填附件未齐。本次未开始审核，未计点。",
    "meego_evidence_unavailable": "当前账号无法核对这份意见所依据的全部资料。",
    "materials_empty": "要审的栏里还没有文件，请先上传文件。",
    "work_item_audit_in_progress": "这个工作项正在审核，请等结果出来后再提交。",
    "submission_preparing": "上一次提交正在准备，请稍等片刻。",
    "node_done": "本节点已完成，资料已递交。",
    "work_item_ended": "工作项已结束，不能再提交。",
    "node_not_started": "本节点还没开始，现在上传的文件不会保存。等节点开始后再上传文件、提交。",
    "release_unverified": "原放行记录与当前流程无法对应，已暂停递交。请由资料评审负责人核实放行。",
    "meego_unreadable": "暂时读不到飞书项目，请稍后再点。",
    "node_not_recognized": "认不出这个控件所在的节点，这次没有提交，请刷新页面后再点。",
    "points_insufficient": "企业的 PPAP 点数不足，这次没有开始审核，请联系空间管理员。",
    "attachment_unreadable": "有附件读不到，这次没有开始审核，请检查附件后重新提交。",
    "no_auditable_files": "要审的栏里没有可以审核的文件，请检查文件后重新提交。",
    "file_not_auditable": "要审的栏里有一份文件不能审核，这次没有开始审核，也没有计点，请换一份能打开的文件后重新提交。",
    "file_in_two_fields": "同一份文件放进了两个栏，这次没有开始审核，也没有计点，请只在对的那个栏里留一份后重新提交。",
    "precheck_blocked": "预检没有通过，请按提示修改文件后重新提交。",
    "meego_access_denied": "提交人已不能查看这个工作项，请联系空间管理员。",
    "meego_unavailable": "暂时连不上飞书项目，请稍后重新提交。",
    "meego_material_changed": "提交后文件改过，请重新提交。",
    "meego_material_unavailable": "暂时读不到工作项里的文件，请稍后重新提交。",
    "preparation_timeout": "准备时间过长，请重新提交。",
    "recognition_failed": "文件没有读完，请稍后重新提交。",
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
    cannot stand (``customer_not_offered``, ``type_not_in_customer``, ``field_bound_twice``, ``field_not_attachment``,
    ``field_type_mismatch``, ``approval_options_invalid``)."""

    def __init__(self, code: str, message: str):
        super().__init__(code)
        self.code, self.message = code, message
        self.status = 400 if code == "invalid_space_settings" else 409


_INVALID = "设置的内容不完整，请刷新页面后重新保存。"
_GONE = "有一个选中的栏在飞书项目里找不到了，请刷新页面后重新选择。"
# Where a review's result goes: what each field is for, and the kinds of field it may be (``meego_configuration.catalog``).
_REVIEW_KINDS = {
    "approval_field_key": ("认可状态", ("select",), "单选栏"),
    "category_field_key": ("条件认可分类", ("select", "text"), "单选栏或文本栏"),
    "deadline_field_key": ("条件认可截止日期", ("date",), "日期栏"),
    "list_field_key": ("条件认可清单", ("attachment",), "附件栏"),
}
_OPTIONS = ("approved_option", "conditional_option", "rejected_option")


def offered_customers() -> list[dict]:
    """The customers a space may choose, each with the document types of its type set: ``[{"code", "name", "types":
    [{"code", "name"}]}]``. A customer's code is its id in the register, as settings keep it."""
    names = type_names()
    return [{"code": customer.id, "name": customer.name, "types": [{"code": code, "name": names.get(code, code)} for code in customer.type_set.types]} for customer in CUSTOMERS if customer.type_set]


def _ordered(customer_id: str, rows: Sequence[Mapping]) -> list[dict]:
    """Bound fields in the order they are read and shown: the audited ones as the customer's type set lists their
    types, then those only compared against, kind by kind."""
    customer = find(customer_id)
    types = list(customer.type_set.types) if customer and customer.type_set else []
    kinds = list(REFERENCE_KINDS)

    def place(row: Mapping) -> tuple:
        order = kinds if row["reference"] else types
        return bool(row["reference"]), order.index(row["type_code"]) if row["type_code"] in order else len(order), row["type_code"], row["field_key"]

    return [{"field_key": row["field_key"], "type_code": row["type_code"], "reference": bool(row["reference"])} for row in sorted(rows, key=place)]


def _settings_public(conn, product, row: dict | None) -> dict | None:
    if row is None:
        return None
    bound = type_fields(conn, str(row["tenant_id"]), row["plugin_id"], row["meego_tenant_key"], row["project_key"], row["work_item_type_key"])
    return {
        "customer": row["customer"],
        "type_fields": _ordered(row["customer"], bound),
        "review_fields": {key: row[key] for key in REVIEW_FIELDS},
        "updated_by": product._display_name(conn, str(row["tenant_id"]), str(row["updated_by"])),
        "updated_at": row["updated_at"].isoformat(),
    }


def _settings_row(conn, space: Space, type_key: str) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """SELECT * FROM product.meego_space_settings
               WHERE tenant_id = %s AND plugin_id = %s AND meego_tenant_key = %s AND project_key = %s AND work_item_type_key = %s""",
            (*space.key, type_key),
        )
        return cur.fetchone()


def space_settings(product, space: Space, type_key: str) -> dict | None:
    """What the space chose for one work item type, or None when nothing is chosen yet: ``{"customer", "type_fields":
    [{"field_key", "type_code", "reference"}], "review_fields": {the seven keys of REVIEW_FIELDS, None where nothing is
    chosen}, "updated_by", "updated_at"}``."""
    with product._conn() as conn:
        return _settings_public(conn, product, _settings_row(conn, space, type_key))


def bound_fields(settings: Mapping | None) -> dict[str, dict]:
    """The fields a space's settings bind, as ``MeegoClient.work_item_files`` takes them: ``{field_key: {"type_code",
    "reference"}}`` in the order they are read. Empty without settings."""
    return bound_of((settings or {}).get("type_fields") or [])


def configured_types(product, space: Space) -> list[str]:
    """The work item types the space chose settings for, the latest chosen first."""
    with product._conn() as conn:
        rows = conn.execute(
            """SELECT work_item_type_key FROM product.meego_space_settings
               WHERE tenant_id = %s AND plugin_id = %s AND meego_tenant_key = %s AND project_key = %s ORDER BY updated_at DESC, work_item_type_key""",
            space.key,
        ).fetchall()
    return [row[0] for row in rows]


def check_review_fields(review: Mapping, known: Mapping[str, Mapping]) -> None:
    """A destination is optional. Once chosen, it must represent every outcome, including on retries."""
    for key, (purpose, kinds, kind_name) in _REVIEW_KINDS.items():
        field_key = review.get(key)
        if field_key is None:
            continue
        if field_key not in known:
            raise SettingsRefused("field_type_mismatch", _GONE)
        if known[field_key].get("type") not in kinds:
            raise SettingsRefused("field_type_mismatch", f"「{known[field_key].get('name') or field_key}」的类型不对：{purpose}要选{kind_name}。")
    if review.get("approval_field_key") and review["approval_field_key"] == review.get("category_field_key"):
        raise SettingsRefused("field_bound_twice", "认可状态和条件认可分类需要各用一个栏，请另选或清空其中一项。")
    options = [review[key] for key in _OPTIONS if review.get(key)]
    if options or review.get("approval_field_key"):
        approval = review.get("approval_field_key")
        if approval is None:
            raise SettingsRefused("approval_options_invalid", "先选认可状态栏，再选它的三个选项。")
        offered = {str(option.get("value")) for option in known[approval].get("options") or ()}
        if len(set(options)) != len(_OPTIONS) or not set(options) <= offered:
            raise SettingsRefused("approval_options_invalid", f"三种结果要各选「{known[approval].get('name') or approval}」里的一个选项，不能重复，请重新选择。")


def _checked_settings(settings: object, catalog: Sequence[Mapping]) -> tuple[str, list[dict], dict]:
    """The customer, bound fields and review fields a configuration request asks to save, or ``SettingsRefused``.

    ``catalog`` is the work item type's own fields as the page chose from them (``meego_configuration.catalog``): a
    field not in it is gone, is PPAP's own or is of an unsupported type."""
    if not isinstance(settings, dict) or set(settings) != {"customer", "type_fields", "review_fields"}:
        raise SettingsRefused("invalid_space_settings", _INVALID)
    rows, review = settings["type_fields"], settings["review_fields"]
    if not isinstance(rows, list) or not isinstance(review, dict) or not set(review) <= set(REVIEW_FIELDS):
        raise SettingsRefused("invalid_space_settings", _INVALID)
    if any(value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 200) for value in review.values()):
        raise SettingsRefused("invalid_space_settings", _INVALID)
    for row in rows:
        shaped = isinstance(row, dict) and set(row) == {"field_key", "type_code", "reference"} and type(row["reference"]) is bool
        if not shaped or any(not isinstance(row[key], str) or not row[key].strip() or len(row[key]) > 200 for key in ("field_key", "type_code")):
            raise SettingsRefused("invalid_space_settings", _INVALID)
    customer = find(settings["customer"]) if isinstance(settings["customer"], str) else None
    if customer is None or customer.type_set is None:
        raise SettingsRefused("customer_not_offered", "选的客户现在不能用，请重新选择客户。")
    known = {str(field["field_key"]): field for field in catalog}

    def name(field_key: str) -> str:
        return str(known[field_key].get("name") or field_key)

    names = type_names()
    audited = [row["type_code"] for row in rows if not row["reference"]]
    for row in rows:
        if row["reference"] and row["type_code"] not in REFERENCE_KINDS:
            raise SettingsRefused("invalid_space_settings", _INVALID)
        # A kind only compared against is never audited on its own, whichever customer it is.
        if not row["reference"] and (row["type_code"] not in customer.type_set.types or row["type_code"] in REFERENCE_KINDS):
            raise SettingsRefused("type_not_in_customer", f"「{row['type_code']}」不是{customer.name}的文件类型，请刷新页面后重新选择。")
        if not row["reference"] and audited.count(row["type_code"]) > 1:
            raise SettingsRefused("invalid_space_settings", f"「{names.get(row['type_code'], row['type_code'])}」选了不止一个栏，一种文件只能放在一个栏里。")
    review = {key: (review.get(key) or None) for key in REVIEW_FIELDS}
    # One field holds one thing: a document type, a kind compared against, or the condition list PPAP uploads.
    chosen = [row["field_key"] for row in rows] + ([review["list_field_key"]] if review["list_field_key"] else [])
    for field_key in chosen:
        if field_key not in known:
            raise SettingsRefused("field_not_attachment", _GONE)
        if chosen.count(field_key) > 1:
            raise SettingsRefused("field_bound_twice", f"「{name(field_key)}」被选了不止一次，一个栏只能选一次。")
    for row in rows:
        if known[row["field_key"]].get("type") != "attachment":
            raise SettingsRefused("field_not_attachment", f"「{name(row['field_key'])}」不是附件栏，不能用来放文件。")
    check_review_fields(review, known)
    return customer.id, [{"field_key": row["field_key"], "type_code": row["type_code"], "reference": row["reference"]} for row in rows], review


def save_space_settings(product, principal: Principal, space: Space, type_key: str, settings: object, catalog: Sequence[Mapping]) -> dict:
    """Save a space administrator's choice for one work item type, replacing what was chosen before: the customer, what
    each attachment field holds, and where a review's result is written. Returns it as ``space_settings`` does.

    ``settings`` is ``{"customer", "type_fields": [{"field_key", "type_code", "reference"}], "review_fields": {...}}``;
    ``catalog`` the type's fields as ``MeegoConfiguration.prepare`` read them just now. An audited field's type is one
    of the customer's, each type in one field at most; a field only compared against names its kind
    (``REFERENCE_KINDS``), and one kind may sit in several fields; no field is chosen twice, the condition list's
    included. The review fields may all be empty: what is not chosen is not written. ``SettingsRefused`` says what
    cannot be saved; nothing is saved then.
    """
    customer, rows, review = _checked_settings(settings, catalog)
    if principal.provider != PROVIDER_MEEGO or principal.tenant_id != space.tenant_id:
        raise KeyError("missing")
    columns = ", ".join(REVIEW_FIELDS)
    with product._conn() as conn, conn.transaction():
        conn.execute(
            f"""INSERT INTO product.meego_space_settings
               (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, customer, {columns}, updated_by)
               VALUES (%s, %s, %s, %s, %s, %s, {", ".join(["%s"] * len(REVIEW_FIELDS))}, %s)
               ON CONFLICT (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key)
               DO UPDATE SET customer = EXCLUDED.customer, {", ".join(f"{key} = EXCLUDED.{key}" for key in REVIEW_FIELDS)}, updated_by = EXCLUDED.updated_by, updated_at = now()""",
            (*space.key, type_key, customer, *(review[key] for key in REVIEW_FIELDS), principal.user_id),
        )
        conn.execute(
            "DELETE FROM product.meego_type_fields WHERE tenant_id = %s AND plugin_id = %s AND meego_tenant_key = %s AND project_key = %s AND work_item_type_key = %s",
            (*space.key, type_key),
        )
        for row in rows:
            conn.execute(
                """INSERT INTO product.meego_type_fields (tenant_id, plugin_id, meego_tenant_key, project_key, work_item_type_key, field_key, type_code, reference, updated_by)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (*space.key, type_key, row["field_key"], row["type_code"], row["reference"], principal.user_id),
            )
        return _settings_public(conn, product, _settings_row(conn, space, type_key)) or {}


# Submissions -------------------------------------------------------------------


def _job_id(submission_id: str) -> str:
    return str(uuid.uuid5(uuid.UUID(submission_id), KIND))


def submission_visit(product, submission_id: str) -> dict | None:
    """Both immediate acceptance and approval after a wait consult the same original click."""
    with product._conn() as conn:
        job = conn.execute("SELECT payload->'visit' FROM engine.jobs WHERE id = %s AND kind = %s", (_job_id(submission_id), KIND)).fetchone()
    visit = job[0] if job else None
    if isinstance(visit, dict):
        # In-flight jobs may include the submitter’s assignment. It does not identify a node visit.
        visit.pop("owner", None)
    return visit


def public(conn, product, row: dict, visible: set[tuple[str, str]]) -> dict:
    reason = row["reason_code"]
    if reason and not sources_visible(row["materials"], visible):
        reason = "meego_evidence_unavailable"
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


def material_selection(files: Sequence[Mapping]) -> list[tuple[str, str, str, bool]]:
    """File identities, their bound fields and their role in this submission, independent of listing order."""
    return sorted((file["field_key"], file["uid"], file["type_code"], file["reference"]) for file in files)


def submit(
    product,
    submitter: Principal,
    space: Space,
    user_key: str,
    object_ref: str,
    request_id: str,
    settings: dict,
    work_item_name: str,
    node_key: str | None,
    visit: dict | None,
    files: Sequence[Mapping],
    expected_round_id: str | None,
    visible: set[tuple[str, str]],
) -> tuple[dict, bool]:
    """Take one submission of a work item, or return the one this request already made. ``settings`` are the space's;
    ``node_key`` is the state key of the node the control it was asked from sits in, None when that cannot be told:
    once the round passes, that node is the one handed in."""
    with product._conn() as conn, conn.transaction():
        lock_space(conn, space)
        known = _row(conn, request_id, lock=True)
        if known is not None:
            if (str(known["tenant_id"]), known["object_ref"], str(known["submitted_by"])) != (submitter.tenant_id, object_ref, submitter.user_id):
                raise ValueError("idempotency_conflict")
            return public(conn, product, known, visible), False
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
               (id, tenant_id, submitted_by, plugin_id, meego_tenant_key, user_key, object_ref, state, work_item_name, customer, node_key, materials)
               VALUES (%s, %s, %s, %s, %s, %s, %s, 'preparing', %s, %s, %s, %s)""",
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
                node_key,
                Jsonb([{key: file[key] for key in MATERIAL_KEYS} for file in files]),
            ),
        )
        conn.execute(
            """INSERT INTO engine.jobs (id, tenant_id, kind, payload, status, result)
               VALUES (%s, %s, %s, %s, 'queued', '{"state":"queued","reason":null}'::jsonb)""",
            (_job_id(request_id), submitter.tenant_id, KIND, Jsonb({"submission_id": request_id, "visit": visit})),
        )
        return public(conn, product, _row(conn, request_id) or {}, visible), True


def read(product, tenant_id: str, object_ref: str, request_id: str, visible: set[tuple[str, str]]) -> dict | None:
    """One submission of this work item, as it stands."""
    with product._conn() as conn:
        row = _row(conn, request_id)
        if row is None or str(row["tenant_id"]) != tenant_id or row["object_ref"] != object_ref:
            return None
        return public(conn, product, row, visible)


def latest(conn, product, tenant_id: str, object_ref: str, visible: set[tuple[str, str]]) -> dict | None:
    """The work item's latest submission, whatever became of it."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT * FROM product.meego_submissions WHERE tenant_id = %s AND object_ref = %s ORDER BY created_at DESC, id DESC LIMIT 1",
            (tenant_id, object_ref),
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


def record(product, submission_id: str, **values) -> bool:
    """Record what preparing learned while the submission is still preparing: the work item's name
    (``work_item_name``), the files it read in the bound fields (``materials``: ``[{"field_key", "field_name", "uid",
    "name", "type_code", "reference"}]``, every one of them, audited or not), the task (``draft_id``)."""
    allowed = {"work_item_name", "materials", "draft_id"}
    if not values or not set(values) <= allowed:
        raise ValueError("invalid_submission_update")
    if "materials" in values:
        values["materials"] = Jsonb([{key: file[key] for key in MATERIAL_KEYS} for file in values["materials"]])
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
                     LEFT JOIN product.meego_submissions s ON s.round_id = r.id AND s.state = 'accepted'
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
        # A round that did not run to its end lists nothing for the SQE, whatever its checks counted.
        checks = 0 if opinion["conclusion"] == "INCOMPLETE" else counts.get("customer", 0) + counts.get("technical", 0)
        return {"conclusion": opinion["conclusion"], "supplier_items": counts["supplier"], "check_items": checks, "finished_at": history["updated_at"]}
    counts = history["result_counts"]
    supplier = counts["NG"]
    undecided = counts["UNABLE"] + history["uncovered_count"] or history["has_execution_error"] or counts["ERR"] > 0
    conclusion = "INCOMPLETE" if history["execution"] == "failed" else "NG" if supplier else "UNKNOWN" if undecided else "PASS"
    # How many items the SQE checks is known only from the round's own opinion.
    return {"conclusion": conclusion, "supplier_items": supplier, "check_items": None, "finished_at": history["updated_at"]}


def round_summary(product, conn, tenant_id: str, object_ref: str) -> dict | None:
    """The work item's latest accepted round as its PPAP control reads it. ``outcome``: "incomplete" for a finished round
    that did not run to its end (no conclusion is written for it), "complete" for any other finished one. ``settled``:
    what the round decided is kept, or its result writeback ended; until then a finished round's figures may change.
    ``check_items``: how many items wait for the SQE's stance, once the round's opinion is kept. The conclusion itself
    is the field's alone."""
    row = latest_round(conn, tenant_id, object_ref)
    if row is None:
        return None
    state = {"completed": "completed", "failed": "failed"}.get(row["execution"], "running")
    summary = {"id": str(row["id"]), "number": row["number"], "state": state, "outcome": None, "supplier_items": None, "check_items": None, "finished_at": None, "settled": False}
    if state != "running":
        outcome = round_outcome(product, conn, tenant_id, str(row["id"]))
        # A round that failed is incomplete also when an earlier version kept another conclusion for it.
        incomplete = outcome["conclusion"] == "INCOMPLETE" or state == "failed"
        checks = 0 if incomplete and outcome["check_items"] is not None else outcome["check_items"]
        summary.update(outcome=("incomplete" if incomplete else "complete"), supplier_items=outcome["supplier_items"], check_items=checks, finished_at=outcome["finished_at"])
    return summary


def items_round(conn, round: dict | None) -> str | None:
    """The latest round (``round_summary``) when the node control can list its items: they are kept, and its result is
    written to the work item, so 「PPAP 审核意见」 holds this round. None otherwise (still running, not written, did not run
    to its end, or ended before items were kept)."""
    return round["id"] if round is not None and round["state"] != "running" and items_kept(conn, round["id"]) else None


def round_items(conn, tenant_id: str, object_ref: str, visible: set[tuple[str, str]], files: Sequence[Mapping]) -> dict:
    """The supplier's items of the work item's latest round as the node control lists them, by the same test as
    ``items_round``. Nothing is computed again: they are the copy the round's records were written from. What the SQE
    takes a stance on is not listed: only the owner of the node that follows reads it (``meego_review.pending_items``)."""
    row = latest_round(conn, tenant_id, object_ref)
    kept = kept_items(conn, str(row["id"])) if row is not None and row["execution"] in {"completed", "failed"} else None
    if row is None or kept is None:
        return {"state": "none", "round": None, "groups": []}
    materials = kept_materials(conn, str(row["id"]))
    if not sources_visible(materials, visible):
        return {"state": "unavailable", "round": None, "groups": []}
    sheet, number = kept
    # The frozen file identifies the source field. Only the current viewer's catalog supplies its displayed name.
    fields_by_file: dict[str, set[str]] = {}
    for material in materials or ():
        fields_by_file.setdefault(_clean(material.get("name")) or "未命名文件", set()).add(material["field_key"])
    field_names = {file["field_key"]: file["field_name"] for file in files}
    groups = []
    for group in sheet["groups"]:
        candidates = fields_by_file.get(group.get("file") or "") if group["kind"] == "file" else None
        field = field_names.get(next(iter(candidates))) if candidates and len(candidates) == 1 else None
        groups.append({**group, "field_name": field} if field else group)
    return {"state": "shown", "round": {"id": str(row["id"]), "number": number if number is not None else row["number"]}, "groups": groups}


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


def materials_standing(conn, round: dict | None, files: Sequence[Mapping], fields: Sequence[str], visible: set[tuple[str, str]]) -> dict:
    """The files in the work item's bound fields (``files``, as ``MeegoClient.work_item_files`` lists them; ``fields``
    its ``bound_field_keys``) against its latest accepted round (``round_summary``), which this completes.

    ``changed``: the audited files are not those the round was submitted with, each in its field
    (``meego_writeback.changed_since``: files only compared against do not count; False without a round, or when what
    it read is not known). ``current``: the audited files as read now (``current_pairs``), sorted. ``established`` and
    ``cleared_for_current``: whether what 「PPAP 审核结论」 holds can be taken for the round's and for these files
    (``meego_writebacks.conclusion_standing``).
    """
    if round is None:
        return {"sources_visible": True, "changed": False, "current": [], "established": True, "cleared_for_current": False}
    kept = kept_materials(conn, round["id"])
    current = current_pairs(files, kept)
    standing = conclusion_standing(conn, round["id"], round["state"] != "running", current)
    round["settled"] = standing.pop("settled")
    return {"sources_visible": sources_visible(kept, visible), "changed": changed_since(kept, files, fields), "current": [list(pair) for pair in sorted(current)], **standing}


def in_hand_changed(conn, tenant_id: str, object_ref: str, files: Sequence[Mapping], fields: Sequence[str] | None = None) -> bool:
    """The work item's submission preparing or waiting read other files to audit than its bound fields hold now
    (``files``; ``fields`` the bound fields that reading covered): it would be refused at acceptance
    (``api.meego_submit.materials_unchanged``). False when there is none, or it has not read them yet."""
    row = conn.execute(
        "SELECT materials FROM product.meego_submissions WHERE tenant_id = %s AND object_ref = %s AND state IN ('preparing', 'waiting')",
        (tenant_id, object_ref),
    ).fetchone()
    return bool(row and changed_since(row[0], files, fields))


# Handing the node in, and a conclusion that no longer stands (ADR 0003) -------------------


def handoff(conn, tenant_id: str, object_ref: str) -> dict | None:
    """The work item's latest accepted round as handing in and reviewing read it; None when it has no round.

    ``{"round_id", "node_key"`` (the state key of the node it was submitted from; None on rounds kept before that
    was)``, "handin"`` ("done", "refused", "unknown", or None while nobody tried)``, "handin_reason"`` (why it was not
    done: ``{"code", "fields"}`` as ``meego_writeback.refusal_of`` gives it, else None)``, "handin_by"`` (the user key
    it was last tried as)``, "handed_at"`` (when Feishu Project says the node finished)``, "voided"`` (None, or why the
    conclusion no longer stands: "materials", "reopened", "returned")``, "voided_at", "review_state"`` and
    ``"review_decision"`` (the round's review, None without one)``, "submitter_key"`` and ``"submitted_by"`` (who
    submitted it: their Feishu Project user key and their user id)``, "materials"`` (the files it read, as kept; None
    when not known)``}``. ``product.meego_review.mode`` takes it as it is.
    """
    latest = latest_round(conn, tenant_id, object_ref)
    if latest is None:
        return None
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """SELECT s.node_key, s.handin, s.handin_reason, s.handin_by, s.handed_at, s.void_cause, s.voided_at, s.materials, s.user_key, s.submitted_by::text AS submitted_by,
                      v.state AS review_state, v.decision AS review_decision, v.node_key AS review_node_key, v.created_at AS review_created_at,
                      v.steps->'target'->'binding' AS review_binding, v.steps->'node'->>'began_at' AS review_began_at,
                      coalesce(v.steps->'observed_completion'->>'at', v.steps->'node'->>'at') AS review_finished_at
               FROM product.meego_submissions s LEFT JOIN product.meego_reviews v ON v.round_id = s.round_id AND v.tenant_id = s.tenant_id
               WHERE s.round_id = %s AND s.tenant_id = %s AND s.state = 'accepted'
                 AND NOT EXISTS (SELECT 1 FROM product.meego_installations i
                                  WHERE i.plugin_id = s.plugin_id AND i.project_key = split_part(s.object_ref, '/', 1)
                                    AND (i.disabled_at IS NOT NULL OR i.enabled_at > s.created_at)) LIMIT 1""",
            (latest["id"], tenant_id),
        )
        row = cur.fetchone() or {}
    try:
        reason = json.loads(row["handin_reason"]) if row.get("handin_reason") else None
    except ValueError:
        reason = None
    return {
        "round_id": str(latest["id"]),
        "node_key": row.get("node_key"),
        "handin": row.get("handin"),
        "handin_reason": {"code": str(reason.get("code") or "other"), "fields": [str(name) for name in reason.get("fields") or ()]} if isinstance(reason, dict) and reason.get("code") else None,
        "release": reason.get("release") if isinstance(reason, dict) and isinstance(reason.get("release"), dict) else None,
        "handin_by": row.get("handin_by"),
        "handed_at": row.get("handed_at"),
        "voided": row.get("void_cause"),
        "voided_at": row.get("voided_at"),
        "review_state": row.get("review_state"),
        "review_decision": row.get("review_decision"),
        "review_node_key": row.get("review_node_key"),
        "review_created_at": row.get("review_created_at"),
        "review_binding": row.get("review_binding"),
        "review_began_at": row.get("review_began_at"),
        "review_finished_at": row.get("review_finished_at"),
        "submitter_key": row.get("user_key"),
        "submitted_by": row.get("submitted_by"),
        "materials": row.get("materials"),
    }


def handin_shown(handed: Mapping | None, flow: Mapping | None) -> dict | None:
    """What became of handing the latest round's node in, as the control shows it: ``{"state", "reason": {"code",
    "message"} | None, "node": {"key", "name"} | None}``; None while nobody tried. ``handed`` is ``handoff``'s, ``flow``
    the workflow as read (the node's name is empty when it cannot be read)."""
    if not handed or not handed.get("handin"):
        return None
    reason, key = handed.get("handin_reason"), handed.get("node_key")
    found = flow_node(flow, key)
    return {
        "state": handed["handin"],
        "reason": {"code": reason["code"], "message": node_refusal_text(reason["code"], reason["fields"]) + "。"} if reason else None,
        "node": {"key": key, "name": found["name"] if found else ""} if key else None,
    }


def mark_handin(conn, round_id: str, state: str, *, reason: Mapping | None = None, by: str | None = None, at: datetime | None = None, release: Mapping | None = None) -> bool:
    """Record what became of completing the round's hand-in node: "done" (``at``: when Feishu Project says it finished,
    now when that could not be read), "refused" (``reason``: ``meego_writeback.refusal_of``'s ``{"code", "fields"}``)
    or "unknown". ``by`` is the user key it was tried as. A round handed in stays handed in: False then, and for a
    round no accepted submission stands behind."""
    if state not in HANDIN_STATES:
        raise ValueError("invalid_handin_state")
    # An SQE may release the files and a supplier may retry delivery. The two actions have different authors.
    details: dict = {"code": str(reason.get("code") or "other"), "fields": [str(name) for name in reason.get("fields") or ()]} if reason and state == "refused" else {}
    if release:
        details["release"] = release
    kept = json.dumps(details, ensure_ascii=False) if details else None
    return bool(
        conn.execute(
            """UPDATE product.meego_submissions SET handin = %s, handin_reason = %s, handin_by = %s, handed_at = CASE WHEN %s THEN COALESCE(%s, now()) END
               WHERE round_id = %s AND state = 'accepted' AND handin IS DISTINCT FROM 'done' RETURNING 1""",
            (state, kept, by, state == "done", at, round_id),
        ).fetchone()
    )


def void(conn, round_id: str, cause: str) -> bool:
    """The round's conclusion no longer stands, for ``cause`` (``VOID_CAUSES``). Once only: a round already voided keeps
    its first cause and time. A round its reviewer confirmed to the end is not voided for its files ("materials": they,
    or the space's bindings, changing afterwards leave it as it was reviewed); its node begun again still voids it.
    True when this call voided it."""
    if cause not in VOID_CAUSES:
        raise ValueError("invalid_void_cause")
    return bool(
        conn.execute(
            """UPDATE product.meego_submissions s SET voided_at = now(), void_cause = %s WHERE s.round_id = %s AND s.state = 'accepted' AND s.voided_at IS NULL
               AND (%s <> 'materials' OR NOT EXISTS (SELECT 1 FROM product.meego_reviews v WHERE v.round_id = s.round_id AND v.state = 'done')) RETURNING 1""",
            (cause, round_id, cause),
        ).fetchone()
    )


def unvoid(conn, round_id: str, cause: str) -> bool:
    """Take back a ``void`` for ``cause`` that did not come about: a reviewer's rejection whose rollback Feishu Project
    refused leaves the round as it stood. Only a round voided for that very cause is touched; True when it was."""
    return bool(
        conn.execute(
            "UPDATE product.meego_submissions SET voided_at = NULL, void_cause = NULL WHERE round_id = %s AND state = 'accepted' AND void_cause = %s RETURNING 1",
            (round_id, cause),
        ).fetchone()
    )


def reopened(handed: Mapping | None, flow: Mapping | None) -> bool:
    """The latest round (``handoff``) was handed in and stands, yet the node it was handed in from is under way again,
    or began again after it was handed in: someone reopened it by other means than the round's review. False whenever
    the workflow or the node cannot be read. A round reviewed to its end is reopened like any other: whoever sends the
    work item back to its hand-in node asks for a new round."""
    if not handed or handed.get("handin") != "done" or handed.get("voided") or not handed.get("node_key"):
        return False
    found = flow_node(flow, handed["node_key"])
    if found is None:
        return False
    began, at = found.get("began_at"), handed.get("handed_at")
    return found["state"] == "ongoing" or bool(began and at and began > at)


def void_if_reopened(conn, tenant_id: str, handed: dict | None, flow: Mapping | None) -> bool:
    """Whoever reads the work item with its workflow at hand settles this: when the latest round's node was reopened
    (``reopened``), its conclusion stops standing at once (``void``) and the work item is told (``queue_void``).
    ``handed`` is updated to say so. True when it was voided here."""
    if handed is None or not reopened(handed, flow) or not void(conn, handed["round_id"], REOPENED):
        return False
    queue_void(conn, tenant_id, handed["round_id"], REOPENED)
    handed.update(voided=REOPENED, voided_at=datetime.now(timezone.utc))
    return True


def conclusion_stands(handed: Mapping | None, round: Mapping | None, files: Sequence[Mapping], field_label: str | None, fields: Sequence[str] | None = None) -> bool:
    """The latest round's conclusion still lets its node be handed in: the round ran to its end and its result is
    settled, nothing voided it, the audited fields hold exactly the files it read (``files``, as listed now, and
    ``fields`` the bound fields that listing covered: ``meego_writeback.changed_since``), and 「PPAP 审核结论」 holds
    符合, 待审核 or 人工放行 (``field_label``: its label as read now).

    ``handed`` is ``handoff``'s, ``round`` ``round_summary``'s once ``materials_standing`` completed it. While this
    holds and the node is not handed in, submitting only completes the node: no new round, no charge.
    """
    if not handed or not round or handed.get("voided") or handed.get("materials") is None:
        return False
    if round.get("id") != handed.get("round_id") or round.get("outcome") != "complete" or not round.get("settled"):
        return False
    return field_label in PASSING and not changed_since(handed["materials"], files, fields)
