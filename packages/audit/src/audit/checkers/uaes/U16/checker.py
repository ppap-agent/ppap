"""Clause declarations; the field names, thresholds and exception policies belong to the rule that uses them."""

from __future__ import annotations

import re
from dataclasses import replace

from audit.checker_lib.uaes.flowchart import controlled_reference, graphical_mark
from audit.checker_lib.uaes.materials import own_drawings, untyped_drawings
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
    DefinitionRegion,
    DrawingRead,
    _text,
)
from audit.checker_lib.uaes.resources import flowchart as flow_resources
from audit.checker_lib.uaes.tables import sheet_extent
from audit.checker_lib.uaes.visual import controlled_stamp, read_visual_fields
from audit.clauses import Verdict, clause, ng, ok, unable
from audit.engine.rule_engine import Decision, GuardStop, Sheet, Table
from audit.engine.rule_engine.context import unable as incomplete
from audit.tools.compare import all_of, any_of, compact, same_unique
from audit.tools.rules import require, rule_all
from audit.tools.visual import is_present


@clause("PFD:1", title="关键工序标记、特性符号与图例", formats=FORMATS, read=TABLES)
def require_marks_and_legend(read: Chart) -> Verdict:
    ctx = read.scope
    if read.pictured_pages():
        raise incomplete("流程图含扫描页，关键工序标记、特性符号和图例要看原页图形，全图关键标识未能核实，未对扫描页作图像识读。")
    chart = read.chart(ctx)
    marked = None if chart is None else chart.key_operation()
    if marked is False:
        return ng(f"过程流程图“{chart.sheet.title}”全部工序没有关键工序标记（K、★、◆、加粗、底色或虚框均未使用），第1项不满足。", None)
    cells = [] if chart is None else read.cells(ctx)
    symbols: set[str] = set()
    legend_scope = []
    others = ""
    if chart is not None:
        # A legend explains a mark; only an operation's own feature cells can show that it was used.
        header = chart.header
        _rows, columns = sheet_extent(chart.sheet)
        roles = (*_SPECIAL_COLUMN, "产品特性", "过程特性", "product characteristic", "process characteristic")
        special = [column for column in range(1, columns + 1) if any(word in compact(chart.text(header, column)) for word in map(compact, roles))]
        op_rows = set(chart.operation_rows())
        for row in sorted(op_rows):
            texts = [chart.text(row, column) for column in special]
            marked_cells = [(column, mark[0]) for column, text in zip(special, texts, strict=True) for mark in _CHARACTERISTIC_MARK.finditer(text)]
            if not marked_cells and any(re.search(r"(?:关键|重要|特殊)特性[:：]|(?:critical|key|special) characteristic[:：]", text, re.I) for text in texts):
                if not chart.pdf and not any(chart.drawings_in((row, col, row, col)) for col in special):
                    for col in special:
                        read.cite(chart.sheet, row, col)
                    return ng(f"“{chart.sheet.title}”第{row}行明确写有关键、重要或特殊特性，实际特性栏未标类别符号；图例不能代替本行标注。", None)
            for column, symbol in marked_cells:
                read.cite(chart.sheet, row, column)
                symbols.add(symbol)
        legend_scope = [entry for entry in cells if entry[0].ws is not chart.sheet.ws or entry[1] not in op_rows]
        if special and not any(chart.text(row, column) for column in special for row in chart.operation_rows()):
            # Only this part's drawings can show that the chart left special characteristics unmarked: the drawing's
            # material number against the chart's part number, a parts list being no drawing (materials.own_drawings).
            # Drawings are found as for PCE:6, comparison files of no recognised type included (materials.untyped_drawings).
            cache: dict = {}
            witness = read.facts.reads.record
            untyped, unresolved = untyped_drawings(read.batch, read.target.audit_id, read_image=read.transcribe, witness=witness, cache=cache)
            peers = [*read.batch_files("图纸", "产品图纸"), *untyped]
            drawings, excluded = own_drawings(peers, str(read.doc.path), read_image=read.transcribe, witness=witness, version=read.doc.file_version_id, cache=cache)
            others = f"同批{'；'.join(excluded)}，不据以核对特殊特性列是否漏标。" if excluded else ""
            counterparts = [kind for kind, found in (("控制计划", read.batch_files("控制计划")), ("图纸", drawings)) if found]
            if not counterparts and unresolved:
                raise incomplete(f"过程流程图特殊特性列整列空白；同批有未识别类型的原件，尚不能排除其中有本零件的图纸：{'、'.join(unresolved[:4])}，需人工复核。")
            if counterparts:
                raise incomplete(f"过程流程图特殊特性列整列空白；同批次有{'、'.join(counterparts)}，检查程序尚未读取其中是否确有特殊特性（若有即按漏标判不通过），需人工复核。")
    legend_cells = [
        (sheet, row, column, text)
        for sheet, row, column, text in legend_scope
        if any(symbol in text for symbol in symbols) and _LEGEND_WORDS.search(text.replace(next((s for s in symbols if s in text), ""), ""))
    ]
    key_legend = [text for _sheet, _row, _column, text in legend_scope if re.search(r"(?<![A-Za-z])K\d*(?![A-Za-z])|[★◆]", text) and _LEGEND_WORDS.search(text)]
    # Ask for missing observations only. Until both kinds of legend are identified, read the
    # characteristic and legend together so that a graphic cannot validate an unrelated legend.
    have_characteristic_and_legend = all_of((bool(symbols), all(any(symbol in entry[3] for entry in legend_cells) for symbol in symbols), bool(key_legend))) is True
    facts = {"key_operation": marked, "characteristic_marks": have_characteristic_and_legend, "legend": have_characteristic_and_legend}
    if all_of(facts.values()) is not True:
        fields = {name: text for name, text in read.KEY_MARKS.items() if facts[name] is not True}
        found = visual_requirements(read, fields, "关键工序、特性标记和标记定义", unreadable=None)
        return replace(found, reason=found.reason + others) if others and found.status == "PASS" else found
    sheet, row, column, text = legend_cells[0]
    read.cite(sheet, row, column)
    return ok(f"工序有关键工序标记；特性列有符号{'、'.join(sorted(symbols))}；图例/注释“{text[:60]}”说明了标识含义。{others}", None)


@clause("PFD:2", title="图形符号规范性", formats=FORMATS, read=TABLES)
def compare_symbols(read: Chart) -> Verdict:
    ctx = read.scope
    if read.pictured_pages():
        raise incomplete("流程图有扫描页，图形符号要看原页图形，不能从其余页面认定全图符号及检验活动，未对扫描页作图像识读。")
    from audit.checker_lib.uaes.flowchart import FlowChart

    sheets = Table(ctx).find_sheets("过程流程图", on_missing=Decision.IGNORE) if ctx.workbook is not None else []
    if not sheets:
        return compare_page_observations(read) if read.doc.path.suffix.lower() == ".pdf" else unable("未定位含工序号与描述的表格，无法查全符号。", None)
    outcomes: list[Verdict] = []
    charts = []
    names: dict[str, set[str]] = {}
    code_glyphs: dict[str, set[str]] = {}
    for sheet in sheets:
        try:
            chart = FlowChart(ctx, str(read.doc.path), sheet)
            for mark, name in chart.legend().items():
                names.setdefault(mark, set()).add(name)
            for row, col in dict.fromkeys([*chart.legend_locations, *chart.standard_locations]):
                read.cite(sheet, row, col)
            for code, glyph in chart.code_glyphs.items():
                code_glyphs.setdefault(code, set()).add(glyph)
            charts.append(chart)
        except GuardStop as stop:
            if stop.decision != Decision.UNABLE:
                raise
            outcomes.append(unable(stop.message, None))
    conflicts = {key for key, labels in (*names.items(), *code_glyphs.items()) if len(labels) > 1}
    if conflicts:
        outcomes.append(unable(f"同一原件图例对{'、'.join(sorted(conflicts))}有不同定义，不能任意选一种。", None))
    legend = {key: next(iter(labels)) for key, labels in names.items() if key not in conflicts}
    any_inspections = False
    uses: list[tuple[str, str, str]] = []
    incomplete_legend = bool(outcomes)
    controlled_standard = any(chart.standard_locations for chart in charts)
    for chart in charts:
        try:
            observed = native_symbol_requirements(read, chart, legend, code_glyphs, uses, incomplete_legend, controlled_standard)
            outcomes.append(observed)
        except GuardStop as stop:
            if stop.decision != Decision.UNABLE:
                raise
            outcomes.append(unable(stop.message, None))
        any_inspections |= any(_INTEGRATED.search(op.description) or re.search(flow_resources.INSPECTION_ACTIVITY, op.description, re.I) for op in chart.operations)
    outcomes.extend(symbol_consistency(uses))
    if not any_inspections:
        outcomes.append(unable("全图未定位检验类活动，是否应设检验工序须请客户确认。", None))
    result = rule_all(*outcomes)
    if result.status == "UNABLE" and read.doc.path.suffix.lower() == ".pdf":
        # The native table lost drawings or did not locate the source. Compare page-level facts instead.
        return compare_page_observations(read)
    return result


def symbol_consistency(uses: list[tuple[str, str, str]]) -> list[Verdict]:
    """Compare actual activity operands, not merely similar words in the legend."""
    categories: dict[str, set[str]] = {}
    definitions: dict[str, set[tuple[str, str]]] = {}
    for category, definition, glyph in uses:
        # These are unambiguous, single activity labels from the signed clause.
        # Broad, compound or novel headings cannot certify equivalence between steps.
        if category not in {"加工", "移动", "搬运", "存储", "存取", "贮存", "检验", "返工", "返修", "报废", "processing", "transport", "storage", "inspection", "rework", "scrap"}:
            category = ""
        if category:
            categories.setdefault(category, set()).add(glyph)
        definitions.setdefault(definition, set()).add((category, glyph))
    outcomes = [ng(f"实际工序的活动类别同为“{name}”，但使用不同符号：{'、'.join(sorted(marks))}。", None) for name, marks in categories.items() if len(marks) > 1]
    for definition, pairs in definitions.items():
        if len({glyph for _, glyph in pairs}) > 1 and any(not category for category, _ in pairs):
            outcomes.append(unable(f"不同符号的图例都写“{definition}”，但未能从工序本身确认活动类别相同，不能据此判符号混用。", None))
    return outcomes


def compare_page_observations(read: Chart) -> Verdict:
    """Use the independently located legend, then compare individual observed operations in code."""
    native = read.native_symbols()
    pages = []
    # The text layer is the original's own characters: where it binds one glyph to a step or a legend line,
    # it replaces the visual transcription of that glyph.
    for number, (page, where) in enumerate(read.symbol_pages(), start=1):
        steps, written = native.get(number, ({}, {}))
        if page is not None and (steps or written):
            operations = [
                op.model_copy(update={"marks": [steps[op.step]], "form": "glyph"}) if op.step in steps and len({mark for mark in op.marks if graphical_mark(mark)}) <= 1 else op
                for op in page.operations
            ]
            legend_read = page.legend_fully_examined or (bool(written) and all(set(op.marks) <= written.keys() for op in operations if op.form == "glyph"))
            entries = [entry for entry in page.legend if entry.mark not in written]
            entries += [DefinitionRegion(bbox=[0, 0, 1000, 1000], quote=f"{activity} {mark}", mark=mark, glyph=mark, activity=activity) for mark, activity in written.items()]
            page = page.model_copy(update={"operations": operations, "legend": entries, "legend_fully_examined": legend_read})
        pages.append((page, where))
    legend: dict[str, set[tuple[str, str]]] = {}
    controlled = any(controlled_reference(w.quote) for p, _ in pages if p is not None for w in p.standard_references)
    outcomes = []
    for page, where in pages:
        if page is None or not page.operations_fully_examined or not page.legend_fully_examined:
            outcomes.append(unable(f"{where}的工序或图例未核全。", None))
        if page is not None:
            for entry in page.legend:
                legend.setdefault(entry.mark, set()).add((entry.activity.strip(), entry.glyph))
    legend_complete = bool(pages) and all(page is not None and page.legend_fully_examined for page, _ in pages)
    uses: list[tuple[str, str, str]] = []
    stations: list[str] = []
    inspected = False
    for page, where in pages:
        for op in page.operations if page else ():
            loc = f"{where}工序{op.step}“{op.description}”"
            if not op.step or not op.description or not op.marks_fully_examined:
                outcomes.append(unable(f"{loc}的工序身份或分类符号未读全。", None))
                continue
            if op.form == "unknown":
                outcomes.append(unable(f"{loc}分类标记的载体未读清。", None))
                continue
            if op.form == "plain_text" or not op.marks:
                outcomes.append(ng(f"{loc}的分类区域已读全，未标符号。", None))
                continue
            names = set()
            for symbol in op.marks:
                meanings = legend.get(symbol, set())
                if len(meanings) != 1:
                    if not meanings and legend_complete:
                        outcomes.append(ng(f"{loc}标注的“{symbol}”在完整图例内无定义。", None))
                    else:
                        outcomes.append(unable(f"{loc}的“{symbol}”没有唯一可读的图例定义。", None))
                    continue
                name, shape = next(iter(meanings))
                effective = shape or symbol
                # A self-defined graphic, used uniformly with a complete legend, is standardized too; a bare code is not a graphic.
                if not graphical_mark(effective) and not controlled:
                    outcomes.append(unable(f"{loc}未取得自定义编码“{symbol}”对应的图形或供应商受控标准声明。", None))
                names.add(name)
                category = op.activity_label.strip()
                uses.append((category if category in op.quote and len(op.marks) == 1 else "", name, effective))
            is_integrated = bool(_INTEGRATED.search(op.description))
            if is_integrated or re.search(flow_resources.INSPECTION_ACTIVITY, op.description, re.I):
                inspected = True
                if not any(re.search(flow_resources.INSPECTION_NAME, name, re.I) for name in names):
                    if is_integrated and len(names) == len(set(op.marks)) and any(re.search(_PROCESSING, name, re.I) for name in names):
                        # An integrated test station drawn with the processing symbol is not "未用检验符号" (item 4).
                        stations.append(f"{loc}为集成式测试工位，以加工符号表达，不视为未用检验符号；该工位归加工还是检验，建议客户书面确认。")
                    elif is_integrated or not legend_complete or len(names) != len(set(op.marks)):
                        outcomes.append(unable(f"{loc}未核实检验归类或三份文件的工位对应关系。", None))
                    else:
                        outcomes.append(ng(f"{loc}没有使用图例中的检验符号。", None))
    outcomes.extend(symbol_consistency(uses))
    if not inspected:
        outcomes.append(unable("未定位到已知的检验活动，是否应设检验工序须客户确认。", None))
    reminder = "".join(stations) + ("" if controlled else STANDARD_REMINDER)
    if not outcomes:
        return ok(f"已按原页逐工序比较全部分类符号及其图例，检验活动使用检验符号。{reminder}（目视取证，请人工复核。）", None)
    result = rule_all(*outcomes)
    return replace(result, reason=result.reason + reminder) if reminder and result.status != "UNABLE" else result


STANDARD_REMINDER = "提醒：图中符号为本图自定，请在流程图上注明所依据的制图标准。"


_PROCESSING = r"加工|制造|操作|process|manufactur|operation"


def native_symbol_requirements(read, chart, legend, code_glyphs, uses, incomplete_legend, controlled_standard):
    ctx = read.scope
    links: list[str] = []
    gaps: list[str] = []
    labelled = []
    for op in chart.operations:
        where = f"“{chart.sheet.title}”第{op.rows[0]}行，工序{op.step}“{_text(op.description)}”"
        if op.symbols:
            labelled.append((op, where))
            if op.unread_lane:
                gaps.append(f"{where}的符号区域未读全")
            continue
        read.cite(chart.sheet, op.rows[0], chart.operation)
        if not op.unread_lane:
            return ng(f"{where}没有过程分类符号（单元格及图形解析，请人工复核）。", None)
        gaps.append(f"{where}符号列有未读图形")

    # Classification written only in a code column, with no graphic anywhere, is a text list (item 1).
    if (
        labelled
        and all(column in chart.code_columns for op, _ in labelled for column, _ in op.marks)
        and not any(code_glyphs.get(symbol) for op, _ in labelled for symbol in op.symbols)
        and not any(op.unread_lane for op, _ in labelled)
        and not chart.has_pictures()
    ):
        read.cite(chart.sheet, labelled[0][0].rows[0], next(iter(chart.code_columns)))
        return ng("全图只在代码列里写过程分类，没有任何图形符号，属于文字列表，不算标准化图形符号（第1项）。请改用图形符号表示各类活动，并在图例中定义。", None)
    activity = flow_resources
    inspections = {symbol for symbol, name in legend.items() if re.search(activity.INSPECTION_NAME, name, re.I)}
    processing = {symbol for symbol, name in legend.items() if re.search(_PROCESSING, name, re.I)}
    integrated = []
    headings = chart.typed_lanes()
    for op, where in labelled:
        if not legend:
            if incomplete_legend or chart.has_pictures():
                raise incomplete("单元格中未定位图例，图片或图形仍未辨识，需人工复核。")
            return ng("全图没有符号图例（单元格及图形解析，请人工复核）。", None)
        undefined = set(op.symbols) - legend.keys()
        if undefined and (incomplete_legend or chart.has_pictures()):
            gaps.append(f"{where}的符号在已读图例内未定义，但图例未读全")
            continue
        if undefined:
            return ng(f"{where}使用图例未定义的符号{'、'.join(sorted(undefined))}（单元格及图形解析，请人工复核）。", None)
        for column, symbol in op.marks:
            read.cite(chart.sheet, op.rows[0], column)
            glyphs = code_glyphs.get(symbol, {symbol})
            heading = headings.get(column, "").strip()
            if heading:
                read.cite(chart.sheet, chart.header, column)
            uses.extend((heading, legend[symbol].strip(), glyph) for glyph in glyphs)
            # A self-defined graphic, used uniformly with a complete legend, is standardized too; a bare code is not a graphic.
            if any(not graphical_mark(glyph) for glyph in glyphs) and not controlled_standard:
                gaps.append(f"{where}使用代码“{symbol}”，图例中没有对应的图形，尚未定位供应商受控制图标准说明")
        is_integrated = bool(_INTEGRATED.search(op.description))
        if not (is_integrated or re.search(activity.INSPECTION_ACTIVITY, op.description, re.I)):
            continue
        if inspections.intersection(op.symbols):
            continue
        if is_integrated and processing.intersection(op.symbols):
            # An integrated test station drawn with the processing symbol is not "未用检验符号" (item 4), whatever the
            # other files hold: the three-file correspondence is a further way to pass, not a condition of this one.
            read.cite(chart.sheet, op.rows[0], chart.operation)
            links.append(f"{where}为集成式测试工位，以加工符号表达，不视为未用检验符号；该工位归加工还是检验，建议客户书面确认")
        elif is_integrated and not op.unread_lane:
            integrated.append((op, where))
        elif op.unread_lane or is_integrated:
            gaps.append(f"{where}的加工/检验归类或符号未核实")
        else:
            read.cite(chart.sheet, op.rows[0], chart.operation)
            return ng(f"{where}未用图例中的检验符号（实际{'、'.join(op.symbols)}；单元格及图形解析，请人工复核）。", None)
    # An integrated station drawn otherwise passes only when the three files correspond. Read them after inspecting
    # every local station, so their availability cannot erase a proved defect elsewhere.
    for op, where in integrated:
        read.cite(chart.sheet, op.rows[0], chart.operation)
        complete, notes = match_related_rows(
            read,
            ctx,
            op,
            {compact(item.step) for item in chart.operations},
            read.station_part(chart.sheet, chart.header),
            read.station_target(chart, op),
            # Test parameters and control methods in the control plan no longer bear on item 4.
            (("潜在过程失效模式及后果分析", "PFMEA", False), ("控制计划", "控制计划", False)),
        )
        (links if complete else gaps).append(f"{where}：{notes}")
    return require(
        None if gaps else True,
        passed="工序符号均有图例定义，各活动列符号一致，检验活动已核对。"
        + "".join(f"{link}。" for link in links)
        + ("" if controlled_standard else STANDARD_REMINDER)
        + "（单元格及图形解析，请人工复核。）",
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
        return ng("原件没有任何图片（媒体、图片库、页眉页脚和绘图层中均无），单元格和图形中也没有“受控”字样，过程流程图没有受控章。", None)
    # U16:3: "如果无法辨识则不通过，但判定依据需提醒用户进行人工复核".
    return controlled_stamp(read.doc, read.target, read.facts.reads, unreadable_fails=True)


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
                if not phrase or re.search(r"是否|如需|例如|图例|示例|禁止|不得|拟|建议|待批|待确认|未获准|未批准|已撤|已取消|不适用.{0,4}免检|不免检|不是|尚未|草案|返工率|报废率|偏差率|\?", phrase):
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
    """An observed imprint is existential; its absence requires an exhaustive page inventory."""
    unknown, unclear, negatives = [], [], []
    positive: str | None = None
    for n, whole, crop, locator, gap in pages:
        if gap:
            unknown.append(gap)
            continue
        controlled = whole.get("controlled_stamp")
        if whole.get("fully_examined") is True and whole.get("seal_present") is False and controlled is not True and whole.get("bbox") in ([], None):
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
            if whole.get("fully_examined") is True and controlled is False and crop.get("legible") is True and text and not matches:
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
    tested = any(required for _, _, required in requirements)
    proof = "三表号、名完全对应且控制计划已有测试参数和控制方法" if tested else "三表工序号与工序名称完全对应"
    return linked, "；".join(facts) + (f"；{proof}" if linked else f"；未证实{proof}，不能套用加工符号例外")
