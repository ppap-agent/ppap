"""Clause declarations; the field names, thresholds and exception policies belong to the rule that uses them."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from functools import partial

from audit.checker_lib.uaes.diagnostic_sites import cell_site, examined_range, occurrence, sites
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
from audit.contracts import EvidenceSource, UnreadPoint
from audit.engine.rule_engine import Decision, GuardStop, Sheet, Table
from audit.engine.rule_engine.context import unable as incomplete
from audit.tools.audit_diagnostics import condition_failure, diagnosed, visual_witnesses
from audit.tools.compare import all_of, any_of, compact, same_unique
from audit.tools.read import evidence_source
from audit.tools.rules import require, rule_all
from audit.tools.visual import is_present


def _violation(code: str, requirement: str, reason: str, *required: EvidenceSource | None, observation: str, complete: bool = False) -> Verdict:
    """An NG with its one point. ``reason`` says how the check went (for reports); ``observation`` only what the original
    shows and ``requirement`` what it must show instead, the clause's own accepted forms named (for the supplier)."""
    bound = sites(*required)
    return diagnosed(ng(reason, None), condition_failure(point_id=occurrence(code, bound), requirement=requirement, observation=observation, sources=bound), complete=complete)


def _all_failures(failures: list[Verdict], *rests: Verdict | None) -> Verdict:
    """Every item of a clause found not met, with what the remaining items came to: the supplier fixes all at once.
    Complete only when every failure is located and the remaining items were all settled."""
    rest = [verdict for verdict in rests if verdict is not None]
    # A remaining item found not met joins the findings; one left open only leaves the diagnosis incomplete.
    parts = [*failures, *(verdict for verdict in rest if verdict.status == "NG")]
    reason = "；".join(part.reason.rstrip("。") for part in parts) + "。"
    settled = all(verdict.status == "PASS" or verdict.status == "NG" and verdict.diagnostic_complete for verdict in rest)
    complete = settled and all(failure.diagnostic_complete for failure in failures)
    return diagnosed(ng(reason, None), *(point for part in parts for point in part.diagnostic_points), complete=complete)


# PFD:1, item by item, in the clause's own words.
KEY_OPERATION = "至少一道工序带关键工序标记（K、K1…、★、◆，或加粗、底色、虚框任一形式）"
FEATURE_MARK = "写明的关键、重要或特殊特性在本行特性栏标上符号（CC、SC、YC、YS、★ 等），图例不能代替本行标注"
# PFD:1 items read from the page image: what the clause asks and what the original shows when it is not met.
MARK_POINTS = {
    "key_operation": (KEY_OPERATION, "所有工序都没有关键工序标记"),
    "characteristic_marks": ("产品特性、过程特性中的关键、重要、特殊特性标上符号（CC、SC、YC、YS、★ 等），不能只写文字", "关键、重要或特殊特性没有标符号"),
    "legend": ("流程图内有图例或注释，说明所用关键标识的含义", "图例或注释没有说明所用关键标识的含义"),
}

# PFD:2, item by item, in the clause's own words.
OPERATION_SYMBOL = "每道工序都标注过程分类符号（图形勾选、连线或代码列任一形式），所用符号在图例中有定义"
LEGEND_COVERS = "图内有图例，图例覆盖所有已使用的符号"
SAME_SYMBOL = "同一类活动在全图使用同一个符号"
INSPECTION_SYMBOL = "进货、过程、最终、巡检、自检等检验类活动用图例中的检验符号表达"
GRAPHIC_SYMBOLS = "工序活动用标准化图形符号表达并在图例中定义，不能只在代码列写过程分类"

# PFD:3: a stamp, its words legible.
CONTROLLED_STAMP = "流程图上盖受控章，章内文字和受控标识清晰可辨"
NO_STAMP = "没有受控章"
ILLEGIBLE_STAMP = "有疑似受控章，章内文字或受控标识辨认不清"

# PFD:4: each node class with the clause's own forms; a written declaration counts for incoming and shipping.
_NOT_APPLICABLE = "；工艺客观上不具备该类节点的，在流程图或提交说明中书面写明"
_DECLARED = "，或写明“免检”“顾客免检”“直送上线”“供方自检”等声明"
NODE_REQUIREMENTS = {
    "来料控制": "流程图上有来料控制的工序或标注（进货检验／来料接收／原材料入库检验）" + _DECLARED + _NOT_APPLICABLE,
    "发运控制": "流程图上有发运控制的工序或标注（出货检验／GP12／发运前确认）" + _DECLARED + _NOT_APPLICABLE,
    "异常处理": "流程图上有异常处理的工序或标注，写成不合格品处理、返工返修、隔离、报废、偏差处理中任一种" + _NOT_APPLICABLE,
    "成品仓储与交付": "流程图上有成品仓储与交付的工序或标注（成品入库、仓储、包装、发运）" + _NOT_APPLICABLE,
}


def _unread_pages(read: Chart, numbers: list[int], scope: str, reason: str) -> Verdict:
    sources = tuple(evidence_source(read.doc.file_version_id, {"kind": "pdf_page", "page": n}, "") for n in numbers)
    read.facts.reads.include(sources)
    return diagnosed(unable(reason, None), UnreadPoint(point_id="unread-pages", scope=scope, reason=reason, sources=sources), complete=True)


@clause("PFD:1", title="关键工序标记、特性符号与图例", formats=FORMATS, read=TABLES)
def require_marks_and_legend(read: Chart) -> Verdict:
    ctx = read.scope
    if pages := read.pictured_pages():
        return _unread_pages(read, pages, "关键工序标记、特性符号和图例", "流程图含扫描页，关键工序标记、特性符号和图例要看原页图形，全图关键标识未能核实，未对扫描页作图像识读。")
    chart = read.chart(ctx)
    marked = None if chart is None else chart.key_operation()
    failures: list[Verdict] = []
    # Why the special-characteristic item stays open (its column is blank and the batch may say otherwise).
    pending: str | None = None
    if marked is False:
        rows = chart.operation_rows()
        inspected_cols = [chart.step, *chart.lanes, chart.operation, *chart.identification]
        where = examined_range(read, chart.sheet, min(rows), min(inspected_cols), max(rows), max(inspected_cols))
        if where is None and chart.examined_page is not None:
            # The one original page whose operations were read without any mark.
            where = evidence_source(read.doc.file_version_id, {"kind": "pdf_page", "page": chart.examined_page}, "")
            read.facts.reads.include((where,))
        named = f"第 {chart.examined_page} 页" if chart.pdf and chart.examined_page else f"“{chart.sheet.title}”"
        failures.append(
            _violation(
                "key-operation",
                KEY_OPERATION,
                f"过程流程图{named}全部工序没有关键工序标记（K、★、◆、加粗、底色或虚框均未使用），第1项不满足。",
                where,
                observation="所有工序都没有关键工序标记",
                complete=True,
            )
        )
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
                    failures.append(
                        _violation(
                            "feature-classification",
                            FEATURE_MARK,
                            f"“{chart.sheet.title}”第{row}行明确写有关键、重要或特殊特性，实际特性栏未标类别符号；图例不能代替本行标注。",
                            *(cell_site(read, chart.sheet, row, col) for col in special),
                            observation="写明了关键、重要或特殊特性，特性栏没有标符号",
                            complete=True,
                        )
                    )
                    continue
            for column, symbol in marked_cells:
                # After a proved failure a cite only adds evidence: an unmapped PDF cell must not turn the NG into UNABLE.
                if failures:
                    cell_site(read, chart.sheet, row, column)
                else:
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
                pending = f"过程流程图特殊特性列整列空白；同批有未识别类型的原件，尚不能排除其中有本零件的图纸：{'、'.join(unresolved[:4])}，需人工复核。"
            elif counterparts:
                pending = f"过程流程图特殊特性列整列空白；同批次有{'、'.join(counterparts)}，检查程序尚未读取其中是否确有特殊特性（若有即按漏标判不通过），需人工复核。"
            if pending and not failures:
                raise incomplete(pending)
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
    if failures:
        # What is already proved not met is said at once; the rest is settled in the same round, so one fix is enough.
        settled = {"key_operation"} if marked is False else set()
        unmarked = any(failure.diagnostic_points and failure.diagnostic_points[0].point_id.startswith("feature-classification") for failure in failures)
        settled |= {"characteristic_marks"} if pending or unmarked else set()
        fields = {name: text for name, text in read.KEY_MARKS.items() if name not in settled and facts[name] is not True}
        rest = visual_requirements(read, fields, "关键工序、特性标记和标记定义", unreadable=None) if fields else None
        return _all_failures(failures, rest, unable(pending, None) if pending else None)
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
    if pages := read.pictured_pages():
        return _unread_pages(read, pages, "工序图形符号及检验活动", "流程图有扫描页，图形符号要看原页图形，不能从其余页面认定全图符号及检验活动，未对扫描页作图像识读。")
    from audit.checker_lib.uaes.flowchart import FlowChart

    sheets = Table(ctx).find_sheets("过程流程图", on_missing=Decision.IGNORE) if ctx.workbook is not None else []
    if not sheets:
        return compare_page_observations(read) if read.doc.path.suffix.lower() == ".pdf" else unable("未定位含工序号与描述的表格，无法查全符号。", None)
    outcomes: list[Verdict] = []
    charts = []
    symbol_locations: dict[str, list[EvidenceSource | None]] = {}
    names: dict[str, set[str]] = {}
    code_glyphs: dict[str, set[str]] = {}
    for sheet in sheets:
        try:
            chart = FlowChart(ctx, str(read.doc.path), sheet)
            for mark, name in chart.legend().items():
                names.setdefault(mark, set()).add(name)
                symbol_locations.setdefault(mark, []).extend(cell_site(read, sheet, row, col) for row, col in chart.symbol_locations.get(mark, ()))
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
    uses: list[tuple[str, str, str, Callable[[], tuple[EvidenceSource | None, ...]]]] = []
    incomplete_legend = bool(outcomes)
    controlled_standard = any(chart.standard_locations for chart in charts)

    def examined_legends():
        areas = []
        for current in charts:
            rows, columns = current.extent()
            if current.has_pictures() or (rows, columns) != (current.sheet.ws.max_row, current.sheet.ws.max_column):
                return (None,)
            areas.append(examined_range(read, current.sheet, 1, 1, rows, columns))
        return tuple(areas)

    for chart in charts:
        try:
            observed = native_symbol_requirements(read, chart, legend, code_glyphs, uses, incomplete_legend, controlled_standard, symbol_locations, examined_legends)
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


def symbol_consistency(uses: list[tuple[str, str, str, Callable[[], tuple[EvidenceSource | None, ...]]]]) -> list[Verdict]:
    """Compare actual activity operands, not merely similar words in the legend."""
    categories: dict[str, set[str]] = {}
    definitions: dict[str, set[tuple[str, str]]] = {}
    for category, definition, glyph, _sites in uses:
        # These are unambiguous, single activity labels from the signed clause.
        # Broad, compound or novel headings cannot certify equivalence between steps.
        if category not in {"加工", "移动", "搬运", "存储", "存取", "贮存", "检验", "返工", "返修", "报废", "processing", "transport", "storage", "inspection", "rework", "scrap"}:
            category = ""
        if category:
            categories.setdefault(category, set()).add(glyph)
        definitions.setdefault(definition, set()).add((category, glyph))
    outcomes = []
    for name, marks in categories.items():
        if len(marks) <= 1:
            continue
        # One original-backed use per distinct conflicting glyph suffices; an absent origin stays unlocated.
        sources = tuple(src for glyph in sorted(marks) for src in next(entry[3] for entry in uses if entry[0] == name and entry[2] == glyph)())
        outcomes.append(
            _violation(
                f"activity-symbol:{name}",
                SAME_SYMBOL,
                f"实际工序的活动类别同为“{name}”，但使用不同符号：{'、'.join(sorted(marks))}。",
                *sources,
                observation=f"“{name}”类活动用了不同符号：{'、'.join(sorted(marks))}",
                complete=True,
            )
        )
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
            for original, bound_operation in zip(page.operations, operations, strict=True):
                if original is not bound_operation and original.marks != bound_operation.marks:
                    bound_operation._site = None
            legend_read = page.legend_fully_examined or (bool(written) and all(set(op.marks) <= written.keys() for op in operations if op.form == "glyph"))
            entries = [entry for entry in page.legend if entry.mark not in written]
            entries += [DefinitionRegion(bbox=[0, 0, 1000, 1000], quote=f"{activity} {mark}", mark=mark, glyph=mark, activity=activity) for mark, activity in written.items()]
            page = page.model_copy(update={"operations": operations, "legend": entries, "legend_fully_examined": legend_read})
        pages.append((page, where))
    legend: dict[str, set[tuple[str, str]]] = {}
    legend_sites: dict[str, list[EvidenceSource | None]] = {}
    controlled = any(controlled_reference(w.quote) for p, _ in pages if p is not None for w in p.standard_references)
    outcomes = []
    for page, where in pages:
        if page is None or not page.operations_fully_examined or not page.legend_fully_examined:
            outcomes.append(unable(f"{where}的工序或图例未核全。", None))
        if page is not None:
            for entry in page.legend:
                legend.setdefault(entry.mark, set()).add((entry.activity.strip(), entry.glyph))
                legend_sites.setdefault(entry.mark, []).append(entry._site)
    legend_complete = bool(pages) and all(page is not None and page.legend_fully_examined for page, _ in pages)
    uses: list[tuple[str, str, str, Callable[[], tuple[EvidenceSource | None, ...]]]] = []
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
                outcomes.append(_violation("operation-symbol", OPERATION_SYMBOL, f"{loc}的分类区域已读全，未标符号。", op._site, observation="没有过程分类符号", complete=True))
                continue
            names = set()
            for symbol in op.marks:
                meanings = legend.get(symbol, set())
                if len(meanings) != 1:
                    if not meanings and legend_complete:
                        regions = sites(*(p._legend_scope if p else None for p, _ in pages))
                        read.facts.reads.include(regions)
                        bound = sites(op._site, *regions) if regions else ()
                        outcomes.append(
                            _violation(
                                f"undefined-symbol:{symbol}",
                                LEGEND_COVERS,
                                f"{loc}标注的“{symbol}”在完整图例内无定义。",
                                *bound,
                                observation=f"用了图例里没有定义的符号“{symbol}”",
                                complete=True,
                            )
                        )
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
                uses.append((category if category in op.quote and len(op.marks) == 1 else "", name, effective, partial(tuple, (op._site, *legend_sites.get(symbol, (None,))))))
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
                        outcomes.append(
                            _violation(
                                "inspection-symbol",
                                INSPECTION_SYMBOL,
                                f"{loc}没有使用图例中的检验符号。",
                                op._site,
                                *(source for mark in op.marks for source in legend_sites.get(mark, (None,))),
                                observation=f"检验活动用的是{'、'.join(f'“{name}”' for name in sorted(names))}符号，不是检验符号",
                                complete=True,
                            )
                        )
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


def native_symbol_requirements(read, chart, legend, code_glyphs, uses, incomplete_legend, controlled_standard, symbol_locations, examined_legends):
    """Every operation and symbol of the chart, compared with the legend already read: each failure is its own point,
    so the supplier fixes all in one round; the diagnosis is complete only when nothing was left open."""
    ctx = read.scope
    links: list[str] = []
    gaps: list[str] = []
    failures: list[Verdict] = []
    labelled = []

    def cite(sheet, row, column):
        # After a proved failure a cite only adds evidence: an unmapped PDF cell must not turn the NG into UNABLE.
        return cell_site(read, sheet, row, column) if failures else read.cite(sheet, row, column)

    for op in chart.operations:
        where = f"“{chart.sheet.title}”第{op.rows[0]}行，工序{op.step}“{_text(op.description)}”"
        if op.symbols:
            labelled.append((op, where))
            if op.unread_lane:
                gaps.append(f"{where}的符号区域未读全")
            continue
        cite(chart.sheet, op.rows[0], chart.operation)
        if not op.unread_lane:
            failures.append(
                _violation(
                    "operation-symbol",
                    OPERATION_SYMBOL,
                    f"{where}没有过程分类符号（单元格及图形解析，请人工复核）。",
                    cell_site(read, chart.sheet, op.rows[0], chart.operation),
                    *(examined_range(read, chart.sheet, min(op.rows), col, max(op.rows), col) for col in chart.lanes),
                    observation="没有过程分类符号",
                    complete=True,
                )
            )
            continue
        gaps.append(f"{where}符号列有未读图形")

    # Classification written only in a code column, with no graphic anywhere, is a text list (item 1).
    text_list = bool(
        labelled
        and all(column in chart.code_columns for op, _ in labelled for column, _ in op.marks)
        and not any(code_glyphs.get(symbol) for op, _ in labelled for symbol in op.symbols)
        and not any(op.unread_lane for op, _ in labelled)
        and not chart.has_pictures()
    )
    if text_list:
        cite(chart.sheet, labelled[0][0].rows[0], next(iter(chart.code_columns)))
        failures.append(
            _violation(
                "classification-graphics",
                GRAPHIC_SYMBOLS,
                "全图只在代码列里写过程分类，没有任何图形符号，属于文字列表，不算标准化图形符号（第1项）。请改用图形符号表示各类活动，并在图例中定义。",
                *examined_legends(),
                observation="过程分类只写在代码列，全图没有图形符号",
                complete=True,
            )
        )
    activity = flow_resources
    inspections = {symbol for symbol, name in legend.items() if re.search(activity.INSPECTION_NAME, name, re.I)}
    processing = {symbol for symbol, name in legend.items() if re.search(_PROCESSING, name, re.I)}
    integrated = []
    headings = chart.typed_lanes()

    def bound_use(rows, column, symbol):
        return cell_site(read, chart.sheet, chart.header, column), examined_range(read, chart.sheet, min(rows), column, max(rows), column), *symbol_locations.get(symbol, (None,))

    if labelled and not legend:
        # Without a legend no symbol has a meaning: neither undefined symbols nor inspection symbols can be told apart.
        if incomplete_legend or chart.has_pictures():
            missing_legend = unable("单元格中未定位图例，图片或图形仍未辨识，需人工复核。", None)
            if not failures:
                return missing_legend
            return rule_all(*failures, missing_legend)
        failures.append(_violation("symbol-legend", LEGEND_COVERS, "全图没有符号图例（单元格及图形解析，请人工复核）。", *examined_legends(), observation="没有符号图例"))
        labelled = []
    for op, where in labelled:
        undefined = set(op.symbols) - legend.keys()
        if undefined and (incomplete_legend or chart.has_pictures()):
            gaps.append(f"{where}的符号在已读图例内未定义，但图例未读全")
            continue
        if undefined:
            failures.append(
                _violation(
                    "undefined-symbol",
                    LEGEND_COVERS,
                    f"{where}使用图例未定义的符号{'、'.join(sorted(undefined))}（单元格及图形解析，请人工复核）。",
                    # The operation's own cell keeps two operations on one PDF page apart (one point each).
                    *((cell_site(read, chart.sheet, op.rows[0], chart.operation),) if chart.pdf else ()),
                    *(examined_range(read, chart.sheet, min(op.rows), col, max(op.rows), col) for col, mark in op.marks if mark in undefined),
                    *examined_legends(),
                    observation=f"用了图例里没有定义的符号{'、'.join(f'“{mark}”' for mark in sorted(undefined))}",
                    complete=True,
                )
            )
            continue
        for column, symbol in op.marks:
            cite(chart.sheet, op.rows[0], column)
            glyphs = code_glyphs.get(symbol, {symbol})
            heading = headings.get(column, "").strip()
            if heading:
                cite(chart.sheet, chart.header, column)
            uses.extend(
                (
                    heading,
                    legend[symbol].strip(),
                    glyph,
                    partial(bound_use, op.rows, column, symbol),
                )
                for glyph in glyphs
            )
            # A self-defined graphic, used uniformly with a complete legend, is standardized too; a bare code is not a graphic.
            # A chart written only in codes already fails item 1 as a whole.
            if not text_list and any(not graphical_mark(glyph) for glyph in glyphs) and not controlled_standard:
                gaps.append(f"{where}使用代码“{symbol}”，图例中没有对应的图形，尚未定位供应商受控制图标准说明")
        is_integrated = bool(_INTEGRATED.search(op.description))
        if not (is_integrated or re.search(activity.INSPECTION_ACTIVITY, op.description, re.I)):
            continue
        if inspections.intersection(op.symbols):
            continue
        if is_integrated and processing.intersection(op.symbols):
            # An integrated test station drawn with the processing symbol is not "未用检验符号" (item 4), whatever the
            # other files hold: the three-file correspondence is a further way to pass, not a condition of this one.
            cite(chart.sheet, op.rows[0], chart.operation)
            links.append(f"{where}为集成式测试工位，以加工符号表达，不视为未用检验符号；该工位归加工还是检验，建议客户书面确认")
        elif is_integrated and not op.unread_lane:
            integrated.append((op, where))
        elif op.unread_lane or is_integrated:
            gaps.append(f"{where}的加工/检验归类或符号未核实")
        else:
            cite(chart.sheet, op.rows[0], chart.operation)
            failures.append(
                _violation(
                    "inspection-symbol",
                    INSPECTION_SYMBOL,
                    f"{where}未用图例中的检验符号（实际{'、'.join(op.symbols)}；单元格及图形解析，请人工复核）。",
                    cell_site(read, chart.sheet, op.rows[0], chart.operation),
                    *(examined_range(read, chart.sheet, min(op.rows), col, max(op.rows), col) for col, _ in op.marks),
                    *(source for glyph in op.symbols for source in symbol_locations.get(glyph, (None,))),
                    observation=f"检验活动用的是{'、'.join(f'“{legend[symbol].strip()}”' for symbol in dict.fromkeys(op.symbols))}符号，不是检验符号",
                    complete=True,
                )
            )
    # An integrated station drawn otherwise passes only when the three files correspond. Read them after inspecting
    # every local station, so their availability cannot erase a proved defect elsewhere. With a defect already proved,
    # the other files are not read: the stations stay unsettled and the diagnosis says it is incomplete.
    pending = bool(failures and integrated)
    if pending:
        integrated = []
    for op, where in integrated:
        cite(chart.sheet, op.rows[0], chart.operation)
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
    rest = require(
        None if gaps else True,
        passed="工序符号均有图例定义，各活动列符号一致，检验活动已核对。"
        + "".join(f"{link}。" for link in links)
        + ("" if controlled_standard else STANDARD_REMINDER)
        + "（单元格及图形解析，请人工复核。）",
        failed="已核实活动符号不符合原件图例。",
        unknown="；".join(gaps[:5]) + "；未据此判不通过，请人工复核。" if gaps else "全图未定位检验类活动，是否应设检验工序属工程有效性判断，请客户确认。",
    )
    if pending:
        return replace(rule_all(*failures, rest), diagnostic_complete=False)
    return rule_all(*failures, rest) if failures else rest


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
        ranges: list[EvidenceSource | None] = []
        for ws in ctx.workbook.worksheets if ctx.workbook else ():
            sheet = Sheet(ctx, ws)
            rows, cols = sheet_extent(sheet)
            if (rows, cols) != (ws.max_row, ws.max_column):
                ranges = []
                break
            ranges.append(examined_range(read, sheet, 1, 1, rows, cols))
        return _violation(
            "controlled-stamp",
            CONTROLLED_STAMP,
            "原件没有任何图片（媒体、图片库、页眉页脚和绘图层中均无），单元格和图形中也没有“受控”字样，过程流程图没有受控章。",
            *ranges,
            observation=NO_STAMP,
            complete=True,
        )
    # U16:3: "如果无法辨识则不通过，但判定依据需提醒用户进行人工复核".
    result = controlled_stamp(read.doc, read.target, read.facts.reads, unreadable_fails=True)
    if result.status != "NG":
        return result
    # "Unreadable by the reader" and a *located illegible imprint* have different meanings.
    negative = visual_witnesses(read.facts.reads.sources, "controlled_stamp", False)
    # controlled_stamp fails either for no stamp or for an illegible one; only the latter speaks of 无法辨识.
    seen = ILLEGIBLE_STAMP if "无法辨识" in result.reason else NO_STAMP
    point = condition_failure(point_id="controlled-stamp", requirement=CONTROLLED_STAMP, observation=seen, sources=negative)
    return diagnosed(result, point, complete=True)


@clause("PFD:4", title="四类核心控制节点", formats=FORMATS, read=TABLES)
def cover_groups(read: Chart) -> Verdict:
    ctx = read.scope
    pdf = str(read.doc.path).lower().endswith(".pdf")
    if pdf and (pages := read.unread_pages()):
        return _unread_pages(read, pages, "控制节点或书面说明", "流程图含扫描页，未从扫描页核取控制节点或书面说明；请人工复核。")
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
    verdict = require(
        coverage,
        passed="四类节点分别有下列工序、标注或书面说明：" + seen + "。",
        failed=f"{drawings.reviewed_scope}，未见{absent}的对应工序、标注或书面说明{looked}。",
        unknown=f"{seen}；尚未取得{absent}的对应工序、标注或书面说明{clue}。不以关键词未命中认定节点缺失，请工程复核。",
    )
    if verdict.status != "NG":
        return verdict
    # A category may be met anywhere in the original. Report its searched extent, not the first or last unrelated node.
    regions: list[EvidenceSource | None] = []
    if not pdf:
        for ws in ctx.workbook.worksheets if ctx.workbook else ():
            sheet = Sheet(ctx, ws)
            rows, cols = sheet_extent(sheet)
            if (rows, cols) != (ws.max_row, ws.max_column):
                regions = []
                break
            regions.append(examined_range(read, sheet, 1, 1, rows, cols))
    if drawings.visual:
        if not drawings.examined or not pdf and not regions:
            return verdict
        regions.extend(drawings.examined)
    bound = sites(*regions)
    return diagnosed(
        verdict,
        *(condition_failure(point_id=f"node:{node}", requirement=NODE_REQUIREMENTS[node], observation=f"没有{node}的工序、标注或书面说明", sources=bound) for node in missing),
        complete=True,
    )


def visual_requirements(read: Chart, fields: dict[str, str], description: str, *, unreadable) -> Verdict:
    """Use only located observations. Evidence unavailability is not a negative answer."""
    reading, error = read_visual_fields(read.target, fields, native=False)
    read.facts.reads.include(reading.sources)
    if error:
        return error
    states = {key: is_present(reading.state(key), unreadable=unreadable) for key in fields}
    result = require(
        all_of(states.values()),
        passed="已从完整原件核实：" + description,
        failed="原件确认不满足：" + "；".join(fields[key] for key, yes in states.items() if yes is False),
        unknown=description + "尚未全部核实，需人工确认原件。",
    )
    if result.status != "NG":
        return result
    return diagnosed(
        result,
        *(
            condition_failure(point_id=field, requirement=MARK_POINTS[field][0], observation=MARK_POINTS[field][1], sources=visual_witnesses(reading.sources, field, False))
            for field, yes in states.items()
            if yes is False
        ),
        complete=all(yes is not None for yes in states.values()),
    )


def check_located_text(read: Chart, pages, *, accepted) -> Verdict:
    """An observed imprint is existential; its absence requires an exhaustive page inventory."""
    unknown, unclear, negatives = [], [], []
    positive: str | None = None
    checked: list[EvidenceSource] = []

    def observed(locator, text):
        source = evidence_source(read.doc.file_version_id, locator, text, visual=True)
        read.facts.reads.include((source,))
        checked.append(source)

    for n, whole, crop, locator, gap in pages:
        if gap:
            unknown.append(gap)
            continue
        controlled = whole.get("controlled_stamp")
        if whole.get("fully_examined") is True and whole.get("seal_present") is False and controlled is not True and whole.get("bbox") in ([], None):
            negatives.append(n)
            observed(locator, "整页未见印迹")
            continue
        if crop is None:
            unknown.append(f"第{n}页未能定位或确认印迹")
            continue
        text = _text(crop.get("text"))
        matches = accepted(text)
        if crop.get("seal_present") is True:
            if all_of((controlled is True, crop.get("legible") is True, matches)) is True:
                observed(locator, text)
                positive = f"原件第{n}页的印迹内可读“{text[:80]}”（全页定位后读印迹局部，请对照原件核实）。"
                break  # One located imprint suffices; do not render later pages merely to repeat the witness.

            if controlled is None and crop.get("legible") is False and not matches:
                observed(locator, "疑似印章图形，章内受控标识不可辨")
                unclear.append(n)
                continue
            if whole.get("fully_examined") is True and controlled is False and crop.get("legible") is True and text and not matches:
                observed(locator, text)
                negatives.append(n)
                continue
        unknown.append(f"第{n}页整页与局部读数未能共同确认印迹性质")
    seen = any_of([True] if positive else [None] * len(unknown) + [False] * (len(negatives) + len(unclear)))
    detail = "；".join(unknown[:6])
    prior = f"另有第{'、'.join(map(str, unclear))}页疑似印迹不可辨；" if unclear else ""
    result = require(
        seen,
        passed=positive or "",
        failed=(
            f"第{'、'.join(map(str, unclear))}页已定位疑似印章并核对局部，章内文字或受控标识无法辨认，请人工复核。"
            if unclear
            else f"已逐页查看原件全部{len(negatives)}页，未见受控章（原件图像目视识读，请对照原件核实）。"
        ),
        unknown=f"{prior}{detail}；不能据此认定整份没有受控章，需人工复核。" if unknown else "没有取得可核实的页面观察，需人工复核。",
    )
    if result.status != "NG":
        return result
    stamp = ILLEGIBLE_STAMP if unclear else NO_STAMP
    return diagnosed(result, condition_failure(point_id="controlled-stamp", requirement=CONTROLLED_STAMP, observation=stamp, sources=tuple(checked)), complete=True)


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
