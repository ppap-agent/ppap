"""CEA:1: veto first, then evaluate only the requirements on the route actually stated."""

import re
from contextlib import nullcontext
from datetime import date

from documents.original import Original

from audit.checker_lib.uaes.diagnostic_sites import occurrence
from audit.checker_lib.uaes.engineering_approval import ApprovalReport, current_assertions, read_approval, read_promises
from audit.checker_lib.uaes.resources import combine
from audit.checker_lib.uaes.resources.engineering_approval import CATEGORIES, COVER, DEVIATIONS, PDF_SPECS, ROLES
from audit.clauses import ClauseReadError, PreparedProof
from audit.contracts import EvidenceSource, GroupContextInput
from audit.engine.rule_engine import Decision, ReadAbort, Sheet
from audit.kernel.table_receipts import finish_table, table_gap, unread_point
from audit.proofs import ApprovalRoute, ClauseProof, ConflictDefect, Met, NotApplicable, PointOutcome, ReadFailure, ReadScope, SupplyDefect, Violated, observed_defect
from audit.tools.batch import version_of
from audit.tools.text import TextReadError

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


def prove_approval(doc: Original, batch: GroupContextInput, rule: str, route: ApprovalRoute) -> PreparedProof:
    if route.vetoes != CATEGORIES or route.signers != ROLES or not all(q in rule for q in (_VETO, _ROUTE_QUOTE, _SIGN_OFF, _SIGN_ORDER)):
        raise ClauseReadError("否决项或签署顺序与冻结条文不一致。", None)
    with read_approval(doc, batch, resource=combine(COVER, DEVIATIONS), layouts=PDF_SPECS) as report:
        return finish_table(report.tables, _approval(report, route), priority="P1")


def _approval(report: ApprovalReport, route: ApprovalRoute) -> ClauseProof:
    try:
        outcomes, notes = _approval_outcomes(report, route)
    except ReadAbort as stop:
        if stop.status == "ERR":
            raise ClauseReadError(stop.message, report.tables.reads.evidence, priority="P1") from stop
        sources = tuple(report.tables.reads.sources)
        if stop.status == "NG":
            outcomes = [observed_defect("approval-structure", "具备可读的认可结论和对应依据", stop.message, _ROUTE_QUOTE, sources)]
        else:
            outcomes = [unread_point("approval-read", "顾客工程批准原件", stop.message, sources)]
        notes = ()
    receipts = (report.tables.conversion, *(coverage.conversion for coverage in report.tables.related_reads))
    sources = tuple(dict.fromkeys((*report.tables.reads.sources, *(source for receipt in receipts if receipt is not None for source in receipt.sources))))
    proof = ClauseProof(outcomes=tuple(outcomes), notes=notes, scope=ReadScope(total=len(sources), checked=len(sources), searched_sources=sources))
    return proof


def _approval_outcomes(report: ApprovalReport, route: ApprovalRoute) -> tuple[list[PointOutcome], tuple[str, ...]]:
    sheet, section = report.cover()
    marks, failure = report.read_marks(sheet, section)
    if failure:
        sources = tuple(report.tables.reads.sources)
        if failure.status == "ERR":
            raise ClauseReadError(failure.message, report.tables.reads.evidence, priority="P1")
        if failure.status == "NG":
            return [observed_defect("veto-read", _VETO, failure.message, _VETO_VISUAL, sources)], ()
        return [unread_point("veto-read", "封面否决栏", failure.message, sources)], ()
    marked = [name for name in route.vetoes if name in marks and marks[name].state == "present"]
    unreadable = [name for name in route.vetoes if name in marks and marks[name].state == "unreadable"]
    if marked or unreadable:
        points: list[PointOutcome] = [
            observed_defect(
                f"veto:{name}",
                _VETO,
                f"封面否决列{name}有否决标记",
                _VETO,
                marks[name].sources,
            )
            for name in marked
        ]
        points.extend(
            observed_defect(
                f"veto:{name}",
                "封面否决栏标记可辨认",
                f"{name}否决栏勾选经视觉取证后仍无法读出，请人工复核",
                _VETO_VISUAL,
                marks[name].sources,
            )
            for name in unreadable
        )
        return points, ()
    if marks.keys() != set(route.vetoes) or any(mark.state != "absent" for mark in marks.values()):
        return [unread_point("veto-read", "封面否决栏", "未能从原件核实四项否决栏，需人工复核", tuple(report.tables.reads.sources))], ()

    remarks, remark_source = report.remark(sheet)
    try:
        stated, denied, unclear = current_assertions(remarks)
    except TextReadError as exc:
        return [table_gap("approval-route", "本次认可结论", exc.problem.reason, (remark_source,), failure=exc.problem)], ()
    approvals = stated & {"full_approval", "conditional_approval"}
    if approvals & denied or approvals and stated & {"refusal", "no_decision"}:
        return [observed_defect("approval-route", _ROUTE, "备注中本次认可的表述相互冲突，认可结论无法辨识，请人工复核", "“两处表述相互冲突”按无法归入处理。", (remark_source,))], ()
    if not approvals:
        return [observed_defect("approval-route", _ROUTE, "备注没有写明本次为完全认可或偏差／条件认可，认可结论无法辨识，请人工复核", _ROUTE_QUOTE, (remark_source,))], ()

    deviating = {"deviation", "out_of_tolerance", "rectification_commitment"}
    if approvals == {"full_approval"} and not stated & deviating:
        if unclear & deviating:
            return [unread_point("approval-route", "本次完全认可是否附带偏差或承诺", "备注中偏差、超差或整改承诺的表述肯否未能读清，需人工复核", (remark_source,))], ()
        signed = report.signed_dates(sheet)
        inapplicable = NotApplicable(basis="封面完全认可，偏差认可汇总清单、整改期限、临时偏差有效期、两处期限一致性四项无判定对象", witnesses=(remark_source,))
        points = [
            observed_defect(
                f"sign-off:{role}",
                f"{role}栏有签名和日期（手写签名、签章或电子审批系统生成的姓名都算签名）",
                f"{role}栏" + ("没有签名，也没有日期" if not name and day is None else "没有签名" if not name else "没有能辨认的日期"),
                _SIGN_OFF,
                report.signature_sources.get(role, ()),
            )
            for role, (name, day) in signed.items()
            if not name or day is None
        ]
        ordered = [(role, *signed[role]) for role in route.signers if role in signed]
        sites = tuple(dict.fromkeys(source for role in route.signers for source in report.signature_sources.get(role, ())))
        if len(ordered) != len(route.signers):
            return [*points, unread_point("sign-off", "组长、审核、批准的签名与日期", "尚未定位全部签署栏", sites), inapplicable], ()
        signature_summary = "，".join(f"{role}{name} {day}" for role, name, day in ordered if day is not None)
        days = [day for _role, _name, day in ordered if day is not None]
        if days != sorted(days):
            points.append(observed_defect("sign-off-order", "签字日期满足组长≤审核≤批准", f"已读签字日期依次为：{signature_summary}", _SIGN_ORDER, sites))
        elif len(days) != len(route.signers):
            points.append(unread_point("sign-off-order", "组长、审核、批准的签署日期次序", "尚未读齐三方日期", sites))
        if points:
            return [*points, inapplicable], ()
        if any(not report.signature_sources.get(role) for role in route.signers):
            return [unread_point("sign-off", "组长、审核、批准的签名与日期", "缺少可定位的原件依据"), inapplicable], ()
        return [Met(witnesses=sites, summary=f"封面完全认可，{signature_summary}，签名及日期齐全且组长≤审核≤批准"), inapplicable], ()

    return _deviation_outcomes(report, sheet, remarks, remark_source)


def _deviation_outcomes(report: ApprovalReport, sheet: Sheet, remarks: str, remark_source: EvidenceSource) -> tuple[list[PointOutcome], tuple[str, ...]]:
    notes = (f"封面备注“{remarks}”按偏差／条件认可路径判定",)
    ctx = report.tables.scope
    today = report.batch.audit_date
    points: list[PointOutcome] = []
    readings = read_promises(remarks)
    current = [promise.day for promise, reading in readings if reading == "current_commitment" and promise.day]
    unsure = [promise for promise, reading in readings if reading in {"unclear", "unread"}]
    undated = [promise for promise, reading in readings if reading == "undated"]
    deadline: date | None = None
    if undated:
        reason = "封面备注中" + "、".join(f"“{promise.text}”" for promise in undated) + "的承诺期限未能读为日期，需人工复核"
        points.append(unread_point("cover-date-format", "封面本次整改承诺期限", reason, (remark_source,)))
    if unsure:
        reason = "封面备注中" + "、".join(f"“{promise.text}”" for promise in unsure) + "是否本次认可的整改承诺期限未能读清，整改期限需人工复核"
        points.append(unread_point("cover-deadline-reading", "封面本次整改承诺期限", reason, (remark_source,)))
    for promise, reading in readings:
        if isinstance(reading, ReadFailure):
            unsure.append(promise)
            points.append(table_gap(f"cover-deadline-reading:{promise.start}", "封面本次整改承诺期限", reading.reason, (remark_source,), failure=reading))
    if current:
        latest = max(current)
        deadline = None if undated or unsure else latest
        if not undated and max([*current, *(promise.day for promise in unsure if promise.day)]) <= today:
            others = "及其他待确认的期限均" if unsure else ""
            points.append(observed_defect("cover-validity", _COVER_VALIDITY, f"封面整改承诺的最晚期限{latest}{others}不晚于当前日期{today}", _COVER_VALIDITY, (remark_source,)))
        elif deadline is not None:
            points.append(Met(witnesses=(remark_source,), summary=f"封面整改承诺最晚期限{deadline}晚于当前日期"))
    elif readings and not undated and not unsure:
        written = "、".join(f"“{promise.text}”" for promise, _reading in readings)
        reason = f"封面备注中的{written}读作历史、其他对象、否定或假设的说法，未读出本次整改承诺的最晚期限，需人工复核"
        points.append(unread_point("cover-deadline-reading", "封面本次整改承诺期限", reason, (remark_source,)))
    elif not readings and re.search(r"\d{1,4}\s*[-/.年月]\s*\d{1,2}", remarks):
        reason = f"封面备注“{remarks}”中写有日期，但未能读出整改承诺的最晚期限（…前完成／截止…；预计整改时间不算），需人工复核"
        points.append(unread_point("cover-deadline-reading", "封面本次整改承诺期限", reason, (remark_source,)))
    elif not readings:
        points.append(observed_defect("deadline", "在封面写明整改承诺的完成期限", "封面备注缺期限", _COVER_DEADLINE, (remark_source,)))

    try:
        part, name = report.identity(ctx, sheet)
    except ReadAbort as stop:
        if stop.status != Decision.UNABLE:
            raise
        return [*points, unread_point("cover-identity", "封面零件号与零件名称", stop.message)], notes
    if not part or not name:
        return [*points, unread_point("cover-identity", "封面零件号与零件名称", "未读到取值，不能确定比对件")], notes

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
        points.append(unread_point("deviation-list", "同零件的偏差认可汇总清单", "；".join(list_issues) + "，需人工复核"))
        if len(lists) != 1:
            return points, notes

    selected = lists[0]
    item = selected.item
    gap = report.tables.coverage_gap(item) if item is not None else report.tables.limitation
    if gap:
        points.append(unread_point("list-coverage", "偏差清单完整范围", "所选偏差清单未能读全，不能确认所有项目或最晚期限：" + gap))
    try:
        with ctx.reading(report.load_list(item), version_of(item)) if item is not None else nullcontext(ctx):
            listed, unread_dates = report.list_deadlines(selected)
    except ReadAbort as stop:
        if stop.status != Decision.UNABLE:
            raise
        return [*points, unread_point("list-validity-read", "偏差清单临时偏差有效期", stop.message)], notes
    for row, source in unread_dates.items():
        point_id = occurrence("list-date-reading", (source,))
        points.append(unread_point(point_id, f"清单第{row}行临时偏差有效期", "“临时偏差至”后的日期未能读取，需人工复核", (source,)))
    by_cell: dict[EvidenceSource, set[date]] = {}
    for day, source in listed:
        if day <= today:
            by_cell.setdefault(source, set()).add(day)
    for source, dates in by_cell.items():
        points.append(
            observed_defect(
                occurrence("list-validity", (source,)),
                _LIST_VALIDITY,
                f"临时偏差有效期{'、'.join(map(str, sorted(dates)))}不晚于审核日{today}",
                _LIST_VALIDITY,
                (source,),
            )
        )

    if deadline is not None and not unread_dates and not gap and not list_issues:
        latest_listed = max((day for day, _ in listed), default=None)
        if latest_listed is None:
            points.append(unread_point("deadline-agreement", "封面与清单的期限一致性", f"清单备注中没有“临时偏差至<日期>”，封面期限{deadline}没有可比的清单期限，需人工复核", (remark_source,)))
        else:
            latest_sources = tuple(source for day, source in listed if day == latest_listed)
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
    return observed_defect(
        "deadline-agreement",
        "封面整改承诺期限与清单最晚有效期为同一天",
        f"封面期限{deadline}与清单最晚有效期{latest}不一致",
        _DEADLINE_AGREEMENT,
        (remark_source, *latest_sources),
    )
