"""UAES trial assembly form. Each of the six requirements needs an observation."""

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.trial import AREAS, CHOICES, FLOW, TrialForm, compare_part
from audit.clauses import Verdict, clause, required_status
from audit.contracts import GroupContextInput
from audit.tools.read import read_form_text
from documents.original import Original


@clause("TA:1", title="试装单区域、流程、结论勾选、UAES签字与试装零件号", formats=frozenset({".pdf", ".xls", ".xlsm", ".xlsx", ".docx"}))
def trial_assembly(doc: Original, batch: GroupContextInput) -> Verdict:
    reads = OriginalReads(doc)
    form = TrialForm(read_form_text(doc), reads)
    findings = [
        form.required_words(AREAS, form.areas, "试装单"),
        form.required_words(FLOW, form.flow, "流转记录"),
        *(form.choice(*choice) for choice in CHOICES),
        form.signatures(batch.by_audit_id[doc.file_version_id]),
        compare_part(doc, batch, reads),
    ]
    issues = [f for f in findings if f.status != "PASS"]
    reason = "；".join(f.reason.rstrip("。") for f in issues or findings) + "。"
    return Verdict(required_status(*findings), reason, reads.evidence, scope=reads.scope)
