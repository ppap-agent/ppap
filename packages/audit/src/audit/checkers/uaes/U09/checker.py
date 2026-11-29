"""UAES packaging plan. Verify the substantive plan and the supplier's sign-off independently."""

from dataclasses import replace

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.packaging import SIGNERS, missing_sections, sign_fields, supplier_roles
from audit.checker_lib.uaes.visual import read_visual_fields
from audit.clauses import Verdict, clause, ng, ok, read_failure, required_status, unable
from audit.contracts import AuditInput, GroupContextInput
from audit.tools.read import FormText, read_form_text
from documents.original import Original


@clause("PKG:1", title="包装方案标题、六个内容块与供应商签署", formats=frozenset({".xlsx", ".xlsm", ".xls", ".docx", ".pdf"}))
def packaging_plan(doc: Original, batch: GroupContextInput) -> Verdict:
    form = read_form_text(doc)
    reads = OriginalReads(doc)
    findings = [check_content(form, reads), *supplier_signoff(form, batch.by_audit_id[doc.file_version_id], reads)]
    # Retain each independent finding, including incomplete reads alongside established defects.
    problems = [finding for finding in findings if finding.status != "PASS"]
    if problems:
        status = required_status(*findings)
        reason = ("包装方案" if status == "NG" else "") + "；".join(item.reason.rstrip("。") for item in problems) + "。"
        decision = Verdict(status, reason, None)
    else:
        decision = ok("原件标题含“包装方案”，六个内容块均有实际内容；编制、审核、批准签署栏均有手写签字，签署区有印章。", None)
    return replace(decision, evidence=reads.evidence, scope=reads.scope)


def check_content(form: FormText, reads: OriginalReads) -> Verdict:
    try:
        missing, complete = missing_sections(form, reads)
    except Exception as exc:
        return read_failure(exc)
    if not missing:
        return ok("原件标题含“包装方案”，六个内容块均有实际内容。", None)
    form.cite_scope(reads.record)
    labels = "、".join(missing)
    if complete:
        return ng(f"原件缺少{labels}", None)
    return unable(f"未能在可读取内容中确认{labels}，原件仍有未读取内容", None)


def supplier_signoff(form: FormText, item: AuditInput, reads: OriginalReads) -> list[Verdict]:
    roles = supplier_roles(form, reads)
    findings: list[Verdict] = []
    missing = [role for role in SIGNERS if role not in roles]
    if missing:
        form.cite_scope(reads.record)
        labels = "、".join(f"“{role}”" for role in missing)
        if form.unread:
            findings.append(unable(f"尚未核实供应商{labels}签署栏", None))
        else:
            findings.append(ng("原件中没有供应商编制、审核、批准签署栏" if not roles else f"原件中没有{labels}签署栏", None))
    if not roles:
        return findings
    marks, failure = read_visual_fields(item, sign_fields(roles), native=False)
    reads.include(marks.sources)
    if failure:
        return [*findings, replace(failure, reason="签字和印章未能读取：" + failure.reason)]

    if not marks.sources:
        return [*findings, unable("签署区的签字和印章缺少可定位的原件依据，需人工复核", None)]

    unsigned, uncertain = [], []
    for index, role in enumerate(roles):
        state = marks.state(f"sign_{index}")
        if state == "absent":
            unsigned.append(f"“{role}”")
        elif state != "present":
            uncertain.append(f"“{role}”栏手写签字")
    if unsigned:
        findings.append(ng("、".join(unsigned) + "栏没有手写签字", None))
    seal = marks.state("seal")
    if seal == "absent":
        findings.append(ng("编制、审核、批准签署区没有受控印章或公章", None))
    elif seal != "present":
        uncertain.append("签署区的受控印章或公章")
    if uncertain:
        findings.append(unable("尚未从原件核实" + "、".join(uncertain) + "，需人工复核", None))
    return findings
