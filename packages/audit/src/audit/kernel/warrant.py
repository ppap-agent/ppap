"""Bind visual warrant observations to the frozen policy and main form."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Any, cast

from documents.model_access import ModelUnavailable
from documents.original import Original
from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.psw import WARRANT, Form, approval_details, stamp_and_signature, submission_reason
from audit.clauses import PreparedProof, UnreadableOriginal
from audit.contracts import AuditEvidence, AuditInput, EvidenceDiagnostic, GroupContextInput
from audit.engine.checkers.psw_evidence_trace import required_psw_evidence
from audit.engine.checkers.psw_visual_evidence import PswPolicy, prove_psw_observation
from audit.kinds import PpapDocumentType
from audit.proofs import ClauseProof, ReadScope, Undetermined, UnreadGap, Warrant
from audit.tools.carrier_proofs import PSW_DOCX_CONTRACT, CarrierWorkbook, issue_proof, open_carrier_workbook
from audit.tools.visual import OpticalReads, VisualFactsUnavailable


def _prepared(proof: ClauseProof, rule_no: int, *, source: str, prepared: str, strategies: Sequence[str] = (), diagnostics: Sequence[EvidenceDiagnostic] = ()) -> PreparedProof:
    sources = proof.cited_sources()
    kinds = {s.kind for s in sources}
    return PreparedProof(
        proof=proof,
        evidence=AuditEvidence(
            required=required_psw_evidence(rule_no),
            used=cast(Any, "both" if len(kinds) > 1 else next(iter(kinds), "none")),
            source_format=cast(Any, source),
            prepared_format=cast(Any, prepared),
            conversion_strategies=tuple(strategies),
            sources=sources,
            diagnostics=tuple(diagnostics),
        ),
    )


def unlocated_warrant(carrier: CarrierWorkbook, rule_no: int) -> PreparedProof:
    reason = carrier.issue.reason if carrier.issue is not None else "尚未定位本次实际提交的保证书主表"
    source = carrier.file_scope()
    gap = UnreadGap(point_id=f"psw-{rule_no}", scope_label="零件提交保证书主表", reason=reason, sources=(source,))
    proof = ClauseProof(outcomes=(Undetermined(gap=gap),))
    return PreparedProof(proof=proof, evidence=carrier.prepared_evidence(proof))


def prove_carrier(form: Form, rule_no: int, *, rule_text: str, policy: PswPolicy, today: date | None = None) -> PreparedProof:
    try:
        facts = (
            stamp_and_signature(form, rule_no, policy.typed_signature)
            if rule_no in {3, 5}
            else submission_reason(form)
            if rule_no == 7
            else approval_details(form, rule_no, comment_below=policy.comment_below, filled_disposition=policy.filled_disposition)
        )
    except VisualFactsUnavailable:
        facts = {}
    except ModelUnavailable as exc:
        if exc.code not in ModelUnavailable.UNGRANTED:
            raise UnreadableOriginal("原件模型请求失败或结果尚未确认，尚未取得业务结论。", None) from exc
        facts = {}
    proof = prove_psw_observation(rule_no, facts, rule_text=rule_text, date_policy=policy.date, today=today)
    evidence = form.carrier.prepared_evidence(proof)
    if evidence is not None:
        return PreparedProof(proof=proof, evidence=evidence.model_copy(update={"required": required_psw_evidence(rule_no)}))
    source = form.carrier.source_format
    return _prepared(
        proof,
        rule_no,
        source=source,
        prepared="png" if form.rendered_observation and any(s.kind == "visual" for s in proof.cited_sources()) else source,
        strategies=("docx_ooxml",) if source == "docx" else (),
    )


def prove_pdf(doc: Original, audit: AuditInput, rule_no: int, *, optical: OpticalReads, rule_text: str, policy: PswPolicy, today: date | None = None) -> PreparedProof:
    from audit.engine.checkers import psw_scope

    cache = cast(dict[Any, Any], doc.read_cache)
    try:
        proof = psw_scope.prove_psw_pdf_rule(audit, rule_no, optical=optical, rule_text=rule_text, cache=cache, policy=policy, today=today)
    except VisualFactsUnavailable:
        proof = prove_psw_observation(rule_no, {}, rule_text=rule_text, date_policy=policy.date, today=today)
    except ModelUnavailable as exc:
        if exc.code not in ModelUnavailable.UNGRANTED:
            raise UnreadableOriginal("原件模型请求失败或结果尚未确认，尚未取得业务结论。", None) from exc
        proof = prove_psw_observation(rule_no, {}, rule_text=rule_text, date_policy=policy.date, today=today)
    visual = any(s.kind == "visual" for s in proof.cited_sources())
    diagnostics = (
        (EvidenceDiagnostic(code="psw.visual.fact_unconfirmed", stage="visual", severity="warning", message="原件视觉事实尚未定位或无法核实。", blocks_pass=True),) if proof.status == "UNABLE" else ()
    )
    return _prepared(proof, rule_no, source="pdf", prepared="pdf", strategies=("native_pdf", "ocr_llm") if visual else ("native_pdf",), diagnostics=diagnostics)


def _main_sheets(carrier: CarrierWorkbook) -> tuple[tuple[Worksheet, ...], ReadScope]:
    return carrier.select_sheets(include=WARRANT.titles, exclude=WARRANT.exclude, fallback_all=True, printed=WARRANT.printed)


def prove_warrant(plan: Warrant, doc: Original, batch: GroupContextInput, rule: str, optical: OpticalReads) -> ClauseProof | PreparedProof:
    policy, check = plan.policy, plan.requirement
    audit = batch.by_audit_id[doc.file_version_id]

    def from_form() -> ClauseProof | PreparedProof:
        with open_carrier_workbook(doc, doc_type=PpapDocumentType.PSW, docx_contract=PSW_DOCX_CONTRACT) as carrier:
            if carrier.issue:
                if carrier.source_format == "docx" and (check in {3, 5} or carrier.issue.kind == "ambiguous_table"):
                    return unlocated_warrant(carrier, check)
                return issue_proof(carrier, rule_text=rule, requirement="零件提交保证书读取")
            sheets, _ = _main_sheets(carrier)
            if len(sheets) != 1:
                return unlocated_warrant(carrier, check)
            return prove_carrier(Form(doc, audit, carrier, sheets[0], optical), check, rule_text=rule, policy=policy, today=batch.audit_date)

    if doc.path.suffix.lower() != ".pdf":
        return from_form()
    if check == 7:
        try:
            structured = from_form()
        except UnreadableOriginal:
            pass
        else:
            if (structured.proof if isinstance(structured, PreparedProof) else structured).status == "PASS":
                return structured
    return prove_pdf(doc, audit, check, optical=optical, rule_text=rule, policy=policy, today=batch.audit_date)
