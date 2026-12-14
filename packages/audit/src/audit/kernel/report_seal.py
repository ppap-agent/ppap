"""A report needs one visible seal. Exclusion needs complete coverage of the original."""

from __future__ import annotations

import base64
from typing import Any, cast

from audit.checker_lib.report_headers import TEST_REPORT
from audit.clauses import PreparedProof, SearchInput, UnreadableOriginal, read_failure
from audit.contracts import AuditInput
from audit.engine.checkers.pdf_presence import read_pdf_presence
from audit.models import EvidenceSource, ExcelSheet, FileSpan
from audit.proofs import ClauseProof, Met, ReadScope, ReportSeal, ScopeDefect, Violated
from audit.tools.carrier_proofs import issue_proof
from audit.tools.visual import boolean_visual_proof


def report_seal(query: SearchInput[ReportSeal]) -> ClauseProof | PreparedProof:
    doc = query.doc
    fallback = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=FileSpan())
    sites: list[EvidenceSource] = []
    if doc.path.suffix.lower() == ".pdf":
        audit = AuditInput(audit_id=doc.file_version_id, file_url=str(doc.path))
        cache = cast(dict[Any, Any], doc.read_cache).setdefault("report-seal", {})
        try:
            present = read_pdf_presence(audit, field="seal", description=query.obligation.description, operation="dpvr_seal", cache=cache, optical=query.optical)
        except Exception as exc:
            if read_failure(exc).status == "ERR":
                raise UnreadableOriginal("原件模型请求失败或结果尚未确认，尚未取得业务结论。", None) from exc
            present = None
        sites = [field.source for field in query.optical.used if present is not True or field.value is True]
    else:
        from documents.images.detectors import detect_seal

        with TEST_REPORT(doc) as carrier:
            if carrier.issue:
                return issue_proof(carrier, rule_text=query.rule, requirement="试验报告印章检查")
            present = False
            from audit.kernel import numbered_reports, summary_reports

            sheets = numbered_reports.select_dpvr_sheets(carrier)[0] if query.obligation.customer == "蔚来" else summary_reports.open_dpvr(carrier).sheets
            for sheet in sheets:
                site = EvidenceSource(file_version_id=doc.file_version_id, kind="visual", locator=ExcelSheet(sheet=sheet.title))
                sites.append(site)
                for image in getattr(sheet, "_images", ()):
                    try:
                        data = getattr(image, "_ppap_cached_data", None) or image._data()
                        if not data:
                            present = None
                        elif detect_seal("data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")):
                            return ClauseProof(outcomes=(Met(witnesses=(site,), summary="试验报告工作表检测到印章"),))
                    except Exception:
                        present = None
    sources = tuple(sites) or (fallback,)
    if present is True:
        return ClauseProof(outcomes=(Met(witnesses=sources, summary="原PDF检测到实际印章"),))
    if present is None:
        return boolean_visual_proof(
            point_id="seal",
            scope_label="试验报告印章",
            reason="原件图片尚未核实，无法确认是否有印章。",
            requirement="试验报告须有实际印章",
            absent_observation="已检查试验报告，未检测到印章",
            rule_quote=query.rule,
            sources=sources,
        )
    scope = ReadScope(total=len(sources), checked=len(sources), searched_sources=sources)
    defect = ScopeDefect(
        point_id="seal", requirement="试验报告须有实际印章", observation="未找到试验报告工作表" if not sites else "已检查试验报告，未检测到印章", rule_quote=query.rule, scope=scope, sources=sources
    )
    return ClauseProof(outcomes=(Violated(defect=defect),), scope=scope)
