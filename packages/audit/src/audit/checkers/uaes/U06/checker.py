"""Compare observed quantities, coverage, and paired specification fields."""

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from audit.checker_lib.uaes.capability import (
    _DRAWING,
    _EMPTY,
    _PGQP1,
    _QUAL,
    FORMATS,
    PART_LABELS,
    PLAN_LAYOUTS,
    REPORT_LAYOUTS,
    ReportTableReads,
    _placed,
    column_rows,
    counted_fields,
    declared_header,
    metric,
    read_named_parameters,
    read_report_tables,
    solid_fill,
    target_table_rows,
)
from audit.checker_lib.uaes.resources.capability import _NAME, _PROC, DRAWING_SECTION, DRAWING_TABLE, PLAN_SECTION, SUMMARY_SECTION
from audit.clauses import Verdict, clause, na, ng, ok
from audit.clauses import unable as unknown
from audit.contracts import AuditInput
from audit.engine.rule_engine import Decision, GuardStop, Sheet
from audit.engine.rule_engine.context import unable
from audit.tools.compare import all_of, any_of, compact, missing
from audit.tools.records import single
from audit.tools.rules import require, rule_all
from audit.tools.table_layout import strict_section

_MIN_READINGS = 125
_CPK, _PPK = Decimal("1.33"), Decimal("1.67")
_STATISTICS = ("Cpk", "Ppk")
_SC = {"sc/特殊特性", "特殊特性", "特殊特性标识", "特殊特性标记"}
_WHITE = {"FFFFFFFF", "00FFFFFF", "theme:0"}
_YELLOW = {"FFFFFF00", "00FFFF00"}
_MARK = {"√", "✓", "x", "*", "是", "yes", "sc", "cc", "kc", "k", "g", "s", "★", "●"}


def minimum_findings(read: ReportTableReads, failures: list[str], errors: list[str], gaps: list[str], subject: str, passed: str) -> Verdict:
    """Compose proved low values, original errors, and unread facts as independent requirements."""
    bounds = require(
        not failures,
        passed="已读数值满足最低值",
        failed="；".join(map(read.named, failures[:3])) + "。",
        unknown="最低值尚未核实",
    )
    valid = require(
        not errors,
        passed="报告实测值可读",
        failed="工艺能力认证报告" + "；".join(map(read.named, errors[:3])) + "，原件中不是有效数值，不满足阈值要求。",
        unknown="原件中的数值状态尚未核实",
    )
    coverage = require(
        None if gaps else True,
        passed="相关报告数值均已核实",
        failed="报告读数未核实",
        unknown=f"检查程序未能读取全部工艺能力认证报告的{subject}：" + "；".join(map(read.named, gaps[:3])) + "，需人工复核。",
    )
    return rule_all(bounds, valid, coverage, passed=passed)


@clause("PCE:1", title="所有能力认证报告样本数不少于125且Cpk不低于1.33", formats=FORMATS, read=read_report_tables)
def minimum_count_and_value(read: ReportTableReads) -> Verdict:
    count_failures: list[str] = []
    cpk_failures: list[str] = []
    errors: list[str] = []
    gaps: list[str] = []
    for report in read.read_reports(read.scope):
        readings, cpk = (report.values.get(field) for field in ("读数次数", "Cpk"))
        if readings is not None and readings < _MIN_READINGS:
            if report.bounded:
                # An upper bound can prove shortfall but cannot prove the minimum.
                count_failures.append(_placed(f"工艺能力认证报告{report.where}的实测结果区域有读数的单元格最多{readings}个，少于125", report.where))
            else:
                count_failures.append(f"工艺能力认证报告{report.where}读数次数（Number of readings）为{readings}，少于125")
        if cpk is not None and cpk < _CPK:
            cpk_failures.append(f"工艺能力认证报告{report.where}Process Capability (Cpk)为{cpk}，低于1.33")
        for field, value in (("读数次数", readings), ("Cpk", cpk)):
            if field in report.errors:
                errors.append(_placed(f"{report.where}{report.errors[field]}", report.errors[field], report.where))
            elif value is None or (field == "读数次数" and report.bounded and value >= _MIN_READINGS):
                default_gap = "实测结果区域的数值个数只是有读数单元格的上限，不少于125但不能确认" if field == "读数次数" else "未读到Cpk"
                gap = report.gaps.get(field, default_gap)
                gaps.append(_placed(f"{report.where}：" + gap, gap, report.where))
    return minimum_findings(read, count_failures + cpk_failures, errors, gaps, "样本数与Cpk", "全部工艺能力认证报告样本数不少于125，Cpk均不低于1.33（恰为1.33按达标）。")


def count_reminders(read: ReportTableReads, reports) -> list[str]:
    """Compare a stated plan with the count in exactly the same physical report."""
    reminders = []
    for sheet, plans in counted_fields(read.scope):
        related = [report for report in reports if str(report.where) == f"“{sheet.title}”"]
        if len(related) != 1 or related[0].bounded:
            continue
        readings = related[0].values.get("读数次数")
        if readings is None:
            continue
        if len(plans) == 1:
            planned, cell = next(iter(plans.items()))
            if planned != readings:
                read.cite(sheet, cell.row, cell.column)
                reminders.append(f"提醒：“{sheet.title}”{cell.coordinate}规定样本数{planned}与本表实际读数{readings}不符")
        elif plans:
            reminders.append(f"“{sheet.title}”载明多个不同规定样本数，不能确定计划与实际读数是否相符")
    return reminders


@clause("PCE:2", title="所有能力认证报告Ppk不低于1.67", formats=FORMATS, read=read_report_tables)
def explicit_minimum_value(read: ReportTableReads) -> Verdict:
    ctx = read.scope
    failures, errors, gaps, notes = [], [], [], []
    reports = read.indexed_reports(ctx)
    for report in reports:
        ppk = report.values.get("Ppk")
        if ppk is not None and (ppk_ref := report.cells.get("Ppk")):
            read.cite(*ppk_ref)
        if "Ppk" in report.errors:
            errors.append(_placed(f"{report.where}{report.errors['Ppk']}", report.errors["Ppk"], report.where))
        elif ppk is None and report.only_cpk:
            failures.append(f"工艺能力认证报告{report.where}仅列出Cpk而没有给出Ppk值")
        elif ppk is None:
            gap = report.gaps.get("Ppk", "未读到Ppk")
            gaps.append(_placed(f"{report.where}：" + gap, gap, report.where))
        elif ppk < _PPK:
            failures.append(f"工艺能力认证报告{report.where}Performance index (Ppk)为{ppk}，低于1.67")
        # The sample size is PCE:1's count; this clause sets none of its own and only reminds where the
        # prescribed 125 and the readings actually taken differ.
        readings = report.values.get("读数次数")
        if readings is not None and readings < _MIN_READINGS:
            count = f"最多{readings}" if report.bounded else str(readings)
            notes.append(f"提醒：{report.where}规定样本数125与实际读数{count}不符")
    reminders = count_reminders(read, reports)
    tail = "；".join(reminders[:3] + notes[:3])
    finding = minimum_findings(read, failures, errors, gaps, "Ppk", "全部已定位的工艺能力认证报告Ppk均不低于1.67（恰为1.67按达标）。")
    unobserved = []
    if finding.status == "PASS" and not read.pdf:
        located = {str(report.where) for report in reports}
        for ws in ctx.workbook.worksheets:
            if ws.sheet_state == "visible" and f"“{ws.title}”" not in located and "能力认证报告" in compact(ws.title):
                unobserved.append(f"另有“{ws.title}”研究页，尚未核实其Ppk，不按已读子集通过。")
    if finding.status == "PASS" and read.unreadable_pdf():
        unobserved.append(f"{finding.reason}另有未读页面，其Ppk未核实。")
    coverage = require(
        None if unobserved else True,
        passed="所有相关页的Ppk已核实",
        failed="相关研究页不完整",
        unknown="；".join(unobserved[:3]),
    )
    result = rule_all(finding, coverage, passed=finding.reason)
    return Verdict(result.status, result.reason + ("；" + tail if tail else ""), result.evidence)


def target_overrides(read: ReportTableReads, part):
    targets: dict[tuple[str, str], Decimal] = {}
    for item in read.batch_files(_PGQP1):
        with read.reading(item, PLAN_LAYOUTS, ("PGQP1",)):
            for sheet in read.sheets():
                if compact(sheet.title) != "pgqp1":
                    continue
                for name, key, cell in target_table_rows(sheet, SUMMARY_SECTION, ("tCpk", "tPpk")):
                    other = read.identity(sheet, PART_LABELS)
                    if not part or not other:
                        raise unable("PGQP1列有能力目标，但零件号未能唯一核实。")
                    if part != other:
                        continue
                    wanted = metric(cell.value, target=True)
                    rec = (name, key)
                    if wanted is None or (rec in targets and targets[rec] != wanted):
                        raise unable(f"PGQP1第{cell.row}行{key[1:]}目标未能唯一读取。")
                    read.cite(sheet, cell.row, cell.column)
                    targets[rec] = wanted
    return targets


@clause("PCE:3", title="能力值汇总清单及低于目标值行的反应计划", formats=FORMATS, read=read_report_tables)
def row_targets_or_plan(read: ReportTableReads):
    ctx = read.scope
    checked = low_rows = 0
    opens = []
    saw_summary = False
    if ctx.workbook is None:
        return unknown("原件汇总清单未能读出。", None)
    for sheet in read.sheets():
        ws = sheet.ws
        # Four target/result columns themselves establish a summary, independent of its title.
        table = declared_header(sheet, SUMMARY_SECTION, "name", "Cpk", "Ppk")
        if not table:
            table = declared_header(sheet, SUMMARY_SECTION, "name", "Ppk") or declared_header(sheet, SUMMARY_SECTION, "name", "Cpk")
            if not table:
                if "汇总" in compact(ws.title):
                    opens.append(f"“{ws.title}”疑似能力汇总，但未能核实结果列")
                continue
        saw_summary = True
        start, cols = table
        overrides = target_overrides(read, read.identity(sheet, PART_LABELS))
        for r in range(start + 1, ws.max_row + 1):
            raw = {key: ws.cell(r, col).value for key, col in cols.items()}
            name = compact(raw.get("name"))
            if name in _EMPTY or name in _NAME:
                continue
            checked += 1
            planned = any(compact(raw.get(key)) not in _EMPTY for key in ("plan", "note"))
            below, unresolved = [], []
            comparisons: list[bool | None] = []
            for key, default in (("Cpk", _CPK), ("Ppk", _PPK)):
                target_key = "t" + key
                target = overrides.get((name, target_key))
                if target is None:
                    stated = raw.get(target_key)
                    target = default if compact(stated) in _EMPTY else metric(stated, target=True)
                actual = metric(raw.get(key))
                if target is None or actual is None:
                    unresolved.append(key)
                    comparisons.append(None)
                else:
                    read.cite(sheet, r, cols[key])
                    comparisons.append(actual >= target)
                    if actual < target:
                        below.append((key, actual, target))
            row_state = any_of((all_of(comparisons), planned))
            if row_state is False:
                k, a, t = below[0]
                read.cite(sheet, r, cols[k])
                return ng(f"能力汇总“{ws.title}”第{r}行“{raw['name']}”{k}为{a}，低于目标{t}，同行没有反应计划或备注。", None)
            if below:
                low_rows += 1
            if unresolved:
                opens.append(f"“{ws.title}”第{r}行{'、'.join(unresolved)}目标或结果未能核实")
    if opens:
        return unknown("；".join(opens[:3]) + "，不能按达标处理。", None)
    if not saw_summary:
        if read.unreadable_pdf() or (read.pdf and read.pdf_mentions("汇总")):
            return unknown("PDF汇总清单结构未能完整读取。", None)
        return ng("文件中没有能力值汇总清单。", None)
    if not checked:
        return unknown("能力汇总没有可确认的特性行。", None)
    return ok(f"能力汇总共核对{checked}行，" + (f"{low_rows}行低于目标，均有反应计划或备注。" if low_rows else "全部达标，反应计划不适用。"), None)


@clause("PCE:4", title="过程能力报告目录覆盖PGQP1全部特殊特性", formats=FORMATS, read=read_report_tables)
def directory_marked_records(read: ReportTableReads) -> Verdict:
    scoped = directory_sources(read, process_only=False)
    if isinstance(scoped, Verdict):
        return scoped
    absent = set(missing(scoped.expected, scoped.observed))
    return compare_coverage(read, scoped, absent)


@clause("PCE:5", title="过程能力报告目录覆盖PGQP1全部过程特性且研究页齐套", formats=FORMATS, read=read_report_tables)
def directory_and_record_coverage(read: ReportTableReads) -> Verdict:
    scoped = directory_sources(read, process_only=True)
    if isinstance(scoped, Verdict):
        return scoped
    directory = compare_coverage(read, scoped, set(missing(scoped.expected, scoped.observed)))
    if directory.status != "PASS":
        return directory
    expected, local = scoped.expected, scoped.local
    studies = read.report_studies(read.scope)
    # Only the directories are pooled. A sibling's listing does not prove the study is in this volume.
    if set(expected) - set(local):
        return unknown("同套分册目录合并后覆盖，但部分条目仅在其他册；研究页不能据此跨册补足。", None)
    check = dict(expected)
    for name, rows in local.items():
        if any(flag in _MARK for _, flag, _ in rows):
            check.setdefault(name, (rows[0][0], all(q for _, _, q in rows)))
    gaps = []
    for name, (at, qualitative) in check.items():
        if qualitative is True or (qualitative is None and all(q for _, _, q in local[name])):
            continue
        found = studies.get(name, [])
        if len(found) > 1:
            gaps.append(f"“{name}”对应多张研究页，未能逐一确认。")
            continue
        if not found or not any(k in found[0][1].values for k in _STATISTICS):
            if read.pdf:
                gaps.append(f"“{name}”的PDF研究页未能确认。")
            else:
                return ng(f"报告未齐套：{at}“{name}”在本册没有对应的可读Cpk/Ppk研究页。", None)
        else:
            for key in _STATISTICS:
                if ref := found[0][1].cells.get(key):
                    read.cite(*ref)
    return require(
        None if gaps else True,
        passed=f"按同零件号PGQP1核对{len(expected)}项，目录覆盖。定量过程特性的本册研究页均有可读Cpk或Ppk。",
        failed="报告未齐套。",
        unknown="；".join(gaps[:3]),
    )


def expected_rows(sheet: Sheet, *, process_only: bool):
    h = declared_header(sheet, PLAN_SECTION, *(("process",) if process_only else ("name", "sc")))
    if not h and process_only:
        # A labelled process parameter can prove a missing item, but this is not an exhaustive characteristic list.
        certain = read_named_parameters(
            sheet,
            {"operation": {"process/工艺", "工艺"}, "description": {"description/描述", "工艺描述"}},
            stop=("3.specialrequirements", "3.特殊要求"),
            pattern=r"\s*([一-鿿]{2,16})\s*\((?:m?pa|kpa|bar|mm|°c|°f|rpm|nm)\)\s*[:：]?\s*[+-]?\d+(?:\.\d+)?(?:\s*[-~～至]+\s*[+-]?\d+(?:\.\d+)?)?\s*",
        )
        if certain:
            return certain, False
    if not h:
        raise unable("PGQP1没有可逐项辨认的过程特性列或特殊特性标记列；工序名/是否做能力研究的勾选不能代替特性。")
    start, cols = h
    rows: dict[str, tuple[str, bool | None]] = {}
    for vals in column_rows(sheet, start, cols, stop=("5.productaudit", "5，产品审核", "5.产品审核")):
        name_cell = vals.get("name")
        if process_only:
            mc = vals["process"]
            mark = compact(mc.value)
            if mark in _EMPTY or mark in _PROC or mark in {"否", "no", "普通"}:
                continue
            if name_cell is not None and mark not in _MARK and mark != compact(name_cell.value):
                raise unable(f"PGQP1 {mc.coordinate}的过程特性标记或名称与特性栏关系不明。")
            if mark not in _MARK:
                name_cell = mc  # a named process characteristic, rather than a flag
        else:
            mc = vals["sc"]
            mark = compact(mc.value)
            if mark in _EMPTY or mark in _SC or mark in {"否", "no", "普通"}:
                continue
            if mark not in _MARK:
                # A yellow-filled cell in the SC column marks a special characteristic (product owner, 2026-11-24);
                # an unfilled one is an ordinary row. Any other fill is no confirmed convention.
                fill = solid_fill(mc)
                if fill is None or fill in _WHITE:
                    continue
                if fill not in _YELLOW:
                    raise unable(f"PGQP1 {mc.coordinate}不是可确定的特殊特性标志；规格或填色未经说明不能当作标记。")
        if not name_cell or compact(name_cell.value) in _EMPTY:
            raise unable(f"PGQP1 {mc.coordinate}对应特性未读出。")
        name = compact(name_cell.value)
        category = compact(vals["nature"].value) if "nature" in vals else ""
        qualitative = True if category in _QUAL else False if category in {"定量", "quantitative"} else None
        if name in rows and rows[name][1] != qualitative:
            raise unable(f"PGQP1 {mc.coordinate}“{name}”有不一致的特性类型。")
        rows[name] = (name_cell.coordinate, qualitative)
    return rows, True


@dataclass(frozen=True)
class DirectorySources:
    expected: dict[str, tuple[str, bool | None]]
    local: dict[str, list[tuple[str, str, bool]]]
    observed: set[str]
    possible: set[str]
    wholly_unread: bool
    exhaustive: bool
    plan_sheet: Sheet


def directory_sources(read: ReportTableReads, *, process_only: bool) -> DirectorySources | Verdict:
    ctx = read.scope
    plans = read.batch_files(_PGQP1)
    if not plans and read.unavailable(_PGQP1):
        return unknown("同批有未能读取的资料，尚不能确认是否已提交采购件质量计划。", None)
    if not plans:
        read.inventory()
        read.need("采购件质量计划（PGQP1）")
        return ng("同批次没有《采购件质量计划》独立文件（整份未交）。", None)
    own = read.directory(ctx)
    if not own:
        if read.pdf or read.scope.workbook is None:
            return unknown("原件目录未能完整定位，不能确定是否缺页。", None)
        return ng("过程能力报告没有目录页。", None)
    part, family, local = own
    if not part:
        return unknown("报告目录未能唯一确定零件号码。", None)
    union = set(local)
    unclear = read.unavailable("过程能力研究")
    possible_names = set()
    for item in read.batch_files("过程能力研究"):
        if not read.is_table(item):
            unclear = True
            continue
        with read.reading(item, REPORT_LAYOUTS):
            other = read.directory(ctx)
            if other is None:
                # A report without a directory cannot be counted as a qualifying volume.
                continue
            opart, ofamily, rows = other
            if not opart or (opart == part and (not family or not ofamily)):
                possible_names.update(rows)
            elif opart == part and ofamily == family:
                union.update(rows)
    expected = None
    for item in plans:
        with read.reading(item, PLAN_LAYOUTS, ("PGQP1",)):
            for ws in ctx.workbook.worksheets:
                if compact(ws.title) != "pgqp1":
                    continue
                sheet = Sheet(ctx, ws)
                p = read.identity(sheet, PART_LABELS)
                if not p:
                    return unknown("PGQP1零件号未能唯一读取。", None)
                if p != part:
                    continue
                if expected is not None:
                    return unknown("同零件号有多个PGQP1，不能确定有效基准。", None)
                expected, exhaustive = expected_rows(sheet, process_only=process_only)
                plan_sheet = sheet
                for position, _category in expected.values():
                    cell = ws[position]
                    read.cite(sheet, cell.row, cell.column)
    if expected is None and read.unavailable(_PGQP1):
        return unknown("有未能读取的同批件，尚不能确认是否已提交本件号的采购件质量计划。", None)
    if expected is None:
        read.inventory()
        read.need("采购件质量计划（PGQP1）", part=part)
        return ng(f"同批没有零件号{part}的独立PGQP1表（整份未交）。", None)
    return DirectorySources(expected, local, union, possible_names, unclear, exhaustive, plan_sheet)


def compare_coverage(read: ReportTableReads, scoped: DirectorySources, absent: set[str]) -> Verdict:
    unverified = absent <= scoped.possible or scoped.wholly_unread
    if absent:
        if unverified:
            return unknown("目录尚缺条目，但同批报告分册的归属未核实，不能确认合并范围。", None)
        first = min(absent - scoped.possible)
        at = scoped.expected[first][0]
        cell = scoped.plan_sheet.ws[at]
        read.cite(scoped.plan_sheet, cell.row, cell.column)
        return ng(f"PGQP1 {at}“{first}”没有出现在同套已核实的目录中。", None)
    if not scoped.exhaustive:
        return unknown("PGQP1的已读过程参数有目录记录，但工艺描述未能拆出完整特性集合。", None)
    if not scoped.expected:
        return unknown("PGQP1中没有可确认的适用条目，不能按空范围通过。", None)
    return ok(f"按同零件号PGQP1核对{len(scoped.expected)}项，目录覆盖。", None)


@clause("PCE:6", title="图纸定量特殊特性纳入能力研究且规格一致", formats=FORMATS, read=read_report_tables)
def complete_key_agreement(read: ReportTableReads):
    ctx = read.scope
    group = read.batch
    drawings: list[AuditInput] = []
    if group is not None:
        if read.unavailable(*_DRAWING):
            return unknown("同批次有无法读取的原件，尚不能排除其中有图纸。", None)
        typed = {item.audit_id for items in group.by_doc_type.values() for item in items}
        for kind, items in group.by_doc_type.items():
            if any(t in compact(kind) for t in _DRAWING):
                drawings.extend(item for item in items if item.audit_id != read.target.audit_id)
        # An original of no recognised type is a drawing only when its own page shows a title block with its
        # drawing number; a titled parts list is not one; anything else stays open.
        unresolved: list[str] = []
        for item in group.by_audit_id.values():
            if item.audit_id == read.target.audit_id or item.audit_id in typed:
                continue
            try:
                pages = read.drawing_page_types(item)
            except GuardStop as stop:
                if stop.decision == Decision.ERR:
                    raise
                pages = [{"kind": "unknown", "where": stop.message}]
            kinds = {page["kind"] for page in pages}
            if "drawing" in kinds:
                drawings.append(item)
            elif kinds != {"parts_list"}:
                unresolved.extend(page["where"] for page in pages if page["kind"] == "unknown")
        if unresolved:
            return unknown("同批次有未识别类型的原件，尚不能从原件确认是否为图纸：" + "、".join(unresolved[:4]) + "；不能排除其中有图纸。", None)
    if not drawings:
        read.inventory()
        return na("不适用：同批次未提交图纸，本条无判定对象（缺件仅在包级计数）。", None)
    # A PDF watermark or OCR numbers cannot establish an exhaustive drawing baseline. The
    # narrow structured path requires a drawing explicitly enumerating all marked characteristics.
    if len(drawings) != 1 or not read.is_table(drawings[0], formats=frozenset({".xlsx"})):
        return unknown("图纸的全部标注、对象和名义值/上下公差未能逐项读取，不能从目录或相同上下限推定通过。", None)
    if read.pdf:
        return unknown("尚未逐页读取PDF能力研究的特性与公差。", None)
    directories = read.directory(ctx)
    part = directories[0] if directories else None
    inventory_gaps: dict[str | None, list[str]] = {}
    studies = read.report_studies(ctx, inventory_gaps=inventory_gaps)
    with read.reading(drawings[0], REPORT_LAYOUTS):
        sheet = single(read.sheets())
        if sheet is None:
            return unknown("图纸未能识别为完整的特殊特性标注表。", None)
        drawing_part = read.identity(sheet, PART_LABELS)
        if not part or not drawing_part or drawing_part != part:
            return unknown("图纸和能力研究的零件号未核实一致。", None)
        # The strict same-row read disallows two nominal or tolerance columns from
        # being collapsed to the first match by a general layout resolver.
        spec_keys = ("nom", "up", "low")
        located = strict_section(sheet, DRAWING_SECTION, "图纸:name", "图纸:nature", optional=("图纸:combined", *(f"图纸:{k}" for k in spec_keys)))
        if located is None:
            return unknown("未定位图纸特性明细的表头。", None)
        section, columns = located
        header_row = section.resolved.header_row
        titles = {compact(title) for title in ctx.resource.sheets[DRAWING_TABLE].include_keywords}
        if compact(sheet.title) not in titles and not any(compact(cell.value()) in titles for cell in sheet.scan_non_empty(row_min=1, row_max=header_row, col_min=1, col_max=sheet.ws.max_column)):
            return unknown("图纸原件未声明可逐项核对的全量特殊特性标注表。", None)
        incomplete, missing_studies, mismatches, count = [], [], [], 0
        rows = []
        for row in section.rows_from(columns, allow_unresolved_anchors=True):
            name_cell = row.observation("图纸:name")
            nature_cell = row.observation("图纸:nature")
            rows.append((row, compact(name_cell.value) if name_cell.state == "known" else "", compact(nature_cell.value) if nature_cell.state == "known" else ""))
        quantitative = {"定量", "quantitative"}
        # Only rows that could describe a quantitative characteristic compete for the same study.
        # An unread name can match any row; an unread type with a known name affects only that name.
        competing = Counter(name for _row, name, typ in rows if name not in _EMPTY and typ not in _QUAL)
        unknown_names = any(name in _EMPTY and typ not in _QUAL for _row, name, typ in rows)
        for row, name, typ in rows:
            if typ in _QUAL:
                continue
            if name in _EMPTY:
                position = columns["图纸:name"].header_col
                read.cite(sheet, row.row_index, position)
                incomplete.append(f"{sheet.ws.cell(row.row_index, position).coordinate}的特性名称未读出")
                continue
            at = f"{row.cell('图纸:name').coordinate}“{name}”"
            if typ not in quantitative:
                position = columns["图纸:nature"].header_col
                read.cite(sheet, row.row_index, position)
                incomplete.append(f"{at}的{sheet.ws.cell(row.row_index, position).coordinate}未明确类型")
                continue
            count += 1
            candidates = studies.get(name, [])
            uncertain_studies = inventory_gaps.get(name, [])
            if not candidates:
                uncertain_studies = uncertain_studies + inventory_gaps.get(None, [])
            if uncertain_studies:
                incomplete.append(f"{at}对应的原件研究页尚未核实完整：" + "、".join(uncertain_studies))
                continue
            if not candidates:
                read.cite(sheet, row.row_index, columns["图纸:name"].header_col)
                missing_studies.append(at)
                continue
            if unknown_names or competing[name] > 1:
                incomplete.append(f"{at}图纸有未核实名称或同名的潜在定量特性，不能唯一匹配研究页")
                continue
            # Scope the candidates before comparing tolerances. Never pick among
            # same-name pages by whichever nominal or tolerance would pass.
            peers = []
            for study_sheet, report in candidates:
                stated = read.identities(study_sheet, PART_LABELS, full_sheet=True)
                if not stated or stated == {drawing_part}:  # within this already identified report
                    peers.append((study_sheet, report))
            peer = single(peers)
            if peer is None or len(peers) != len(candidates) or not any(key in peer[1].values for key in _STATISTICS):
                incomplete.append(f"{at}的同件号实测研究值未能唯一核实")
                continue
            study_sheet, report = peer
            drawn_components: list[set[Decimal]] = [set() for _ in spec_keys]
            for i, key in enumerate(spec_keys):
                column = columns.get(f"图纸:{key}")
                if column is None:
                    continue
                field = row.observation(column.column_name)
                if field.state == "known" and (value := read.component(field.value, diameter=i == 0)) is not None:
                    drawn_components[i].add(value)
                elif field.state in {"known", "unresolved"} or read.uncomputed(sheet, row.row_index, column.header_col):
                    read.cite(sheet, row.row_index, column.header_col)
                    incomplete.append(f"{at}的图纸字段{sheet.ws.cell(row.row_index, column.header_col).coordinate}尚未核实")
            if combined := columns.get("图纸:combined"):
                field = row.observation(combined.column_name)
                alternate = read.compact_spec(field.value) if field.state == "known" else None
                if alternate is not None:
                    for values, value in zip(drawn_components, alternate):
                        values.add(value)
                elif field.state in {"known", "unresolved"} or read.uncomputed(sheet, row.row_index, combined.header_col):
                    # An unread inscription cannot establish agreement or erase independently printed values.
                    read.cite(sheet, row.row_index, combined.header_col)
                    incomplete.append(f"{at}的组合规格尚未核实")
            for key in _STATISTICS:
                if ref := report.cells.get(key):
                    read.cite(*ref)
            observed_components, unread_fields = read.research_components(study_sheet)
            if unread_fields:
                incomplete.append(f"{at}的研究页规格尚未核实：" + "、".join(unread_fields))
            drawn = tuple(single(tuple(values)) for values in drawn_components)
            observed = tuple(single(tuple(values)) for values in observed_components)
            comparisons = tuple(None if x is None or y is None else x == y for x, y in zip(drawn, observed))
            roles = ("名义值", "上公差", "下公差")
            open_fields = "、".join(role for role, agrees in zip(roles, comparisons) if agrees is None)
            failed_fields = "、".join(role for role, agrees in zip(roles, comparisons) if agrees is False)
            conflicts = "、".join(role for role, xs, ys in zip(roles, drawn_components, observed_components) if len(xs) > 1 or len(ys) > 1)
            open_reason = f"{open_fields}尚未核实" + (f"（{conflicts}有矛盾取值）" if conflicts else "")
            match = require(
                all_of(comparisons),
                passed=f"{at}名义值、上公差和下公差逐项相同",
                failed=f"{at}图纸{drawn}、研究页{observed}；{failed_fields}不一致",
                unknown=f"{at}{open_reason}，不把单侧上限补为零",
            )
            if match.status == "UNABLE":
                incomplete.append(match.reason)
            elif match.status == "NG":
                mismatches.append(match.reason)
                if open_fields:
                    incomplete.append(f"{at}{open_reason}")
    findings = []
    if missing_studies or mismatches:
        failures = (["没有对应研究页：" + "、".join(missing_studies)] if missing_studies else []) + mismatches
        findings.append(ng("；".join(failures) + "（目录记录不代替研究页，不按相同上下限替代逐项比较）。", None))
    if incomplete or not count:
        findings.append(unknown("待复核：" + "；".join(incomplete) if incomplete else "未找到可逐项核实的定量产品特殊特性。", None))
    if findings:
        return rule_all(*findings)
    return ok(f"图纸列明的{count}项定量特殊特性均有独立研究页及实测指数；名义值（去直径符号）、上公差和带符号的下公差逐项相同。", None)
