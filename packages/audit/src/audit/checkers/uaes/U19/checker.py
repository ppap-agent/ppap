"""CEA:1: veto first, then evaluate only the requirements on the route actually stated."""

import re
from contextlib import nullcontext
from datetime import date
from functools import partial

from audit.checker_lib.uaes.engineering_approval import ApprovalReport, current_assertions, read_approval, read_promises
from audit.checker_lib.uaes.resources import combine
from audit.checker_lib.uaes.resources.engineering_approval import COVER, DEVIATIONS, FORMATS, PDF_SPECS, ROLE_NAMES, ROLES
from audit.clauses import Verdict, clause, ng, ok, unable
from audit.contracts import SupplyNeed
from audit.engine.rule_engine import Decision, GuardStop
from audit.tools.batch import version_of
from audit.tools.compare import all_of, any_of
from audit.tools.rules import require, require_field
from audit.tools.visual import is_present

READ = partial(read_approval, resource=combine(COVER, DEVIATIONS), layouts=PDF_SPECS)


@clause("CEA:1", title="否决前置与完全认可或偏差认可两路判定", formats=FORMATS, read=READ)
def clause_1(report: ApprovalReport) -> Verdict:
    sheet, section = report.cover()
    marks, failure = report.read_marks(sheet, section)
    if failure:
        return failure
    marked = [name for name, mark in marks.items() if mark == "present"]
    if marked:
        return ng(f"封面否决列{'、'.join(marked)}有否决标记，为否决件，直接不通过。", None)
    if "unreadable" in marks.values():
        return ng("封面否决列的勾选经视觉层取证后仍无法读出，判不通过，请人工复核。", None)
    if any_of(is_present(mark, unreadable=None) for mark in marks.values()) is None:
        return unable("未能从原件核实四项否决栏，需人工复核。", None)

    remarks, remark_source = report.remark(sheet)
    basis = f"封面备注“{remarks}”"
    stated, denied, unclear = current_assertions(remarks)
    approvals = stated & {"full_approval", "conditional_approval"}
    if approvals & denied or approvals and stated & {"refusal", "no_decision"}:
        return ng(f"{basis}本次认可表述相互冲突，认可结论无法辨识，判不通过，请人工复核。", None)
    if not approvals:
        return ng(f"{basis}不能归入完全认可或偏差／条件认可，认可结论无法辨识，判不通过，请人工复核。", None)
    deviating = {"deviation", "out_of_tolerance", "rectification_commitment"}
    if approvals == {"full_approval"} and not stated & deviating:
        if unclear & deviating:
            return unable(f"{basis}写有完全认可，但其中偏差、超差或整改承诺的表述肯否未能读清，不能确定认可路径，需人工复核。", None)
        route = basis + "按完全认可路径判定；"
        na = "偏差认可汇总清单、整改期限、临时偏差有效期、两处期限一致性四项在完全认可路径下无判定对象，记不适用（仅作提醒）。"
        signed = report.signed_dates(sheet)
        complete = all_of(bool(name) and day is not None for name, day in signed.values())
        if complete is None:
            return unable("封面完全认可；尚未核实组长、审核、批准的签名与日期，需人工复核。", None)
        if not complete:
            missing = [ROLE_NAMES[role] for role, (name, day) in signed.items() if not name or day is None]
            return ng(route + "封面完全认可，但" + "、".join(missing) + "缺少签名或日期。" + na, None)
        # The order is the roles' order, 组长 → 审核 → 批准, not where the reader met them on the cover.
        ordered = [(role, *signed[role]) for role in ROLES if role in signed]
        signature_summary = "，".join(f"{role}{name} {day}" for role, name, day in ordered)
        days = [day for _role, _name, day in ordered if day is not None]
        return require(
            days == sorted(days),
            passed=route + "封面完全认可，" + signature_summary + "，签名及日期齐全且组长≤审核≤批准。" + na,
            failed=route + "封面完全认可，但签字日期不满足组长≤审核≤批准：" + signature_summary + "。" + na,
            unknown="封面完全认可；尚未核实三方签署日期次序，需人工复核。",
        )

    route = basis + "按偏差／条件认可路径判定；"
    ctx = report.tables.scope
    today = date.today()
    failures: list[str] = []
    open_points: list[str] = []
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
            failed=f"{stated_route}封面没有任何整改承诺期限，缺期限即不满足此项，请在封面写明整改承诺的完成期限",
            unknown="尚未核实封面的整改承诺期限",
        )
        failures.append(deadline_requirement.reason)

    def conclude(*, supply: SupplyNeed | None = None) -> Verdict:
        if failures:
            unresolved = "另：" + "；".join(open_points) + "。" if open_points else ""
            # The typed projection may replace the clause fallback only when each proved failure has an action.
            coverage = deadline_requirement is not None and len(failures) == 1 + (supply is not None)
            return ng(
                route + "；".join(failures) + "。" + unresolved,
                None,
                supply=supply,
                field_findings=deadline_requirement.field_findings if coverage and deadline_requirement is not None else (),
                diagnostic_points=deadline_requirement.diagnostic_points if deadline_requirement is not None else (),
                diagnostic_complete=coverage,
            )
        return unable(route + "；".join(open_points) + "。", None)

    try:
        part, name = report.identity(ctx, sheet)
    except GuardStop as stop:
        if stop.status != Decision.UNABLE or not (failures or open_points):
            raise
        open_points.append(stop.message.rstrip("。"))
        return conclude()
    if not part or not name:
        reason = "封面零件号或零件名称未填，不能确定比对件"
        if not failures and not open_points:
            return unable(reason + "。", None)
        open_points.append(reason)
        return conclude()

    lists, list_issues = report.deviation_lists(ctx, part, name)
    if not lists and not list_issues:
        need = SupplyNeed(kind="missing", document="偏差认可汇总清单", part_number=part or None)
        failures.append(f"文件内及同批次没有零件号“{part}”、零件名称“{name}”的偏差认可汇总清单")
        return conclude(supply=need)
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
    valid = [day for day, _item in listed]
    expired: dict[date, list[str]] = {}
    for day, entry in listed:
        if day <= today and entry not in expired.setdefault(day, []):
            expired[day].append(entry)
    for day, entries in sorted(expired.items()):
        if entries:
            failures.append(f"清单{'、'.join(entries)}临时偏差至{day}，有效期不晚于当前日期{today}")
    if deadline is not None and not unread_dates and not gap:
        if not valid:
            if not failures:
                open_points.append(f"清单备注中没有“临时偏差至<日期>”，封面期限{deadline}没有可比的清单期限，需人工复核")
        elif deadline != max(valid):
            failures.append(f"封面期限{deadline}与清单期限（{'、'.join(str(day) for day in sorted(set(valid)))}，最晚{max(valid)}）不一致")
    if failures or open_points:
        return conclude()
    return ok(route + f"同零件的偏差认可汇总清单四个字段齐全；封面整改承诺最晚期限{deadline}晚于当前日期，与清单最晚有效期一致；清单临时偏差有效期均晚于当前日期。", None)
