"""Require the listed content, filled supplier signature fields and a stamp."""

from documents.original import Original

from audit.checker_lib.uaes.diagnostic_sites import occurrence
from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.packaging import read_sections, sign_fields, supplier_roles
from audit.checker_lib.uaes.resources.traceability import (
    ANYWHERE,
)
from audit.checker_lib.uaes.traceability import LocateIssue, observe_marks, read_regions
from audit.clauses import ClauseReadError, PreparedProof, read_failure
from audit.contracts import GroupContextInput
from audit.kernel.table_receipts import table_gap as _gap
from audit.kernel.table_receipts import unread_point
from audit.proofs import ClauseProof, Met, PackagingContent, ReadScope, TraceableAreas, Undetermined, UnreadGap, Violated, observed_defect, proof_all
from audit.tools.audit_diagnostics import visual_field_defect, visual_witnesses
from audit.tools.read import read_form_text
from audit.tools.text import TextReadError
from audit.tools.visual import boolean_visual_proof, read_visual_fields


def _content_requirement(label: str) -> str:
    if label.startswith("含"):
        return "文件内容标题含“包装方案”"
    return f"有{label.removesuffix('实质内容')}内容块并写有实际内容，小标题可以不同"


def prove_packaging(doc: Original, batch: GroupContextInput, selection: PackagingContent) -> PreparedProof:
    form = read_form_text(doc)
    reads = OriginalReads(doc)
    outcomes: list[Met | Violated | Undetermined | ClauseProof] = []
    # A technical failure never replaces a defect already proved from the original.
    errors: list[tuple[str, str, str]] = []
    try:
        observed = read_sections(form, reads)
    except TextReadError as exc:
        outcomes.append(_gap("content-read-error", "标题和内容块", exc.problem.reason, tuple(reads.sources), failure=exc.problem))
    except Exception as exc:
        unreadable = read_failure(exc)
        if unreadable.status == "ERR":
            errors.append(("content-read-error", "标题和内容块", unreadable.message))
        else:
            outcomes.append(_gap("content-read", "标题和内容块", unreadable.message))
    else:
        missing = [] if observed.titled else ["含“包装方案”的文件内容标题"]
        unresolved = [name for name in selection.sections if name not in observed.found]
        if not observed.unclassified:
            missing.extend(f"“{name}”实质内容" for name in unresolved)
        scope = tuple(reads.record(area, inspected) for area, inspected in form.search_areas) if missing else ()
        labels = "、".join(missing)
        if missing and observed.unread:
            outcomes.append(_gap("content-unread", labels, f"未能在可读取内容中确认{labels}，原件仍有未读取内容", scope))
        else:
            outcomes.extend(observed_defect(f"content:{label}", _content_requirement(label), f"原件缺少{label}", selection.content_quote, scope) for label in missing)
            if unresolved and observed.unclassified:
                outcomes.append(_gap("content-unassessed", "六个内容块", "文件缺少“包装方案”内容标题，其余正文未归类读取，未据此判断各内容块是否缺失", scope))

    found = supplier_roles(form, reads, doc)
    roles = [role for role in selection.signers if role in found]
    absent_roles = [role for role in selection.signers if role not in roles]
    if absent_roles:
        scope = tuple(reads.record(area, inspected) for area, inspected in form.search_areas)
        labels = "、".join(f"“{role}”" for role in absent_roles)
        if form.unread:
            outcomes.append(_gap("slot-unread", f"供应商{labels}签署栏", "原件仍有未读取内容", scope))
        else:
            outcomes.extend(
                observed_defect(f"slot:{role}", f"设供应商“{role}”签署栏，栏内手写签字", f"原件中没有“{role}”签署栏" if roles else f"原件中没有供应商“{role}”签署栏", selection.sign_quote, scope)
                for role in absent_roles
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
            checks = [
                (
                    f"sign_{i}",
                    f"sign:{role}",
                    f"“{role}”栏手写签字",
                    f"供应商“{role}”栏手写签字（纯打印体姓名不算，电子手写签名也算）",
                    f"“{role}”栏没有手写签字",
                )
                for i, role in enumerate(roles)
            ]
            checks.append(
                (
                    "seal",
                    "seal",
                    "签署区的受控印章或公章",
                    "签署区盖受控印章或公章（电子签章也算），一处即可；章面没有“受控”字样的普通部门专用章（如“质量部专用章”）不算",
                    "编制、审核、批准签署区没有受控印章或公章（只盖“质量部专用章”这类普通部门专用章的不算），请在签署区加盖受控章或公章",
                )
            )
            for field, point_id, label, requirement, absent in checks:
                state = marks.state(field)
                if state == "absent":
                    outcomes.append(
                        visual_field_defect(
                            point_id=point_id,
                            requirement=requirement,
                            observation=absent,
                            rule_quote=selection.sign_quote,
                            witnesses=visual_witnesses(marks, field, False),
                            fallback=marks.sources,
                        )
                    )
                elif state != "present":
                    reason = "尚未从原件核实，需人工复核"
                    sites = visual_witnesses(marks, field, None) or marks.sources
                    outcomes.append(
                        _gap(point_id, label, reason, sites)
                        if errors
                        else boolean_visual_proof(
                            point_id=point_id, scope_label=label, reason=reason, requirement=requirement, absent_observation=absent, rule_quote=selection.sign_quote, sources=sites
                        )
                    )

    sources = tuple(reads.sources)
    if errors and not any(isinstance(outcome, Violated) for outcome in outcomes):
        raise ClauseReadError(errors[0][2], reads.evidence, checks_performed=len(reads.sources))
    outcomes.extend(_gap(point_id, label, reason, sources) for point_id, label, reason in errors)
    if not outcomes:
        passed = "原件标题含“包装方案”，六个内容块均有实际内容；编制、审核、批准签署栏均有手写签字，签署区有印章"
        outcomes.append(Met(witnesses=sources, summary=passed) if sources else _gap("original-facts", "原件事实", "未取得可追溯的原件事实，不能判为通过"))
    coverage = ReadScope(total=len(sources), checked=len(sources), searched_sources=sources)
    parts = [item if isinstance(item, ClauseProof) else ClauseProof(outcomes=(item,)) for item in outcomes]
    return PreparedProof(proof_all(*parts, scope=coverage), evidence=reads.evidence)


_SIGN_TARGETS = {
    "手写签字": "代表供应商的签署栏有手写签字",
    "供应商有效印章": "代表供应商的签署栏盖供应商有效印章；只盖“质量部专用章”“生产部专用章”这类部门专用章的不算",
}
_CONTENT_PASSED = "供应商零件追溯表五个区域均有实质内容，无内部整行或整列空洞及占位词"


def prove_trace(doc: Original, batch: GroupContextInput, selection: TraceableAreas) -> PreparedProof:
    reads = OriginalReads(doc)
    form = read_form_text(doc)
    regions = read_regions(doc, form, reads, areas=dict(selection.areas))
    outcomes: list[Met | Violated | Undetermined] = []
    notes: list[str] = []
    content_passed = content_failed = False

    def finish() -> PreparedProof:
        read = tuple(reads.sources)
        unread = tuple(outcome.gap for outcome in outcomes if isinstance(outcome, Undetermined) and isinstance(outcome.gap, UnreadGap))
        extent = ReadScope(total=len(read), checked=len(read), unread=unread, searched_sources=read)
        return PreparedProof(ClauseProof(outcomes=tuple(outcomes), notes=tuple(notes), scope=extent), evidence=reads.evidence)

    if isinstance(regions, LocateIssue):
        # Only a missing table observed on a fully readable original is a defect.
        if regions.state == "error":
            raise ClauseReadError(regions.reason, reads.evidence, checks_performed=len(reads.sources))
        if regions.state == "absent":
            scope = tuple(reads.record(area, inspected) for area, inspected in form.search_areas)
            outcomes.append(
                observed_defect(
                    "trace-table", "文件包含“供应商零件追溯”表，表内“基本信息”“分供方追溯”“生产过程追溯”“交付追溯”“追溯状态总结”五个区域都有实质内容", regions.reason, selection.table_quote, scope
                )
            )
            content_failed = isinstance(outcomes[-1], Violated)
        else:
            outcomes.append(unread_point("trace-table", "“供应商零件追溯”表", regions.reason, tuple(reads.sources)))
    else:
        groups = (
            ("region", regions.untitled, "未见区域标题", "", "表内有“{}”区域，并填写实质内容"),
            ("region", regions.missing, "区域整块缺失", "（致命）", "“{}”区域填写实质内容；只有标题、列头、空白或占位词不算"),
            ("hole", regions.holes, "局部空洞", "（主要）", "“{}”区域已有内容之间不留整行或整列空白"),
            ("placeholder", regions.placeholders, "填占位词", "", "“{}”区域填写实际内容，不用占位词，也不用空心方框“□”或涂黑块代替"),
        )
        for kind, entries, label, severity, requirement in groups:
            if not entries:
                continue
            count = "" if kind == "placeholder" else f"{len(entries)}处"
            notes.append(f"{label}{count}{severity}：" + "；".join(entry.description for entry in entries))
            for entry in entries:
                point_id = occurrence(f"{kind}:{entry.area}", entry.sources)
                outcomes.append(observed_defect(point_id, requirement.format(entry.area), entry.observation, selection.content_quote, entry.sources))
        accounted = {entry.area for _, entries, *_ in groups for entry in entries}
        for name, _ in selection.areas:
            if not regions.values.get(name) and name not in accounted and not regions.unread:
                outcomes.append(unread_point(f"area:{name}", name, "未取得本区域的内容依据", tuple(reads.sources)))
        content_failed = any(isinstance(outcome, Violated) for outcome in outcomes)
        content_passed = not outcomes and not regions.unread
        if regions.unread:
            outcomes.append(unread_point("trace-unread", "追溯表区域内容", "；".join(regions.unread), tuple(reads.sources)))

    if content_failed:
        # A proved content failure ends the clause; record the remaining unchecked requirement as a gap so completeness stays False.
        outcomes.append(unread_point("remaining-requirements", "本条其余要求", "追溯表内容存在缺项，其余要求待内容补齐后复验", tuple(reads.sources)))
        return finish()

    # First locate marks in the whole original, then establish that each belongs to the required role.
    absent, unknown, failure, sign_sources = observe_marks(
        batch.by_audit_id[doc.file_version_id],
        reads,
        anywhere=ANYWHERE,
        local=dict(selection.marks),
        fields=(("手写签字", "any_handwriting", "supplier_signature"), ("供应商有效印章", "any_imprint", "supplier_seal")),
    )
    read = tuple(reads.sources)
    if absent:
        outcomes.extend(observed_defect(f"supplier:{field}", _SIGN_TARGETS[field], "代表供应商的签署栏没有" + field, selection.sign_quote, sign_sources.get(field, ())) for field in absent)
        if failure:
            outcomes.append(unread_point("signature-read-error", "供应商签署栏", "签署区读取失败：" + failure.message, read))
        elif unknown:
            outcomes.append(unread_point("supplier-unverified", "供应商签署栏", "尚未核实" + "、".join(unknown), read))
    elif failure:
        reason = "供应商签署栏的签字和印章未能读取：" + failure.message
        if failure.status == "ERR" and not any(isinstance(outcome, Violated) for outcome in outcomes):
            raise ClauseReadError(f"{_CONTENT_PASSED}；{reason}" if content_passed else reason, reads.evidence, checks_performed=len(reads.sources))
        outcomes.append(unread_point("signature-read", "供应商签署栏的签字和印章", reason, read))
    elif unknown:
        outcomes.append(unread_point("supplier-unverified", "供应商签署栏", "尚未核实" + "、".join(unknown), read))
    if not outcomes:
        passed = f"{_CONTENT_PASSED}；代表供应商的签署栏有手写签字和供应商印章"
        outcomes.append(Met(witnesses=read, summary=passed) if read else unread_point("original-facts", "原件事实", "未取得可追溯的原件事实，不能判为通过", ()))
    return finish()
