"""Read original PDF fixture reports and prove their required sections and attachment checks."""

from __future__ import annotations

import re
from contextlib import ExitStack

import fitz
from documents.files.printed import printed_text

from audit.checker_lib.report_headers import FIXTURE_REPORT, FIXTURE_REPORT_FIELDS
from audit.clauses import PreparedProof, SearchInput, UnreadableOriginal, quote_clause
from audit.contracts import AuditEvidence, AuditInput, EvidenceSource
from audit.models import PdfPage
from audit.proofs import AttachmentConclusion, ClauseProof, FixtureList, Met, PointOutcome, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated
from audit.tools.audit_ir import Read, Unread
from audit.tools.carrier_proofs import issue_proof
from audit.tools.compare import compact
from audit.tools.scan_transcription import Manifest, TranscribedPage, readable_pdf
from audit.tools.visual import VisualReadError, observe, visual_frame

_LIST = "fixture_list_present"
_REPORT = "fixture_report_present"
_ATTACHMENTS = "fixture_attachments_present"
_NUMBERED = "fixture_numbered_cells_filled"
_READABLE = "fixture_attachment_choices_readable"
_NEGATIVE = "fixture_negative_attachment_selected"
_CONCLUSION = "fixture_conclusion_present"
_REPORT_SLOTS = {
    **{name: f"检具认可报告“{name}”栏的值是否有文字。只看本栏，不借相邻标签或其他栏的值。/ 和 NA 算有文字。" for name, _ in FIXTURE_REPORT_FIELDS},
    "检具认可负责人": "检具认可报告的检具认可负责人栏是否有文字。没有该栏时，取技术中心检具负责人说明中的姓名。",
    "日期": "检具认可报告的日期栏是否有文字。",
}
_FIELDS = {
    _LIST: "按原表标题或表头（序号和零件号）是否能识别唯一一份实际检具清单。目录、指南不算实际表。",
    _REPORT: "按原表标题或所附文件栏是否能识别唯一一份检具认可报告。目录、指南不算实际表。",
    _ATTACHMENTS: "实际报告的所附文件区域是否列有至少一个文件项。",
    **_REPORT_SLOTS,
    "fixture_attachment_states_written": "每个所附文件是否写有状态，文字或符号都逐字视作填写，不要求选中。",
    _NUMBERED: "清单是否有序号列及零件号、零件名称、检具号、检具名称、检具数量五列，每个有序号的行这五列是否都有可见内容；覆盖合并序号单元格所跨的行。/ 和 NA 都有文字；备注和其他列不检查。",
    "fixture_numbered_row_present": "清单中是否存在至少一行写有序号。",
    _READABLE: "附件文件项及其对应状态是否看清，能否区分实际勾选和选项说明；图形或范围不完整返回 null。",
    _CONCLUSION: "结论栏右侧或下一行是否有实际文字，排除模板说明“认可状态及后续是否有行动措施”。填写 NA 或 N/A 也有文字。",
    "fixture_conclusion_is_na": "结论栏实际填写的全部内容是否只有 NA 或 N/A。",
}
_REPORT_FIELDS = (_LIST, _REPORT, _ATTACHMENTS, *_REPORT_SLOTS, "fixture_attachment_states_written", _NUMBERED, _CONCLUSION, "fixture_conclusion_is_na")
_MISSING = {
    _LIST: "未能在完整原件中识别唯一检具清单",
    _REPORT: "未能在完整原件中识别唯一检具认可报告",
    _ATTACHMENTS: "检具认可报告没有列出所附文件项",
    **{name: f"检具认可报告“{name}”栏未填写" for name in _REPORT_SLOTS},
    "fixture_attachment_states_written": "所附文件中有文件未写状态",
    _NUMBERED: "检具清单缺少要求的列或有编号行的必填栏为空",
    "fixture_numbered_row_present": "检具清单没有填写序号的行",
    _CONCLUSION: "结论栏没有填写内容",
    "fixture_conclusion_is_na": "结论栏只写了 NA 或 N/A",
}


def _report_cells(scan: TranscribedPage, page: fitz.Page, version: str) -> dict[str, Read[bool] | Unread]:
    """Only a single ruled value between two labels or before the table edge is a known slot."""

    def label(text: str | None) -> str | None:
        token = compact(text)
        return next((name for name, aliases in FIXTURE_REPORT_FIELDS if any(re.fullmatch(re.escape(alias) + r"(?::?[a-z][a-z./&#]*)?", token) for alias in aliases)), None)

    fields: dict[str, Read[bool] | Unread] = {}
    for i, grid in enumerate(scan.pair.grids):
        sites = scan.cell_sites(page, grid)
        tables = [obs.tables[i] for obs in scan.readings]
        cells = {(r, c): tuple((t.rows[r - 1] if r else t.columns)[c] for t in tables) for r, c, _, _ in grid.spans}
        labels = {key: role for key, (a, b) in cells.items() if (role := label(a)) and role == label(b)}
        ends = {(r, c): (bottom, right) for r, c, bottom, right in grid.spans}
        for (r, c), name in labels.items():
            bottom, right = ends[r, c]
            if (r, right) in labels or (r, right) not in ends:
                continue
            end, edge = ends[r, right]
            if end != bottom or (edge != len(grid.xs) - 1 and (r, edge) not in labels):
                continue
            source = visual_frame(sites[r + 1, right + 1], version=version)
            a, b = cells[r, right]
            if name in fields or a is None or b is None or bool(a.strip()) != bool(b.strip()) or label(a) or label(b):
                fields[name] = Unread(f"检具认可报告“{name}”值格未能唯一确认", source)
            else:
                fields[name] = Read(bool(a.strip()), source)
    return fields


def fixture_proof(query: SearchInput[FixtureList | AttachmentConclusion]) -> PreparedProof | ClauseProof:
    scans = Manifest()
    with ExitStack() as stack:
        try:
            if isinstance(query.obligation, FixtureList) and query.doc.path.suffix.lower() == ".pdf":
                # Bind the grid here. OpticalReads binds the individual flags separately.
                _, scans = readable_pdf(query.doc.path, version=query.doc.file_version_id, bind_tables=True)
            carrier = None if scans.transcribed or scans.failed else stack.enter_context(FIXTURE_REPORT(query.doc))
        except (OSError, fitz.FileNotFoundError, fitz.FileDataError) as exc:
            raise UnreadableOriginal("检具报告原件读取失败。", None) from exc
        except UnreadableOriginal:
            if query.doc.path.suffix.lower() != ".pdf":
                raise
            carrier = None
        if carrier is not None:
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
        return fixture_pdf_proof(query, scans)


def fixture_pdf_proof(query: SearchInput[FixtureList | AttachmentConclusion], scans: Manifest) -> PreparedProof | ClauseProof:
    doc, batch, rule_text = query.doc, query.batch, query.rule
    requirement_type = query.obligation
    attachments = isinstance(requirement_type, AttachmentConclusion)
    try:
        with fitz.open(doc.path) as original:
            pages = len(original)
            text_only = pages and all(not page.get_image_info() and not page.get_drawings() and not list(page.annots() or ()) and not list(page.widgets() or ()) for page in original)
            text = "".join("".join(printed_text(page).split()) for page in original) if text_only else ""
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
    outcomes: list[PointOutcome] = []
    roles = {field: query.optical.page_flags(field, range(1, pages + 1), read) for field in (_LIST, _REPORT, _ATTACHMENTS) if field in fields}
    present = {field: {page for page, fact in facts.items() if fact.raw} for field, facts in roles.items()}

    def unconfirmed(role: str) -> PointOutcome:
        if len(roles[role]) == pages and not present[role]:
            return defect(role, _MISSING[role], tuple(fact.source for fact in roles[role].values()))
        return gap(role, "未能在对应表页确认：" + fields[role])

    def expect(page: int, field: str, expected: bool = True, cell: Read[bool] | Unread | None = None) -> bool | None:
        fact = cell if cell is not None else query.optical.page_flags(field, (page,), read).get(page)
        if isinstance(fact, Unread):
            outcomes.append(gap(field, f"第{page}页{fact.reason}"))
            return None
        if fact is None:
            outcomes.append(gap(field, f"第{page}页缺少对应原件见证：" + fields[field]))
            return None
        elif fact.raw != expected:
            outcomes.append(defect(field, _MISSING[field], (fact.source,)))
        else:
            outcomes.append(Met(witnesses=(fact.source,)))
        return fact.raw

    if not attachments:
        lists = sorted(present[_LIST])
        if not lists:
            outcomes.append(unconfirmed(_LIST))
        elif len(lists) > 1:
            outcomes.append(defect(_LIST, "识别到多份检具清单", tuple(roles[_LIST][p].source for p in lists)))
        else:
            page = lists[0]
            outcomes.append(Met(witnesses=(roles[_LIST][page].source,)))
            expect(page, _NUMBERED)
            if "fixture_numbered_row_present" in fields:
                expect(page, "fixture_numbered_row_present")

    # A report name can recur on appended inspection sheets. Only an attached
    # file section on that report's own page can trigger its conclusion.
    reports = sorted(present[_REPORT] & present[_ATTACHMENTS])
    if not reports:
        if not present[_REPORT]:
            outcomes.append(unconfirmed(_REPORT))
        if present[_REPORT] or not present[_ATTACHMENTS]:
            outcomes.append(unconfirmed(_ATTACHMENTS))
        # Missing attachments do not erase independently established form defects.
        if attachments or len(present[_REPORT]) != 1:
            return prepared(*outcomes)
        reports = sorted(present[_REPORT])
    if not attachments and len(reports) > 1:
        return prepared(*outcomes, defect(_REPORT, "识别到多份检具认可报告", tuple(roles[_REPORT][p].source for p in reports)))
    for page in reports:
        anchors = tuple(dict.fromkeys(roles[field][page].source for field in (_REPORT, _ATTACHMENTS) if page in present[field]))
        outcomes.append(Met(witnesses=anchors))
        if not attachments:
            scan = scans.page(page)
            cells = {}
            if scan and scan.pair.grids:
                with fitz.open(doc.path) as original:
                    cells = _report_cells(scan, original[page - 1], doc.file_version_id)
            for name in _REPORT_SLOTS:
                expect(page, name, cell=cells.get(name))
            if page in present[_ATTACHMENTS]:
                expect(page, "fixture_attachment_states_written")
            if expect(page, _CONCLUSION) is not False:
                expect(page, "fixture_conclusion_is_na", expected=False)
            continue
        negative = query.optical.page_flags(_NEGATIVE, (page,), read).get(page)
        needed = _CONCLUSION if negative and negative.raw else _READABLE
        linked = query.optical.page_flags(needed, (page,), read).get(page)
        if not negative or not linked or not negative.raw and not linked.raw:
            outcomes.append(gap("fixture-attachment-result", f"未能在第{page}页同时定位附件的勾选状态和该状态所需的结论。"))
        else:
            sources = tuple(dict.fromkeys((negative.source, linked.source)))
            outcomes.append(Met(witnesses=sources) if linked.raw else defect("fixture-conclusion", "附件勾选了不合格或未完成，但对应结论没有填写内容", sources))
    return prepared(*outcomes)
