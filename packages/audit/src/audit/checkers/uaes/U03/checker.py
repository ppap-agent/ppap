"""UAES laboratory accreditation certificate."""

import re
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
from audit.clauses import ClauseReadError, PreparedProof, UnreadableOriginal, clause
from audit.contracts import EvidenceSource, GroupContextInput
from audit.engine.checkers.date_utils import normalize_excel_date
from audit.evidence import resolve
from audit.models import ExcelCell
from audit.proofs import ClauseProof, Met, PointOutcome, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated
from audit.tools.audit_diagnostics import visual_field_defect, visual_field_met, visual_witnesses
from audit.tools.batch import has_unavailable_counterpart, named_files, original_name, version_of
from audit.tools.compare import any_of, compact, same_unique
from audit.tools.label_binding import named_membership
from audit.tools.read import evidence_source, read_form_text
from audit.tools.visual import is_present
from documents.original import Original

_VALIDITY = "截止日期晚于当前日期（审核基准日）"
_LAB_MATCH = "证书上的被认可实验室名称须与出具试验报告的实验室名称一致"
_REPORT_VALIDITY = "报告签发日期晚于证书截止日期的，按证书失效判"
_VISUAL_RULES = {
    "iso17025": "证书为 ISO/IEC 17025 实验室认可证书",
    "accreditation": "具备下列任一认可标识或其等效写法：CNAS（中国合格评定国家认可委员会）、DAkkS、A2LA、UKAS、ILAC-MRA 互认标志，或其他 ILAC 互认成员机构的认可标识",
    "issuer_seal": "证书载有发证机关印章",
    "lab_name": "被认可机构名称可读",
}


def _gap(point_id: str, label: str, reason: str, sources: tuple[EvidenceSource, ...] = ()) -> Undetermined:
    return Undetermined(gap=UnreadGap(point_id=point_id, scope_label=label, reason=reason, sources=sources))


def _defect(point_id: str, requirement: str, observation: str, quote: str, sources: tuple[EvidenceSource, ...]) -> PointOutcome:
    if not sources:
        return _gap(point_id, requirement, observation + "，缺少可定位的原件依据")
    return Violated(
        defect=ScopeDefect(
            point_id=point_id,
            requirement=requirement,
            observation=observation,
            rule_quote=quote,
            scope=ReadScope(total=len(sources), checked=len(sources)),
            sources=sources,
        )
    )


def _certificate_source(doc: Original, source: EvidenceSource) -> EvidenceSource:
    # The table reader emits str(datetime); original snapshots use ISO 8601 with a T.
    if not isinstance(source.locator, ExcelCell) or not re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:", source.excerpt):
        return source
    observed = resolve(doc.snapshot, source.locator)
    if observed.known and observed.values[0].replace("T", " ", 1) == source.excerpt:
        return source.model_copy(update={"excerpt": observed.values[0]})
    return source


@clause("LAB:1", title="实验室资质证书截止日期、认可标识与发证印章", formats=FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    certificate = read_deadline(doc, aliases=LAB_DEADLINE, layout=PDF_LAYOUT, bounds=LABEL_BOUNDS)
    evidence = certificate.evidence
    certificate_sources = tuple(_certificate_source(doc, source) for source in evidence.sources) if evidence else ()
    deadline = certificate.deadline
    today = batch.audit_date
    peers = named_files(batch, doc.file_version_id, LAB_REPORT_NAMES) if deadline is not None else []
    reads = OriginalReads(doc)
    outcomes: list[PointOutcome] = []
    notes: list[str] = []
    failures: list[str] = []

    def finish() -> ClauseProof | PreparedProof:
        sources = tuple(dict.fromkeys((*certificate_sources, *reads.sources)))
        if failures and not any(isinstance(outcome, Violated) for outcome in outcomes):
            raise ClauseReadError("；".join(failures), add_sources(evidence, reads.sources) if evidence else reads.evidence)
        if failures:
            outcomes.append(_gap("certificate-report-read", "证书与同批报告原件", "；".join(failures)))
        if has_unavailable_counterpart(batch, LAB_REPORT_NAMES, customer="UAES"):
            outcomes.append(_gap("unavailable-reports", "同批试验报告", "本批有未能读取的资料，尚不能完成试验报告与证书的核对"))
        proof = ClauseProof(
            outcomes=tuple(dict.fromkeys(outcomes)),
            notes=tuple(notes),
            scope=ReadScope(total=len(sources), checked=len(sources), searched_sources=sources),
            fact_questions=certificate.questions if deadline is None else (),
            fact_evaluation=certificate.evaluation.model_copy(update={"resolves_point": "certificate-validity"}) if deadline is None and certificate.evaluation else None,
        )
        return PreparedProof(proof=proof, evidence=evidence) if evidence is not None else proof

    deadline_sources = tuple(_certificate_source(doc, source) for source in certificate.deadline_sources)
    if deadline is None:
        if certificate.absent:
            outcomes.append(_defect("certificate-validity", "证书写明晚于审核基准日的截止日期", certificate.reason, _VALIDITY, certificate_sources))
        else:
            outcomes.append(_gap("certificate-validity", "证书截止日期", certificate.reason, certificate_sources))
        if not certificate.field_observed:
            return finish()
    elif deadline <= today:
        outcomes.append(_defect("certificate-validity", "证书截止日期晚于审核日期", f"证书截止日期为{deadline}，不晚于审核日期{today}，资质已到期", _VALIDITY, deadline_sources))
        return finish()
    elif deadline_sources:
        outcomes.append(Met(witnesses=deadline_sources, summary=f"实验室资质证书截止日期{deadline}晚于审核日期"))
    else:
        outcomes.append(_gap("certificate-validity", "证书截止日期", f"读到截止日期{deadline}，缺少可定位的原件依据"))

    holder = None
    certificate_form = None
    reports: list[tuple[str, str, set[str], tuple[EvidenceSource, ...], date | None, tuple[EvidenceSource, ...]]] = []
    reading, visual_error = read_visual_fields(batch.by_audit_id[doc.file_version_id], FIELDS, native=certificate.scope is None)
    reads.include(reading.sources)
    marks = {key: reading.state(key) if reading.sources else "unknown" for key in FIELDS}
    if visual_error and visual_error.status == "ERR":
        failures.append("印章与机构名称未能读取：" + visual_error.message)
    if peers:
        try:
            certificate_form = read_form_text(doc)
            names = set(certificate_form.field_values(HOLDER, reads.record)) - {""}
            holder = next(iter(names)) if len(names) == 1 else None
            if not names:
                certificate_form.cite_scope(lambda location, _description: reads.record(location, ""))
        except UnreadableOriginal as exc:
            failures.append(f"证书的实验室名称读取失败：{exc}")
            if exc.evidence:
                reads.include(exc.evidence.sources)
    for item in peers:
        title = original_name(item)
        original = Original(version_of(item), Path(item.file_url))
        cite = partial(reads.record, version=original.file_version_id)
        try:
            form = read_form_text(original)
        except UnreadableOriginal as exc:
            failures.append(f"同批报告{title}读取失败：{exc}")
            if exc.evidence:
                reads.include(exc.evidence.sources)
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
            form.cite_scope(lambda location, _description: cite(location, ""))
        reports.extend((title, original.file_version_id, issuers, tuple(issuer_sites), day, tuple(source for when, source in date_sites if when == day)) for day in dict.fromkeys(dates or [None]))

    recognized_mark = next((key for key in MARKS if marks[key] == "present"), None)
    alternatives = [marks[key] for key in MARKS]
    recognized = any_of(is_present(value, unreadable=False) for value in alternatives)
    mark = ("其他明确的ILAC互认成员机构" if recognized_mark == "other" else MARKS[recognized_mark].split("（")[0]) if recognized_mark else ""
    mark_failure = "本证书的认可标识无法辨识，请人工复核" if "unreadable" in alternatives else "原件没有本证书向所列实验室实际签发的任一认可标识"
    visual_checks = (
        ("iso17025", is_present(marks["iso17025"], unreadable=False), "为ISO/IEC 17025认可证书", "本证书未按ISO/IEC 17025认可所列实验室", "本证书的认可标准无法辨识，请人工复核"),
        ("accreditation", recognized, f"认可标识：{mark}", mark_failure, mark_failure),
        ("issuer_seal", is_present(marks["issuer_seal"], unreadable=False), "有发证机关印章", "证书上没有发证机关印章", "发证机关印章无法辨识，请人工复核"),
        ("lab_name", is_present(marks["lab_name"], unreadable=False), "被认可机构名称可读", "被认可机构名称不可读，请人工复核", "被认可机构名称不可读，请人工复核"),
    )
    shared_area = reading.sources if not reading.observations and len(reading.sources) == 1 else ()
    for key, state, met, absent, illegible in visual_checks:
        quote = _VISUAL_RULES[key]
        if state is None:
            reason = visual_error.message if visual_error else "尚未能从原件核实，需人工复核"
            outcomes.append(_gap(key, quote, reason, reading.sources))
        elif state is True:
            field = recognized_mark if key == "accreditation" else key
            assert field is not None
            outcomes.append(visual_field_met(point_id=key, scope_label=quote, summary=met, witnesses=visual_witnesses(reading, field, True) or shared_area, fallback=reading.sources))
        else:
            if key == "accreditation":
                by_mark = [visual_witnesses(reading, field, None if marks[field] == "unreadable" else False) or shared_area for field in MARKS]
                witnesses = tuple(source for sources in by_mark for source in sources) if all(by_mark) else ()
                observation = mark_failure
            else:
                witnesses = visual_witnesses(reading, key, None if marks[key] == "unreadable" else False) or shared_area
                observation = illegible if marks[key] == "unreadable" else absent
            outcomes.append(visual_field_defect(point_id=key, requirement=quote, observation=observation, rule_quote=quote, witnesses=witnesses, fallback=reading.sources))

    for title, version, issuers, issuer_sources, issued_on, report_date_sources in reports:
        if holder is None:
            outcomes.append(_gap(f"lab-match:{version}", "报告出具实验室", f"同批报告{title}的出具实验室需与证书人工比对（证书上的实验室名称未能读出）", issuer_sources))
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
                outcomes.append(
                    _defect(
                        occurrence("excluded-lab", pair) if pair else f"excluded-lab:{version}",
                        "证书上的被认可实验室名称与出具试验报告的实验室名称一致",
                        f"证书明确排除同批报告《{title}》的出具实验室“{issuer}”，不覆盖该报告",
                        _LAB_MATCH,
                        pair,
                    )
                )
            elif covered is None:
                outcomes.append(
                    _gap(
                        f"lab-match:{version}",
                        "报告与证书的实验室名称一致性",
                        f"同批报告{title}中未读到唯一对应的实验室名称“{holder}”，是否为同一实验室（含子公司、事业部对应）需人工比对",
                        issuer_sources,
                    )
                )
        if issued_on is None:
            outcomes.append(_gap(f"report-date:{version}", "报告签发日期", f"同批报告{title}签发日期尚未核实", report_date_sources))
        elif deadline is not None and issued_on > deadline:
            dates_evidence = (*deadline_sources, *report_date_sources) if deadline_sources and report_date_sources else ()
            outcomes.append(
                _defect(
                    occurrence("report-within-validity", dates_evidence) if dates_evidence else f"report-within-validity:{version}:{issued_on}",
                    "报告签发日期不晚于证书截止日期",
                    f"同批报告{title}签发日期{issued_on}晚于证书截止日期{deadline}，证书失效",
                    _REPORT_VALIDITY,
                    dates_evidence,
                )
            )

    if certificate.conversion_gap:
        outcomes.append(_gap("certificate-conversion", "证书原件表格", certificate.conversion_gap))
    if peers:
        notes.append("同批有试验或验证报告，请比对测试机构。")
    return finish()
