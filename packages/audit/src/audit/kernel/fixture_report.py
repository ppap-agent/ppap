"""Read original PDF fixture reports and prove their required sections and attachment checks."""

from __future__ import annotations

from contextlib import ExitStack

import fitz

from audit.checker_lib.report_headers import FIXTURE_REPORT
from audit.clauses import PreparedProof, SearchInput, UnreadableOriginal, quote_clause
from audit.contracts import AuditEvidence, AuditInput, EvidenceSource
from audit.models import PdfPage
from audit.proofs import AttachmentConclusion, ClauseProof, FixtureList, Met, PointOutcome, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated
from audit.tools.audit_ir import Read
from audit.tools.carrier_proofs import issue_proof
from audit.tools.visual import VisualReadError, observe

_LIST = "fixture_list_present"
_REPORT = "fixture_report_present"
_ATTACHMENTS = "fixture_attachments_present"
_NUMBERED = "fixture_numbered_cells_filled"
_READABLE = "fixture_attachment_choices_readable"
_NEGATIVE = "fixture_negative_attachment_selected"
_CONCLUSION = "fixture_conclusion_present"
_FIELDS = {
    _LIST: "按原表标题或表头（序号和零件号）是否能识别唯一一份实际检具清单。目录、指南不算实际表。",
    _REPORT: "按原表标题或所附文件栏是否能识别唯一一份检具认可报告。目录、指南不算实际表。",
    _ATTACHMENTS: "实际报告的所附文件区域是否列有至少一个文件项。",
    "fixture_report_fields_written": (
        "报告的零件号、零件名、G.D&T图号、产品图纸更改级别、总成号、年型、设计方、制造方、检具号、三坐标检测机构、检具认可负责人和日期是否逐项有文字。"
        "负责人栏缺失时读取技术中心检具负责人的姓名。/ 和 NA 均有文字。"
    ),
    "fixture_attachment_states_written": "每个所附文件是否写有状态，文字或符号都逐字视作填写，不要求选中。",
    _NUMBERED: "清单是否有序号列及零件号、零件名称、检具号、检具名称、检具数量五列，每个有序号的行这五列是否都有可见内容；覆盖合并序号单元格所跨的行。/ 和 NA 都有文字；备注和其他列不检查。",
    "fixture_numbered_row_present": "清单中是否存在至少一行写有序号。",
    _READABLE: "附件文件项及其对应状态是否看清，能否区分实际勾选和选项说明；图形或范围不完整返回 null。",
    _CONCLUSION: "结论栏右侧或下一行是否有实际文字，排除模板说明“认可状态及后续是否有行动措施”。填写 NA 或 N/A 也有文字。",
    "fixture_conclusion_is_na": "结论栏实际填写的全部内容是否只有 NA 或 N/A。",
}
_REPORT_FIELDS = (_LIST, _REPORT, _ATTACHMENTS, "fixture_report_fields_written", "fixture_attachment_states_written", _NUMBERED, _CONCLUSION, "fixture_conclusion_is_na")
_MISSING = {
    _LIST: "未能在完整原件中识别唯一检具清单",
    _REPORT: "未能在完整原件中识别唯一检具认可报告",
    _ATTACHMENTS: "检具认可报告没有列出所附文件项",
    "fixture_report_fields_written": "检具认可报告有要求填写的栏位没有文字",
    "fixture_attachment_states_written": "所附文件中有文件未写状态",
    _NUMBERED: "检具清单缺少要求的列或有编号行的必填栏为空",
    "fixture_numbered_row_present": "检具清单没有填写序号的行",
    _CONCLUSION: "结论栏没有填写内容",
    "fixture_conclusion_is_na": "结论栏只写了 NA 或 N/A",
}


def fixture_proof(query: SearchInput[FixtureList | AttachmentConclusion]) -> PreparedProof | ClauseProof:
    with ExitStack() as stack:
        try:
            carrier = stack.enter_context(FIXTURE_REPORT(query.doc))
        except UnreadableOriginal:
            if query.doc.path.suffix.lower() != ".pdf":
                raise
        else:
            if not carrier.issue:
                from audit.kernel import numbered_reports, summary_reports

                policy = query.obligation
                if isinstance(policy, FixtureList):
                    check = numbered_reports.fixture_completeness if policy.require_numbered_row else summary_reports.fixture_completeness
                    return check(carrier, query.rule, policy)
                link = numbered_reports.fixture_conclusion_link if policy.mark == "same_cell" else summary_reports.fixture_conclusion_link
                return link(carrier, query.rule, policy)
            if carrier.source_format != "pdf":
                return issue_proof(carrier, rule_text=query.rule, requirement="检具验收报告表格读取")
        return fixture_pdf_proof(query)


def fixture_pdf_proof(query: SearchInput[FixtureList | AttachmentConclusion]) -> PreparedProof | ClauseProof:
    doc, batch, rule_text = query.doc, query.batch, query.rule
    requirement_type = query.obligation
    attachments = isinstance(requirement_type, AttachmentConclusion)
    try:
        with fitz.open(doc.path) as original:
            pages = len(original)
            text_only = pages and all(not page.get_image_info() and not page.get_drawings() and not list(page.annots() or ()) and not list(page.widgets() or ()) for page in original)
            text = "".join("".join(page.get_text().split()) for page in original) if text_only else ""
    except Exception as exc:
        raise UnreadableOriginal("检具报告原件读取失败。", None) from exc
    quote = quote_clause(rule_text)
    requirement = "不合格或未完成的附件须有对应结论" if attachments else "检具清单及检具认可报告填写完整"

    def defect(point: str, observation: str, sources: tuple[EvidenceSource, ...]) -> Violated:
        scope = ReadScope(total=len(sources), checked=len(sources), searched_sources=sources)
        return Violated(defect=ScopeDefect(point_id=point, requirement=requirement, observation=observation, rule_quote=quote, scope=scope, sources=sources))

    def gap(point: str, reason: str) -> Undetermined:
        return Undetermined(gap=UnreadGap(point_id=point, scope_label=requirement, reason=reason))

    def prepared(*outcomes: PointOutcome) -> PreparedProof:
        proof = ClauseProof(outcomes=outcomes)
        sources = proof.cited_sources()
        kinds = {source.kind for source in sources}
        evidence = AuditEvidence(required="structure_or_visual", used="both" if len(kinds) > 1 else next(iter(kinds), "none"), source_format="pdf", prepared_format="pdf", sources=sources)
        return PreparedProof(proof=proof, evidence=evidence)

    if not pages:
        return prepared(gap("fixture-pages", "原件没有可读取的页面"))
    if text_only:
        headers = {"检具清单": "检具清单" in text or ("序号" in text and "零件号" in text), "检具认可报告": "检具认可报告" in text or "所附文件" in text, "所附文件": "所附文件" in text}
        required = ("检具认可报告", "所附文件") if attachments else ("检具清单", "检具认可报告")
        missing = [title for title in required if not headers[title]]
        if missing:
            inspected = tuple(EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=PdfPage(page=page)) for page in range(1, pages + 1))
            return prepared(defect("fixture-sections", "缺少必要部分：" + "、".join(missing), inspected))

    fields = {field: _FIELDS[field] for field in ((_REPORT, _ATTACHMENTS, _READABLE, _CONCLUSION) if attachments else _REPORT_FIELDS)}
    if isinstance(requirement_type, AttachmentConclusion):
        where = "勾在该选项后的括号内或紧挨该选项" if requirement_type.mark == "adjacent" else "该文件状态栏内同时出现勾选符号和上述状态字样"
        fields[_NEGATIVE] = "是否有文件勾选“不合格”“非完成”或“未完成”。符号认 √、✔、☑、✅，" + where + "；■、× 不算。"
    elif requirement_type.require_numbered_row:
        fields["fixture_numbered_row_present"] = _FIELDS["fixture_numbered_row_present"]
    elif requirement_type.stop_after_empty:
        fields[_NUMBERED] += f"只查连续{requirement_type.stop_after_empty}个空序号行之前的清单。"
    item = batch.by_audit_id.get(doc.file_version_id) or AuditInput(audit_id=doc.file_version_id, file_url=str(doc.path))
    try:
        read = observe(item, fields, operation="fixture_original_facts", cache=doc.read_cache) if query.optical.supplied is None else None
    except VisualReadError as exc:
        if getattr(exc.cause, "status", None) == "UNABLE":
            return prepared(gap("fixture-visual", "检具报告原件图形事实未能读清"))
        raise UnreadableOriginal("检具报告原件图形读取失败。", None) from exc
    if read and read.unavailable_reason:
        return prepared(gap("fixture-visual", read.unavailable_reason))
    witnesses: dict[str, tuple[EvidenceSource, ...]] = {}
    values = {}
    for field in fields:
        fact = query.optical.page_flag(field, pages, read)
        if isinstance(fact, Read):
            values[field], witnesses[field] = fact.raw, (fact.source,)

    def expect(field: str, expected: bool = True) -> PointOutcome:
        if field not in values:
            return gap(field, "缺少对应原件见证：" + fields[field])
        if values[field] != expected:
            return defect(field, _MISSING[field], witnesses[field])
        return Met(witnesses=witnesses[field])

    if not attachments:
        return prepared(*(expect(field, expected=field != "fixture_conclusion_is_na") for field in fields))
    existence = [expect(field) for field in (_REPORT, _ATTACHMENTS)]
    if any(isinstance(point, Violated) for point in existence):
        return prepared(*existence)
    negative = values.get(_NEGATIVE)
    if negative is True and _CONCLUSION in values:
        sources = tuple(dict.fromkeys((*witnesses[_NEGATIVE], *witnesses[_CONCLUSION])))
        outcome: PointOutcome = Met(witnesses=sources) if values[_CONCLUSION] else defect("fixture-conclusion", "附件勾选了不合格或未完成，但对应结论没有填写内容", sources)
    elif negative is False and values.get(_READABLE) is True:
        outcome = Met(witnesses=tuple(dict.fromkeys((*witnesses[_NEGATIVE], *witnesses[_READABLE]))))
    else:
        outcome = gap("fixture-attachment-result", "未能同时定位附件的勾选状态和该状态所需的结论。")
    return prepared(*existence, outcome)
