"""Require the listed content, filled supplier signature fields and a stamp."""

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.packaging import SIGNERS, missing_sections, sign_fields, supplier_roles
from audit.checker_lib.uaes.visual import read_visual_fields
from audit.clauses import ClauseReadError, PreparedProof, clause, read_failure
from audit.contracts import EvidenceSource, GroupContextInput
from audit.proofs import ClauseProof, Met, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated
from audit.tools.audit_diagnostics import visual_field_defect, visual_witnesses
from audit.tools.compare import all_of
from audit.tools.read import read_form_text
from audit.tools.visual import is_present
from documents.original import Original

_CONTENT_QUOTE = (
    "文件内容标题必须包含“包装方案”；文件还必须同时包含“零件基础信息”“供应商基础信息”“包装设计的基本要求”"
    "“针对该零件包装的特殊要求”“包装方案信息”“包装材料清单”六个内容块。以上七项全部满足才通过，否则不通过。"
)
_MARKS_QUOTE = "代表供应商的编制、审核、批准签署栏还须同时具备手写签字与受控印章或公章"


def _content_requirement(label: str) -> str:
    if label.startswith("含"):
        return "文件内容标题含“包装方案”"
    return f"有{label.removesuffix('实质内容')}内容块并写有实际内容，小标题可以不同"


def _gap(point_id: str, label: str, reason: str, sources: tuple[EvidenceSource, ...] = ()) -> Undetermined:
    return Undetermined(gap=UnreadGap(point_id=point_id, scope_label=label, reason=reason, sources=sources))


def _defect(point_id: str, requirement: str, observation: str, quote: str, sources: tuple[EvidenceSource, ...]) -> Violated | Undetermined:
    """A located absence is a defect; one without a located witness is only an open reading."""
    if not sources:
        return _gap(point_id, requirement, observation + "，但缺少可定位的原件依据，需人工复核")
    scope = ReadScope(total=len(sources), checked=len(sources), searched_sources=sources)
    return Violated(defect=ScopeDefect(point_id=point_id, requirement=requirement, observation=observation, rule_quote=quote, scope=scope, sources=sources))


@clause("PKG:1", title="包装方案标题、六个内容块与供应商签署", formats=frozenset({".xlsx", ".xlsm", ".xls", ".docx", ".pdf"}))
def required_content_and_marks(doc: Original, batch: GroupContextInput) -> PreparedProof:
    form = read_form_text(doc)
    reads = OriginalReads(doc)
    outcomes: list[Met | Violated | Undetermined] = []
    # A technical failure never replaces a defect already proved from the original.
    errors: list[tuple[str, str, str]] = []
    try:
        missing, complete, assessed = missing_sections(form, reads)
    except Exception as exc:
        unreadable = read_failure(exc)
        if unreadable.status == "ERR":
            errors.append(("content-read-error", "标题和内容块", unreadable.message))
        else:
            outcomes.append(_gap("content-read", "标题和内容块", unreadable.message))
    else:
        scope = tuple(reads.record(area, inspected) for area, inspected in form.search_areas) if missing else ()
        labels = "、".join(missing)
        if missing and not complete:
            outcomes.append(_gap("content-unread", labels, f"未能在可读取内容中确认{labels}，原件仍有未读取内容", scope))
        else:
            outcomes.extend(_defect(f"content:{label}", _content_requirement(label), f"原件缺少{label}", _CONTENT_QUOTE, scope) for label in missing)
            if missing and not assessed:
                outcomes.append(_gap("content-unassessed", "六个内容块", "文件缺少“包装方案”内容标题，其余正文未归类读取，未据此判断各内容块是否缺失", scope))

    roles = supplier_roles(form, reads, doc)
    absent = [role for role in SIGNERS if role not in roles]
    if absent:
        scope = tuple(reads.record(area, inspected) for area, inspected in form.search_areas)
        labels = "、".join(f"“{role}”" for role in absent)
        if form.unread:
            outcomes.append(_gap("slot-unread", f"供应商{labels}签署栏", "原件仍有未读取内容", scope))
        else:
            outcomes.extend(
                _defect(f"slot:{role}", f"设供应商“{role}”签署栏，栏内手写签字", f"原件中没有“{role}”签署栏" if roles else f"原件中没有供应商“{role}”签署栏", _MARKS_QUOTE, scope) for role in absent
            )
    if roles:
        marks, failure = read_visual_fields(batch.by_audit_id[doc.file_version_id], sign_fields(roles), native=False)
        reads.include(marks.sources)
        if failure:
            reason = "签字和印章未能读取：" + failure.message
            if failure.status == "ERR":
                errors.append(("signature-read-error", "签字和印章", reason))
            else:
                outcomes.append(_gap("signature-unread", "签字和印章", reason, marks.sources))
        elif not marks.sources:
            outcomes.append(_gap("signature-sources", "签署区的签字和印章", "缺少可定位的原件依据，需人工复核"))
        else:
            signed = {role: is_present(marks.state(f"sign_{i}"), unreadable=None) for i, role in enumerate(roles)}
            seal = is_present(marks.state("seal"), unreadable=None)
            shared_area = marks.sources if not marks.observations and len(marks.sources) == 1 else ()
            if all_of((*signed.values(), seal)) is not True:
                for i, role in enumerate(roles):
                    if signed[role] is False:
                        outcomes.append(
                            visual_field_defect(
                                point_id=f"sign:{role}",
                                requirement=f"供应商“{role}”栏手写签字（纯打印体姓名不算，电子手写签名也算）",
                                observation=f"“{role}”栏没有手写签字",
                                rule_quote=_MARKS_QUOTE,
                                witnesses=visual_witnesses(marks, f"sign_{i}", False) or shared_area,
                                fallback=marks.sources,
                            )
                        )
                    elif signed[role] is None:
                        outcomes.append(_gap(f"sign:{role}", f"“{role}”栏手写签字", "尚未从原件核实，需人工复核", marks.sources))
                if seal is False:
                    outcomes.append(
                        visual_field_defect(
                            point_id="seal",
                            requirement="签署区盖受控印章或公章（电子签章也算），一处即可；章面没有“受控”字样的普通部门专用章（如“质量部专用章”）不算",
                            observation="编制、审核、批准签署区没有受控印章或公章（只盖“质量部专用章”这类普通部门专用章的不算），请在签署区加盖受控章或公章",
                            rule_quote=_MARKS_QUOTE,
                            witnesses=visual_witnesses(marks, "seal", False) or shared_area,
                            fallback=marks.sources,
                        )
                    )
                elif seal is None:
                    outcomes.append(_gap("seal", "签署区的受控印章或公章", "尚未从原件核实，需人工复核", marks.sources))
            elif marks.observations:
                for i, role in enumerate(roles):
                    if not visual_witnesses(marks, f"sign_{i}", True):
                        outcomes.append(_gap(f"sign:{role}", f"“{role}”栏手写签字", "缺少该栏专属的可定位目视依据，需人工复核", marks.sources))
                if not visual_witnesses(marks, "seal", True):
                    outcomes.append(_gap("seal", "签署区的受控印章或公章", "缺少印章专属的可定位目视依据，需人工复核", marks.sources))

    sources = tuple(reads.sources)
    if errors and not any(isinstance(outcome, Violated) for outcome in outcomes):
        raise ClauseReadError(errors[0][2], reads.evidence, checks_performed=len(reads.sources))
    outcomes.extend(_gap(point_id, label, reason, sources) for point_id, label, reason in errors)
    if not outcomes:
        passed = "原件标题含“包装方案”，六个内容块均有实际内容；编制、审核、批准签署栏均有手写签字，签署区有印章"
        outcomes.append(Met(witnesses=sources, summary=passed) if sources else _gap("original-facts", "原件事实", "未取得可追溯的原件事实，不能判为通过"))
    return PreparedProof(ClauseProof(outcomes=tuple(outcomes), scope=ReadScope(total=len(sources), checked=len(sources), searched_sources=sources)), evidence=reads.evidence)
