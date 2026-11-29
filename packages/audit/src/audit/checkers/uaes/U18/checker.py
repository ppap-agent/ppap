"""UAES component traceability. Inspect the areas and separately establish supplier sign-off."""

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.resources.traceability import (
    ANYWHERE,
    SIGN_FIELDS,
    TRACEABILITY_AREAS,
)
from audit.checker_lib.uaes.traceability import LocateIssue, observe_marks, read_regions
from audit.clauses import Verdict, clause, ng, unable
from audit.contracts import GroupContextInput
from audit.tools.read import read_form_text
from audit.tools.rules import require, rule_all
from documents.original import Original


@clause("TRACE:1", title="供应商零件追溯表五个区域实质内容与供应商签章", formats=frozenset({".pdf", ".xls", ".xlsm", ".xlsx", ".docx"}))
def clause_1(doc: Original, batch: GroupContextInput) -> Verdict:
    reads = OriginalReads(doc)
    regions = read_regions(doc, read_form_text(doc), reads, areas=TRACEABILITY_AREAS)
    if isinstance(regions, LocateIssue):
        # Only a missing table observed on a fully readable original is a defect.
        if regions.state == "absent":
            content = ng(regions.reason, None)
        elif regions.state == "error":
            content = Verdict("ERR", regions.reason, None)
        else:
            content = unable(regions.reason, None)
    else:
        problems = []
        for label, severity, entries in (("区域整块缺失", "（致命）", regions.missing), ("局部空洞", "（主要）", regions.holes), ("填占位词", "", regions.placeholders)):
            if entries:
                problems.append(f"{label}{len(entries)}处{severity}：" + "；".join(entries))
        if regions.unread:
            problems.append("尚未核实：" + "；".join(regions.unread))
        content = require(
            False if regions.missing or regions.holes or regions.placeholders else None if regions.unread else True,
            passed="供应商零件追溯表五个区域均有实质内容，无内部整行或整列空洞及占位词",
            failed="。".join(problems),
            unknown="。".join(problems),
        )

    # First locate marks in the whole original, then establish that each belongs to the required role.
    absent, unknown, failure = observe_marks(
        batch.by_audit_id[doc.file_version_id],
        reads,
        anywhere=ANYWHERE,
        local=SIGN_FIELDS,
        fields=(("手写签字", "any_handwriting", "supplier_signature"), ("供应商有效印章", "any_imprint", "supplier_seal")),
    )
    if absent:
        reason = "代表供应商的签署栏缺少" + "、".join(absent)
        if failure:
            reason += "；签署区读取失败：" + failure.reason
        elif unknown:
            reason += "；尚未核实" + "、".join(unknown)
        sign = ng(reason, None)
    elif failure:
        sign = Verdict(failure.status, "供应商签署栏的签字和印章未能读取：" + failure.reason, None)
    else:
        sign = require(
            None if unknown else True,
            passed="代表供应商的签署栏有手写签字和供应商印章",
            failed="",
            unknown="供应商签署栏尚未核实" + "、".join(unknown),
        )
    decision = rule_all(content, sign)
    # Both outcomes are useful to the supplier, even when one independent requirement already failed.
    reason = "；".join(f.reason.rstrip("。") for f in (content, sign)) + "。"
    return Verdict(decision.status, reason, reads.evidence, scope=reads.scope)
