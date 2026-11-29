"""Compare observed quantities, coverage, and paired specification fields."""

from decimal import Decimal

from audit.checker_lib.uaes.capability import (
    _DRAWING,
    _EMPTY,
    _NAME,
    _PGQP1,
    _PROC,
    _QUAL,
    _SUM_COLS,
    _TOL,
    FORMATS,
    PART_LABELS,
    PLAN_LAYOUTS,
    REPORT_LAYOUTS,
    ReportTableReads,
    _placed,
    column_rows,
    counted_fields,
    header,
    metric,
    read_named_parameters,
    read_report_tables,
    solid_fill,
    target_table_rows,
)
from audit.clauses import Verdict, clause, na, ng, ok
from audit.clauses import unable as unknown
from audit.contracts import AuditInput
from audit.engine.rule_engine import Decision, GuardStop, Sheet
from audit.engine.rule_engine.context import unable
from audit.tools.compare import all_of, any_of, compact, missing

_MIN_READINGS = 125
_CPK, _PPK = Decimal("1.33"), Decimal("1.67")
_STATISTICS = ("Cpk", "Ppk")
_SC = {"sc/特殊特性", "特殊特性", "特殊特性标识", "特殊特性标记"}
_WHITE = {"FFFFFFFF", "00FFFFFF", "theme:0"}
_YELLOW = {"FFFFFF00", "00FFFF00"}
_MARK = {"√", "✓", "x", "*", "是", "yes", "sc", "cc", "kc", "k", "g", "s", "★", "●"}


def minimum_findings(read: ReportTableReads, failures: list[str], errors: list[str], gaps: list[str], subject: str, passed: str) -> Verdict:
    """A clear failure first; then an index the original itself shows as a formula error, which is no value at or
    above the threshold; an index the program could not read leaves the clause open."""
    if failures:
        return ng("；".join(map(read.named, failures[:3])) + "。", None)
    if errors:
        return ng("工艺能力认证报告" + "；".join(map(read.named, errors[:3])) + "，原件中不是有效数值，不满足阈值要求。", None)
    if gaps:
        return unknown(f"检查程序未能读取全部工艺能力认证报告的{subject}：" + "；".join(map(read.named, gaps[:3])) + "，需人工复核。", None)
    return ok(passed, None)


@clause("PCE:1", title="所有能力认证报告样本数不少于125且Cpk不低于1.33", formats=FORMATS, read=read_report_tables)
def minimum_count_and_value(read: ReportTableReads):
    ctx = read.scope
    failures: list[str] = []
    errors: list[str] = []
    gaps: list[str] = []
    for report in read.read_reports(ctx):
        readings = report.values.get("读数次数")
        if readings is not None and readings < _MIN_READINGS:
            if report.bounded:
                # A PDF page's readings grid converts with merged cells: its numbers bound the reading cells from above.
                failures.append(_placed(f"工艺能力认证报告{report.where}的实测结果区域有读数的单元格最多{readings}个，少于125", report.where))
            else:
                failures.append(f"工艺能力认证报告{report.where}读数次数（Number of readings）为{readings}，少于125")
        cpk = report.values.get("Cpk")
        if cpk is not None and cpk < _CPK:
            failures.append(f"工艺能力认证报告{report.where}Process Capability (Cpk)为{cpk}，低于1.33")
        errors.extend(_placed(f"{report.where}{report.errors[name]}", report.errors[name], report.where) for name in ("读数次数", "Cpk") if name in report.errors)
        if "读数次数" not in report.errors and (readings is None or (report.bounded and readings >= _MIN_READINGS)):
            gap = report.gaps.get("读数次数", "实测结果区域的数值个数只是有读数单元格的上限，不少于125但不能确认")
            gaps.append(_placed(f"{report.where}：" + gap, gap, report.where))
        if cpk is None and "Cpk" not in report.errors:
            gap = report.gaps.get("Cpk", "未读到Cpk")
            gaps.append(_placed(f"{report.where}：" + gap, gap, report.where))
    return minimum_findings(read, failures, errors, gaps, "样本数与Cpk", "全部工艺能力认证报告样本数不少于125，Cpk均不低于1.33（恰为1.33按达标）。")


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
def explicit_minimum_value(read: ReportTableReads):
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
    if finding.status == "PASS" and not read.pdf:
        located = {str(report.where) for report in reports}
        for ws in ctx.workbook.worksheets:
            if ws.sheet_state == "visible" and f"“{ws.title}”" not in located and "能力认证报告" in compact(ws.title):
                return unknown(f"另有“{ws.title}”研究页，尚未核实其Ppk，不按已读子集通过。", None)
    if finding.status == "PASS" and read.unreadable_pdf():
        return unknown(f"{finding.reason}另有未读页面，其Ppk未核实。{tail}", None)
    return Verdict(finding.status, finding.reason + ("；" + tail if tail else ""), finding.evidence)


def target_overrides(read: ReportTableReads, part):
    targets: dict[tuple[str, str], Decimal] = {}
    for item in read.batch_files(_PGQP1):
        with read.reading(item, PLAN_LAYOUTS, ("PGQP1",)):
            for sheet in read.sheets():
                if compact(sheet.title) != "pgqp1":
                    continue
                for name, key, cell in target_table_rows(sheet, _SUM_COLS, ("tCpk", "tPpk")):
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
        table = header(sheet, _SUM_COLS, ("name", "Cpk", "Ppk"))
        if not table:
            table = header(sheet, _SUM_COLS, ("name", "Ppk")) or header(sheet, _SUM_COLS, ("name", "Cpk"))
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
    coverage = directory_coverage(read, process_only=False)
    if isinstance(coverage, Verdict):
        return coverage
    expected, _local = coverage
    return ok(f"按同零件号PGQP1核对{len(expected)}项，目录覆盖。", None)


@clause("PCE:5", title="过程能力报告目录覆盖PGQP1全部过程特性且研究页齐套", formats=FORMATS, read=read_report_tables)
def directory_and_record_coverage(read: ReportTableReads) -> Verdict:
    coverage = directory_coverage(read, process_only=True)
    if isinstance(coverage, Verdict):
        return coverage
    expected, local = coverage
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
    if gaps:
        return unknown("；".join(gaps[:3]), None)
    return ok(f"按同零件号PGQP1核对{len(expected)}项，目录覆盖。定量过程特性的本册研究页均有可读Cpk或Ppk。", None)


def expected_rows(sheet: Sheet, *, process_only: bool):
    fields = {"name": _NAME, "sc": _SC, "process": _PROC, "nature": {"特性类型", "检验方式", "规格类型", "判定方式"}}
    h = header(sheet, fields, ("process",) if process_only else ("name", "sc"))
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


def directory_coverage(read: ReportTableReads, *, process_only: bool):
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
                plan_sheet = ws
                for position, _category in expected.values():
                    cell = ws[position]
                    read.cite(sheet, cell.row, cell.column)
    if expected is None and read.unavailable(_PGQP1):
        return unknown("有未能读取的同批件，尚不能确认是否已提交本件号的采购件质量计划。", None)
    if expected is None:
        read.inventory()
        read.need("采购件质量计划（PGQP1）", part=part)
        return ng(f"同批没有零件号{part}的独立PGQP1表（整份未交）。", None)
    missed = set(missing(expected, union))
    if missed:
        if unclear or missed <= possible_names:
            return unknown("目录尚缺条目，但同批报告分册的归属未核实，不能确认合并范围。", None)
        first = sorted(missed - possible_names)[0]
        cell = plan_sheet[expected[first][0]]
        read.cite(plan_sheet, cell.row, cell.column)
        return ng(f"PGQP1 {expected[first][0]}“{first}”没有出现在同套已核实的目录中。", None)
    if not exhaustive:
        return unknown("PGQP1的已读过程参数有目录记录，但工艺描述未能拆出完整特性集合。", None)
    if not expected:
        return unknown("PGQP1中没有可确认的适用条目，不能按空范围通过。", None)
    return expected, local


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
    studies = read.report_studies(ctx)
    with read.reading(drawings[0], REPORT_LAYOUTS):
        sheets = [Sheet(ctx, ws) for ws in ctx.workbook.worksheets if ws.sheet_state == "visible"]
        if len(sheets) != 1 or compact(sheets[0].title) not in {"图纸全部特殊特性", "图纸特殊特性全表", "allmarkedcharacteristics"}:
            return unknown("图纸未能识别为完整的特殊特性标注表。", None)
        sheet = sheets[0]
        if not part or read.identity(sheet, PART_LABELS) != part:
            return unknown("图纸和能力研究的零件号未核实一致。", None)
        spec_keys = ("nom", "up", "low")
        h = header(sheet, {"name": _NAME, "nature": {"特性类型", "类型", "定性/定量"}, "combined": {"规格", "尺寸规格", "图纸规格", "specification"}, **dict(zip(spec_keys, _TOL))}, ("name", "nature"))
        if not h:
            return unknown("未定位图纸特性明细的表头。", None)
        start, cols = h
        incomplete, missing_studies, mismatches, count = [], [], [], 0
        for r in range(start + 1, sheet.ws.max_row + 1):
            nc = sheet.ws.cell(r, cols["name"])
            typ = compact(sheet.ws.cell(r, cols["nature"]).value)
            if compact(nc.value) in _EMPTY:
                if typ:
                    incomplete.append(f"第{r}行特性名称未读出")
                continue
            name = compact(nc.value)
            if typ in _QUAL:
                continue
            if typ not in {"定量", "quantitative"}:
                incomplete.append(f"{nc.coordinate}“{name}”未明确类型")
                continue
            count += 1
            found = studies.get(name, [])
            if not found:
                read.cite(sheet, r, cols["name"])
                missing_studies.append(f"{nc.coordinate}“{name}”")
                continue
            if len(found) != 1 or not any(k in found[0][1].values for k in ("Ppk", "Cpk")):
                incomplete.append(f"{nc.coordinate}“{name}”的实测研究值未能唯一核实")
                continue
            drawn = tuple(read.component(sheet.cell(r, cols[k]).value(), diameter=i == 0) if k in cols else None for i, k in enumerate(spec_keys))
            if "combined" in cols and (spec := sheet.ws.cell(r, cols["combined"]).value) is not None:
                alt = read.compact_spec(spec)
                if alt is None or any(a is not None and a != b for a, b in zip(drawn, alt)):
                    incomplete.append(f"{nc.coordinate}规格未读出或有矛盾")
                    continue
                read.cite(sheet, r, cols["combined"])
                drawn = alt
            study_sheet, report = found[0]
            for key in _STATISTICS:
                if ref := report.cells.get(key):
                    read.cite(*ref)
            observed = read.research_spec(study_sheet)
            read.cite(sheet, r, cols["name"])
            if None in drawn or None in observed:
                incomplete.append(f"{nc.coordinate}“{name}”名义值或上下公差缺项，不把单侧上限补为零")
            elif observed != drawn:
                mismatches.append(f"{nc.coordinate}“{name}”图纸{drawn}、研究页{observed}")
    if missing_studies or mismatches:
        return ng("；".join((["没有对应研究页：" + "、".join(missing_studies)] if missing_studies else []) + mismatches) + "（目录记录不代替研究页，不按相同上下限替代逐项比较）。", None)
    if not count or incomplete:
        return unknown("；".join(incomplete[:4]) or "未找到可逐项核实的定量产品特殊特性。", None)
    return ok(f"图纸列明的{count}项定量特殊特性均有独立研究页及实测指数；名义值（去直径符号）、上公差和带符号的下公差逐项相同。", None)
