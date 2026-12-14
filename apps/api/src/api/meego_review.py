"""Read and answer the current work item's own pending original facts."""

from __future__ import annotations

from fastapi.responses import JSONResponse
from product.identity import PROVIDER_MEEGO
from product.meego import MeegoError, sources_visible
from product.meego_feedback import text_digest
from product.meego_writeback import basis_key
from product.store import meego_submissions as submissions
from product.store import meego_writebacks as writes
from product.store.meego_review import review
from product.store.store import _as_uuid

_ERRORS = {
    "review_forbidden": (403, "当前账号无权复核，或无法读取本轮原件和核对项。"),
    "submission_changed": (409, "本轮资料或审核范围已变更，请刷新后查看。"),
    "review_unavailable": (409, "当前轮次没有可复核的审核结果。"),
    "review_not_delivered": (409, "核对项尚未写回或已变更，请刷新后再试。"),
    "round_signed": (409, "本轮已签署，不能再复核。"),
    "invalid_review_rationale": (400, "请填写复核理由，最多 2,000 字。"),
    "invalid_fact_answer_request": (400, "请核对复核内容并重新提交。"),
    "fact_question_expired": (409, "该核对项已失效，请刷新后查看。"),
    "fact_question_changed": (409, "该核对项已变更，请刷新后查看。"),
    "fact_answer_conflict": (409, "该核对项已复核，请刷新后查看。"),
    "fact_revision_conflict": (409, "已有新的复核结论，请刷新后查看。"),
    "idempotency_conflict": (409, "复核请求与已提交的内容不一致，请刷新后查看。"),
}


def _checks_error(seen, accepted: dict | None, standing: dict) -> str | None:
    outputs = (seen.settings or {}).get("outputs")
    if not accepted or accepted.get("voided") or not outputs or (standing.get("delivery_outputs") or accepted["contract"]["outputs"]) != outputs:
        return "submission_changed"
    key = outputs.get("checks")
    if not key or not standing.get("checks_written") or standing.get("checks_notice_field") not in (None, key):
        return "review_not_delivered"
    try:
        native = seen.client.field_text(seen.user_key, seen.item, key)
    except MeegoError:
        return "review_forbidden"
    if not native:
        return "review_forbidden"
    if text_digest(native) != standing.get("checks_digest"):
        return "review_not_delivered"
    return None


def checks_readable(seen, accepted: dict | None, standing: dict) -> bool:
    """The viewer can still read this delivery at its actual native destination."""
    return _checks_error(seen, accepted, standing) is None


def _current(store, conn, seen, round_id, body):
    tenant, ref = seen.principal.tenant_id, seen.item.object_ref()
    settings, listed = seen.settings, seen.listed
    latest = submissions.latest_round(conn, tenant, ref)
    accepted = writes.kept_materials(conn, round_id, tenant_id=tenant, space=seen.space)
    if not latest or str(latest["id"]) != round_id or not accepted or accepted["voided"] or not settings:
        raise ValueError("submission_changed")
    if latest["execution"] != "completed" or (body is not None and listed["ended"]):
        raise ValueError("review_unavailable")
    if not listed["audit_fields_available"] or listed.get("basis_unavailable"):
        raise ValueError("review_forbidden")
    basis = basis_key(settings["customer"], listed["files"], settings["scope"])
    if basis != basis_key(accepted["customer"], accepted["materials"], accepted["contract"]["scope"]):
        raise ValueError("submission_changed")
    if not sources_visible(accepted["materials"], listed["visible_sources"]):
        raise ValueError("review_forbidden")
    standing = writes.conclusion_standing(conn, round_id, True, basis)
    if reason := _checks_error(seen, accepted, standing):
        raise ValueError(reason)
    return review(store, conn, seen.principal, seen.space, ref, round_id, accepted["customer"], latest["number"], body)


def review_response(store, seen, round_id, *, authorized: bool, body: dict | None = None) -> JSONResponse:
    """The route resolves SQE authority as the current caller while holding the same work-item lock as delivery."""
    headers = {"Cache-Control": "private, no-store"}
    try:
        if not authorized or seen.principal.provider != PROVIDER_MEEGO:
            raise ValueError("review_forbidden")
        if not _as_uuid(round_id):
            raise ValueError("invalid_fact_answer_request")
        with store._conn() as conn, conn.transaction():
            result = _current(store, conn, seen, round_id, body)
        return JSONResponse(result, headers=headers)
    except ValueError as exc:
        code = str(exc)
        if code not in _ERRORS:
            raise
    status, message = _ERRORS[code]
    return JSONResponse({"error": code, "message": message}, status_code=status, headers=headers)
