"""CEA:1: veto first, then evaluate only the requirements on the route actually stated."""

import re
from contextlib import nullcontext
from datetime import date
from functools import partial

from audit.checker_lib.uaes.engineering_approval import ApprovalReport, current_assertions, dated_quotes, deadlines, read_approval
from audit.checker_lib.uaes.resources import combine
from audit.checker_lib.uaes.resources.engineering_approval import COVER, DEVIATIONS, FORMATS, PDF_SPECS, ROLE_NAMES
from audit.clauses import Verdict, clause, ng, ok, unable
from audit.contracts import SupplyNeed
from audit.engine.rule_engine import GuardStop
from audit.tools.batch import version_of
from audit.tools.compare import all_of, any_of
from audit.tools.rules import require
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

    remarks = report.remark(sheet)
    basis = f"封面备注“{remarks}”"
    stated, denied, facts = current_assertions(remarks)
    approvals = stated & {"full_approval", "conditional_approval"}
    if approvals & denied or approvals and stated & {"refusal", "no_decision"}:
        return ng(f"{basis}本次认可表述相互冲突，认可结论无法辨识，判不通过，请人工复核。", None)
    if not approvals:
        return ng(f"{basis}不能归入完全认可或偏差／条件认可，认可结论无法辨识，判不通过，请人工复核。", None)
    if approvals == {"full_approval"} and not stated & {"deviation", "out_of_tolerance", "rectification_commitment"}:
        route = basis + "按完全认可路径判定；"
        na = "偏差认可汇总清单、整改期限、临时偏差有效期、两处期限一致性四项在完全认可路径下无判定对象，记不适用（仅作提醒）。"
        signed = report.signed_dates()
        complete = all_of(bool(name) and day is not None for name, day in signed.values())
        if complete is None:
            return unable("封面完全认可；尚未核实组长、审核、批准的签名与日期，需人工复核。", None)
        if not complete:
            missing = [ROLE_NAMES[role] for role, (name, day) in signed.items() if not name or day is None]
            return ng(route + "封面完全认可，但" + "、".join(missing) + "缺少签名或日期。" + na, None)
        signature_summary = "，".join(f"{role}{name} {day}" for role, (name, day) in signed.items())
        days = [day for _name, day in signed.values() if day is not None]
        return require(
            days == sorted(days),
            passed=route + "封面完全认可，" + signature_summary + "，签名及日期齐全且组长≤审核≤批准。" + na,
            failed=route + "封面完全认可，但签字日期不满足组长≤审核≤批准：" + signature_summary + "。" + na,
            unknown="封面完全认可；尚未核实三方签署日期次序，需人工复核。",
        )

    route = basis + "按偏差／条件认可路径判定；"
    remarks = dated_quotes(facts) if facts else remarks
    ctx = report.tables.scope
    today = date.today()
    failures: list[str] = []
    promised = deadlines(remarks)
    deadline: date | None = None
    if any(item is None for item in promised):
        return unable(f"{route}封面备注“{remarks}”中的承诺期限未能读为日期，需人工复核。", None)
    if promised:
        deadline = max(item for item in promised if item is not None)
        if deadline <= today:
            failures.append(f"封面整改承诺的最晚期限{deadline}不晚于当前日期{today}")
    elif re.search(r"\d{1,4}\s*[-/.年月]\s*\d{1,2}", remarks):
        return unable(f"{route}封面备注“{remarks}”中写有日期，但未能读出整改承诺的最晚期限（…前完成／截止…；预计整改时间不算），需人工复核。", None)
    else:
        failures.append("封面没有整改承诺的最晚期限")
    try:
        part, name = report.identity(ctx, sheet)
    except GuardStop as stop:
        if failures:
            return ng(route + "；".join([*failures, stop.message]) + "。", None)
        raise
    if not part or not name:
        reason = "封面零件号或零件名称未填，不能确定比对件。"
        if failures:
            return ng(route + "；".join([*failures, reason]) + "。", None)
        return unable(reason, None)
    lists, open_points = report.deviation_lists(ctx, part, name)
    if not lists and not open_points:
        need = SupplyNeed(kind="missing", document="偏差认可汇总清单", part_number=part or None)
        failures.append(f"文件内及同批次没有零件号“{part}”、零件名称“{name}”的偏差认可汇总清单")
        return ng(route + "；".join(failures) + "。", None, supply=need)
    if len(lists) > 1:
        open_points.append(f"文件内及同批次有{len(lists)}份同零件的偏差认可汇总清单，尚不能确定按哪一份核对")
    if open_points:
        # The list's own conditions cannot be decided; a failure already found on the cover still decides.
        pending = "；".join(open_points) + "，清单相关各项（清单是否存在、临时偏差有效期、两处期限一致性）未核对，需人工复核"
        if failures:
            return ng(route + "；".join(failures) + "。另：" + pending + "。", None)
        return unable(route + pending + "。", None)
    item, selected = lists[0]
    try:
        with ctx.reading(report.load_list(item), version_of(item)) if item is not None else nullcontext(ctx):
            listed = report.list_deadlines(selected)
    except GuardStop as stop:
        if failures:
            return ng(route + "；".join([*failures, stop.message]) + "。", None)
        raise
    valid = [day for day, _item in listed]
    expired: dict[date, list[str]] = {}
    for day, entry in listed:
        if day <= today and entry not in expired.setdefault(day, []):
            expired[day].append(entry)
    for day, entries in sorted(expired.items()):
        if entries:
            failures.append(f"清单{'、'.join(entries)}临时偏差至{day}，有效期不晚于当前日期{today}")
    if deadline is not None:
        if not valid:
            if not failures:
                return unable(f"{route}清单备注中没有“临时偏差至<日期>”，封面期限{deadline}没有可比的清单期限，需人工复核。", None)
        elif deadline != max(valid):
            failures.append(f"封面期限{deadline}与清单期限（{'、'.join(str(day) for day in sorted(set(valid)))}，最晚{max(valid)}）不一致")
    if failures:
        return ng(route + "；".join(failures) + "。", None)
    return ok(route + f"同零件的偏差认可汇总清单四个字段齐全；封面整改承诺最晚期限{deadline}晚于当前日期，与清单最晚有效期一致；清单临时偏差有效期均晚于当前日期。", None)
