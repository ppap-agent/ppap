"""TA:1 is the conjunction of six observations on the scoped original and its typed same-round counterpart."""

from dataclasses import replace
from pathlib import Path

from audit.checker_lib.source_facts import UnknownFact
from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.resources.trial import (
    AREAS,
    BASELINE_KINDS,
    BASELINE_LABELS,
    CHOICES,
    COUNTERPART_KINDS,
    COUNTERPART_LABELS,
    CUSTOMER_HEADINGS,
    FLOW,
    FORMATS,
    PART_LABELS,
    ROLES,
    ROUTING_AREA,
    SUPPLIER_HEADINGS,
)
from audit.checker_lib.uaes.trial import FormMarks, labelled_identifiers, part_key
from audit.checker_lib.uaes.visual import read_visual_fields
from audit.clauses import Verdict, clause, ng, ok, unable
from audit.contracts import EvidenceSource, GroupContextInput, MismatchPoint, UnreadPoint
from audit.tools.audit_diagnostics import condition_failure, diagnosed, visual_witnesses
from audit.tools.batch import has_unavailable_counterpart, original_name, related_files, version_of
from audit.tools.compare import all_of, compact, missing, same_unique
from audit.tools.label_binding import bound_title
from audit.tools.read import read_form_text
from audit.tools.rules import require, rule_all
from audit.tools.visual import is_present
from documents.original import Original


@clause("TA:1", title="试装单区域、流程、结论勾选、UAES签字与试装零件号", formats=FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> Verdict:
    reads = OriginalReads(doc)
    text = read_form_text(doc)
    form = FormMarks(
        text,
        reads,
        sections=AREAS,
        state_section=ROUTING_AREA,
        states=FLOW,
        choices=CHOICES,
        roles=ROLES,
        party_prefix="uaes",
        party_headings=CUSTOMER_HEADINGS,
        other_party_headings=SUPPLIER_HEADINGS,
    )
    findings: list[Verdict] = []

    def absent(point_id: str, description: str, requirement: str, observation: str, sources: tuple[EvidenceSource, ...] = ()) -> Verdict:
        scope = sources or tuple(reads.record(area, inspected) for area, inspected in text.search_areas)
        if text.unread:
            return unable("原件仍有未读内容，尚未核实" + description, None)
        return diagnosed(ng("原件中未见" + description, None), condition_failure(point_id=point_id, requirement=requirement, observation=observation, sources=scope), complete=True)

    for required, observed, label, target in (
        (AREAS, form.areas, "试装单", "试装单包含“流转记录”“试装结论”“检验结论”三个区域"),
        (FLOW, form.flow, "流转记录", "流转记录中同时有“流程结束”“流程完成”两项内容"),
    ):
        if label == "流转记录" and ROUTING_AREA not in form.areas:
            # The routing area was not identified, so its states were never read.
            continue
        absent_words = missing(required, observed)
        words = "、".join(f"“{word}”" for word in absent_words or required)
        findings.append(
            absent(f"section:{label}", label + "中的" + words, target, label + "中未见" + "".join(f"“{word}”" for word in absent_words)) if absent_words else ok(label + "有" + words, None)
        )

    for label, positive, negative in CHOICES:
        if label not in form.areas:
            # The area was not identified, so its choice marks were never read; section:试装单 covers the absence.
            continue
        marks = form.picks.get(label, set())
        sources = tuple(form.choice_sources.get(label, ()))
        point_id = f"selection:{label}"
        if len(marks) > 1 or (True, True) in marks:
            verdict = unable(f"“{label}”的勾选不唯一，需人工复核", None)
            findings.append(diagnosed(verdict, UnreadPoint(point_id=point_id, scope=label, reason=verdict.reason, sources=sources) if sources else None, complete=True))
        elif (False, True) in marks:
            verdict = ng(f"{label}勾选的是“{negative}”", None)
            findings.append(diagnosed(verdict, condition_failure(point_id=point_id, requirement=f"{label}勾选“{positive}”", observation=f"{label}勾选了“{negative}”", sources=sources), complete=True))
        elif (True, False) in marks:
            findings.append(ok(f"{label}勾选“{positive}”", None))
        else:
            findings.append(absent(point_id, f"“{label}”的勾选", f"{label}勾选“{positive}”", f"未读到{label}的勾选", sources))

    present = [role for role in ROLES if role in form.roles]
    slots = "UAES侧工艺、质量、项目工程师三方中至少两方的签字栏用手写签名或电子签章签署；模板设全部三栏的，三栏都签"
    if not present:
        findings.append(absent("responsible-slots", "UAES工艺、质量、项目工程师签字栏", slots, "未见UAES侧工艺、质量、项目工程师签字栏"))
    elif len(present) < 2 and not text.unread:
        findings.append(absent("responsible-slots", "至少两个UAES责任职能签字栏", slots, f"UAES侧只读到{present[0]}签字栏"))
    elif any(finding.status == "NG" for finding in findings):
        # A proved failure ends the clause: no new reads, so the points do not cover the rest.
        return replace(rule_all(*findings), evidence=reads.evidence, scope=reads.scope, diagnostic_complete=False)
    else:
        fields = {role: f"UAES侧“{role}”职能栏有手写签名或电子签章；打印体姓名、空白、只写“/”或“N/A”为false；供应商方签字不算。" for role in present}
        reading, error = read_visual_fields(batch.by_audit_id[doc.file_version_id], fields, native=False)
        reads.include(reading.sources)
        if error:
            findings.append(error)
        elif not reading.sources:
            findings.append(unable("尚无可定位的UAES签署依据", None))
        else:
            states = {role: is_present(reading.state(role), unreadable=None) for role in present}
            signed = all_of(states.values())
            if signed is False:
                unsigned = "、".join(role for role, state in states.items() if state is False)
                unknown = "、".join(role for role, state in states.items() if state is None)
                findings.append(
                    diagnosed(
                        ng(f"UAES侧{unsigned}栏未签，请补签" + (f"；尚未核实{unknown}栏的签署" if unknown else ""), None),
                        *(
                            condition_failure(
                                point_id=f"signature:{role}",
                                requirement=f"UAES侧{role}栏有手写签名或电子签章；打印体姓名、空白、只写“/”或“N/A”都不算签字",
                                observation=f"UAES侧{role}栏没有签字",
                                sources=visual_witnesses(reading.sources, role, False),
                            )
                            for role in present
                            if states[role] is False
                        ),
                        complete=not unknown,
                    )
                )
            elif signed is None or len(present) < 2 or (len(present) != len(ROLES) and text.unread):
                findings.append(unable("尚未核实UAES侧全部适用的签字栏及其签署", None))
            else:
                findings.append(ok("UAES侧" + "、".join(present) + "栏均已签署", None))

    if any(finding.status == "NG" for finding in findings):
        return replace(rule_all(*findings), evidence=reads.evidence, scope=reads.scope, diagnostic_complete=False)

    primary = [item for kind, items in batch.by_doc_type.items() if kind in BASELINE_KINDS for item in items if item.audit_id != doc.file_version_id]
    primary_gap = has_unavailable_counterpart(batch, BASELINE_KINDS, customer="UAES")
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
            title = bound_title(original.snapshot, BASELINE_KINDS)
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
        findings.append(unable("同批件号基准已提交但无法读取，尚不能完成比对。" if unavailable else "没有读到可比对的送审件号基准或同批 PSW 客户零件号", None))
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
            findings.append(unable(str(exc), None))
        except Exception:
            findings.append(Verdict("ERR", "无法读取件号比对所需的原件。", None))
        else:
            detail = f"试装单件号“{'、'.join(sorted(own)) or '未读到'}”；同批{basis_role}“{'、'.join(sorted(basis))}”（{'、'.join(map(original_name, peers))}）"
            same = same_unique(own, basis, key=part_key)
            unresolved = "；尚不能确定唯一的对比对象"
            if same is True and unavailable:
                same = None
                unresolved = "；还有已提交但无法读取的件号基准，尚不能确定唯一的对比对象"
            identity = require(
                same,
                passed=detail + "；仅归一全半角、空格和连字符后逐字相同",
                failed=detail + "；比对源错配",
                unknown=detail + unresolved,
            )
            if same is False and len(own) == len(basis) == 1:
                expected, actual = next(iter(basis)), next(iter(own))
                target_sources, peer_sources = own[actual], basis[expected]
                if target_sources and peer_sources and peer_sources[0].locator != target_sources[0].locator:
                    identity = diagnosed(
                        identity,
                        MismatchPoint(
                            point_id="part-number",
                            field="零件号",
                            expected_role=basis_role,
                            actual_role="试装单件号",
                            expected=expected,
                            actual=actual,
                            sources=(peer_sources[0], target_sources[0], *peer_sources[1:], *target_sources[1:]),
                        ),
                        complete=True,
                    )
            findings.append(identity)

    return replace(rule_all(*findings), evidence=reads.evidence, scope=reads.scope)
