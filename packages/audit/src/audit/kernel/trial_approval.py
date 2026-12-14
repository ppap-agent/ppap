"""TA:1 is the conjunction of six observations on the scoped original and its typed same-round counterpart."""

import re
from pathlib import Path

from documents.original import Original

from audit.checker_core import _contains_excerpt
from audit.checker_lib.source_facts import UnknownFact
from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.resources.trial import (
    BASELINE_LABELS,
    COUNTERPART_KINDS,
    COUNTERPART_LABELS,
    CUSTOMER_HEADINGS,
    FORMATS,
    PART_LABELS,
    ROUTING_AREA,
    SUPPLIER_HEADINGS,
)
from audit.checker_lib.uaes.trial import FormMarks, labelled_identifiers, part_key
from audit.clauses import ClauseReadError, PreparedProof, UnreadableOriginal
from audit.contracts import EvidenceSource, GroupContextInput
from audit.kernel.table_receipts import unread_point
from audit.models import ExcelCell, PdfCell, WordCell
from audit.proofs import (
    BooleanFactEvaluation,
    ClauseProof,
    ConflictDefect,
    EqualsExpect,
    FactQuestion,
    Met,
    PointOutcome,
    ReadScope,
    ScopeDefect,
    TargetDefect,
    TrialApproval,
    Violated,
    observed_defect,
)
from audit.tools.audit_diagnostics import visual_witnesses
from audit.tools.batch import has_unavailable_counterpart, original_name, related_files, version_of
from audit.tools.compare import compact, inline_field_value, missing, same_unique
from audit.tools.locate import source_title_location
from audit.tools.read import read_form_text
from audit.tools.visual import is_present, read_visual_fields

_AREAS = "包含“流转记录”“试装结论”“检验结论”三个区域"
_FLOW = "流转记录中同时存在“流程结束”“流程完成”两项内容"
_SIGNATURE = "按职能栏认定，工艺、质量、项目工程师三方中至少两方签署；模板设全部三栏的，按模板要求全部签署。签字须为手写签名或电子签章，打印体姓名不构成签字"
_PART_NUMBER = "所载试装零件号与本次提交的零件号一致"
_SLOTS = "UAES侧工艺、质量、项目工程师三方中至少两方的签字栏用手写签名或电子签章签署；模板设全部三栏的，三栏都签"


def _part_defect(actual: str, expected: str, basis_role: str, target_sources: list[EvidenceSource], peer_sources: list[EvidenceSource], detail: str) -> PointOutcome:
    sources = (*target_sources, *peer_sources)
    if not target_sources or not peer_sources:
        return unread_point("part-number", "零件号一致性", detail + "；两侧取值尚无完整的原件定位", sources)
    target, peer = target_sources[0], peer_sources[0]
    distinct = (target.file_version_id, target.locator) != (peer.file_version_id, peer.locator)
    authority_located = _contains_excerpt(expected, peer.excerpt)
    expect = EqualsExpect(authority_value=expected, authority_source=peer, authority_role=basis_role) if expected.strip() else None
    authority_exact = expect is not None and (not expect.is_violated_by(peer.excerpt) if peer.kind == "structure" and isinstance(peer.locator, (ExcelCell, PdfCell, WordCell)) else authority_located)
    actual_located = _contains_excerpt(actual, target.excerpt)
    inline_label = (
        next(
            (
                label
                for line in target.excerpt.splitlines()
                if len(parts := re.split("[:：=]", line, maxsplit=1)) == 2 and (label := parts[0].strip()) and inline_field_value(target.excerpt, label) == actual.strip()
            ),
            None,
        )
        if target.kind == "structure" and target.excerpt.strip() != actual.strip()
        else None
    )
    if distinct and authority_exact and expect is not None and (target.kind != "structure" or target.excerpt.strip() == actual.strip() or inline_label is not None):
        return Violated(
            defect=TargetDefect(
                point_id="part-number",
                field="零件号",
                source=target,
                actual=actual,
                inline_label=inline_label,
                expect=expect,
                rule_quote=_PART_NUMBER,
            )
        )
    if distinct and (target.kind != "structure" or actual_located) and (peer.kind != "structure" or authority_located):
        return Violated(
            defect=ConflictDefect(
                point_id="part-number",
                field="零件号",
                left_role="试装单件号",
                right_role=basis_role,
                left_value=actual,
                right_value=expected,
                left_source=target,
                right_source=peer,
                extra_sources=(*target_sources[1:], *peer_sources[1:]),
            )
        )
    return observed_defect("part-number", _PART_NUMBER, detail + "；零件号不一致", _PART_NUMBER, sources)


def trial_approval(doc: Original, batch: GroupContextInput, selection: TrialApproval) -> PreparedProof:
    reads = OriginalReads(doc)
    text = read_form_text(doc)
    form = FormMarks(
        text,
        reads,
        sections=selection.areas,
        state_section=ROUTING_AREA,
        states=selection.routing,
        choices=selection.choices,
        roles=selection.roles,
        party_prefix="uaes",
        party_headings=CUSTOMER_HEADINGS,
        other_party_headings=SUPPLIER_HEADINGS,
    )
    findings: list[PointOutcome] = []
    questions: list[FactQuestion] = []
    notes: list[str] = []

    def finish(*, remaining: int = 0) -> PreparedProof:
        sources = tuple(reads.sources)
        return PreparedProof(
            ClauseProof(
                outcomes=tuple(findings),
                notes=tuple(notes),
                fact_questions=tuple(questions),
                fact_evaluation=BooleanFactEvaluation(file_version_id=doc.file_version_id, facts={q.field: None for q in questions}, description="UAES各适用职能栏均已签署") if questions else None,
                scope=ReadScope(total=len(sources) + remaining, checked=len(sources), searched_sources=sources),
            ),
            evidence=reads.evidence,
        )

    def absent(point_id: str, description: str, requirement: str, observation: str, quote: str, sources: tuple[EvidenceSource, ...] = ()) -> PointOutcome:
        if text.unread:
            return unread_point(point_id, description, "原件仍有未读内容，尚未核实" + description, sources)
        scope = sources or tuple(reads.record(area, "") for area, _ in text.search_areas)
        return observed_defect(point_id, requirement, observation, quote, scope)

    def met(label: str, reason: str, sources: tuple[EvidenceSource, ...]) -> PointOutcome:
        return Met(witnesses=sources, summary=reason) if sources else unread_point(label, label, "缺少可定位的原件依据")

    for required, observed, label, quote in ((selection.areas, form.areas, "试装单", _AREAS), (selection.routing, form.flow, "流转记录", _FLOW)):
        if label == "流转记录" and ROUTING_AREA not in form.areas:
            continue
        absent_words = missing(required, observed)
        words = "、".join(f"“{word}”" for word in absent_words or required)
        if absent_words:
            findings.append(absent(f"section:{label}", label + "中的" + words, quote, label + "中的" + words + "未见", quote))
        else:
            findings.append(met(label, label + "有" + words, tuple(reads.sources)))

    for label, positive, negative in selection.choices:
        if label not in form.areas:
            continue
        marks = form.picks.get(label, set())
        sources = tuple(form.choice_sources.get(label, ()))
        point_id = f"selection:{label}"
        quote = f"{label}勾选“{positive}”，未勾选或勾选“{negative}”均不通过"
        if len(marks) > 1 or (True, True) in marks:
            findings.append(unread_point(point_id, label, f"“{label}”的勾选不唯一，需人工复核", sources))
        elif (False, True) in marks:
            findings.append(observed_defect(point_id, f"{label}勾选“{positive}”", f"{label}勾选的是“{negative}”", quote, sources))
        elif (True, False) in marks:
            findings.append(met(label, f"{label}勾选“{positive}”", sources))
        else:
            findings.append(absent(point_id, f"“{label}”的勾选", f"{label}勾选“{positive}”", f"“{label}”的勾选为空", quote, sources))

    present = [role for role in selection.roles if role in form.roles]
    if not present:
        findings.append(absent("responsible-slots", "UAES工艺、质量、项目工程师签字栏", _SLOTS, "没有UAES侧工艺、质量、项目工程师签字栏", _SIGNATURE))
    elif len(present) < selection.minimum and not text.unread:
        findings.append(absent("responsible-slots", "至少两个UAES责任职能签字栏", _SLOTS, f"UAES侧只有{present[0]}签字栏", _SIGNATURE))
    elif any(isinstance(finding, Violated) for finding in findings):
        # A proved defect ends the clause before the signatures and part number are read.
        return finish(remaining=2)
    else:
        fields = {role: f"UAES侧“{role}”职能栏有手写签名或电子签章；打印体姓名、空白、只写“/”或“N/A”为false；供应商方签字不算。" for role in present}
        reading, error = read_visual_fields(batch.by_audit_id[doc.file_version_id], fields, native=False)
        reads.include(reading.sources)
        if error and error.status == "ERR":
            raise ClauseReadError(error.message, reads.evidence, checks_performed=len(reads.sources))
        if error and error.status == "NG":
            findings.append(observed_defect("signatures", _SLOTS, error.message, _SIGNATURE, reading.sources))
        elif error or not reading.sources:
            findings.append(unread_point("signatures", "UAES签署", error.message if error else "尚无可定位的UAES签署依据", reading.sources))
        else:
            states = {role: is_present(reading.state(role), unreadable=None) for role in present}
            for role, state in states.items():
                point_id = f"signature:{role}"
                if state is False:
                    findings.append(
                        observed_defect(
                            point_id,
                            f"UAES侧{role}栏有手写签名或电子签章",
                            f"UAES侧{role}栏未签",
                            _SIGNATURE,
                            visual_witnesses(reading, role, False),
                        )
                    )
                elif state is None:
                    sites = visual_witnesses(reading, role, None)
                    findings.append(unread_point(point_id, f"{role}栏的签署", "需从原件复核", sites or reading.sources))
                    if len(sites) == 1:
                        requirement = f"UAES侧{role}栏有手写签名或电子签章"
                        absent_mark = ScopeDefect(
                            point_id=point_id,
                            requirement=requirement,
                            observation=f"UAES侧{role}栏未签",
                            rule_quote=_SIGNATURE,
                            scope=ReadScope(total=1, checked=1),
                            sources=sites,
                        )
                        questions.append(
                            FactQuestion(
                                file_version_id=doc.file_version_id, field=point_id, prompt=f"原件此处的{requirement}吗？", answer_type="boolean", locator=sites[0].locator, when_false=absent_mark
                            )
                        )
                elif witnesses := visual_witnesses(reading, role, True):
                    findings.append(Met(witnesses=witnesses, summary=f"UAES侧{role}栏已签署"))
                else:
                    findings.append(unread_point(point_id, f"{role}栏的签署", "缺少该职能签字栏的定位", reading.sources))
            if len(present) < selection.minimum or len(present) != len(selection.roles) and text.unread:
                findings.append(unread_point("signature-slots", "UAES侧全部适用的签字栏及其签署", "原件仍有未读内容", reading.sources))

    if any(isinstance(finding, Violated) for finding in findings):
        return finish(remaining=1)

    primary = [item for kind, items in batch.by_doc_type.items() if kind in selection.baselines for item in items if item.audit_id != doc.file_version_id]
    primary_gap = has_unavailable_counterpart(batch, selection.baselines, customer="UAES")
    # The platform can deliver an unclassified attachment. Inspect its native title;
    # a filename, an arbitrary part field or a reference in prose does not authorize it.
    classified = {item.audit_id for kind, items in batch.by_doc_type.items() if kind and compact(kind) not in {"unknown", "未知", "未知类型"} for item in items}
    for item in batch.by_audit_id.values():
        if item.audit_id == doc.file_version_id or item.audit_id in classified:
            continue
        if Path(item.file_url).suffix.lower() not in FORMATS:
            primary_gap = True
            continue
        try:
            original = Original(version_of(item), Path(item.file_url))
            title = source_title_location(original.snapshot, selection.baselines)
            if title:
                primary.append(item)
                reads.record(*title, version_of(item))
        except (OSError, ValueError):
            primary_gap = True
    peers = primary if primary or primary_gap else related_files(batch, doc.file_version_id, COUNTERPART_KINDS, customer="UAES")
    labels = BASELINE_LABELS if primary else COUNTERPART_LABELS
    basis_role = "送审件号基准" if primary else "PSW客户零件号"
    unavailable = primary_gap if primary else primary_gap or has_unavailable_counterpart(batch, COUNTERPART_KINDS, customer="UAES")
    if not peers:
        findings.append(unread_point("part-number", "送审件号基准", "同批件号基准已提交但无法读取，尚不能完成比对" if unavailable else "没有读到可比对的送审件号基准或同批 PSW 客户零件号"))
    else:
        try:
            own = labelled_identifiers(doc, PART_LABELS, reads)
            basis: dict[str, list[EvidenceSource]] = {}
            for item in peers:
                counterpart = Original(version_of(item), Path(item.file_url))
                values = labelled_identifiers(counterpart, labels, reads)
                if not values:
                    raise UnknownFact(f"未能从《{original_name(item)}》读取{basis_role if primary else '客户零件号'}")
                for value, bound_sources in values.items():
                    basis.setdefault(value, []).extend(bound_sources)
        except UnknownFact as exc:
            findings.append(unread_point("part-number", "零件号一致性", str(exc)))
        except UnreadableOriginal as exc:
            if exc.evidence:
                reads.include(exc.evidence.sources)
            raise ClauseReadError(str(exc), reads.evidence, checks_performed=len(reads.sources)) from exc
        except Exception as exc:
            raise ClauseReadError("无法读取件号比对所需的原件。", reads.evidence, checks_performed=len(reads.sources)) from exc
        else:
            detail = f"试装单件号“{'、'.join(sorted(own)) or '未读到'}”；同批{basis_role}“{'、'.join(sorted(basis))}”（{'、'.join(map(original_name, peers))}）"
            same = same_unique(own, basis, key=part_key)
            if same is True and not unavailable:
                witnesses = tuple(source for values in (own, basis) for sites in values.values() for source in sites)
                findings.append(met("零件号一致性", detail + "；仅归一全半角、空格和连字符后逐字相同", witnesses))
            elif same is False:
                actual, expected = next(iter(own)), next(iter(basis))
                findings.append(_part_defect(actual, expected, basis_role, own[actual], basis[expected], detail))
                notes.append(detail + "；零件号不一致")
            else:
                missing_basis = "还有已提交但无法读取的件号基准，" if unavailable else ""
                findings.append(unread_point("part-number", "零件号一致性", f"{detail}；{missing_basis}尚不能确定唯一的对比对象"))

    return finish()
