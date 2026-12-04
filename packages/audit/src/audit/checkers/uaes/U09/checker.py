"""Require the listed content, filled supplier signature fields and a stamp."""

from dataclasses import replace

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.packaging import SIGNERS, missing_sections, sign_fields, supplier_roles
from audit.checker_lib.uaes.visual import read_visual_fields
from audit.clauses import Verdict, clause, ng, read_failure, unable
from audit.contracts import GroupContextInput
from audit.tools.compare import all_of
from audit.tools.read import read_form_text
from audit.tools.rules import require, rule_all
from audit.tools.visual import is_present
from documents.original import Original


@clause("PKG:1", title="包装方案标题、六个内容块与供应商签署", formats=frozenset({".xlsx", ".xlsm", ".xls", ".docx", ".pdf"}))
def required_content_and_marks(doc: Original, batch: GroupContextInput) -> Verdict:
    form = read_form_text(doc)
    reads = OriginalReads(doc)
    findings: list[Verdict] = []
    try:
        missing, complete = missing_sections(form, reads)
    except Exception as exc:
        findings.append(read_failure(exc))
    else:
        if missing:
            form.cite_scope(reads.record)
        labels = "、".join(missing)
        findings.append(
            require(
                True if not missing else False if complete else None,
                passed="标题及六个内容块有实际内容",
                failed=f"原件缺少{labels}",
                unknown=f"未能在可读取内容中确认{labels}，原件仍有未读取内容",
            )
        )

    roles = supplier_roles(form, reads, doc)
    absent = [role for role in SIGNERS if role not in roles]
    if absent:
        form.cite_scope(reads.record)
        labels = "、".join(f"“{role}”" for role in absent)
        if form.unread:
            findings.append(unable(f"尚未核实供应商{labels}签署栏", None))
        else:
            findings.append(ng("原件中没有供应商编制、审核、批准签署栏" if not roles else f"原件中没有{labels}签署栏", None))
    if roles:
        marks, failure = read_visual_fields(batch.by_audit_id[doc.file_version_id], sign_fields(roles), native=False)
        reads.include(marks.sources)
        if failure:
            findings.append(Verdict(failure.status, "签字和印章未能读取：" + failure.reason, None))
        elif not marks.sources:
            findings.append(unable("签署区的签字和印章缺少可定位的原件依据，需人工复核", None))
        else:
            signed = {role: is_present(marks.state(f"sign_{i}"), unreadable=None) for i, role in enumerate(roles)}
            seal = is_present(marks.state("seal"), unreadable=None)
            if all_of((*signed.values(), seal)) is not True:
                unsigned = [f"“{role}”" for role, seen in signed.items() if seen is False]
                if unsigned:
                    findings.append(ng("、".join(unsigned) + "栏没有手写签字", None))
                if seal is False:
                    findings.append(ng("编制、审核、批准签署区没有受控印章或公章（只盖“质量部专用章”这类普通部门专用章的不算），请在签署区加盖受控章或公章", None))
                unclear = [f"“{role}”栏手写签字" for role, seen in signed.items() if seen is None]
                if seal is None:
                    unclear.append("签署区的受控印章或公章")
                if unclear:
                    findings.append(unable("尚未从原件核实" + "、".join(unclear) + "，需人工复核", None))

    finding = rule_all(
        *findings,
        passed="原件标题含“包装方案”，六个内容块均有实际内容；编制、审核、批准签署栏均有手写签字，签署区有印章。",
    )
    return replace(finding, reason=("包装方案" if finding.status == "NG" else "") + finding.reason, evidence=reads.evidence, scope=reads.scope)
