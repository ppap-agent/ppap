"""CEA:1: veto first, then evaluate only the requirements on the route actually stated."""

import re
from contextlib import nullcontext
from datetime import date
from functools import partial

from audit.checker_lib.uaes.diagnostic_sites import occurrence
from audit.checker_lib.uaes.engineering_approval import ApprovalReport, current_assertions, read_approval, read_promises
from audit.checker_lib.uaes.resources import combine
from audit.checker_lib.uaes.resources.engineering_approval import COVER, DEVIATIONS, FORMATS, PDF_SPECS, ROLE_NAMES, ROLES
from audit.clauses import Verdict, clause, ng, ok, unable
from audit.contracts import DiagnosticPoint, EvidenceSource, MismatchPoint, UnreadPoint
from audit.engine.rule_engine import Decision, GuardStop
from audit.models import Locator
from audit.tools.audit_diagnostics import condition_failure, diagnosed, missing_document
from audit.tools.batch import version_of
from audit.tools.compare import all_of, any_of
from audit.tools.rules import require, require_field
from audit.tools.visual import is_present

READ = partial(read_approval, resource=combine(COVER, DEVIATIONS), layouts=PDF_SPECS)
_ROUTE = "备注写明本次认可结论，能归入“完全认可”或“偏差认可／条件认可”之一，且前后表述不冲突"


@clause("CEA:1", title="否决前置与完全认可或偏差认可两路判定", formats=FORMATS, read=READ)
def clause_1(report: ApprovalReport) -> Verdict:
    sheet, section = report.cover()
    marks, failure = report.read_marks(sheet, section)
    if failure:
        return failure
    marked = [name for name, mark in marks.items() if mark == "present"]
    if marked:
        return diagnosed(
            ng(f"封面否决列{'、'.join(marked)}有否决标记，为否决件，直接不通过。", None),
            *(
                condition_failure(
                    point_id=f"veto:{name}",
                    requirement="封面“否决/Reject”列中尺寸、材料、性能、试装四项均不标否决",
                    observation=f"{name}一项标有否决",
                    sources=tuple(report.mark_sources.get(name, ())),
                )
                for name in marked
            ),
            # The veto stops before the route and its branch requirements are read, so the vetoes are not the whole defect.
            complete=False,
        )
    if "unreadable" in marks.values():
        return diagnosed(
            ng("封面否决列的勾选经视觉层取证后仍无法读出，判不通过，请人工复核。", None),
            *(
                condition_failure(
                    point_id=f"veto:{name}",
                    requirement="封面“否决/Reject”列的标记清楚，能看出尺寸、材料、性能、试装各项是否否决",
                    observation=f"{name}一项的否决栏标记看不清",
                    sources=tuple(report.mark_sources.get(name, ())),
                )
                for name, mark in marks.items()
                if mark == "unreadable"
            ),
            complete=False,
        )
    if any_of(is_present(mark, unreadable=None) for mark in marks.values()) is None:
        return unable("未能从原件核实四项否决栏，需人工复核。", None)

    remarks, remark_source = report.remark(sheet)
    basis = f"封面备注“{remarks}”"
    stated, denied, unclear = current_assertions(remarks)
    approvals = stated & {"full_approval", "conditional_approval"}
    if approvals & denied or approvals and stated & {"refusal", "no_decision"}:
        result = ng(f"{basis}本次认可表述相互冲突，认可结论无法辨识，判不通过，请人工复核。", None)
        return diagnosed(result, condition_failure(point_id="approval-route", requirement=_ROUTE, observation="备注中本次认可的表述相互冲突", sources=(remark_source,)), complete=False)
    if not approvals:
        result = ng(f"{basis}不能归入完全认可或偏差／条件认可，认可结论无法辨识，判不通过，请人工复核。", None)
        return diagnosed(result, condition_failure(point_id="approval-route", requirement=_ROUTE, observation="备注没有写明本次为完全认可或偏差／条件认可", sources=(remark_source,)), complete=False)
    deviating = {"deviation", "out_of_tolerance", "rectification_commitment"}
    if approvals == {"full_approval"} and not stated & deviating:
        if unclear & deviating:
            result = unable(f"{basis}写有完全认可，但其中偏差、超差或整改承诺的表述肯否未能读清，不能确定认可路径，需人工复核。", None)
            return diagnosed(result, UnreadPoint(point_id="approval-route", scope="本次完全认可是否附带偏差或承诺", reason=result.reason, sources=(remark_source,)), complete=False)
        route = basis + "按完全认可路径判定；"
        na = "偏差认可汇总清单、整改期限、临时偏差有效期、两处期限一致性四项在完全认可路径下无判定对象，记不适用（仅作提醒）。"
        signed = report.signed_dates(sheet)
        complete = all_of(bool(name) and day is not None for name, day in signed.values())
        if complete is None:
            return unable("封面完全认可；尚未核实组长、审核、批准的签名与日期，需人工复核。", None)
        if not complete:
            missing = [ROLE_NAMES[role] for role, (name, day) in signed.items() if not name or day is None]
            days = [day for role in ROLES if role in signed and (day := signed[role][1]) is not None]
            result = ng(route + "封面完全认可，但" + "、".join(missing) + "未见签名或没有读出可识别的日期。" + na, None)
            return diagnosed(
                result,
                *(
                    condition_failure(
                        point_id=f"sign-off:{role}",
                        requirement=f"{role}栏有签名和日期（手写签名、签章或电子审批系统生成的姓名都算签名）",
                        observation=f"{role}栏" + ("没有签名，也没有日期" if not name and day is None else "没有签名" if not name else "没有能辨认的日期"),
                        sources=report.signature_sources.get(role, ()),
                    )
                    for role, (name, day) in signed.items()
                    if not name or day is None
                ),
                # A missing date leaves the 组长≤审核≤批准 order unchecked; a read order violation is not listed here.
                complete=len(days) == len(signed) and days == sorted(days),
            )
        # The order is the roles' order, 组长 → 审核 → 批准, not where the reader met them on the cover.
        ordered = [(role, *signed[role]) for role in ROLES if role in signed]
        signature_summary = "，".join(f"{role}{name} {day}" for role, name, day in ordered)
        days = [day for _role, _name, day in ordered if day is not None]
        result = require(
            days == sorted(days),
            passed=route + "封面完全认可，" + signature_summary + "，签名及日期齐全且组长≤审核≤批准。" + na,
            failed=route + "封面完全认可，但签字日期不满足组长≤审核≤批准：" + signature_summary + "。" + na,
            unknown="封面完全认可；尚未核实三方签署日期次序，需人工复核。",
        )
        if result.status == "NG":
            sources = tuple(s for role in ROLES for s in report.signature_sources[role]) if all(report.signature_sources.get(role) for role in ROLES) else ()
            return diagnosed(
                result,
                condition_failure(point_id="sign-off-order", requirement="签字日期满足组长≤审核≤批准", observation=f"签字日期依次为：{signature_summary}", sources=sources),
                complete=True,
            )
        return result

    route = basis + "按偏差／条件认可路径判定；"
    ctx = report.tables.scope
    today = date.today()
    failures: list[str] = []
    open_points: list[str] = []
    violations: list[DiagnosticPoint | None] = []
    gaps: list[DiagnosticPoint] = []
    # Promised dates are found by pattern (an expected time is not one); the model reads each only as this approval's
    # commitment, another statement, or unclear. Unclear readings leave the deadline item open, not the clause.
    readings = read_promises(remarks)
    current = [promise.day for promise, reading in readings if reading == "current_commitment" and promise.day]
    unsure = [promise for promise, reading in readings if reading in {"unclear", "unread"}]
    undated = [promise for promise, reading in readings if reading == "undated"]
    deadline: date | None = None
    deadline_requirement: Verdict | None = None
    if undated:
        open_points.append("封面备注中" + "、".join(f"“{promise.text}”" for promise in undated) + "的承诺期限未能读为日期，需人工复核")
    if unsure:
        open_points.append("封面备注中" + "、".join(f"“{promise.text}”" for promise in unsure) + "是否本次认可的整改承诺期限未能读清，整改期限需人工复核")
    if current:
        latest = max(current)
        deadline = None if undated or unsure else latest
        # An unclear date cannot hide that every promised date has already passed; an undated one can.
        if not undated and max([*current, *(promise.day for promise in unsure if promise.day)]) <= today:
            others = "及其他待确认的期限均" if unsure else ""
            failures.append(f"封面整改承诺的最晚期限{latest}{others}不晚于当前日期{today}")
            violations.append(
                condition_failure(
                    point_id="cover-validity",
                    requirement="封面整改承诺的最晚期限晚于审核日（不取“预计整改时间”）",
                    observation=f"整改承诺的最晚期限{latest}{'及其他期限' if unsure else ''}不晚于审核日{today}",
                    sources=(remark_source,),
                )
            )
    elif readings and not undated and not unsure:
        # Reading every promised date as another statement does not prove the cover lacks a deadline.
        written = "、".join(f"“{promise.text}”" for promise, _reading in readings)
        open_points.append(f"封面备注中的{written}读作历史、其他对象、否定或假设的说法，未读出本次整改承诺的最晚期限，需人工复核")
    elif not readings and re.search(r"\d{1,4}\s*[-/.年月]\s*\d{1,2}", remarks):
        open_points.append(f"封面备注“{remarks}”中写有日期，但未能读出整改承诺的最晚期限（…前完成／截止…；预计整改时间不算），需人工复核")
    elif not readings:
        stated_route = "备注写偏差认可或条件认可，" if "conditional_approval" in approvals else ""
        deadline_requirement = require_field(
            False,
            field="整改承诺的完成期限",
            point_id="deadline",
            checked_at=remark_source,
            passed="封面写明了整改承诺期限",
            failed=f"{stated_route}封面备注中未见整改承诺期限，缺期限即不满足此项，请在封面写明整改承诺的完成期限",
            unknown="尚未核实封面的整改承诺期限",
        )
        failures.append(deadline_requirement.reason)
        violations.extend(deadline_requirement.diagnostic_points)

    if open_points:
        gaps.append(UnreadPoint(point_id="cover-deadline-reading", scope="封面本次整改承诺期限", reason="；".join(open_points), sources=(remark_source,)))
    covered_open = len(open_points)

    def conclude(complete: bool = True) -> Verdict:
        complete = complete and covered_open == len(open_points)
        if failures:
            unresolved = "另：" + "；".join(open_points) + "。" if open_points else ""
            result = ng(
                route + "；".join(failures) + "。" + unresolved,
                None,
            )
            return diagnosed(result, *violations, *gaps, complete=complete)
        return diagnosed(unable(route + "；".join(open_points) + "。", None), *gaps, complete=complete)

    if failures:
        # A proved cover-deadline failure ends the clause; the part identity and the list are not read.
        return conclude(complete=False)

    try:
        part, name = report.identity(ctx, sheet)
    except GuardStop as stop:
        if stop.status != Decision.UNABLE or not (failures or open_points):
            raise
        open_points.append(stop.message.rstrip("。"))
        return conclude()
    if not part or not name:
        reason = "封面零件号或零件名称旁未读到取值，不能确定比对件"
        if not failures and not open_points:
            return unable(reason + "。", None)
        open_points.append(reason)
        return conclude()

    lists, list_issues = report.deviation_lists(ctx, part, name)
    if not lists and not list_issues:
        violations.append(missing_document("偏差认可汇总清单", part_number=part or None))
        failures.append(f"文件内及同批次未见可识别的零件号“{part}”、零件名称“{name}”的偏差认可汇总清单")
        # The list's fields, its temporary-deviation date and the deadline agreement stay unchecked.
        return conclude(complete=False)
    if len(lists) > 1:
        list_issues.append(f"文件内及同批次有{len(lists)}份同零件的偏差认可汇总清单，尚不能确定按哪一份核对")
    if list_issues:
        # A candidate list's dates are not part evidence until its applicability is resolved.
        open_points.append("；".join(list_issues) + "，清单相关各项（清单是否存在、临时偏差有效期、两处期限一致性）未核对，需人工复核")
        if len(lists) != 1:
            return conclude()
    item, selected = lists[0]
    gap = report.tables.coverage_gap(item) if item is not None else report.tables.limitation
    if gap:
        open_points.append("所选偏差清单未能读全，不能确认所有项目或最晚期限：" + gap)
    try:
        with ctx.reading(report.load_list(item), version_of(item)) if item is not None else nullcontext(ctx):
            listed, unread_dates = report.list_deadlines(selected)
    except GuardStop as stop:
        if stop.status != Decision.UNABLE or not (failures or open_points):
            raise
        open_points.append(stop.message.rstrip("。"))
        return conclude()
    if unread_dates:
        rows = "、".join(map(str, unread_dates))
        open_points.append(f"偏差认可汇总清单第{rows}行“临时偏差至”后的日期未能读取，需人工复核")
        for row, source in unread_dates.items():
            gaps.append(UnreadPoint(point_id=occurrence("list-date-reading", (source,)), scope=f"清单第{row}行临时偏差有效期", reason="已读到期限表述，但未能确定日期", sources=(source,)))
        covered_open += 1
    valid = [day for day, _item, _source in listed]
    expired: dict[date, list[str]] = {}
    by_cell: dict[tuple[str, Locator], tuple[EvidenceSource, set[date]]] = {}
    for day, entry, source in listed:
        if day <= today:
            if entry not in expired.setdefault(day, []):
                expired[day].append(entry)
            by_cell.setdefault((source.file_version_id, source.locator), (source, set()))[1].add(day)
    for day, entries in sorted(expired.items()):
        failures.append(f"清单{'、'.join(entries)}临时偏差至{day}，有效期不晚于当前日期{today}")
    for source, dates in by_cell.values():
        violations.append(
            condition_failure(
                point_id=occurrence("list-validity", (source,)),
                requirement="清单备注中“临时偏差至<日期>”的有效期晚于审核日",
                observation=f"临时偏差有效期{'、'.join(map(str, sorted(dates)))}不晚于审核日{today}",
                sources=(source,),
            )
        )
    if deadline is not None and not unread_dates and not gap:
        if not valid:
            if not failures:
                open_points.append(f"清单备注中没有“临时偏差至<日期>”，封面期限{deadline}没有可比的清单期限，需人工复核")
        elif deadline != max(valid):
            failures.append(f"封面期限{deadline}与清单期限（{'、'.join(str(day) for day in sorted(set(valid)))}，最晚{max(valid)}）不一致")
            latest_sources = tuple(s for day, _, s in listed if day == max(valid))
            violations.append(
                MismatchPoint(
                    point_id="deadline-agreement",
                    field="最晚有效期",
                    expected_role="封面整改承诺",
                    actual_role="偏差清单",
                    expected=str(deadline),
                    actual=str(max(valid)),
                    sources=(remark_source, *latest_sources),
                )
                if latest_sources and (latest_sources[0].file_version_id, latest_sources[0].locator) != (remark_source.file_version_id, remark_source.locator)
                else None
            )
    if failures or open_points:
        return conclude()
    return ok(route + f"同零件的偏差认可汇总清单四个字段齐全；封面整改承诺最晚期限{deadline}晚于当前日期，与清单最晚有效期一致；清单临时偏差有效期均晚于当前日期。", None)
