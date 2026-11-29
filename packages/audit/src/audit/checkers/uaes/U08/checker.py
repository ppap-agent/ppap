"""UAES control-plan clauses. The leaf selects original fields and composes the comparisons."""

from __future__ import annotations

import re
from typing import Any, Literal

from audit.checker_lib.uaes.control_plan import (
    _APPLICATION_PROMPT,
    _AUDIT_PROMPT,
    _CAPABILITY,
    _CARRIERS,
    _CHARACTERISTIC,
    _FIELDS,
    _MARK_HEADINGS,
    _NAMES,
    _NO_CPK,
    _NO_DEVICE_FILLS,
    _ORDER_PROMPT,
    _PFD,
    _PFMEA,
    _PGQP1,
    _PLACEHOLDERS,
    _PROJECT,
    _STAGES,
    FORMATS,
    ApplicationReading,
    AuditItem,
    AuditReading,
    OrderReading,
    PlanFacts,
    PlanRow,
    _cjk,
    _dimension,
    _fold,
    _independent_name,
    _key,
    _manual_only,
    _manufacturing,
    _marks,
    _name_key,
    _plan_stage,
    _read_rows,
    _row_fields,
    _sampling,
    _spec_like,
    _stage,
    _text,
    _tolerance,
    _two_key_rows,
    _without_documents,
    matched_rows,
    read_plan,
)
from audit.checker_lib.uaes.resources import flowchart_counterpart, pfmea_counterpart, pgqp1
from audit.checker_lib.uaes.tables import sheet_extent
from audit.checker_lib.uaes.visual import controlled_stamp
from audit.clauses import Verdict, VerdictStatus, clause, ng, ok, unable
from audit.engine.rule_engine import Decision, GuardStop, Table
from audit.tools.compare import all_of, any_of, compact, same_unique

COUNTERPARTS = {
    _PFD: ("过程流程图", flowchart_counterpart),
    _PFMEA: ("PFMEA", pfmea_counterpart),
    _PGQP1: ("采购件质量计划", pgqp1),
}


@clause("CP:1", title="逐工序核对独立的生产资源列", formats=FORMATS, read=read_plan)
def clause_1(read: PlanFacts) -> Verdict:
    scope = read.scope
    sheets = read.plan_sheets(scope)
    rows = read.plan(scope)
    # Determine actual, distinct column positions; the two alternatives cannot share evidence.
    aliases = ({"设备工装", "机器装置夹具工装"}, {"生产资源", "生产资源信息", "生产设备", "工装设备"})
    alternatives: dict[int, list[tuple[str, str]]] = {way: [] for way in range(len(aliases))}
    witnessed: dict[int, list[tuple[Any, int, int]]] = {way: [] for way in alternatives}
    count = 0
    for sheet in sheets:
        section = read.section(sheet, "控制计划区")
        header = section.resolved.header_row
        columns = section.columns("工序名称", optional=("CP工序号", "评价测量技术"))
        op_col = columns["工序名称"].header_col
        width = sheet_extent(sheet)[1]
        resource_cols: list[set[int]] = [set(), set()]
        for cell in sheet.scan_non_empty(row_min=max(1, header - 3), row_max=header + 2, col_min=1, col_max=width):
            for way, labels in enumerate(aliases):
                if _cjk(str(cell.value())) in labels:
                    resource_cols[way].add(cell.col_index)
                    break
        resource_cols[1] -= resource_cols[0]
        masters = {}
        last = None
        for row in (r for r in rows if r.sheet is not None and r.sheet.ws is sheet.ws):
            key = (row.step, row.operation)
            if row.operation and key != last:
                merge = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, row.row, op_col)
                idx = merge.min_row if merge else row.row
                if _fold(sheet.ws.cell(idx, op_col).value) == _fold(row.operation):
                    masters[idx] = row.operation
                    last = key
        # A numbered operation with no evaluation-method value can be absent from plan()'s
        # characteristic rows altogether. The written operation still falls under CP:1.
        if step := columns.get("CP工序号"):
            for idx in range(max(col.data_start_row for col in columns.values()), sheet_extent(sheet)[0] + 1):
                number = sheet.ws.cell(idx, step.header_col).value
                name = sheet.ws.cell(idx, op_col).value
                if name and number is not None and re.match(r"^(?:op\s*)?\d+(?:[.\-\s]|$)", str(number).strip(), re.I):
                    masters[idx] = str(name).strip()
        if not masters:
            return unable(f"控制计划“{sheet.title}”未能定位工序主行，不能按空范围通过。", None)
        count += len(masters)
        for way, cols in enumerate(resource_cols):
            if len(cols) != 1:
                alternatives[way].append(("UNABLE" if len(cols) > 1 else "NG", f"“{sheet.title}”未能唯一定位该类生产资源列" if cols else f"“{sheet.title}”无该类生产资源列"))
                continue
            col = next(iter(cols))
            for idx, name in masters.items():
                merge = sheet.ctx.ops.get_detailed_merge_info(sheet.ws, idx, col)
                cell = sheet.ws.cell(merge.min_row, merge.min_col) if merge else sheet.ws.cell(idx, col)
                value = _fold(cell.value)

                if value not in _PLACEHOLDERS or value in _NO_DEVICE_FILLS and _manual_only(name):
                    witnessed[way].append((sheet, idx, col))
                    continue
                read.cite(sheet, idx, col)
                status = "UNABLE" if not value and read._resource_graphic(sheet, idx, col) else "NG"
                alternatives[way].append((status, f"“{sheet.title}”{cell.coordinate}工序“{' '.join(name.split())}”生产资源为“{cell.value or '空'}”"))
    accepted = next((way for way, problems in alternatives.items() if not problems), None)
    if accepted is not None:
        for evidence in witnessed[accepted][:10]:
            read.cite(*evidence)
        return Verdict("PASS", f"已在同一类独立生产资源列逐一核对{count}个工序主行，均已填写生产资源或合规的手工作业标记。", None)
    satisfied = any_of(all_of(False if status == "NG" else None for status, _ in problems) for problems in alternatives.values())
    state: VerdictStatus = "NG" if satisfied is False else "UNABLE"
    reasons = []
    for way, problems in alternatives.items():
        confirmed = [reason for status, reason in problems if status == "NG"]
        why = "、".join(confirmed[:5]) if confirmed else problems[0][1] + "（位置或图形需人工核实）"
        reasons.append(f"方式{way + 1}：{why}")
    return Verdict(state, "；".join(reasons) + "。", None)


@clause("CP:2", title="同环节逐行核对追溯与实际取用顺序", formats=FORMATS, read=read_plan)
def clause_2(read: PlanFacts) -> Verdict:
    scope = read.scope
    rows = read.plan(scope)
    if not read.plan_column(scope, "CP规格公差"):
        if any("规格" in text or "规范" in text or "公差" in text for text in read.header_texts(scope)):
            return unable("控制计划表头有规格/公差字样，但检查程序未能定位“产品/过程规格/公差”列，需人工复核。", None)
        return Verdict("NG", "控制计划没有“产品/过程规格/公差”列，追溯标识无处写明。", None)
    problems: list[str] = []
    unknown: list[str] = []
    notes: list[str] = []
    pending = []
    states: dict[str, tuple[list[PlanRow], list[PlanRow], set[str]]] = {}
    for stage, _ in _STAGES:
        mine: list[PlanRow] = []
        possible: list[PlanRow] = []
        for row in rows:
            stages = {_stage(name) for name in row.owners()}
            if stage in stages:
                (mine if len(stages) == 1 else possible).append(row)
        if not mine:
            (unknown if possible else problems).append(f"未能确认{stage}环节行" if possible else f"缺少{stage}环节")
            continue
        carrier = next((r for r in mine if any(word in _fold(read.spanned(r, "CP规格公差")) for word in _CARRIERS)), None)
        if carrier:
            notes.append(f"{stage}追溯标识：{read.at(carrier, 'CP规格公差')}")
        else:
            (unknown if possible or read.graphic_in_blank(mine, "CP规格公差") else problems).append(f"{stage}规格/公差列未读到明确的追溯标识载体")
        if stage != "进料":
            states[stage] = (mine, possible, set())
            for row in mine:
                fields = _row_fields(row)
                # Operation and step establish the scope but can themselves contain instructions. Retain
                # written words, not numeric-only entries that cannot express an ordering requirement.
                fields = {k: v for k, v in fields.items() if any(c.isalpha() for c in v[0])}
                plain = {k: v for k, v in fields.items() if k not in ("工序名称", "CP工序号") and _fold(v[0]) not in _CARRIERS}
                keys = {k for k, v in plain.items() if k in ("CP规格公差", "CP控制方法") and _fold(v[0]) in ("先进先出", "先入先出", "fifo")}
                if keys and set(plain) == keys and _fold(row.operation) in dict(_STAGES)[stage]:
                    states[stage][2].add("oldest_first")
                    for k in keys:
                        text, r, c = fields[k]
                        read.cite(row.sheet, r, c)
                        notes.append(f"{stage}{row.where}「{text}」")
                else:
                    pending.append((stage, row, fields))
    if problems:
        return Verdict("NG", "；".join(problems + unknown + notes) + "。", None)
    readings = _read_rows("cp_fifo_order", [_text(f) for _, _, f in pending], _ORDER_PROMPT, OrderReading)
    for (stage, row, fields), facts in zip(pending, readings, strict=True):
        seen = states[stage][2]
        if facts is None:
            seen.add("unknown")
            continue
        for fact in facts:
            seen.add(fact.kind)
            if fact.kind in ("oldest_first", "different_order"):
                _, r, c = fields[fact.source]
                read.cite(row.sheet, r, c)
                notes.append(f"{stage}{row.where}「{fact.quote}」")
    for stage, (mine, possible, seen) in states.items():
        if "unknown" in seen or {"oldest_first", "different_order"} <= seen:
            unknown.append(f"{stage}未完整确认现行取用顺序，或同环节存在互不一致的要求")
        elif "oldest_first" not in seen:
            drawings = any(read._resource_graphic(r.sheet, r.row, col) for r in mine for col in r.columns.values())
            (unknown if possible or drawings else problems).append(f"{stage}未确认先入批次先领/先发的现行要求")
    status: VerdictStatus = "NG" if problems else "UNABLE" if unknown else "PASS"
    return Verdict(status, "；".join(problems + unknown + notes) + "。", None)


@clause("CP:3", title="量产SOP类型及真实受控章", formats=FORMATS, read=read_plan)
def clause_3(read: PlanFacts) -> Verdict:
    scope = read.scope
    checked, unseen, where = read.plan_type(scope)
    # A PDF is read through converted tables, whose sheet and cell names are not the user's.
    at = "" if str(read.doc.path).lower().endswith(".pdf") else f"（{where}）"
    if not where:
        return unable("控制计划未能读出类型选项（样件/试生产/量产）的勾选，尚不能确认是否为量产/SOP控制计划，需人工复核。", None)
    if len(checked) != 1:
        written = "、".join(" ".join(text.split()) for text in checked) or "无"
        return unable(f"控制计划类型选项{at}没有唯一的勾选（勾选：{written}），尚不能确认类型，需人工复核。", None)
    if _plan_stage(checked[0]) != "production":
        return Verdict("NG", f"控制计划类型勾选为“{' '.join(checked[0].split())}”{at}，不是量产/SOP。", None)
    absent = read.pdf_without_stamp()
    status: VerdictStatus
    if absent:
        status, reason = "NG", absent
    else:
        mark = controlled_stamp(read.doc, read.target, read.facts.reads, unreadable_fails=False)
        status, reason = mark.status, mark.reason
        if status in {"UNABLE", "ERR"}:
            return mark
    if status == "PASS" and unseen:
        return unable(f"控制计划类型勾选“{checked[0]}”，但选项“{unseen[0]}”的勾选框在原件中不可读{at}，尚不能确认唯一为量产；{reason}", None)
    return Verdict(status, f"控制计划类型勾选“{' '.join(checked[0].split()).split('(')[0]}”{at}；{reason}", None)


@clause("CP:4", title="特性类型列实际特性标记", formats=FORMATS, read=read_plan)
def clause_4(read: PlanFacts) -> Verdict:
    scope = read.scope
    for sheet in read.plan_sheets(scope):
        heading = read.mark_heading(scope, sheet)
        if heading is None:
            continue
        # Only the Chinese wording names the column: the English gloss, slashes and line breaks do not.
        if "".join(re.findall(r"[一-鿿]", heading)) not in _MARK_HEADINGS:
            return unable(f"控制计划的特性标记列名为“{' '.join(heading.split())}”，与条文的“特性类型”“特殊特性”相近但未登记，按条文交人工确认，不直接当作该列已具备。", None)
    rows = read.plan(scope)
    if not read.plan_column(scope, "CP特殊特性"):
        heads = read.header_texts(scope)
        if any(word in text.replace("/", "") for text in heads for word in ("特殊特性", "特性类型", "特性分类", "特性类别")):
            return unable("控制计划表头有特殊特性/特性类型字样，但检查程序未能定位该列，需人工复核。", None)
        return Verdict("NG", "控制计划表头没有“特性类型”或“特殊特性”列。", None)
    marked = [row for row in rows if compact(row.cells.get("CP特殊特性")) not in _PLACEHOLDERS]
    if not marked:
        # A mark drawn as a symbol picture or strokes converts to an empty cell.
        if where := read.graphic_in_blank(rows, "CP特殊特性"):
            return unable(f"控制计划{where}特性类型格内有图形或无法对应原页位置，检查程序未能读取标记，需人工复核。", None)
        return Verdict("NG", f"控制计划“特性类型/特殊特性”列在全部{len(rows)}个特性行中均没有特性标记。", None)
    examples = "、".join(f"{read.at(row, 'CP特殊特性')}“{row.cells['CP特殊特性']}”" for row in marked[:3])
    return Verdict("PASS", f"控制计划“特性类型/特殊特性”列有{len(marked)}行写有特性标记，如{examples}。", None)


@clause("CP:5", title="跑道尺寸过程能力控制", formats=FORMATS, read=read_plan)
def clause_5(read: PlanFacts) -> Verdict:
    scope = read.scope
    rows = read.plan(scope)

    def filled(row: PlanRow, *names: str) -> bool:
        return any(compact(read.spanned(row, name)) not in _PLACEHOLDERS for name in names)

    def dimension(row: PlanRow) -> bool:
        return _dimension(read.spanned(row, *_CHARACTERISTIC))

    racetracks = [
        row
        for row in rows
        if filled(row, "CP产品特性", "CP过程特性") and filled(row, "CP特殊特性") and filled(row, "CP规格公差") and dimension(row) and any(_manufacturing(name) for name in row.owners())
    ]
    if not racetracks:
        incomplete, possible = [], []
        for row in rows:
            name = read.spanned(row, "CP产品特性", "CP过程特性").strip()
            spec = read.spanned(row, "CP规格公差").strip()
            # No eligible three-field row does not prove that the part has no quantitative dimensions.
            if _dimension(name + " " + spec) or (not name and _spec_like(spec)):
                possible.append(row)
                if not name and compact(read.spanned(row, "CP特殊特性")) not in _PLACEHOLDERS and any(_manufacturing(op) for op in row.owners()):
                    incomplete.append(row)
        if possible:
            show = incomplete or possible
            examples = "、".join(f"{read.at(row, 'CP规格公差')}“{read.spanned(row, 'CP规格公差').strip()}”" for row in show[:3])
            detail = "个加工/制造行标有特殊特性、规格有数值但特性名称缺失" if incomplete else "行含有尺寸或待确认的数值规格"
            return Verdict("UNABLE", f"未识别到三列齐全的跑道尺寸行；{len(show)}{detail}（如{examples}）。不能据此认定零件没有定量尺寸；请供应商书面确认适用性。", None)
        if not rows or read.graphic_in_blank(rows, "CP规格公差") or read.graphic_in_blank(rows, "CP产品特性") or read.graphic_in_blank(rows, "CP过程特性"):
            return Verdict("UNABLE", "控制计划的特性或规格栏未能完整读取，不能据此认定该零件没有定量尺寸特性。", None)
        return Verdict("NA", "逐行核查未发现跑道尺寸行，已读特性和规格中未发现定量尺寸。提示：请供应商在控制计划或提交说明中书面确认。", None)
    lacking = [row for row in racetracks if not any(term in compact(read.spanned(row, "评价测量技术", "CP频率", "CP控制方法")) for term in _CAPABILITY)]
    if not lacking:
        return Verdict("PASS", f"控制计划加工/制造工序的{len(racetracks)}个跑道尺寸行，评价测量技术/频率/控制方法均写明SPC、控制图或Cpk/Ppk管控。", None)
    # A row drawn between a manufacturing operation and an inspection may belong to the inspection.
    certain = [row for row in lacking if all(_manufacturing(name) for name in row.owners())]
    if not certain:
        return unable(f"缺少过程能力管控的尺寸行（{read.at(lacking[0], 'CP控制方法')}等）位于加工/制造工序与检验等工序之间且原件没有分隔线，检查程序不能确定其归属，需人工复核。", None)
    lacking = certain
    if where := read.graphic_in_blank(lacking, "CP控制方法"):
        return unable(f"控制计划{where}控制方法格内有图形或无法对应原页位置，检查程序未能读取，需人工复核。", None)
    listed = "、".join(f"{read.at(row, 'CP控制方法')}“{read.spanned(row, 'CP产品特性', 'CP过程特性').strip()}”" for row in lacking[:8])
    return Verdict(
        "NG", f"控制计划加工/制造工序共{len(racetracks)}个跑道尺寸行，其中{len(lacking)}行的评价测量技术/频率/控制方法没有SPC、控制图或Cpk/Ppk管控：{listed}{'等' if len(lacking) > 8 else ''}。", None
    )


@clause("CP:6", title="独立表头字段、图纸身份与最后变更履历日期", formats=FORMATS, read=read_plan)
def clause_6(read: PlanFacts) -> Verdict:
    scope = read.scope
    sheets = read.plan_sheets(scope)
    headers = [(sheet, read.section(sheet, "控制计划区").resolved.header_row - 1) for sheet in sheets]
    values, missing, opened, failures = {}, [], [], []
    is_pdf = str(read.doc.path).lower().endswith(".pdf")

    def unique(texts):
        values = {text for text, _ in texts if _fold(text) not in _PLACEHOLDERS}
        return next(iter(values)) if len(values) == 1 else None

    raw_part = unique([pair for sheet, end in headers for pair in read._fields(sheet, _FIELDS[-1][1], stop=end)])
    for field, aliases in _FIELDS:  # noqa: F402
        readings = [pair for sheet, end in headers for pair in read._fields(sheet, aliases, stop=end)]
        value = unique(readings)

        if field == "控制计划编号" and value is not None and raw_part and value == raw_part:
            value = None
        if readings and (field == "受控日期/创建日期/修订日期" or value is not None):
            values[field] = value
            read.facts.named(readings[0][1])
        elif is_pdf and not readings:
            opened.append(f"PDF未能定位独立字段“{field}”")
        else:
            missing.append(field)
            if readings:
                read.facts.named(readings[0][1])
    if missing:
        severity = "重要" if len(missing) < 3 else "致命"
        failures.append(f"独立表头字段缺失或无有效内容：{'、'.join(missing)}（{len(missing)}项，{severity}）")
    history = read._history(scope)
    if history.state in {"absent", "empty"}:
        failures.append("控制计划没有可用的独立变更履历记录；表头日期不能替代最后一条变更日期，第4项不满足")
    elif history.state == "unread":
        opened.append("未能完整读取控制计划变更履历最后一条记录的日期")
    project = unique([pair for sheet, end in headers for pair in read._fields(sheet, _PROJECT, stop=end)])
    state, drawing_reason, baseline = read._paired_drawing(scope, raw_part, values.get("零件名称"), project)
    if state is False:
        failures.append(drawing_reason)
    elif state is None:
        opened.append(drawing_reason)
    change_place = ""
    if history.latest is not None and baseline is not None:
        change_place = read.facts.named(history.place)
        if history.latest < baseline:
            failures.append(f"控制计划{change_place}最后一条变更日期{history.latest}早于{drawing_reason}，第4项不满足")
    if failures:
        if len(failures) > 1:
            read.supply = None
        return Verdict("NG", "；".join(failures + opened) + "。", None)
    if opened:
        return unable("；".join(opened) + "，需人工复核。", None)
    return Verdict("PASS", f"表头独立字段齐全；{drawing_reason}；控制计划{change_place}最后一条变更日期{history.latest}不早于图纸。", None)


@clause("CP:7", title="PFD PFMEA PGQP1全部工序覆盖", formats=FORMATS, read=read_plan)
def clause_7(read: PlanFacts) -> Verdict:
    scope = read.scope
    found, missing, notes = read.sources_by_identity(COUNTERPARTS, required=(_PFD, _PFMEA, _PGQP1), tables={_PGQP1: "PGQP1"})
    if missing and not found:
        return Verdict("NG", "；".join(missing) + "，请补充缺项文件后复审。", None)
    operations = read.operations(scope)
    gaps = []

    def check(label, step):
        # A short name of the same operation matches either way ("高压清洗" / "清洗"); two different words do not.
        key = _key(step)
        if step and not any(key in name or (len(name) >= 2 and name in key) for name in operations):
            gaps.append(f"{label}“{' '.join(step.split())}”")

    def steps(sheet, section, column):
        """Rows of `column` that are operations: those numbered left of it, when the original numbers its operations.

        A PFMEA lists functions and characteristics in the same column under each numbered operation; signature rows
        below a flow chart are no operation either.
        """
        rows = list(section.rows(column))
        name_col = section.column(column).header_col

        def numbered(row):
            return any(re.fullmatch(r"\d{1,4}(?:[-.]\d{1,3})?", compact(sheet.cell(row.row_index, col).value())) for col in range(1, name_col))

        if any(numbered(row) for row in rows):
            rows = [row for row in rows if numbered(row)]
        return [str(row.value(column) or "").strip() for row in rows]

    opened = []
    try:
        if _PFD in found:
            with read.reading(found[_PFD], flowchart_counterpart.PDF_SPECS, tuple(sheet.canonical_name for sheet in flowchart_counterpart.DOCUMENT[0])):
                for sheet in read.counterpart_sheets(scope, "U08流程图", "过程流程图"):
                    for step in steps(sheet, read.section(sheet, "U08流程区"), "U08过程描述"):
                        check("过程流程图", step)
        if _PFMEA in found:
            with read.reading(found[_PFMEA], pfmea_counterpart.PDF_SPECS, tuple(sheet.canonical_name for sheet in pfmea_counterpart.DOCUMENT[0])):
                for sheet in read.counterpart_sheets(scope, "U08PFMEA", "PFMEA"):
                    for step in steps(sheet, read.section(sheet, "U08PFMEA区"), "U08PFMEA工序"):
                        check("PFMEA", step)
    except GuardStop as stop:
        # An unreadable counterpart leaves the clause open unless a missing file already decides it.
        if stop.decision != Decision.UNABLE or not missing:
            raise
        opened.append(stop.message.removesuffix("，需人工复核。").rstrip("。"))
    if _PGQP1 in found:
        with read.reading(found[_PGQP1], pgqp1.PDF_SPECS, tuple(sheet.canonical_name for sheet in pgqp1.DOCUMENT[0])):
            for sheet in Table(scope).find_sheets("PGQP1", on_missing=Decision.IGNORE):
                for row in read.section(sheet, "U08关键工序区").rows("U08PGQP1工艺"):
                    check("PGQP1工艺", str(row.value("U08PGQP1工艺") or "").strip())
    note = f"（{'；'.join(notes)}）" if notes else ""
    if missing:
        listed = list(dict.fromkeys(gaps))
        extra = f"；另以下工序未在控制计划工序名称/操作描述列出现：{'、'.join(listed[:20])}{'等' if len(listed) > 20 else ''}" if listed else ""
        extra += f"；另{'；'.join(opened)}，需人工复核" if opened else ""
        return Verdict("NG", "；".join(missing) + "，请补充缺项文件后复审" + extra + note + "。", None)
    if gaps:
        listed = list(dict.fromkeys(gaps))
        return Verdict("NG", f"以下工序未在控制计划工序名称/操作描述列出现：{'、'.join(listed[:20])}{'等' if len(listed) > 20 else ''}{note}。", None)
    sources = "过程流程图、PFMEA" + ("、PGQP1" if _PGQP1 in found else "")
    return Verdict("PASS", f"{sources}的全部工序都在控制计划工序名称/操作描述列出现{note}。", None)


@clause("CP:8", title="PFD PFMEA PGQP1全部特殊特性覆盖", formats=FORMATS, read=read_plan)
def clause_8(read: PlanFacts) -> Verdict:
    scope = read.scope
    found, missing, notes = read.sources_by_identity(COUNTERPARTS, required=(_PFD, _PFMEA), tables={_PGQP1: "PGQP1"})
    if missing:
        return Verdict("NG", "；".join(missing) + "，请补充缺项文件后复审。", None)
    rows = read.plan(scope)
    gaps, differ, opened = [], [], []

    def pair(source, where, name, spec, mark, operation=""):
        # A repeated page heading or a footer (编号 No., a date) read as a table row names no characteristic.
        folded = _fold(name)
        if not folded or not re.search(r"[a-z一-鿿]", folded) or folded.rstrip(".") in {"编号no", "no", "序号"}:
            return
        if _spec_like(spec):
            matched = _two_key_rows(rows, name, spec)
        else:
            matched = read.qualitative_pairs(rows, name, spec, operation)
            if matched is None or not mark:
                opened.append(f"{source}{where}“{name}”的文字验收要求、工序或标识尚未读全，不能仅凭名称配对")
                return
        if not matched:
            gaps.append(f"{source}{where}“{' '.join((name + ' ' + spec).split())}”")
            return
        if mark is None:
            return
        # A pair whose marks differ is not consistent: the control plan must mark it as the source does.
        agreement = same_unique((row.cells.get("CP特殊特性") for row in matched), (mark,), key=_marks)
        if agreement is None:
            opened.append(f"{source}{where}同名同规格对应多行且标识不同，不能用标识反选配对行")
            return
        if agreement is False:
            differ.append(f"{source}{where}“{' '.join(name.split())}”标识“{mark}”，控制计划{read.at(matched[0], 'CP特殊特性')}标识“{matched[0].cells.get('CP特殊特性') or '空'}”")

    def pair_dimension(source, where, dimension, key, mark, name):
        if not key or name is None:
            opened.append(f"{source}{where}的特性名称或尺寸图片未能完整读取")
            return
        if not _independent_name(name, dimension):
            gaps.append(f"{source}{where}“{dimension}”（原件无独立特性名，仅凭尺寸/框号不能配对）")
            return
        matched = _two_key_rows(rows, name, dimension)
        if not matched:
            gaps.append(f"{source}{where}“{name} {dimension}”（两键不符）")
            return
        agreement = same_unique((row.cells.get("CP特殊特性") for row in matched), (mark,), key=_marks)
        if agreement is None:
            opened.append(f"{source}{where}同名同规格对应多行且标识不同，不能用标识反选配对行")
            return
        if agreement is False:
            differ.append(f"{source}{where}“{name} {dimension}”标识“{mark}”，控制计划{read.at(matched[0], 'CP特殊特性')}标识“{matched[0].cells.get('CP特殊特性') or '空'}”")

    def pair_symbol(where, name, spec, meaning):
        """A characteristic marked by a picture the chart's legend explains: paired as written; its mark is a drawn symbol."""
        if _spec_like(spec):
            matched = _two_key_rows(rows, name, spec)
        else:
            opened.append(f"过程流程图{where}“{name}”有图形标识，但未取得该定性特性的独立文字验收要求、工序与类别，不以名称相同认定配对")
            return
        if not matched:
            gaps.append(f"过程流程图{where}“{' '.join((name + ' ' + spec).split())}”（特性编号栏图形符号：{meaning}）")
            return
        if not any(str(row.cells.get("CP特殊特性") or "").strip() for row in matched):
            differ.append(f"过程流程图{where}“{' '.join(name.split())}”标有图形符号（{meaning}），控制计划{read.at(matched[0], 'CP特殊特性')}特殊特性栏为空")
        else:
            opened.append(f"过程流程图{where}“{' '.join(name.split())}”的图形符号（{meaning}）与控制计划标识“{matched[0].cells.get('CP特殊特性')}”是否一致，检查程序不能比较图形，需人工核对")

    flow = found[_PFD]
    flow_pdf = str(flow.file_url).lower().endswith(".pdf")
    with read.reading(flow, flowchart_counterpart.PDF_SPECS, tuple(sheet.canonical_name for sheet in flowchart_counterpart.DOCUMENT[0])):
        for sheet in read.counterpart_sheets(scope, "U08流程图", "过程流程图"):
            section = read.section(sheet, "U08流程区")
            if scope.optional_column(section.resolved, "U08流程特殊特性") is None:
                symbols = read.symbol_marks(flow, sheet, section)
                if not symbols:
                    opened.append(f"过程流程图“{sheet.title}”没有可读的特性符号列（特性标识可能是图形），检查程序未能确认其中被标识的特性")
                    continue
                columns = {column: section.column(column).header_col for column in ("U08流程产品特性", "U08流程过程特性") if scope.optional_column(section.resolved, column) is not None}
                for row_index, meanings in sorted(symbols.items()):
                    for meaning in dict.fromkeys(meanings):
                        if meaning is None:
                            opened.append(f"过程流程图第{row_index}行特性编号栏的图形符号在图中没有图例说明，检查程序不能确定其含义")
                            continue
                        if "特性" not in meaning:
                            continue
                        wanted = ["U08流程过程特性"] if "过程特性" in meaning else ["U08流程产品特性"] if "产品特性" in meaning else list(columns)
                        for name in wanted:
                            value = str(sheet.ws.cell(row_index, columns[name]).value or "").strip() if name in columns else ""
                            value = _without_documents(value)
                            if value:
                                read.cite(sheet, row_index, columns[name])
                                pair_symbol(f"第{row_index}行", value, _tolerance(value), meaning)
                continue
            flow_rows = list(section.rows("U08过程描述", optional=("U08流程特殊特性", "U08流程产品特性", "U08流程过程特性")))
            if flow_pdf:
                wanted = [section.column(name).header_col for name in ("U08流程产品特性", "U08流程过程特性") if scope.optional_column(section.resolved, name) is not None]
                read.prefetch(flow, [place for row in flow_rows for place in read.pictured(flow, flowchart_counterpart, sheet, row.row_index, wanted, locate=True) or []])
            for row in flow_rows:
                names = [name for name in ("U08流程产品特性", "U08流程过程特性") if name in row.columns]
                if flow_pdf:
                    # A PDF chart may draw its characteristics as dimension pictures whose frame number is their mark.
                    for col in names:
                        drawn = read.pictured(flow, flowchart_counterpart, sheet, row.row_index, [row.columns[col].header_col])
                        if drawn is None:
                            opened.append("PDF版过程流程图的单元格未能在原件页面上定位，其中图片形式的特性未能读取")
                            continue
                        native = _without_documents(str(row.value(col) or "").strip())
                        for dimension, key, frame, picture_name in drawn:
                            if frame or not key:
                                # With several drawings in one cell, do not assign the same nearby caption to all.
                                named = native if native and len(drawn) == 1 else picture_name if not native else None
                                pair_dimension("过程流程图", f"第{row.row_index}行", dimension, key, frame, named)
                mark = str(row.value("U08流程特殊特性") or "").strip() if "U08流程特殊特性" in row.columns else ""
                if compact(mark) in _PLACEHOLDERS:
                    continue
                # In a PDF, a symbol cell holds a short code; longer text there is a neighbouring cell's words.
                if flow_pdf and (len(mark) > 8 or re.search(r"[一-鿿]{3,}", mark)):
                    continue
                for name in names:
                    value = _without_documents(str(row.value(name) or "").strip())
                    if value:
                        read.cite(sheet, row.row_index, row.columns[name].header_col)
                        pair("过程流程图", f"第{row.row_index}行", value, _tolerance(value), mark, row.value("U08过程描述"))
    operations = [name for name in read.operations(scope) if len(name) >= 2]

    def is_operation(name):
        key = _key(name)
        return bool(key) and any(key == operation or (len(key) >= 4 and (key in operation or operation in key)) for operation in operations)

    fmea = found[_PFMEA]
    fmea_pdf = str(fmea.file_url).lower().endswith(".pdf")
    with read.reading(fmea, pfmea_counterpart.PDF_SPECS, tuple(sheet.canonical_name for sheet in pfmea_counterpart.DOCUMENT[0])):
        for sheet in read.counterpart_sheets(scope, "U08PFMEA", "PFMEA"):
            section = read.section(sheet, "U08PFMEA区")
            column = section.column("U08PFMEA工序")
            _height, width = sheet_extent(sheet)
            classes = section.column("U08PFMEA分类").header_col
            classified = [row for row in section.rows("U08PFMEA分类") if compact(str(row.value("U08PFMEA分类") or "").strip()) not in _PLACEHOLDERS]
            if fmea_pdf:
                read.prefetch(fmea, [place for row in classified for place in read.pictured(fmea, pfmea_counterpart, sheet, row.row_index, range(column.header_col, classes), locate=True) or []])
            for row in classified:
                mark = str(row.value("U08PFMEA分类") or "").strip()
                name = str(sheet.cell(row.row_index, column.header_col).value() or "").strip()
                if fmea_pdf:
                    drawn = read.pictured(fmea, pfmea_counterpart, sheet, row.row_index, range(column.header_col, classes))
                    if drawn:
                        for dimension, key, _frame, picture_name in drawn:
                            native = name if name and not is_operation(name) and len(drawn) == 1 else ""
                            pair_dimension("PFMEA", f"第{row.row_index}行", dimension, key, mark, native or picture_name)
                        continue
                if fmea_pdf and is_operation(name):
                    # V040 writes the operation in 项目/功能 and has no characteristic column: an operation is no characteristic.
                    opened.append(f"PFMEA第{row.row_index}行分类“{mark}”所在行的项目/功能栏只写了工序名“{' '.join(name.split())[:20]}”，该表没有产品/过程特性列，检查程序未能确定被标识的特性")
                    continue
                # The tolerance is written next to the characteristic (776/A40: the cell right of it), else inside it.
                right = str(sheet.cell(row.row_index, column.header_col + 1).value() or "").strip() if column.header_col + 1 <= width else ""
                spec = right if _spec_like(right) else _tolerance(name)
                read.cite(sheet, row.row_index, column.header_col)
                pair("PFMEA", f"第{row.row_index}行", name, spec, mark)
    if _PGQP1 in found:
        for name, spec, where in read.important(scope, found[_PGQP1]):
            pair("PGQP1", read.facts.named(where), name, spec, None)
    note = f"（{'；'.join(notes)}）" if notes else ""
    if gaps or differ:
        parts = []
        if gaps:
            parts.append(f"以下特性按“特性名＋公差值”在控制计划产品、过程、规格/公差列中配对不上：{'、'.join(gaps[:15])}{'等' if len(gaps) > 15 else ''}")
        if differ:
            parts.append(f"以下特性配对成功但特殊特性标识不一致：{'、'.join(differ[:10])}{'等' if len(differ) > 10 else ''}")
        if opened:
            parts.append("另" + "；".join(dict.fromkeys(opened)) + "，需人工复核")
        return Verdict("NG", "；".join(parts) + note + "。", None)
    if opened:
        return unable("；".join(dict.fromkeys(opened)) + f"{note}，需人工复核。", None)
    return Verdict("PASS", f"过程流程图、PFMEA{'、PGQP1' if _PGQP1 in found else ''}的被标识特性都按“特性名＋公差值”在控制计划中配对成功且标识一致{note}。", None)


@clause("CP:9", title="PGQP1尺寸类特性出货检验覆盖", formats=FORMATS, read=read_plan)
def clause_9(read: PlanFacts) -> Verdict:
    scope = read.scope
    plan, why = read.plan_only(scope)
    if plan is None:
        return Verdict("NG", why + "，请补充后复审。", None)
    dimensions = [(name, spec, where) for name, spec, where in read.important(scope, plan) if _dimension(f"{name} {spec}")]
    if not dimensions:
        return unable("PGQP1重要特性清单中没有读出尺寸类特性，不能按空范围通过，需人工复核。", None)
    rows = read.plan(scope)

    def outgoing_(name):
        return any(word in compact(name) for word in ("出货检验", "outgoinginspection"))

    outgoing = [row for row in rows if outgoing_(row.operation)]
    if not outgoing:
        return unable("控制计划中未找到出货检验工序，尚不能核对PGQP1尺寸是否在出货检验中，需人工复核。", None)
    between = [row for row in rows if any(outgoing_(name) for name in row.candidates)]
    absent: list[str] = []
    differ: list[str] = []
    open_: list[str] = []
    for name, spec, where in dimensions:
        # One row carries the item: its name and its specification are not gathered from different rows.
        if read.pairs(outgoing, name, spec):
            continue
        if read.pairs(between, name, spec):
            open_.append(f"“{name} {spec}”")
            continue
        named = [row for row in outgoing if any(_name_key(name) and _name_key(name) == _name_key(row.cells.get(column, "")) for column in ("CP产品特性", "CP过程特性"))]
        (differ if named else absent).append(f"{read.facts.named(where)}“{name} {spec}”")
    if absent:
        extra = f"；另{len(differ)}项名称出现但同一行的规格写法与PGQP1不同：{'、'.join(differ[:5])}" if differ else ""
        listed = "、".join(absent[:15]) + ("等" if len(absent) > 15 else "")
        return Verdict("NG", f"PGQP1共{len(dimensions)}项尺寸类特性，其中{len(absent)}项未在控制计划出货检验工序（{read.at(outgoing[0], '工序名称')}起）的同一行出现：{listed}{extra}。", None)
    if differ or open_:
        text = []
        if differ:
            text.append(f"{len(differ)}项名称在出货检验工序出现但同一行规格写法与PGQP1不同：{'、'.join(differ[:8])}")
        if open_:
            text.append(f"{'、'.join(open_[:8])}只出现在出货检验与相邻工序之间、原件没有分隔线的行")
        return unable("；".join(text) + "，需人工复核。", None)
    return Verdict("PASS", f"PGQP1全部{len(dimensions)}项尺寸类特性都在控制计划出货检验工序的同一行出现。", None)


@clause("CP:10", title="按PGQP1产品审核项目逐行核对实际定义的型式试验", formats=FORMATS, read=read_plan)
def clause_10(read: PlanFacts) -> Verdict:
    scope = read.scope
    plan, why = read.plan_only(scope)
    if plan is None:
        return Verdict("NG", why + "，请补充后复审。", None)
    required: list[tuple[str, set[str], dict[str, str], str]] = []
    notes: list[str] = []
    unknown: list[str] = []
    audit = read._audit_rows(scope, plan)
    # A bare exact classification used as the sole item defines itself; any descriptive text
    # (including restrictions in either column) is read together instead of relying on keywords.
    readings: list[list[AuditItem] | None] = [None] * len(audit)
    item_kinds: dict[str, Literal["type_test", "annual_material"]] = {"型式试验": "type_test", "年度材质检测": "annual_material"}
    pending = []
    for i, (_, fields) in enumerate(audit):
        if fields.keys() == {"项目"} and (kind := item_kinds.get(_fold(fields["项目"]))):
            readings[i] = [AuditItem(kind=kind, name=fields["项目"], quote=fields["项目"], source="项目", translation=None)]
        else:
            pending.append(i)
    for i, facts in zip(pending, _read_rows("cp_product_audit_item", [audit[i][1] for i in pending], _AUDIT_PROMPT, AuditReading), strict=True):
        readings[i] = facts
    for (where, fields), facts in zip(audit, readings, strict=True):
        if not facts or any(not n.strip() or not any(n in value for value in fields.values()) for f in facts for n in (f.name, *([f.translation] if f.translation is not None else []))):
            unknown.append(f"{where}：未取得能对应原行的所有项目定义")
            continue
        for fact in facts:
            note = f"{where}「{fact.name}」：{fact.quote}"
            if fact.kind in ("type_test", "annual_material"):
                required.append((fact.name, {n for n in (fact.name, fact.translation) if n is not None}, fields, note))
            elif fact.kind in ("other_annual", "unknown"):
                unknown.append(f"{note}（类别未明确）")
            else:
                notes.append(note)
    rows = read.plan(scope) if required else []
    candidates = []
    for row in rows:
        fields = _row_fields(row, _NAMES)
        for i, (name, names, pg, _) in enumerate(required):
            if any(_fold(n) in _fold(v[0]) for n in names for v in fields.values()):
                cells = _row_fields(row, (*_NAMES, "评价测量技术", "CP频率", "CP控制方法"))
                sources = {"PG项目名": name, **{"PG原" + k: v for k, v in pg.items()}, **_text(cells)}
                candidates.append((i, row, cells, sources))
    readings = _read_rows("cp_test_application", [source for _, _, _, source in candidates], _APPLICATION_PROMPT, ApplicationReading)
    covered, undecided = {}, set()
    for (i, row, fields, _), facts in zip(candidates, readings, strict=True):
        name, names, _, _ = required[i]
        if facts is None or any(f.source not in fields or f.name != name or f.kind == "unknown" for f in facts):
            undecided.add(i)
            continue
        if (
            any(f.kind == "test_named" and f.source in _NAMES and any(_fold(n) in _fold(f.quote) for n in names) for f in facts)
            and any(f.kind == "test_instruction" for f in facts)
            and i not in covered
        ):
            for f in facts:
                _, r, c = fields[f.source]
                read.cite(row.sheet, r, c)
            covered[i] = f"控制计划{row.where}：" + "；".join(dict.fromkeys(f.quote for f in facts))
    absent: list[str] = []
    incomplete = len(covered) < len(required) and (not rows or any(not read.plan_column(scope, k) or read.graphic_in_blank(rows, k) for k in _NAMES))
    for i, (_, _, _, note) in enumerate(required):
        if i in covered:
            notes.append(f"{note}；{covered[i]}")
        else:
            (unknown if incomplete or i in undecided else absent).append(f"{note}；未在控制计划指定列读到同一行对应的项目及分析")
    status: VerdictStatus = "NG" if absent else "UNABLE" if unknown else "PASS" if required else "NA"
    prefix = "产品审核表未定义本条范围内的型式试验或年度材质检测：" if status == "NA" else ""
    return Verdict(status, prefix + "；".join(absent + unknown + notes) + "。", None)


@clause("CP:11", title="图纸CPK特殊尺寸在控制计划频次中受SPC管控", formats=FORMATS, read=read_plan)
def clause_11(read: PlanFacts) -> Verdict:
    scope = read.scope
    state, reference, listed = read.drawing_inventory(scope, columns=("name", "specification", "cpk"))
    if state is False:
        return ng(reference, None)
    rows = read.plan(scope)
    if listed and not read.plan_column(scope, "CP规格公差"):
        return unable("未能定位控制计划产品/过程规格/公差列，不能逐项核对图纸。", None)
    failures, unopened, examined = [], [], 0
    for feature in listed:
        label = f"{feature.place}“{feature.name} {feature.specification}”"
        requirement = _fold(feature.cpk)
        if requirement in _NO_CPK:
            continue
        if requirement not in {"是", "yes", "要求", "required", "√", "✓"} and "cpk" not in requirement and not re.fullmatch(r"[≥>]=?\d+(?:\.\d+)?", requirement):
            unopened.append(f"{label}的CPK检验要求“{feature.cpk}”无法确认")
            continue
        if any(word in requirement for word in ("不要求", "无需", "notrequired")):
            continue
        examined += 1

        pairs = matched_rows(read, rows, feature)
        if pairs is None:
            unopened.append(f"{label}不能用规格或图号替代独立特性名")
            continue
        if not pairs:
            if read.doc.path.suffix.lower() == ".pdf":
                unopened.append(f"{label}未找到可从控制计划文字直接定位的对应项，图形尺寸仍待核实")
            else:
                failures.append(f"{label}在控制计划没有可定位的对应项")
            continue
        for row in pairs:
            read.at(row, "CP产品特性", "CP过程特性", "CP规格公差")
        if len(pairs) != 1:
            unopened.append(f"{label}在控制计划有多行同名同规格，尚不能唯一确定对应的频率要求")
            continue
        frequency = _fold(read.spanned(pairs[0], "CP频率"))
        spc_terms = ("spc", "控制图", "x-r", "x̄-r", "xbar-r")
        no_spc = any(prefix + term in frequency for prefix in ("无需", "不要求", "无", "不做", "不作", "不实施", "不使用", "不采用") for term in spc_terms)
        if not any(term in frequency for term in spc_terms) or no_spc:
            failures.append(f"{label}对应控制计划{read.at(pairs[0], 'CP频率')}的频率/频次未写SPC管控")
    if failures:
        return ng(f"图纸“{reference}”：" + "；".join(failures[:6]) + "。", None)
    if unopened:
        return unable("；".join(unopened[:6]) + "，须人工复核。", None)
    return ok(f"图纸“{reference}”完整明细中{examined}项有CPK要求的特殊尺寸均有控制计划对应行，其频率/频次写明SPC管控。", None)


@clause("CP:12", title="独立图纸的特殊特性在控制计划按行覆盖", formats=FORMATS, read=read_plan)
def clause_12(read: PlanFacts) -> Verdict:
    scope = read.scope
    state, reference, listed = read.drawing_inventory(scope, columns=("name", "specification"))
    if state is False:
        return ng(reference, None)
    rows = read.plan(scope)
    if listed and not read.plan_column(scope, "CP规格公差"):
        return unable("未能定位控制计划产品/过程规格/公差列，不能逐项核对图纸。", None)
    failures, unopened, examined = [], [], 0
    for feature in listed:
        label = f"{feature.place}“{feature.name} {feature.specification}”"
        examined += 1

        pairs = matched_rows(read, rows, feature)
        if pairs is None:
            unopened.append(f"{label}不能用规格或图号替代独立特性名")
            continue
        if not pairs:
            if read.doc.path.suffix.lower() == ".pdf":
                unopened.append(f"{label}未找到可从控制计划文字直接定位的对应项，图形尺寸仍待核实")
            else:
                failures.append(f"{label}在控制计划没有可定位的对应项")
            continue
        for row in pairs:
            read.at(row, "CP产品特性", "CP过程特性", "CP规格公差")
    if failures:
        return ng(f"图纸“{reference}”：" + "；".join(failures[:6]) + "。", None)
    if unopened:
        return unable("；".join(unopened[:6]) + "，须人工复核。", None)
    return ok(f"图纸“{reference}”完整明细中{examined}项特殊特性均在控制计划同一对应行写明。", None)


@clause("CP:13", title="PGQP1特性样本容量与抽样频率", formats=FORMATS, read=read_plan)
def clause_13(read: PlanFacts) -> Verdict:
    scope = read.scope
    if not read.batch_files(_PGQP1):
        return Verdict("NA", "不适用：同批次未提交采购件质量计划（PGQP1），本条无比对对象。", None)
    item, why = read.counterpart(scope, _PGQP1, "采购件质量计划", pgqp1, read.part_number(scope))
    read.supply = None
    if item is None:
        return Verdict("NA", f"不适用：{why}，同批次没有本零件的PGQP1，本条无比对对象。", None)
    with read.reading(item, pgqp1.PDF_SPECS, tuple(sheet.canonical_name for sheet in pgqp1.DOCUMENT[0])):
        if not Table(scope).find_sheets("PGQP1", on_missing=Decision.IGNORE):
            return Verdict("NA", "不适用：同批次采购件质量计划中没有PGQP1表，本条无比对对象。", None)
    specified = [(name, spec, where, text) for name, spec, where, text in read.pgqp1_sampling(scope, item) if any(part is not None and part is not False for part in _sampling(text))]
    if not specified:
        return Verdict("NA", "不适用：PGQP1重要特性清单没有对任何特性规定样本容量或频率，本条无判定对象。", None)
    rows = read.plan(scope)
    columns = {id(row.sheet): read.sample_column(row.sheet) for row in rows if row.sheet is not None}
    unpaired, failed, open_ = [], [], []
    for name, spec, where, text in specified:
        label = f"{read.facts.named(where)}“{' '.join((name + ' ' + spec).split())}”（PGQP1：{' '.join(text.split())}）"
        matched = read.pairs(rows, name, spec)
        if not matched:
            unpaired.append(label)
            continue
        full_required, minimum, _cavity, maximum_hours, required_unit = _sampling(text)
        verdicts: list[tuple[bool | None, list[str], str]] = []
        for row in matched:
            column = columns.get(id(row.sheet))
            size_text = str(row.sheet.cell(row.row, column).value() or "").strip() if column is not None else ""
            freq_text = read.spanned(row, "CP频率")
            source = read.at(row, "CP频率")
            # Full inspection is at least as strict as any finite sampling requirement.
            if _sampling(f"{size_text} {freq_text}")[0]:
                verdicts.append((True, [], source))
                continue
            constraints: list[tuple[bool | None, str]] = []
            if full_required:
                constraints.append((False, "PGQP1要求100%检验，控制计划不是全检"))
            elif minimum is not None:
                _, quantity, per_cavity, _, _ = _sampling(size_text)
                if column is None or compact(size_text) in _PLACEHOLDERS:
                    constraints.append((False, "样本容量缺失"))
                elif quantity is None:
                    constraints.append((None, f"样本容量“{' '.join(size_text.split())}”读不出件数"))
                elif quantity < minimum and per_cavity:
                    constraints.append((None, f"样本容量“{' '.join(size_text.split())}”按腔计，腔数未知"))
                else:
                    constraints.append((quantity >= minimum, f"样本容量{quantity}小于PGQP1的{minimum}"))
            if maximum_hours is not None or required_unit is not None:
                _, _, _, hours, unit = _sampling(freq_text)
                if compact(freq_text) in _PLACEHOLDERS:
                    constraints.append((False, "频率缺失"))
                elif maximum_hours is not None and hours is not None:
                    constraints.append((hours <= maximum_hours, f"频率每{hours:g}小时一次，稀于PGQP1的每{maximum_hours:g}小时一次"))
                elif maximum_hours is None and unit is not None and unit == required_unit:
                    constraints.append((True, ""))
                else:
                    constraints.append((None, f"频率“{' '.join(freq_text.split())}”与PGQP1的写法单位不同，检查程序不能比较疏密"))
            verdicts.append((all_of(outcome for outcome, _reason in constraints), [reason for outcome, reason in constraints if outcome is not True], source))
        enough = any_of(state for state, _why, _where in verdicts)
        if enough is True:
            continue
        if enough is False:
            failed.append(label + "：" + "；".join(f"{where_row}{'、'.join(why)}" for _state, why, where_row in verdicts[:3]))
        else:
            open_.append(label + "：" + "；".join(f"{where_row}{'、'.join(why)}" for state, why, where_row in verdicts if state is None))
    if unpaired or failed:
        parts = []
        if unpaired:
            parts.append(f"{len(unpaired)}项按“特性名＋公差值”在控制计划中配对不上（按缺项判）：{'、'.join(unpaired[:10])}{'等' if len(unpaired) > 10 else ''}")
        if failed:
            parts.append(f"{len(failed)}项控制计划的样本容量或频率不及PGQP1：{'、'.join(failed[:8])}{'等' if len(failed) > 8 else ''}")
        if open_:
            parts.append(f"另{len(open_)}项检查程序不能比较，需人工复核：{'、'.join(open_[:3])}")
        return Verdict("NG", f"PGQP1规定样本容量或频率的特性共{len(specified)}项，" + "；".join(parts) + "。", None)
    if open_:
        return unable(f"PGQP1规定样本容量或频率的特性共{len(specified)}项，其中{len(open_)}项检查程序不能比较：{'、'.join(open_[:5])}，需人工复核。", None)
    return Verdict("PASS", f"PGQP1规定样本容量或频率的{len(specified)}项特性，控制计划对应行的样本容量与频率都等于或严于PGQP1。", None)
