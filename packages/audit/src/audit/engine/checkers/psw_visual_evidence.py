"""Deterministic PSW policy over source-located facts; no model verdicts."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal

from audit.models import EvidenceSource
from audit.proofs import ClauseProof, Met, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated, proof_all, proof_any
from audit.tools.audit_ir import Read, Unread
from audit.tools.visual import boolean_visual_proof

_SUBMISSION_CHECKBOX_FIELDS = (
    "dimensional_checked",
    "appearance_checked",
    "material_functional_checked",
    "statistical_checked",
    "requirements_yes_checked",
)
_CONDITIONAL_APPROVAL_WINDOW_DAYS = 92
SIGNATURE_IMAGE_DESCRIPTION = (
    "检查经授权的供方代表签字栏是否有实际的手写签名或签名图片。只有键入、印刷的姓名或空白时为false。其他栏的图片、印章、代表印刷体姓名不能代替签名。看不清图形或不能确认它属于签字栏时返回null。"
)

PSW_RULE_FIELDS: dict[int, dict[str, str]] = {
    3: {
        "psw_stamp_present": "保证书实际盖章",
        "psw_stamp_ends_with_company": (
            "验证目标：实际印章完整文字按阅读顺序最终是否以公司结尾。必须查看完整实际印章，包括外圈、内部和底部用途文字；"
            "外圈有公司名但内部或底部还有质量部、专用章等用途文字时为false。完整可辨且最终以公司结尾才为true；"
            "独立的纯数字防伪或备案编号不属于单位名称或用途文字，不据此否定公司结尾；无法区分编号与用途文字时为null。"
            "清楚不符合为false；看不清、顺序不明或对象归属不明为null。reason简述原图可见依据或不确定原因，不转录全文、不输出推理过程。"
        ),
        "authorization_table_present": (
            "存在实际的部门章授权声明表格或授权正文（说明授权主体、部门和用章授权）；交付物清单、目录、附件列表中仅提到该文件名不算授权表。页面只有清单或保证书而没有实际授权表时为false。"
        ),
        "authorization_company_stamp_present": "实际部门章授权声明中盖有公司章；页面没有实际授权声明时为false。部门章/专用章不是公司章，空白公司章位置或标签不算，无法确认返回null。",
    },
    5: {
        "authorized_signature_present": "仅检查经授权的供方代表签字行是否有实际签字内容；代表印刷体姓名/Print Name、职务及客户签字均不能代替该签字行。清晰可见的空白签字行必须为false。",
        "psw_stamp_present": "保证书实际盖章",
    },
    7: {"submission_any_checked": "提交原因至少一个选项实际被选中", "submission_other_present": "提交原因其他说明有内容"},
    8: {
        "disposition_visible": "存在认可情况字段",
        "approved_checked": "认可情况批准实际被选中",
        "conditional_checked": "认可情况条件批准实际被选中",
        "rejected_checked": "认可情况拒绝实际被选中",
        "dimensional_checked": "提交结果尺寸测量实际被选中",
        "appearance_checked": "提交结果外观标准实际被选中",
        "material_functional_checked": "提交结果材料和功能试验实际被选中",
        "statistical_checked": "提交结果统计过程数据实际被选中",
        "requirements_yes_checked": "这些结果均满足所有图纸和规范要求的是实际被选中",
    },
    9: {
        "approval_date": "只读认可情况栏右侧的顾客签字日期，保留原件年月日。该栏明确空白返回空字符串，未找到或未能看清返回null",
        "disposition_visible": "存在认可情况字段",
        "approved_checked": "认可情况批准实际被选中",
        "conditional_checked": "认可情况条件批准实际被选中",
        "rejected_checked": "认可情况拒绝实际被选中",
    },
    10: {
        "disposition_visible": "存在认可情况字段",
        "approved_checked": "认可情况批准实际被选中",
        "conditional_checked": "认可情况条件批准实际被选中",
        "rejected_checked": "认可情况拒绝实际被选中",
        "comments_present": "条件批准补充评论有内容",
    },
}


PswDatePolicy = Literal["written_ymd", "required_date"]


@dataclass(frozen=True)
class PswPolicy:
    customer: str
    typed_signature: bool
    date: PswDatePolicy
    comment_below: bool
    filled_disposition: bool


PswFacts = Mapping[str, Read[Any] | Unread]
_DISPOSITION = ("approved_checked", "conditional_checked", "rejected_checked")
_LABELS = {
    "psw_stamp_present": "保证书实际盖章",
    "psw_stamp_ends_with_company": "保证书印章完整文字以“公司”结尾",
    "authorization_table_present": "部门章授权声明",
    "authorization_company_stamp_present": "授权声明中的公司章",
    "authorized_signature_present": "经授权的供方代表签字",
    "submission_any_checked": "提交原因至少勾选一项",
    "submission_other_present": "提交原因其他说明有内容",
    "disposition_visible": "认可情况字段",
    "approved_checked": "批准",
    "conditional_checked": "条件批准",
    "rejected_checked": "拒绝",
    "dimensional_checked": "提交结果的尺寸测量已勾选",
    "appearance_checked": "提交结果的外观标准已勾选",
    "material_functional_checked": "提交结果的材料和功能试验已勾选",
    "statistical_checked": "提交结果的统计过程数据已勾选",
    "requirements_yes_checked": "满足图纸和规范要求已勾选“是”",
    "approval_date": "条件批准日期",
    "comments_present": "条件批准已填写补充评论",
}


def _sources(*facts: Read[Any] | Unread) -> tuple[EvidenceSource, ...]:
    return tuple(dict.fromkeys(source for fact in facts for source in ((fact.source, fact.label_source) if isinstance(fact, Read) else (fact.source,)) if source is not None))


def _met(summary: str, *facts: Read[Any] | Unread) -> ClauseProof:
    return ClauseProof(outcomes=(Met(witnesses=_sources(*facts), summary=summary),))


def _gap(point: str, label: str, reason: str, *facts: Read[Any] | Unread) -> ClauseProof:
    return ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id=point, scope_label=label, reason=reason, sources=_sources(*facts))),))


def _violation(point: str, label: str, observation: str, rule_text: str, *facts: Read[Any] | Unread) -> ClauseProof:
    sources = _sources(*facts)
    defect = ScopeDefect(point_id=point, requirement=label, observation=observation, rule_quote=rule_text, scope=ReadScope(total=len(facts), checked=len(facts)), sources=sources)
    return ClauseProof(outcomes=(Violated(defect=defect),))


def _fact(facts: PswFacts, field: str) -> Read[Any] | Unread:
    return facts.get(field, Unread(f"未能从原件确认{_LABELS[field]}"))


def _boolean(facts: PswFacts, field: str) -> Read[bool] | Unread:
    fact = _fact(facts, field)
    if isinstance(fact, Read) and not isinstance(fact.raw, bool):
        return Unread(f"无法确认{_LABELS[field]}的状态", fact.source)
    return fact


def _require(fact: Read[bool] | Unread, field: str, point_id: str, rule_text: str, absent: str) -> ClauseProof:
    label = _LABELS[field]
    point = f"{point_id}:{field}"
    if isinstance(fact, Unread):
        return boolean_visual_proof(point_id=point, scope_label=label, reason=fact.reason, requirement=label, absent_observation=absent, rule_quote=rule_text, sources=_sources(fact))
    if fact.raw:
        return _met(label, fact)
    return _violation(point, label, absent, rule_text, fact)


def psw_stamp_text_ends_with_company(text: str) -> bool:
    return re.sub(r"[\s，。；、,.;:：()（）]", "", text).endswith("公司")


def _stamp(facts: PswFacts, field: str, point_id: str, rule_text: str) -> ClauseProof:
    present = _boolean(facts, "psw_stamp_present")
    ending = facts.get("psw_stamp_ending_text")
    company = _boolean(facts, "psw_stamp_ends_with_company")
    point = f"{point_id}:{field}"
    label = _LABELS[field]
    if isinstance(ending, Read) and isinstance(ending.raw, str) and isinstance(present, Read) and present.raw != bool(ending.raw.strip()):
        return _gap(point, label, "盖章状态与印章文字的读取结果冲突", present, ending)
    if field == "psw_stamp_present":
        return _require(present, field, point_id, rule_text, "未见保证书实际盖章")
    if "psw_stamp_present" in facts and isinstance(present, Unread):
        return _gap(point, label, present.reason, present)
    if isinstance(present, Read) and not present.raw:
        if ending is None and isinstance(company, Read) and company.raw:
            return _gap(point, label, "未见实际盖章，与公司章观察冲突", present, company)
        return _violation(point, label, "保证书上没有印章", rule_text, present)
    absent = "保证书印章完整文字未以“公司”结尾"
    if ending is not None:
        if isinstance(ending, Unread):
            return _require(ending, field, point_id, rule_text, absent)
        if not isinstance(ending.raw, str):
            return _gap(point, label, "印章完整文字未能辨认", ending)
        if psw_stamp_text_ends_with_company(ending.raw):
            return _met(label, ending)
        return _violation(point, label, absent, rule_text, ending)
    return _require(company, field, point_id, rule_text, absent)


def prove_psw_company_stamp(facts: PswFacts, *, rule_text: str, point_id: str) -> ClauseProof:
    return _stamp(facts, "psw_stamp_ends_with_company", point_id, rule_text)


def psw_authorization_gate(stamp: ClauseProof) -> ClauseProof:
    return ClauseProof(outcomes=(Met(witnesses=stamp.cited_sources(), summary="保证书未见以“公司”结尾的印章，需核验部门章授权声明"),))


def prove_psw_authorization(facts: PswFacts, *, rule_text: str, point_id: str) -> ClauseProof:
    """Both observations must concern the same authorization document."""
    table = _boolean(facts, "authorization_table_present")
    seal = _boolean(facts, "authorization_company_stamp_present")
    found = _require(table, "authorization_table_present", point_id, rule_text, "未见实际部门章授权声明")
    if isinstance(table, Read) and not table.raw:
        if isinstance(seal, Read) and seal.raw:
            return _gap(f"{point_id}:authorization_table_present", "部门章授权声明", "同一原件读为无授权声明，却读到声明内盖有公司章", table, seal)
        return found
    stamped = _require(seal, "authorization_company_stamp_present", point_id, rule_text, "声明中未见实际公司章")
    if isinstance(table, Unread) and stamped.status == "NG":
        return stamped
    return proof_all(found, stamped)


def psw_disposition(facts: PswFacts, *, rule_text: str, point_id: str) -> tuple[ClauseProof, str | None]:
    fact = _boolean(facts, "disposition_visible")
    # Confirming the field exists cannot establish its selection or the required follow-up checks.
    if isinstance(fact, Unread):
        return _gap(f"{point_id}:disposition_visible", _LABELS["disposition_visible"], fact.reason, fact), None
    visible = _require(fact, "disposition_visible", point_id, rule_text, "未找到“认可情况”字段")
    if visible.status != "PASS":
        return visible, None
    options = {field: _boolean(facts, field) for field in _DISPOSITION}
    selected = [field for field, fact in options.items() if isinstance(fact, Read) and fact.raw]
    unread = [fact for fact in options.values() if isinstance(fact, Unread)]
    point = f"{point_id}:disposition"
    requirement = "认可情况需且仅需勾选一个选项"
    if len(selected) > 1:
        branch = _violation(point, requirement, "同时勾选" + "、".join(_LABELS[field] for field in selected), rule_text, *(options[field] for field in selected))
    elif unread:
        branch = _gap(point, requirement, "；".join(dict.fromkeys(fact.reason for fact in unread)), *options.values())
    elif not selected:
        branch = _violation(point, requirement, "三个选项均未勾选", rule_text, *options.values())
    else:
        return proof_all(visible, _met(f"认可情况仅勾选{_LABELS[selected[0]]}", *options.values())), selected[0]
    return proof_all(visible, branch), None


def _approval_date(fact: Read[Any] | Unread, rule_text: str, point_id: str, today: date, date_policy: PswDatePolicy) -> ClauseProof:
    point = f"{point_id}:approval_date"
    label = _LABELS["approval_date"]
    if isinstance(fact, Unread):
        return _gap(point, label, fact.reason, fact)
    raw = fact.raw
    if isinstance(raw, datetime):
        observed = raw.date()
    elif isinstance(raw, date):
        observed = raw
    else:
        text = str(raw).strip() if raw is not None else ""
        if not text:
            if raw is None or date_policy == "written_ymd":
                return _gap(point, label, "无法从认可情况日期栏确认条件批准日期", fact)
            return _violation(point, label, "认可情况日期栏为空白", rule_text, fact)
        match = re.fullmatch(r"(\d{4})\s*(?:[-./]|年)\s*(\d+)\s*(?:[-./]|月)\s*(\d+)日?", text) or re.fullmatch(r"(\d{4})(\d{2})(\d{2})", text)
        if not match:
            if date_policy == "written_ymd":
                return _gap(point, label, "无法从认可情况日期栏识别年月日", fact)
            return _violation(point, label, f"认可情况日期栏所填的{text}不是有效日期", rule_text, fact)
        try:
            observed = date(*map(int, match.groups()))
        except ValueError:
            return _violation(point, label, f"原件所写的{text}不是有效的日历日期", rule_text, fact)
    elapsed = (today - observed).days
    if 0 <= elapsed <= _CONDITIONAL_APPROVAL_WINDOW_DAYS:
        return _met(f"条件批准日期{observed}距审核日{today}为{elapsed}天", fact)
    return _violation(point, "条件批准日期不晚于审核日且相距不超过92天", f"原件日期{observed}，审核日{today}，相差{elapsed}天", rule_text, fact)


def prove_psw_observation(
    rule_no: int,
    facts: PswFacts,
    *,
    rule_text: str,
    point_id: str = "psw",
    today: date | None = None,
    date_policy: PswDatePolicy = "required_date",
    authorization: ClauseProof | None = None,
) -> ClauseProof:
    """Evaluate the frozen warrant clause with field-specific original evidence."""
    if rule_no == 3:
        stamp = prove_psw_company_stamp(facts, rule_text=rule_text, point_id=point_id)
        if stamp.fact_questions:
            authorized = authorization if authorization is not None else prove_psw_authorization(facts, rule_text=rule_text, point_id=point_id)
            if authorized.status == "PASS":
                # The clause requires review of unread stamp text before using the authorization.
                return ClauseProof(outcomes=stamp.outcomes)
            if authorized.status != "NG":
                authorized = ClauseProof(
                    outcomes=(
                        Undetermined(gap=UnreadGap(point_id=f"{point_id}:authorization", scope_label="部门章授权声明", reason="授权声明或其中的公司章尚未核实", sources=authorized.cited_sources())),
                    )
                )
            return proof_any(stamp, authorized, point_id=point_id, requirement="保证书有公司章或有盖公司章的部门章授权声明", rule_quote=rule_text)
        if stamp.status != "NG":
            return stamp
        authorized = authorization if authorization is not None else prove_psw_authorization(facts, rule_text=rule_text, point_id=point_id)
        return proof_all(psw_authorization_gate(stamp), authorized)
    if rule_no == 5:
        signature = _require(_boolean(facts, "authorized_signature_present"), "authorized_signature_present", point_id, rule_text, "缺少经授权的供方代表签字")
        return proof_all(signature, _stamp(facts, "psw_stamp_present", point_id, rule_text))
    if rule_no == 7:
        selected = _require(_boolean(facts, "submission_any_checked"), "submission_any_checked", point_id, rule_text, "提交原因没有选中项")
        other = _require(_boolean(facts, "submission_other_present"), "submission_other_present", point_id, rule_text, "其他说明为空")
        return proof_any(selected, other, point_id=point_id, requirement="提交原因至少勾选一项或填写其他说明", rule_quote=rule_text)
    if rule_no not in (8, 9, 10):
        raise ValueError(f"unsupported PSW rule {rule_no}")
    selection, checked = psw_disposition(facts, rule_text=rule_text, point_id=point_id)
    if rule_no == 8 and checked == "approved_checked":
        boxes = (_require(_boolean(facts, field), field, point_id, rule_text, "此项未勾选") for field in _SUBMISSION_CHECKBOX_FIELDS)
        return proof_all(selection, *boxes)
    if checked == "conditional_checked":
        if rule_no == 9:
            return proof_all(selection, _approval_date(_fact(facts, "approval_date"), rule_text, point_id, today or date.today(), date_policy))
        if rule_no == 10:
            return proof_all(selection, _require(_boolean(facts, "comments_present"), "comments_present", point_id, rule_text, "补充评论为空"))
    return selection
