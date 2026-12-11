"""UAES component traceability. Inspect the areas and separately establish supplier sign-off."""

from audit.checker_lib.uaes.diagnostic_sites import occurrence
from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.resources.traceability import (
    ANYWHERE,
    SIGN_FIELDS,
    TRACEABILITY_AREAS,
)
from audit.checker_lib.uaes.traceability import LocateIssue, observe_marks, read_regions
from audit.clauses import ClauseReadError, PreparedProof, clause
from audit.contracts import EvidenceSource, GroupContextInput
from audit.proofs import ClauseProof, Met, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated
from audit.tools.read import read_form_text
from documents.original import Original

_TABLE_QUOTE = "文件必须包含“供应商零件追溯”表；该表内“基本信息”“分供方追溯”“生产过程追溯”“交付追溯”“追溯状态总结”五个区域必须分别存在实质内容。"
_AREA_QUOTE = "表存在且五个区域均有内容才通过；缺少表或任一区域没有内容即不通过。"
_SIGN_QUOTE = "文件代表供应商的签署栏还须同时具备手写签字与供应商有效印章，缺一即不通过。"
_SIGN_TARGETS = {
    "手写签字": "代表供应商的签署栏有手写签字",
    "供应商有效印章": "代表供应商的签署栏盖供应商有效印章；只盖“质量部专用章”“生产部专用章”这类部门专用章的不算",
}
_CONTENT_PASSED = "供应商零件追溯表五个区域均有实质内容，无内部整行或整列空洞及占位词"


def _gap(point_id: str, label: str, reason: str, sources: tuple[EvidenceSource, ...]) -> Undetermined:
    return Undetermined(gap=UnreadGap(point_id=point_id, scope_label=label, reason=reason, sources=sources))


def _defect(point_id: str, requirement: str, observation: str, quote: str, witnesses: tuple[EvidenceSource, ...], read: tuple[EvidenceSource, ...]) -> Violated | Undetermined:
    """The witnesses of the failed fact when located; otherwise the read that observed it."""
    sources = witnesses or read
    if not sources:
        return _gap(point_id, requirement, observation + "，但缺少可定位的原件依据，需人工复核", ())
    return Violated(
        defect=ScopeDefect(
            point_id=point_id, requirement=requirement, observation=observation, rule_quote=quote, scope=ReadScope(total=len(sources), checked=len(sources), searched_sources=sources), sources=sources
        )
    )


@clause("TRACE:1", title="供应商零件追溯表五个区域实质内容与供应商签章", formats=frozenset({".pdf", ".xls", ".xlsm", ".xlsx", ".docx"}))
def clause_1(doc: Original, batch: GroupContextInput) -> PreparedProof:
    reads = OriginalReads(doc)
    form = read_form_text(doc)
    regions = read_regions(doc, form, reads, areas=TRACEABILITY_AREAS)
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
            content_failed = True
            scope = tuple(reads.record(area, inspected) for area, inspected in form.search_areas)
            outcomes.append(
                _defect(
                    "trace-table",
                    "文件包含“供应商零件追溯”表，表内“基本信息”“分供方追溯”“生产过程追溯”“交付追溯”“追溯状态总结”五个区域都有实质内容",
                    regions.reason,
                    _TABLE_QUOTE,
                    scope,
                    tuple(reads.sources),
                )
            )
        else:
            outcomes.append(_gap("trace-table", "“供应商零件追溯”表", regions.reason, tuple(reads.sources)))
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
        defective = content_failed = bool(regions.untitled or regions.missing or regions.holes or regions.placeholders)
        if defective:
            targets = {
                "untitled": "表内有“{}”区域，并填写实质内容",
                "region": "“{}”区域填写实质内容；只有标题、列头、空白或占位词不算",
                "hole": "“{}”区域已有内容之间不留整行或整列空白",
                "placeholder": "“{}”区域填写实际内容，不用占位词，也不用空心方框“□”或涂黑块代替",
            }
            used: set[str] = set()
            for kind, entries in (("untitled", regions.untitled), ("region", regions.missing), ("hole", regions.holes), ("placeholder", regions.placeholders)):
                for entry in entries:
                    # An entry without a located witness still names its area between the first pair of quotation marks.
                    area, sources, observed = regions.witnesses.get(entry, (entry.partition("”")[0].lstrip("“") or "追溯区域", (), ""))
                    # An untitled area keeps the region point identity; only its requirement differs.
                    point = "region" if kind == "untitled" else kind
                    point_id = occurrence(f"{point}:{area}", sources)
                    while point_id in used:
                        point_id += "+"
                    used.add(point_id)
                    outcomes.append(_defect(point_id, targets[kind].format(area), observed or entry, _AREA_QUOTE, sources, tuple(reads.sources)))
            notes.extend(problems)
        if regions.unread:
            outcomes.append(_gap("trace-unread", "追溯表区域内容", "；".join(regions.unread), tuple(reads.sources)))
        content_passed = not defective and not regions.unread

    if content_failed:
        # A proved content failure ends the clause; record the remaining unchecked requirement as a gap so completeness stays False.
        outcomes.append(_gap("remaining-requirements", "本条其余要求", "追溯表内容存在缺项，其余要求待内容补齐后复验", tuple(reads.sources)))
        return finish()

    # First locate marks in the whole original, then establish that each belongs to the required role.
    absent, unknown, failure, sign_sources = observe_marks(
        batch.by_audit_id[doc.file_version_id],
        reads,
        anywhere=ANYWHERE,
        local=SIGN_FIELDS,
        fields=(("手写签字", "any_handwriting", "supplier_signature"), ("供应商有效印章", "any_imprint", "supplier_seal")),
    )
    read = tuple(reads.sources)
    if absent:
        outcomes.extend(_defect(f"supplier:{field}", _SIGN_TARGETS[field], "代表供应商的签署栏没有" + field, _SIGN_QUOTE, sign_sources.get(field, ()), read) for field in absent)
        if failure:
            outcomes.append(_gap("signature-read-error", "供应商签署栏", "签署区读取失败：" + failure.message, read))
        elif unknown:
            outcomes.append(_gap("supplier-unverified", "供应商签署栏", "尚未核实" + "、".join(unknown), read))
    elif failure:
        reason = "供应商签署栏的签字和印章未能读取：" + failure.message
        if failure.status == "ERR" and not any(isinstance(outcome, Violated) for outcome in outcomes):
            raise ClauseReadError(f"{_CONTENT_PASSED}；{reason}" if content_passed else reason, reads.evidence, checks_performed=len(reads.sources))
        outcomes.append(_gap("signature-read", "供应商签署栏的签字和印章", reason, read))
    elif unknown:
        outcomes.append(_gap("supplier-unverified", "供应商签署栏", "尚未核实" + "、".join(unknown), read))
    if not outcomes:
        passed = f"{_CONTENT_PASSED}；代表供应商的签署栏有手写签字和供应商印章"
        outcomes.append(Met(witnesses=read, summary=passed) if read else _gap("original-facts", "原件事实", "未取得可追溯的原件事实，不能判为通过", ()))
    return finish()
