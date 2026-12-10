"""UAES laboratory accreditation certificate."""

from dataclasses import replace
from datetime import date
from functools import partial
from pathlib import Path

from audit.checker_lib.uaes.diagnostic_sites import occurrence
from audit.checker_lib.uaes.evidence import OriginalReads, add_sources
from audit.checker_lib.uaes.lab_qualification import read_deadline
from audit.checker_lib.uaes.resources.lab_certificate import (
    COVERAGE_EXCLUDED,
    COVERAGE_INCLUDED,
    COVERAGE_NEGATIVE,
    COVERAGE_SCOPE,
    FIELDS,
    FORMATS,
    HOLDER,
    ISSUE_DATE,
    ISSUER,
    LAB_DEADLINE,
    LAB_REPORT_NAMES,
    LABEL_BOUNDS,
    MARKS,
    PDF_LAYOUT,
)
from audit.checker_lib.uaes.visual import read_visual_fields
from audit.clauses import UnreadableOriginal, Verdict, clause, ng, ok, unable
from audit.contracts import DiagnosticPoint, EvidenceSource, GroupContextInput
from audit.engine.checkers.date_utils import normalize_excel_date
from audit.tools.audit_diagnostics import condition_failure, diagnosed, visual_witnesses
from audit.tools.batch import has_unavailable_counterpart, named_files, original_name, version_of
from audit.tools.compare import all_of, any_of, compact, same_unique
from audit.tools.label_binding import named_membership
from audit.tools.read import evidence_source, read_form_text
from audit.tools.visual import Presence, is_present
from documents.original import Original


@clause("LAB:1", title="实验室资质证书截止日期、认可标识与发证印章", formats=FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> Verdict:
    certificate = read_deadline(doc, aliases=LAB_DEADLINE, layout=PDF_LAYOUT, bounds=LABEL_BOUNDS)
    deadline = certificate.deadline
    if deadline is None and not certificate.field_observed:
        if certificate.absent:
            return ng(certificate.reason, certificate.evidence)
        return Verdict(
            "UNABLE",
            certificate.reason,
            certificate.evidence,
            certificate.scope,
            fact_questions=certificate.questions,
            fact_evaluation=certificate.evaluation,
        )

    today = date.today()
    peers = named_files(batch, doc.file_version_id, LAB_REPORT_NAMES) if deadline is not None else []
    reads = OriginalReads(doc)
    marks: dict[str, Presence] = {}
    holder = None
    certificate_form = None
    reports: list[tuple[str, set[str], tuple[EvidenceSource, ...], date | None, tuple[EvidenceSource, ...]]] = []
    points: list[DiagnosticPoint | None] = []
    visual_error = None
    failures: list[str] = []
    incomplete_batch = has_unavailable_counterpart(batch, LAB_REPORT_NAMES, customer="UAES")

    def finish(decision: Verdict) -> Verdict:
        if failures:
            decision = replace(decision, status="NG" if decision.status == "NG" else "ERR", reason=decision.reason + "；" + "；".join(failures))
        if incomplete_batch:
            reason = decision.reason + "；本批有未能读取的资料，尚不能完成试验报告与证书的核对。"
            decision = replace(decision, status="UNABLE" if decision.status == "PASS" else decision.status, reason=reason)
        if decision.status == "PASS" and certificate.conversion_gap:
            decision = unable(decision.reason + "；" + certificate.conversion_gap, None)
        if peers and (visual_error is None or decision.status == "NG"):
            decision = replace(decision, reason=decision.reason + "同批有试验或验证报告，请比对测试机构。")
        return replace(decision, evidence=add_sources(certificate.evidence, reads.sources, scope=certificate.scope), scope=certificate.scope)

    if deadline is not None and deadline <= today:
        expired = condition_failure(
            point_id="certificate-validity", requirement="证书截止日期晚于审核日期", observation=f"证书截止日期为{deadline}，审核日期为{today}", sources=certificate.deadline_sources
        )
        return finish(diagnosed(ng(f"实验室资质证书证书截止日期{deadline}不晚于当前日期，资质已到期。", None), expired))

    reading, visual_error = read_visual_fields(batch.by_audit_id[doc.file_version_id], FIELDS, native=certificate.scope is None)
    reads.include(reading.sources)
    if reading.sources:
        marks = {key: reading.state(key) for key in FIELDS}
    if peers:
        try:
            certificate_form = read_form_text(doc)
            names = set(certificate_form.field_values(HOLDER, reads.record)) - {""}
            holder = next(iter(names)) if len(names) == 1 else None
            if not names:
                certificate_form.cite_scope(reads.record)
        except UnreadableOriginal as exc:
            failures.append(f"证书的实验室名称读取失败：{exc}")
    for item in peers:
        title = original_name(item)
        original = Original(version_of(item), Path(item.file_url))
        cite = partial(reads.record, version=original.file_version_id)
        try:
            form = read_form_text(original)
        except UnreadableOriginal as exc:
            failures.append(f"同批报告{title}读取失败：{exc}")
            continue
        issuer_sites: list[EvidenceSource] = []
        date_sites: list[tuple[date | None, EvidenceSource]] = []

        def cite_issuer(raw, loc, excerpt):
            if raw:
                issuer_sites.append(evidence_source(original.file_version_id, loc, excerpt))

        def cite_date(raw, loc, excerpt):
            date_sites.append((normalize_excel_date(raw), evidence_source(original.file_version_id, loc, excerpt)))

        issuers = set(form.field_values(ISSUER, cite, bind=cite_issuer)) - {""}
        dates = [normalize_excel_date(value) for value in form.field_values(ISSUE_DATE, cite, bind=cite_date)]
        if not issuers or not dates:
            form.cite_scope(cite)
        reports.extend((title, issuers, tuple(issuer_sites), day, tuple(source for when, source in date_sites if when == day)) for day in dict.fromkeys(dates or [None]))

    def field(key: str, *, absent: str, illegible: str, unknown: str) -> tuple[bool | None, str]:
        observed = marks.get(key, "unknown")
        reason = {"absent": absent, "unreadable": illegible, "unknown": unknown, "present": ""}[observed]
        return is_present(observed, unreadable=False), reason

    alternatives = [marks.get(key, "unknown") for key in MARKS]
    recognized = any_of(is_present(value, unreadable=False) for value in alternatives)
    mark_reason = "尚未核实本证书的实际认可机构或互认标识"
    if recognized is False:
        mark_reason = "本证书的认可标识无法辨识" if "unreadable" in alternatives else "原件没有本证书向所列实验室实际签发的任一认可标识"
    checks = [
        field("iso17025", absent="本证书未按ISO/IEC 17025认可所列实验室", illegible="本证书的认可标准无法辨识", unknown="本证书的认可标准尚未核实"),
        (recognized, mark_reason),
        field("issuer_seal", absent="证书上没有发证机关印章", illegible="发证机关印章无法辨识", unknown="发证机关印章尚未能从原件核实"),
        field("lab_name", absent="被认可机构名称不可读", illegible="被认可机构名称不可读", unknown="被认可机构名称尚未能从原件核实"),
    ]
    for key, (state, _reason) in zip(("iso17025", "accreditation", "issuer_seal", "lab_name"), checks, strict=True):
        if state is not False:
            continue
        if key == "accreditation":
            # Listed marks are alternatives; never ask for each missing logo individually.
            by_mark = [visual_witnesses(reading.sources, mark, False) for mark in MARKS]
            sources = tuple(source for witnesses in by_mark for source in witnesses) if all(by_mark) else ()
            requirement = "证书具备下列任一认可标识或其等效写法：CNAS（中国合格评定国家认可委员会）、DAkkS、A2LA、UKAS、ILAC-MRA 互认标志，或其他 ILAC 互认成员机构的认可标识"
        else:
            sources = visual_witnesses(reading.sources, key, False) if marks.get(key) == "absent" else ()
            requirement = {"iso17025": "证书为 ISO/IEC 17025 实验室认可证书", "issuer_seal": "证书载有发证机关印章", "lab_name": "证书上被认可机构名称可读"}[key]
        # Sources exist only for an observed absence, so each observation states that absence.
        observation = {
            "iso17025": "证书没有写明按 ISO/IEC 17025 认可所列实验室",
            "accreditation": "原件没有本证书向所列实验室实际签发的任一认可标识",
            "issuer_seal": "证书上没有发证机关印章",
            "lab_name": "证书上没有可读的被认可机构名称",
        }[key]
        points.append(condition_failure(point_id=key, requirement=requirement, observation=observation, sources=sources))
    for title, issuers, issuer_sources, issued_on, report_date_sources in reports:
        if holder is None:
            checks.append((None, f"同批报告{title}的出具实验室需与证书人工比对（证书上的实验室名称未能读出）"))
        elif same_unique(issuers, (holder,), key=compact) is not True:
            issuer = next(iter(issuers)) if len(issuers) == 1 else None
            exclusions: list[EvidenceSource] = []
            covered = (
                named_membership(
                    certificate_form,
                    issuer,
                    included=COVERAGE_INCLUDED,
                    excluded=COVERAGE_EXCLUDED,
                    scopes=COVERAGE_SCOPE,
                    negative_predicates=COVERAGE_NEGATIVE,
                    witness=reads.record,
                    excluded_witness=lambda loc, value: exclusions.append(evidence_source(doc.file_version_id, loc, value)),
                )
                if certificate_form and issuer
                else None
            )
            if covered is False:
                pair = (*issuer_sources, *exclusions) if issuer_sources and exclusions else ()
                points.append(
                    condition_failure(
                        point_id=occurrence("excluded-lab", pair),
                        requirement="证书上的被认可实验室名称与出具试验报告的实验室名称一致",
                        observation=f"证书明确排除了报告出具机构“{issuer}”",
                        sources=pair,
                    )
                )
                checks.append((False, f"证书明确排除同批报告《{title}》的出具实验室“{issuer}”，不覆盖该报告"))
            elif covered is None:
                checks.append((None, f"同批报告{title}中未读到唯一对应的实验室名称“{holder}”，是否为同一实验室（含子公司、事业部对应）需人工比对"))
        if issued_on is None:
            checks.append((None, f"同批报告{title}的签发日期尚未核实"))
        elif deadline is not None and issued_on > deadline:
            dates_evidence = (*certificate.deadline_sources, *report_date_sources) if certificate.deadline_sources and report_date_sources else ()
            points.append(
                condition_failure(
                    point_id=occurrence("report-within-validity", dates_evidence),
                    requirement="报告签发日期不晚于证书截止日期",
                    observation=f"报告签发于{issued_on}，晚于证书截止日期{deadline}",
                    sources=dates_evidence,
                )
            )
            checks.append((False, f"同批报告{title}签发日期{issued_on}晚于证书截止日期{deadline}，证书失效"))

    satisfied = all_of(value for value, _ in checks)
    if satisfied is False:
        problems = "；".join(dict.fromkeys(reason for value, reason in checks if value is False))
        review = any(marks.get(key) == "unreadable" for key in ("iso17025", "issuer_seal", "lab_name")) or marks.get("lab_name") == "absent" or (recognized is False and "unreadable" in alternatives)
        deadline_gap = certificate.reason if deadline is None else ""
        decision = ng("实验室资质证书" + problems + ("，请人工复核" if review else "") + "。" + deadline_gap, None)
        return finish(
            diagnosed(decision, *points, complete=deadline is not None and not (failures or incomplete_batch or certificate.conversion_gap) and all(state is not None for state, _reason in checks))
        )
    if deadline is None:
        if visual_error is not None:
            return finish(replace(visual_error, reason=certificate.reason + "；印章与机构名称未能读取：" + visual_error.reason))
        return finish(unable(certificate.reason, None, fact_questions=certificate.questions, fact_evaluation=certificate.evaluation))
    recognized_mark = next((key for key in MARKS if marks.get(key) == "present"), None)
    mark = ("其他明确的ILAC互认成员机构" if recognized_mark == "other" else MARKS[recognized_mark].split("（")[0]) if recognized_mark else "尚未核实"
    basis = f"实验室资质证书截止日期{deadline}；认可标识：{mark}"
    if visual_error:
        return finish(replace(visual_error, reason=basis + "；印章与机构名称未能读取：" + visual_error.reason))
    if satisfied is None:
        pending = dict.fromkeys(reason for value, reason in checks if value is None)
        return finish(unable(basis + "；" + "；".join(pending) + "。", None))
    return finish(ok(basis + "，为ISO/IEC 17025认可证书，有发证机关印章，被认可机构名称可读。", None))
