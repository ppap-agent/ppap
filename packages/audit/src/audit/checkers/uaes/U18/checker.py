"""UAES component traceability. Inspect the areas and separately establish supplier sign-off."""

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.traceability import supplier_signoff, trace_content
from audit.clauses import Verdict, clause, required_status
from audit.contracts import GroupContextInput
from audit.tools.read import read_form_text
from documents.original import Original


@clause("TRACE:1", title="供应商零件追溯表五个区域实质内容与供应商签章", formats=frozenset({".pdf", ".xls", ".xlsm", ".xlsx", ".docx"}))
def component_traceability(doc: Original, batch: GroupContextInput) -> Verdict:
    reads = OriginalReads(doc)
    content = trace_content(doc, read_form_text(doc), reads)
    sign = supplier_signoff(batch.by_audit_id[doc.file_version_id], reads)
    findings = (content, sign)
    status = required_status(content, sign)
    reason = "；".join(f.reason.rstrip("。") for f in findings) + "。"
    return Verdict(status, reason, reads.evidence, scope=reads.scope)
