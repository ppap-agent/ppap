"""UAES component traceability. Inspect the areas and separately establish supplier sign-off."""

from dataclasses import replace

from audit.checker_lib.uaes.diagnostic_sites import occurrence
from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.resources.traceability import (
    ANYWHERE,
    SIGN_FIELDS,
    TRACEABILITY_AREAS,
)
from audit.checker_lib.uaes.traceability import LocateIssue, observe_marks, read_regions
from audit.clauses import Verdict, clause, ng, unable
from audit.contracts import GroupContextInput
from audit.tools.audit_diagnostics import condition_failure, diagnosed
from audit.tools.read import read_form_text
from audit.tools.rules import require, rule_all
from documents.original import Original

_SIGN_TARGETS = {
    "手写签字": "代表供应商的签署栏有手写签字",
    "供应商有效印章": "代表供应商的签署栏盖供应商有效印章；只盖“质量部专用章”“生产部专用章”这类部门专用章的不算",
}


@clause("TRACE:1", title="供应商零件追溯表五个区域实质内容与供应商签章", formats=frozenset({".pdf", ".xls", ".xlsm", ".xlsx", ".docx"}))
def clause_1(doc: Original, batch: GroupContextInput) -> Verdict:
    reads = OriginalReads(doc)
    form = read_form_text(doc)
    regions = read_regions(doc, form, reads, areas=TRACEABILITY_AREAS)
    if isinstance(regions, LocateIssue):
        # Only a missing table observed on a fully readable original is a defect.
        if regions.state == "absent":
            scope = tuple(reads.record(area, inspected) for area, inspected in form.search_areas)
            content = diagnosed(
                ng(regions.reason, None),
                condition_failure(
                    point_id="trace-table",
                    requirement="文件包含“供应商零件追溯”表，表内“基本信息”“分供方追溯”“生产过程追溯”“交付追溯”“追溯状态总结”五个区域都有实质内容",
                    observation="没有标题为“供应商零件追溯”的表",
                    sources=scope,
                ),
                complete=True,
            )
        elif regions.state == "error":
            content = Verdict("ERR", regions.reason, None)
        else:
            content = unable(regions.reason, None)
    else:
        problems = []
        # The clause counts whole-area gaps and holes; a placeholder entry may cite several places, so it is not counted.
        groups = (("未见区域标题", "", regions.untitled), ("区域整块缺失", "（致命）", regions.missing), ("局部空洞", "（主要）", regions.holes), ("填占位词", "", regions.placeholders))
        for label, severity, entries in groups:
            if entries:
                count = "" if entries is regions.placeholders else f"{len(entries)}处"
                problems.append(f"{label}{count}{severity}：" + "；".join(entries))
        if regions.unread:
            problems.append("尚未核实：" + "；".join(regions.unread))
        content = require(
            False if regions.untitled or regions.missing or regions.holes or regions.placeholders else None if regions.unread else True,
            passed="供应商零件追溯表五个区域均有实质内容，无内部整行或整列空洞及占位词",
            failed="。".join(problems),
            unknown="。".join(problems),
        )

        if content.status == "NG":
            points = []
            targets = {
                "untitled": "表内有“{}”区域，并填写实质内容",
                "region": "“{}”区域填写实质内容；只有标题、列头、空白或占位词不算",
                "hole": "“{}”区域已有内容之间不留整行或整列空白",
                "placeholder": "“{}”区域填写实际内容，不用占位词，也不用空心方框“□”或涂黑块代替",
            }
            for kind, entries in (("untitled", regions.untitled), ("region", regions.missing), ("hole", regions.holes), ("placeholder", regions.placeholders)):
                for entry in entries:
                    area, sources, observed = regions.witnesses.get(entry, ("追溯区域", (), ""))
                    # An untitled area keeps the region point identity; only its requirement differs.
                    point = "region" if kind == "untitled" else kind
                    points.append(condition_failure(point_id=occurrence(f"{point}:{area}", sources), requirement=targets[kind].format(area), observation=observed, sources=sources))
            content = diagnosed(content, *points, complete=not regions.unread)

    if content.status == "NG":
        # A proved content failure ends the clause; the sign-off is not read, so the points do not cover it.
        return replace(content, evidence=reads.evidence, scope=reads.scope, assertions=None, diagnostic_complete=False)

    # First locate marks in the whole original, then establish that each belongs to the required role.
    absent, unknown, failure, sign_sources = observe_marks(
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
        sign = diagnosed(
            ng(reason, None),
            *(condition_failure(point_id=f"supplier:{field}", requirement=_SIGN_TARGETS[field], observation="代表供应商的签署栏没有" + field, sources=sign_sources.get(field, ())) for field in absent),
            complete=not (failure or unknown),
        )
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
    reason = "；".join(f.reason.rstrip("。") for f in (content, sign)) + "。"
    return replace(decision, reason=reason, evidence=reads.evidence, scope=reads.scope, assertions=None)
