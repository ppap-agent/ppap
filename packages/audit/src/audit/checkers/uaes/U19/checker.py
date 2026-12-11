"""CEA:1: veto first, then evaluate only the requirements on the route actually stated."""

import re
from contextlib import nullcontext
from datetime import date
from functools import partial

from audit.checker_lib.uaes.diagnostic_sites import occurrence
from audit.checker_lib.uaes.engineering_approval import ApprovalReport, current_assertions, read_approval, read_promises
from audit.checker_lib.uaes.resources import combine
from audit.checker_lib.uaes.resources.engineering_approval import COVER, DEVIATIONS, FORMATS, PDF_SPECS, ROLES
from audit.clauses import ClauseReadError, PreparedProof, clause
from audit.contracts import EvidenceSource
from audit.engine.rule_engine import Decision, ReadAbort, Sheet
from audit.models import Locator, PdfPage
from audit.proofs import ClauseProof, ConflictDefect, Met, NotApplicable, PointOutcome, ReadScope, ScopeDefect, SupplyDefect, Undetermined, UnreadGap, Violated
from audit.tools.batch import version_of

READ = partial(read_approval, resource=combine(COVER, DEVIATIONS), layouts=PDF_SPECS)
_ROUTE = "备注写明本次认可结论，能归入“完全认可”或“偏差认可／条件认可”之一，且前后表述不冲突"
_ROUTE_QUOTE = "备注栏文字须能归入“完全认可”或“偏差认可／条件认可”之一"
_VETO = "封面“否决/Reject”列中，尺寸、材料、性能、试装四项均不得标有否决"
_VETO_VISUAL = "取证后仍无法读出的，按不通过处理并提示人工复核"
_SIGN_OFF = "组长（Team Leader）、审核（Checked by）、批准（Approved by）的签名及日期须齐全"
_SIGN_ORDER = "日期满足组长 ≤ 审核 ≤ 批准"
_COVER_VALIDITY = "封面整改承诺的最晚期限须晚于当前日期（不取“预计整改时间”）"
_COVER_DEADLINE = "备注写偏差认可或条件认可、封面却没有任何整改承诺期限的，缺期限即不满足此项"
_LIST_VALIDITY = "清单备注列中“临时偏差至<日期>”的各条有效期须晚于当前日期"
_DEADLINE_AGREEMENT = "封面期限须与清单中的相应期限一致（同一天为一致）"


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


@clause("CEA:1", title="否决前置与完全认可或偏差认可两路判定", formats=FORMATS, read=READ)
def clause_1(report: ApprovalReport) -> PreparedProof:
    try:
        outcomes, notes = _approval_outcomes(report)
    except ReadAbort as stop:
        if stop.status == "ERR":
            raise ClauseReadError(stop.message, report.tables.reads.evidence, priority="P1") from stop
        sources = tuple(report.tables.reads.sources)
        if stop.status == "NG":
            outcomes = [_defect("approval-structure", "具备可读的认可结论和对应依据", stop.message, _ROUTE_QUOTE, sources)]
        else:
            outcomes = [_gap("approval-read", "顾客工程批准原件", stop.message, sources)]
        notes = ()
    receipts = (report.tables.conversion, *(coverage.conversion for coverage in report.tables.related_reads))
    sources = tuple(dict.fromkeys((*report.tables.reads.sources, *(source for receipt in receipts if receipt is not None for source in receipt.sources))))
    proof = ClauseProof(outcomes=tuple(outcomes), notes=notes, scope=ReadScope(total=len(sources), checked=len(sources), searched_sources=sources))
    # read_approval uses TableFacts.finish, which preserves the explicit priority and adds conversion metadata.
    return PreparedProof(proof, priority="P1")


def _approval_outcomes(report: ApprovalReport) -> tuple[list[PointOutcome], tuple[str, ...]]:
    sheet, section = report.cover()
    marks, failure = report.read_marks(sheet, section)
    # Native PDF geometry describes marks in a region. The count is an observation of
    # drawn shapes, so the text layer cannot verify the observation as an excerpt.
    geometry = {source: source.model_copy(update={"kind": "visual"}) for source in report.tables.reads.sources if isinstance(source.locator, PdfPage) and source.excerpt.startswith("封面否决列：")}
    if geometry:
        report.tables.reads.sources[:] = [geometry.get(source, source) for source in report.tables.reads.sources]
        report.mark_sources.update({name: [geometry.get(source, source) for source in sources] for name, sources in report.mark_sources.items()})
    if failure:
        sources = failure.evidence.sources if failure.evidence else tuple(report.tables.reads.sources)
        if failure.status == "ERR":
            raise ClauseReadError(failure.reason, failure.evidence or report.tables.reads.evidence, priority=failure.priority or "P1")
        if failure.status == "NA":
            return [NotApplicable(basis=failure.reason, witnesses=sources)], ()
        if failure.status == "NG":
            return [_defect("veto-read", _VETO, failure.reason, _VETO_VISUAL, sources)], ()
        if failure.status == "PASS" and sources:
            return [Met(witnesses=sources, summary=failure.reason)], ()
        return [_gap("veto-read", "封面否决栏", failure.reason, sources)], ()
    marked = [name for name, mark in marks.items() if mark == "present"]
    unreadable = [name for name, mark in marks.items() if mark == "unreadable"]
    if marked or unreadable:
        visual_sources = tuple(source for source in report.tables.reads.sources if source.kind == "visual")
        points = [
            _defect(
                f"veto:{name}",
                _VETO,
                f"封面否决列{name}有否决标记",
                _VETO,
                tuple(report.mark_sources.get(name, ())) or visual_sources,
            )
            for name in marked
        ]
        points.extend(
            _defect(
                f"veto:{name}",
                "封面否决栏标记可辨认",
                f"{name}否决栏勾选经视觉取证后仍无法读出，请人工复核",
                _VETO_VISUAL,
                tuple(report.mark_sources.get(name, ())) or visual_sources,
            )
            for name in unreadable
        )
        return points, ()
    if not marks or any(mark != "absent" for mark in marks.values()):
        return [_gap("veto-read", "封面否决栏", "未能从原件核实四项否决栏，需人工复核", tuple(report.tables.reads.sources))], ()

    remarks, remark_source = report.remark(sheet)
    stated, denied, unclear = current_assertions(remarks)
    approvals = stated & {"full_approval", "conditional_approval"}
    if approvals & denied or approvals and stated & {"refusal", "no_decision"}:
        return [_defect("approval-route", _ROUTE, "备注中本次认可的表述相互冲突，认可结论无法辨识，请人工复核", "“两处表述相互冲突”按无法归入处理。", (remark_source,))], ()
    if not approvals:
        return [_defect("approval-route", _ROUTE, "备注没有写明本次为完全认可或偏差／条件认可，认可结论无法辨识，请人工复核", _ROUTE_QUOTE, (remark_source,))], ()

    deviating = {"deviation", "out_of_tolerance", "rectification_commitment"}
    if approvals == {"full_approval"} and not stated & deviating:
        if unclear & deviating:
            return [_gap("approval-route", "本次完全认可是否附带偏差或承诺", "备注中偏差、超差或整改承诺的表述肯否未能读清，需人工复核", (remark_source,))], ()
        signed = report.signed_dates(sheet)
        inapplicable = NotApplicable(basis="封面完全认可，偏差认可汇总清单、整改期限、临时偏差有效期、两处期限一致性四项无判定对象", witnesses=(remark_source,))
        points = [
            _defect(
                f"sign-off:{role}",
                f"{role}栏有签名和日期（手写签名、签章或电子审批系统生成的姓名都算签名）",
                f"{role}栏" + ("没有签名，也没有日期" if not name and day is None else "没有签名" if not name else "没有能辨认的日期"),
                _SIGN_OFF,
                report.signature_sources.get(role, ()),
            )
            for role, (name, day) in signed.items()
            if not name or day is None
        ]
        ordered = [(role, *signed[role]) for role in ROLES if role in signed]
        sites = tuple(dict.fromkeys(source for role in ROLES for source in report.signature_sources.get(role, ())))
        if points:
            if any(day is None for _, _, day in ordered):
                points.append(_gap("sign-off-order", "组长、审核、批准的签署日期次序", "尚未读齐三方日期", sites))
            return [*points, inapplicable], ()
        if len(ordered) != len(ROLES):
            return [_gap("sign-off", "组长、审核、批准的签名与日期", "尚未定位全部签署栏", sites), inapplicable], ()
        signature_summary = "，".join(f"{role}{name} {day}" for role, name, day in ordered)
        days = [day for _role, _name, day in ordered if day is not None]
        if days != sorted(days):
            return [_defect("sign-off-order", "签字日期满足组长≤审核≤批准", f"签字日期依次为：{signature_summary}", _SIGN_ORDER, sites), inapplicable], ()
        if not sites:
            return [_gap("sign-off", "组长、审核、批准的签名与日期", "缺少可定位的原件依据"), inapplicable], ()
        return [Met(witnesses=sites, summary=f"封面完全认可，{signature_summary}，签名及日期齐全且组长≤审核≤批准"), inapplicable], ()

    return _deviation_outcomes(report, sheet, remarks, remark_source)


def _deviation_outcomes(report: ApprovalReport, sheet: Sheet, remarks: str, remark_source: EvidenceSource) -> tuple[list[PointOutcome], tuple[str, ...]]:
    notes = (f"封面备注“{remarks}”按偏差／条件认可路径判定",)
    ctx = report.tables.scope
    today = date.today()
    points: list[PointOutcome] = []
    readings = read_promises(remarks)
    current = [promise.day for promise, reading in readings if reading == "current_commitment" and promise.day]
    unsure = [promise for promise, reading in readings if reading in {"unclear", "unread"}]
    undated = [promise for promise, reading in readings if reading == "undated"]
    deadline: date | None = None
    if undated:
        reason = "封面备注中" + "、".join(f"“{promise.text}”" for promise in undated) + "的承诺期限未能读为日期，需人工复核"
        points.append(_gap("cover-date-format", "封面本次整改承诺期限", reason, (remark_source,)))
    if unsure:
        reason = "封面备注中" + "、".join(f"“{promise.text}”" for promise in unsure) + "是否本次认可的整改承诺期限未能读清，整改期限需人工复核"
        points.append(_gap("cover-deadline-reading", "封面本次整改承诺期限", reason, (remark_source,)))
    if current:
        latest = max(current)
        deadline = None if undated or unsure else latest
        if not undated and max([*current, *(promise.day for promise in unsure if promise.day)]) <= today:
            others = "及其他待确认的期限均" if unsure else ""
            points.append(_defect("cover-validity", _COVER_VALIDITY, f"封面整改承诺的最晚期限{latest}{others}不晚于当前日期{today}", _COVER_VALIDITY, (remark_source,)))
            return points, notes
        if deadline is not None:
            points.append(Met(witnesses=(remark_source,), summary=f"封面整改承诺最晚期限{deadline}晚于当前日期"))
    elif readings and not undated and not unsure:
        written = "、".join(f"“{promise.text}”" for promise, _reading in readings)
        reason = f"封面备注中的{written}读作历史、其他对象、否定或假设的说法，未读出本次整改承诺的最晚期限，需人工复核"
        points.append(_gap("cover-deadline-reading", "封面本次整改承诺期限", reason, (remark_source,)))
    elif not readings and re.search(r"\d{1,4}\s*[-/.年月]\s*\d{1,2}", remarks):
        reason = f"封面备注“{remarks}”中写有日期，但未能读出整改承诺的最晚期限（…前完成／截止…；预计整改时间不算），需人工复核"
        points.append(_gap("cover-deadline-reading", "封面本次整改承诺期限", reason, (remark_source,)))
    elif not readings:
        return [_defect("deadline", "在封面写明整改承诺的完成期限", "封面备注缺期限", _COVER_DEADLINE, (remark_source,))], notes

    try:
        part, name = report.identity(ctx, sheet)
    except ReadAbort as stop:
        if stop.status != Decision.UNABLE:
            raise
        return [*points, _gap("cover-identity", "封面零件号与零件名称", stop.message)], notes
    if not part or not name:
        return [*points, _gap("cover-identity", "封面零件号与零件名称", "未读到取值，不能确定比对件")], notes

    lists, list_issues = report.deviation_lists(ctx, part, name)
    if not lists and not list_issues:
        items = (*report.batch.by_audit_id.values(), *(item for group in report.batch.by_doc_type.values() for item in group))
        checked = tuple(dict.fromkeys((report.doc.file_version_id, *(version_of(item) for item in items))))
        points.append(
            Violated(
                defect=SupplyDefect(
                    point_id=f"document:偏差认可汇总清单:{part or ''}",
                    mode="missing",
                    document="偏差认可汇总清单",
                    part_number=part or None,
                    checked_versions=checked,
                )
            )
        )
        return points, (*notes, f"文件内及同批次未见可识别的零件号“{part}”、零件名称“{name}”的偏差认可汇总清单")
    if len(lists) > 1:
        list_issues.append(f"文件内及同批次有{len(lists)}份同零件的偏差认可汇总清单，尚不能确定按哪一份核对")
    if list_issues:
        points.append(_gap("deviation-list", "同零件的偏差认可汇总清单", "；".join(list_issues) + "，需人工复核"))
        if len(lists) != 1:
            return points, notes

    item, selected = lists[0]
    gap = report.tables.coverage_gap(item) if item is not None else report.tables.limitation
    if gap:
        points.append(_gap("list-coverage", "偏差清单完整范围", "所选偏差清单未能读全，不能确认所有项目或最晚期限：" + gap))
    try:
        with ctx.reading(report.load_list(item), version_of(item)) if item is not None else nullcontext(ctx):
            listed, unread_dates = report.list_deadlines(selected)
    except ReadAbort as stop:
        if stop.status != Decision.UNABLE:
            raise
        return [*points, _gap("list-validity-read", "偏差清单临时偏差有效期", stop.message)], notes
    read_gaps: dict[str, Undetermined] = {}
    for row, source in unread_dates.items():
        point_id = occurrence("list-date-reading", (source,))
        read_gaps[point_id] = _gap(point_id, f"清单第{row}行临时偏差有效期", "“临时偏差至”后的日期未能读取，需人工复核", (source,))
    points.extend(read_gaps.values())
    by_cell: dict[tuple[str, Locator], tuple[EvidenceSource, set[date]]] = {}
    for day, _, source in listed:
        if day <= today:
            by_cell.setdefault((source.file_version_id, source.locator), (source, set()))[1].add(day)
    for source, dates in by_cell.values():
        points.append(
            _defect(
                occurrence("list-validity", (source,)),
                _LIST_VALIDITY,
                f"临时偏差有效期{'、'.join(map(str, sorted(dates)))}不晚于审核日{today}",
                _LIST_VALIDITY,
                (source,),
            )
        )

    if deadline is not None and not unread_dates and not gap and not list_issues:
        latest_listed = max((day for day, _, _ in listed), default=None)
        if latest_listed is None:
            points.append(_gap("deadline-agreement", "封面与清单的期限一致性", f"清单备注中没有“临时偏差至<日期>”，封面期限{deadline}没有可比的清单期限，需人工复核", (remark_source,)))
        else:
            latest_sources = tuple(source for day, _, source in listed if day == latest_listed)
            if deadline != latest_listed:
                points.append(_deadline_conflict(deadline, latest_listed, remark_source, latest_sources))
            elif not by_cell:
                points.append(Met(witnesses=(remark_source, *latest_sources), summary="同零件的偏差认可汇总清单字段齐全，临时偏差有效期均晚于审核日，清单最晚有效期与封面期限一致"))
    return points, notes


def _deadline_conflict(deadline: date, latest: date, remark_source: EvidenceSource, latest_sources: tuple[EvidenceSource, ...]) -> PointOutcome:
    latest_source = latest_sources[0]
    if (remark_source.file_version_id, remark_source.locator) != (latest_source.file_version_id, latest_source.locator) and all(
        source.kind != "structure" or "".join(value.split()) in "".join(source.excerpt.split()) for value, source in ((str(deadline), remark_source), (str(latest), latest_source))
    ):
        return Violated(
            defect=ConflictDefect(
                point_id="deadline-agreement",
                field="最晚有效期",
                left_role="封面整改承诺",
                right_role="偏差清单",
                left_value=str(deadline),
                right_value=str(latest),
                left_source=remark_source,
                right_source=latest_source,
                extra_sources=latest_sources[1:],
            )
        )
    return _defect(
        "deadline-agreement",
        "封面整改承诺期限与清单最晚有效期为同一天",
        f"封面期限{deadline}与清单最晚有效期{latest}不一致",
        _DEADLINE_AGREEMENT,
        (remark_source, *latest_sources),
    )
