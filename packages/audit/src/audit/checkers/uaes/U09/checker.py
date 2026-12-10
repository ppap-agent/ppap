"""Require the listed content, filled supplier signature fields and a stamp."""

from dataclasses import replace

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.packaging import SIGNERS, missing_sections, sign_fields, supplier_roles
from audit.checker_lib.uaes.visual import read_visual_fields
from audit.clauses import Verdict, clause, ng, read_failure, unable
from audit.contracts import GroupContextInput
from audit.tools.audit_diagnostics import condition_failure, diagnosed, visual_witnesses
from audit.tools.compare import all_of
from audit.tools.read import read_form_text
from audit.tools.rules import require, rule_all
from audit.tools.visual import is_present
from documents.original import Original


def _content_requirement(label: str) -> str:
    if label.startswith("含"):
        return "文件内容标题含“包装方案”"
    return f"有{label.removesuffix('实质内容')}内容块并写有实际内容，小标题可以不同"


def _content_observation(label: str) -> str:
    if label.startswith("含"):
        return "没有读到含“包装方案”的文件内容标题"
    return f"没有{label.removesuffix('实质内容')}的实际内容"


@clause("PKG:1", title="包装方案标题、六个内容块与供应商签署", formats=frozenset({".xlsx", ".xlsm", ".xls", ".docx", ".pdf"}))
def required_content_and_marks(doc: Original, batch: GroupContextInput) -> Verdict:
    form = read_form_text(doc)
    reads = OriginalReads(doc)
    findings: list[Verdict] = []
    try:
        missing, complete, assessed = missing_sections(form, reads)
    except Exception as exc:
        findings.append(read_failure(exc))
    else:
        scope = tuple(reads.record(area, inspected) for area, inspected in form.search_areas) if missing else ()
        labels = "、".join(missing)
        sections = require(
            True if not missing else False if complete else None,
            passed="标题及六个内容块有实际内容",
            failed=f"原件缺少{labels}",
            unknown=f"未能在可读取内容中确认{labels}，原件仍有未读取内容",
        )
        if sections.status == "NG":
            sections = diagnosed(
                sections,
                *(condition_failure(point_id=f"content:{label}", requirement=_content_requirement(label), observation=_content_observation(label), sources=scope) for label in missing),
                complete=assessed,
            )
        findings.append(sections)

    roles = supplier_roles(form, reads, doc)
    absent = [role for role in SIGNERS if role not in roles]
    if absent:
        scope = tuple(reads.record(area, inspected) for area, inspected in form.search_areas)
        labels = "、".join(f"“{role}”" for role in absent)
        if form.unread:
            findings.append(unable(f"尚未核实供应商{labels}签署栏", None))
        else:
            findings.append(
                diagnosed(
                    ng("原件中没有供应商编制、审核、批准签署栏" if not roles else f"原件中没有{labels}签署栏", None),
                    *(condition_failure(point_id=f"slot:{role}", requirement=f"设供应商“{role}”签署栏，栏内手写签字", observation=f"没有供应商“{role}”签署栏", sources=scope) for role in absent),
                    complete=True,
                )
            )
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
                    findings.append(
                        diagnosed(
                            ng("、".join(unsigned) + "栏没有手写签字", None),
                            *(
                                condition_failure(
                                    point_id=f"sign:{role}",
                                    requirement=f"供应商“{role}”栏手写签字（纯打印体姓名不算，电子手写签名也算）",
                                    observation="没有手写签字",
                                    sources=visual_witnesses(marks.sources, f"sign_{i}", False),
                                )
                                for i, role in enumerate(roles)
                                if signed[role] is False
                            ),
                            complete=True,
                        )
                    )
                if seal is False:
                    findings.append(
                        diagnosed(
                            ng("编制、审核、批准签署区没有受控印章或公章（只盖“质量部专用章”这类普通部门专用章的不算），请在签署区加盖受控章或公章", None),
                            condition_failure(
                                point_id="seal",
                                requirement="签署区盖受控印章或公章（电子签章也算），一处即可；章面没有“受控”字样的普通部门专用章（如“质量部专用章”）不算",
                                observation="没有受控印章或公章",
                                sources=visual_witnesses(marks.sources, "seal", False),
                            ),
                            complete=True,
                        )
                    )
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
