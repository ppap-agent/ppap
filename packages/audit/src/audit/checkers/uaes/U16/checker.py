"""Clause declarations; the field names, thresholds and exception policies belong to the rule that uses them."""

from __future__ import annotations

import re

from audit.checker_lib.uaes.process_flow import (
    _CHARACTERISTIC_MARK,
    _DECLARATIONS,
    _INTEGRATED,
    _LEGEND_WORDS,
    _SPECIAL_COLUMN,
    CROP_PROMPT,
    CROP_SCHEMA,
    FORMATS,
    NATIVE_PAGES,
    NODES,
    STAMP_PROMPT,
    STAMP_SCHEMA,
    TABLES,
    Chart,
    DrawingRead,
    _text,
)
from audit.checker_lib.uaes.resources import flowchart as flow_resources
from audit.checker_lib.uaes.tables import sheet_extent
from audit.checker_lib.uaes.visual import controlled_stamp, read_visual_fields
from audit.clauses import Verdict, clause, ng, ok
from audit.engine.rule_engine import Decision, GuardStop, Sheet, Table
from audit.engine.rule_engine.context import unable as incomplete
from audit.tools.compare import all_of, any_of, compact, same_unique
from audit.tools.rules import require
from audit.tools.visual import is_present


@clause("PFD:1", title="关键工序标记、特性符号与图例", formats=FORMATS, read=TABLES)
def require_marks_and_legend(read: Chart) -> Verdict:
    ctx = read.scope
    if read.unread_pages():
        raise incomplete("流程图含扫描页，全图关键标识未能核实，未对扫描页作图像识读。")
    chart = read.chart(ctx)
    marked = None if chart is None else chart.key_operation()
    if marked is False:
        return ng(f"过程流程图“{chart.sheet.title}”全部工序没有关键工序标记（K、★、◆、加粗、底色或虚框均未使用），第1项不满足。", None)
    cells = [] if chart is None else read.cells(ctx)
    symbols = sorted({match.group(0) for _sheet, _row, _column, text in cells for match in _CHARACTERISTIC_MARK.finditer(text)})
    if chart is not None:
        # The special characteristic column: wholly blank while the batch's drawing or control plan has special characteristics.
        header = chart.header
        _rows, columns = sheet_extent(chart.sheet)
        special = [column for column in range(1, columns + 1) if any(word in compact(chart.text(header, column)) for word in map(compact, _SPECIAL_COLUMN))]
        if special and not any(chart.text(row, column) for column in special for row in chart.operation_rows()):
            counterparts = [kind for kind in ("控制计划", "图纸", "产品图纸") if read.batch_files(kind)]
            if counterparts:
                raise incomplete(f"过程流程图特殊特性列整列空白；同批次有{'、'.join(counterparts)}，检查程序尚未读取其中是否确有特殊特性（若有即按漏标判不通过），需人工复核。")
    legend_cells = [
        (sheet, row, column, text)
        for sheet, row, column, text in cells
        if any(symbol in text for symbol in symbols) and _LEGEND_WORDS.search(text.replace(next((s for s in symbols if s in text), ""), ""))
    ]
    key_legend = [text for _sheet, _row, _column, text in cells if re.search(r"(?<![A-Za-z])K\d*(?![A-Za-z])|[★◆]", text) and _LEGEND_WORDS.search(text)]
    # Ask for missing observations only. Until both kinds of legend are identified, read the
    # characteristic and legend together so that a graphic cannot validate an unrelated legend.
    have_characteristic_and_legend = all_of((bool(symbols), bool(legend_cells), bool(key_legend))) is True
    facts = {"key_operation": marked, "characteristic_marks": have_characteristic_and_legend, "legend": have_characteristic_and_legend}
    if all_of(facts.values()) is not True:
        fields = {name: text for name, text in read.KEY_MARKS.items() if facts[name] is not True}
        return visual_requirements(read, fields, "关键工序、特性标记和标记定义", unreadable=None)
    sheet, row, column, text = legend_cells[0]
    read.cite(sheet, row, column)
    return ok(f"工序有关键工序标记；特性列有符号{'、'.join(symbols)}；图例/注释“{text[:60]}”说明了标识含义。", None)


@clause("PFD:2", title="图形符号规范性", formats=FORMATS, read=TABLES)
def compare_symbols(read: Chart) -> Verdict:
    ctx = read.scope
    if read.unread_pages():
        raise incomplete("流程图有扫描页，不能从其余页面认定全图符号及检验活动，未对扫描页作图像识读。")
    chart = read.chart(ctx)
    if chart is None:
        # A symbol-level observation does not establish the existence of an inspection or a three-document match.
        texts = " ".join(txt for _n, txt in read.page_text())
        fields = dict(read.SYMBOL_FIELDS)
        if _INTEGRATED.search(texts):
            fields.pop("inspection_shapes")
        observation = visual_requirements(read, fields, "原件活动符号、图例与一致性", unreadable=None)
        status, basis = observation.status, observation.reason
        if status == "PASS":
            raise incomplete(basis + "；未能将检验或集成测试活动定位到具体工序行，并区分图例与实际符号，需人工复核。")
        return Verdict(status, basis + "（取证方式：原件图像目视识读，请人工复核。）", None)

    links: list[str] = []
    gaps: list[str] = []
    labelled = []
    for op in chart.operations:
        where = f"“{chart.sheet.title}”第{op.rows[0]}行，工序{op.step}“{_text(op.description)}”"
        if op.symbols:
            labelled.append((op, where))
            continue
        read.cite(chart.sheet, op.rows[0], chart.operation)
        if not op.unread_lane:
            return ng(f"{where}没有过程分类符号（单元格及图形解析，请人工复核）。", None)
        gaps.append(f"{where}符号列有未读图形")

    legend = chart.legend()
    activity = flow_resources
    inspections = {symbol for symbol, name in legend.items() if re.search(activity.INSPECTION_NAME, name, re.I)}
    processing = {symbol for symbol, name in legend.items() if re.search(r"加工|制造|操作|process|manufactur|operation", name, re.I)}
    inspected = False
    integrated = []
    for op, where in labelled:
        if not legend:
            if chart.has_pictures():
                raise incomplete("单元格中未定位图例，图片或图形仍未辨识，需人工复核。")
            return ng("全图没有符号图例（单元格及图形解析，请人工复核）。", None)
        undefined = set(op.symbols) - legend.keys()
        if undefined:
            return ng(f"{where}使用图例未定义的符号{'、'.join(sorted(undefined))}（单元格及图形解析，请人工复核）。", None)
        is_integrated = bool(_INTEGRATED.search(op.description))
        if not (is_integrated or re.search(activity.INSPECTION_ACTIVITY, op.description, re.I)):
            continue
        inspected = True
        if is_integrated and processing.intersection(op.symbols):
            integrated.append((op, where))
        elif not inspections.intersection(op.symbols):
            if op.unread_lane or is_integrated or len(inspections) > 1:
                gaps.append(f"{where}的加工/检验归类或符号未核实")
            else:
                read.cite(chart.sheet, op.rows[0], chart.operation)
                return ng(f"{where}未用图例中的检验符号（实际{'、'.join(op.symbols)}；单元格及图形解析，请人工复核）。", None)
    for col, name in chart.typed_lanes().items():
        used = {symbol for op in chart.operations for lane, symbol in op.marks if lane == col}
        if len(used) > 1:
            return ng(f"“{chart.sheet.title}”的“{name}”活动列符号混用：{'、'.join(sorted(used))}（单元格及图形解析，请人工复核）。", None)
    # These links can justify an exception for this integrated station only. Read them
    # after inspecting every local station, so their availability cannot erase a proved defect elsewhere.
    for op, where in integrated:
        read.cite(chart.sheet, op.rows[0], chart.operation)
        complete, notes = match_related_rows(
            read,
            ctx,
            op,
            {compact(item.step) for item in chart.operations},
            read.station_part(chart.sheet, chart.header),
            read.station_target(chart, op),
            (("潜在过程失效模式及后果分析", "PFMEA", False), ("控制计划", "控制计划", True)),
        )
        (links if complete else gaps).append(f"{where}：{notes}")
    return require(
        all_of((True if inspected else None, None if gaps else True)),
        passed="工序符号均有图例定义，各活动列符号一致，检验活动已核对。" + "；".join(links) + "（单元格及图形解析，请人工复核。）",
        failed="已核实活动符号不符合原件图例。",
        unknown="；".join(gaps[:5]) + "；未据此判不通过，请人工复核。" if gaps else "全图未定位检验类活动，是否应设检验工序属工程有效性判断，请客户确认。",
    )


@clause("PFD:3", title="受控章", formats=FORMATS, read=NATIVE_PAGES)
def require_imprint(read: Chart) -> Verdict:
    ctx = read.scope
    from audit.checker_lib.uaes.flowchart import carries_pictures

    path = str(read.doc.path)
    if path.lower().endswith(".pdf"):
        mark = read.regions((STAMP_PROMPT, STAMP_SCHEMA), (CROP_PROMPT, CROP_SCHEMA), present="seal_present", label="受控章", fact="controlled_stamp")
        return check_located_text(
            read,
            mark,
            accepted=lambda text: bool(re.search(r"受控|\bcontrolled\b", text, re.I)) and not re.search(r"非受控|不受控|未受控|not\s+controlled|uncontrolled", text, re.I),
        )
    try:
        pictures = carries_pictures(path)
    except Exception:
        pictures = True
    # A stamp is a picture or the words "受控"; a spreadsheet with neither has none.
    if not pictures and not read.mentions_controlled(ctx):
        return ng("原件没有任何图片（媒体、图片库或页眉页脚中均无），单元格中也没有“受控”字样，过程流程图没有受控章。", None)
    # U16:3: "如果无法辨识则不通过，但判定依据需提醒用户进行人工复核".
    return controlled_stamp(read.doc, read.target, read.facts.reads, unreadable_fails=False)


@clause("PFD:4", title="四类核心控制节点", formats=FORMATS, read=TABLES)
def cover_groups(read: Chart) -> Verdict:
    ctx = read.scope
    pdf = str(read.doc.path).lower().endswith(".pdf")
    if pdf and read.unread_pages():
        raise incomplete("流程图含扫描页，未从扫描页核取控制节点或书面说明；请人工复核。")
    # Four existential node classes may be proved on different flow sheets. Do not require a unique chart.
    places, cells_at, lines_at = [], {}, {}
    for sheet in Table(ctx).find_sheets("过程流程图", on_missing=Decision.IGNORE) if ctx.workbook is not None else []:
        try:
            section = sheet.section("流程区")
            column = section.column("过程描述").header_col
        except GuardStop as stop:
            if stop.decision != Decision.UNABLE:
                raise
            continue
        for row in section.rows("工序号", "过程描述"):
            step, desc = _text(row.value("工序号")), _text(row.value("过程描述"))
            if not desc or not re.fullmatch(r"[\d.\s/、,，-]+", step):
                continue
            loc = f"“{sheet.title}”第{row.row_index}行，工序{step}"
            cells_at[loc] = sheet, row.row_index, column
            places.append((loc, desc, True))
    for sheet, row, col, text in read.cells(ctx):  # type: ignore[assignment]
        loc = f"“{sheet.title}”第{row}行第{col}列"
        cells_at[loc] = sheet, row, col  # type: ignore[assignment]
        # Only specific written declarations or disposition instructions outside confirmed operation-name cells.
        places.append((loc, text, False))
    if pdf:
        for line_number, (page, line, region) in enumerate(read.page_lines(), start=1):
            text = _text(line)
            if text and not any(sym in text for sym in flow_resources.SYMBOLS) and not re.search(r"[《》]|instruction|作业指导", text, re.I):
                loc = f"第{page}页（文本行{line_number}）"
                places.append((loc, text, False))
                lines_at[loc] = (region, line)
    for loc, annotation, source, explicit_node in read.node_annotations(ctx):
        cells_at[loc] = source
        places.append((loc, annotation, explicit_node))
    if not places:
        raise incomplete("过程流程图未能读出任何工序或文字，需人工复核。")
    witnessed: dict[str, str] = {}
    for node, pattern in NODES.items():
        for loc, raw, operation in places:
            for phrase in re.split(r"[；;。]", raw):
                if not phrase or re.search(r"是否|如需|例如|图例|示例|禁止|不得|返工率|报废率|偏差率|\?", phrase):
                    continue
                written_exception = bool(re.search(_DECLARATIONS[node], phrase))
                actual_node = (
                    bool(re.search(pattern, phrase, re.I))
                    and not re.search(r"不设|无需|不(?:需|进行|涉及)|未设|无独立", phrase)
                    and (read.disposition_node(phrase, operation) if node == "异常处理" else operation)
                )
                if not (written_exception or actual_node):
                    continue
                via = "按书面说明" if written_exception else ""
                witnessed[node] = f"{node}{via}（{loc}）“{phrase[:90]}”"
                if loc in cells_at:
                    read.cite(*cells_at[loc])
                elif loc in lines_at:
                    read.facts.reads.record(*lines_at[loc])
                break
            if node in witnessed:
                break

    missing = [node for node in NODES if node not in witnessed]
    drawings = read.inspect_drawings(ctx, locate_arrow=missing == ["异常处理"]) if missing else DrawingRead()
    if missing == ["异常处理"] and drawings.witness:
        witnessed["异常处理"] = "异常处理" + drawings.witness
        missing.clear()
    # Each category requires a witness somewhere. Only full coverage can turn
    # a missing witness into confirmed absence; otherwise the category is open.
    coverage = all_of(True if node in witnessed else False if drawings.reviewed_scope else None for node in NODES)
    leads = [f"{loc}“{raw[:65]}”" for loc, raw, _ in sorted(places, key=lambda entry: not entry[0].startswith("第")) if re.search(r"分选|sorting", raw, re.I)]
    clue = f"；原件有{leads[0]}，未从该表述确认异常去向" if "异常处理" in missing and leads else ""
    looked = "（原图目视识读，请对照原件核实）" if drawings.visual else ""
    seen = "；".join(witnessed.values())
    absent = "、".join(missing)
    return require(
        coverage,
        passed="四类节点分别有下列工序、标注或书面说明：" + seen + "。",
        failed=f"{drawings.reviewed_scope}，未见{absent}的对应工序、标注或书面说明{looked}。",
        unknown=f"{seen}；尚未取得{absent}的对应工序、标注或书面说明{clue}。不以关键词未命中认定节点缺失，请工程复核。",
    )


def visual_requirements(read: Chart, fields: dict[str, str], description: str, *, unreadable) -> Verdict:
    """Use only located observations. Evidence unavailability is not a negative answer."""
    reading, error = read_visual_fields(read.target, fields, native=False)
    read.facts.reads.include(reading.sources)
    if error:
        return error
    states = {key: is_present(reading.state(key), unreadable=unreadable) for key in fields}
    return require(
        all_of(states.values()),
        passed="已从完整原件核实：" + description,
        failed="原件确认不满足：" + "；".join(fields[key] for key, yes in states.items() if yes is False),
        unknown=description + "尚未全部核实，需人工确认原件。",
    )


def check_located_text(read: Chart, pages, *, accepted) -> Verdict:
    """A page looked at whole is "not found" when the reading saw no imprint there, even if it could not vouch for
    every corner: the product owner decided (2026-11-24) that a completely read original without the stamp fails."""
    unknown, unclear, negatives = [], [], []
    positive: str | None = None
    for n, whole, crop, locator, gap in pages:
        if gap:
            unknown.append(gap)
            continue
        controlled = whole.get("controlled_stamp")
        if whole.get("seal_present") is False and controlled is not True and whole.get("bbox") in ([], None):
            negatives.append(n)
            read.facts.reads.record(locator, "整页未见印迹", visual=True)
            continue
        if crop is None:
            unknown.append(f"第{n}页未能定位或确认印迹")
            continue
        text = _text(crop.get("text"))
        matches = accepted(text)
        if crop.get("seal_present") is True:
            if all_of((controlled is True, crop.get("legible") is True, matches)) is True:
                read.facts.reads.record(locator, text, visual=True)
                positive = f"原件第{n}页的印迹内可读“{text[:80]}”（全页定位后读印迹局部，请对照原件核实）。"
                break  # One located imprint suffices; do not render later pages merely to repeat the witness.

            if controlled is None and crop.get("legible") is False and not matches:
                read.facts.reads.record(locator, "疑似印章图形，章内受控标识不可辨", visual=True)
                unclear.append(n)
                continue
            if controlled is False and crop.get("legible") is True and text and not matches:
                read.facts.reads.record(locator, text, visual=True)
                negatives.append(n)
                continue
        unknown.append(f"第{n}页整页与局部读数未能共同确认印迹性质")
    seen = any_of([True] if positive else [None] * len(unknown) + [False] * (len(negatives) + len(unclear)))
    detail = "；".join(unknown[:6])
    prior = f"另有第{'、'.join(map(str, unclear))}页疑似印迹不可辨；" if unclear else ""
    return require(
        seen,
        passed=positive or "",
        failed=(
            f"第{'、'.join(map(str, unclear))}页已定位疑似印章并核对局部，章内文字或受控标识无法辨认，请人工复核。"
            if unclear
            else f"已逐页查看原件全部{len(negatives)}页，未见受控章（原件图像目视识读，请对照原件核实）。"
        ),
        unknown=f"{prior}{detail}；不能据此认定整份没有受控章，需人工复核。" if unknown else "没有取得可核实的页面观察，需人工复核。",
    )


def match_related_rows(read: Chart, ctx, op, flow_steps, flow_part, flow_object: str, requirements) -> tuple[bool, str]:
    """The exception is positive only: retain all three spellings and CP fields, never guess equivalence or missing-file policy."""
    facts, checks = [], [bool(compact(op.step))]
    for key, label, require_parameters in requirements:
        files = read.batch_files(key)
        if len(files) != 1:
            facts.append(f"{label}{'同批未提交' if not files else '同批有多份，对端不唯一'}")
            checks.append(False)
            continue
        source = files[0]
        if not str(source.file_url).lower().endswith((".xlsx", ".xlsm", ".xls")):
            facts.append(f"{label}的原件表格尚未能按栏定位")
            checks.append(False)
            continue
        # Only workbooks reach this path: their exact frozen version is checked by reading().
        with read.reading(source, flow_resources.PDF_SPECS):
            matches = []
            for ws in ctx.workbook.worksheets if ctx.workbook else ():
                matches.extend(read.station_rows(Sheet(ctx, ws), label, op.step, flow_steps))
            names = {read.station_name_key(name) for name, *_ in matches}
            if not matches:
                facts.append(f"{label}未定位到同号工序的表格行")
                checks.append(False)
                continue
            source_name = read.station_name_key(op.description)
            same_name = bool(source_name) and same_unique([source_name], names, key=lambda value: value) is True
            same_object = all(read.station_target_matches(_text(op.description), name, flow_object, target) for name, _, _, _, _, _, target, _ in matches)
            has_control = not require_parameters or any(proof and method for _, _p, method, proof, _, _part, _target, _mode in matches)
            different_parts = {part for _, _, _, _, _, part, _, _ in matches if part and flow_part and part != flow_part}
            if different_parts:
                facts.append(f"流程图零件号{flow_part}，{label}零件号{'、'.join(sorted(different_parts))}，来源不一致")
            checks.extend((same_name, same_object, has_control, not different_parts))
            for name, param, method, _proof, loc, _part, target, mode in matches[:3]:
                detail = f"{label}{loc}同号，工序名“{name or '空白'}”"
                if not name and mode:
                    detail += f"，失效模式栏见“{mode}”（辅助证据，不替代工序名）"
                if target:
                    detail += f"，测试对象“{target}”"
                if require_parameters:
                    detail += f"，测试参数/规格“{param[:90] or '未取到'}”，控制方法“{method[:60] or '未取到'}”"
                facts.append(detail)
    linked = all_of(checks) is True
    return linked, "；".join(facts) + ("；三表号、名完全对应且控制计划已有测试参数和控制方法" if linked else "；未证实三表完全对应及测试控制，不能套用加工符号例外")
