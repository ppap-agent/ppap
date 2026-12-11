"""Clause declarations; the field names, thresholds and exception policies belong to the rule that uses them."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from itertools import groupby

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
    READ_EXTENT,
    STAMP_PROMPT,
    STAMP_SCHEMA,
    TABLES,
    Chart,
    DefinitionRegion,
    DrawingRead,
    _text,
)
from audit.checker_lib.uaes.resources import WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS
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


def _all_failures(failures: list[Verdict], *, settled: bool) -> Verdict:
    """Every item of a clause proved not met, said at once. Complete only when every failure is located and the
    clause's other items were settled from what was read."""
    reason = "；".join(failure.reason.rstrip("。") for failure in failures) + "。"
    complete = settled and all(failure.diagnostic_complete for failure in failures)
    return diagnosed(ng(reason, None), *(point for failure in failures for point in failure.diagnostic_points), complete=complete)


# PFD:1, item by item, in the clause's own words.
KEY_OPERATION = "至少一道工序带关键工序标记（K、K1…、★、◆，以及加粗、底色、虚框等任一形式）"
FEATURE_MARK = "产品特性、过程特性列中的关键、重要、特殊特性标上符号（CC、SC、YC、YS、★ 等）"
# PFD:1 items read from the page image: what the clause asks and what the original shows when it is not met.
MARK_POINTS = {
    "key_operation": (KEY_OPERATION, "工序都没有关键工序标记（K、★、◆、加粗、底色、虚框等）"),
    "characteristic_marks": (FEATURE_MARK, "特性没有标 CC、SC、YC、YS、★ 等符号"),
    "legend": ("文件内有图例或注释，说明所用关键标识的含义", "没有图例或注释说明所用关键标识的含义"),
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
ILLEGIBLE_STAMP = "有疑似印章，但章内文字或受控标识看不清"

# PFD:4: each node class with the clause's own forms; a written declaration counts for incoming and shipping.
# PFD:4: what the text outside operation rows was read for, per node (process_flow._DECLARATIONS, disposition branches).
_DECLARED_READ = "免检、直送上线、供方自检等声明或不设该节点的说明"
_WRITTEN = {
    "来料控制": "来料控制的" + _DECLARED_READ,
    "发运控制": "发运控制的" + _DECLARED_READ,
    "异常处理": "不设异常处理的说明或不合格品处置的写法（如“不合格品隔离”“不合格→返工”）",
    "成品仓储与交付": "不设成品仓储的说明",
}
# PFD:4, what the supplier is to add and what the chart lacks, in plain words: the node, its forms, the way out.
_NOT_SET = "；确实不设的，在流程图上写明"
NODE_REQUIREMENTS = {
    "来料控制": "加一道来料控制工序（进货检验、来料接收或原材料入库检验），或写明“免检”“直送上线”“供方自检”" + _NOT_SET,
    "发运控制": "加一道发运控制工序（出货检验、GP12或发运前确认），或写明“免检”“顾客免检”" + _NOT_SET,
    "异常处理": "加一道异常处理工序或不合格分支" + _NOT_SET,
    "成品仓储与交付": "加成品入库、仓储、包装或发运工序" + _NOT_SET,
}
NODE_ABSENT = {
    "来料控制": "来料控制工序（进货检验、来料接收、原材料入库检验都没有），也没有写明免检、直送上线或供方自检",
    "发运控制": "发运控制工序（出货检验、GP12、发运前确认都没有），也没有写明免检",
    "异常处理": "异常处理工序或不合格分支（不合格品处理、返工返修、隔离、报废、偏差处理都没有）",
    "成品仓储与交付": "成品仓储与交付工序（成品入库、仓储、包装、发运都没有）",
}


_FEATURE_LABEL = re.compile(r"(?:关键|重要|特殊)特性[:：]|(?:critical|key|special) characteristic[:：]", re.I)


def _runs(numbers: list[int]) -> list[list[int]]:
    """Ascending numbers split into runs of consecutive ones."""
    return [[number for _, number in run] for _, run in groupby(enumerate(sorted(set(numbers))), lambda item: item[1] - item[0])]


def _heading(chart, column: int) -> str:
    return f"“{' '.join(chart.text(chart.header, column).split())}”栏"


def _lanes_named(chart, columns) -> str:
    """The classification lanes read, by their own headings; lanes between the step and the description that do not all
    carry one are named by their place."""
    columns = sorted(set(columns))
    between = [column for column in columns if column not in chart.code_columns]
    names = [" ".join(chart.text(chart.header, column).split()) for column in between]
    named = "".join(f"“{name}”" for name in dict.fromkeys(names)) + "栏" if names and all(names) else "工序号与过程描述之间各栏" if between else ""
    codes = "".join(f"“{' '.join(chart.text(chart.header, column).split())}”" for column in columns if column in chart.code_columns)
    return named + ("及" if named and codes else "") + (codes + "栏" if codes else "")


def _lined(chart, rows, columns) -> bool:
    """Connector lines lie over the lanes read: they are not read as classification marks, so only the lanes' cells are
    said empty."""
    return any(chart.drawings_in((min(rows), column, max(rows), column), lines=True) for column in columns)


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
    if marked is False:
        inspected_cols = sorted({chart.step, *chart.lanes, chart.operation, *chart.identification})
        # Only the rows and columns read are cited, each contiguous run on its own, so an unread row or column between
        # them is not.
        row_runs, runs = _runs(chart.operation_rows()), _runs(inspected_cols)
        # A PDF's graphic forms are read only in the step and description cells of one operation band: a vector mark
        # elsewhere on the page was never looked at, so the page cannot witness that no operation is marked.
        where = (None,) if chart.pdf else tuple(examined_range(read, chart.sheet, rows[0], run[0], rows[-1], run[-1]) for rows in row_runs for run in runs)
        # The columns between the step and the description are named by position, not as classification lanes: their
        # headings may say anything. A code column outside them, left of the step or right of the description, is read too
        # and named by its heading.
        extras = [_heading(chart, column) for column in sorted(chart.code_columns) if not chart.step < column < chart.operation] + (["标识栏"] if chart.identification else [])
        # A PDF's middle columns are read as converted text only: a vector ★ or ◆ drawn there was not looked at.
        # With the description left of the step no column lies between them: only the two were read besides the extras.
        span = "工序号至过程描述各栏" if chart.step < chart.operation else "工序号栏、过程描述栏"
        read_cols = span + ("及" + "、".join(extras) if extras else "") + ("的文字中" if chart.pdf else "")
        # The graphic forms were read where key_operation looked: a PDF's one header page, a spreadsheet's whole-cell
        # styles (in-cell rich text, conditional formats and drawn lines were not).
        styled = (
            "表头所在页工序区的工序号和过程描述栏未见只用在部分工序上的加粗、底色或虚框"
            if chart.pdf
            else "工序号和过程描述栏的单元格样式（整格字体、填充、边框）中未见只用在部分工序上的加粗、底色或虚框"
        )
        plain_style = ("表头所在页工序区的" if chart.pdf else "") + "工序号和过程描述栏也没有只用在部分工序上的加粗、底色或虚框"
        failures.append(
            _violation(
                "key-operation",
                KEY_OPERATION,
                f"过程流程图“{chart.sheet.title}”工序行的{read_cols}未见 K、★、◆ 标记，{styled}，第1项不满足。",
                *where,
                observation=f"工序行的{read_cols}没有 K、★、◆ 标记，{plain_style}",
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
            labelled = [(column, text) for column, text in zip(special, texts, strict=True) if _FEATURE_LABEL.search(text)]
            if not marked_cells and labelled:
                if not chart.pdf and not any(chart.drawings_in((row, col, row, col)) for col in special):
                    # A classification lane headed "Classification" also matches the characteristic headings; it is
                    # not cited for what the characteristic cells say. The quoted cell is one of the cited cells: a
                    # label read only in such a lane is quoted with that lane's own heading and cell.
                    feature_cols = [col for col in special if col not in chart.lanes]
                    for col in feature_cols:
                        read.cite(chart.sheet, row, col)
                    at, said = next(((col, text) for col, text in labelled if col in feature_cols), labelled[0])
                    # The quote starts at the feature label, so it holds the declaration that made this row's feature key.
                    text = " ".join(said.split())
                    start = hit.start() if (hit := _FEATURE_LABEL.search(text)) else 0
                    quoted = ("…" if start else "") + text[start : start + 30] + ("…" if len(text) > start + 30 else "")
                    named = "特性栏" if at in feature_cols else f"“{' '.join(chart.text(header, at).split())}”栏"
                    lane = () if at in feature_cols else (cell_site(read, chart.sheet, row, at),)
                    failures.append(
                        _violation(
                            "feature-classification",
                            FEATURE_MARK,
                            f"“{chart.sheet.title}”第{row}行{named}写有“{quoted}”，未见 CC、SC、YC、YS、★、◆ 类别符号；图例不能代替本行标注。",
                            *(cell_site(read, chart.sheet, row, col) for col in feature_cols),
                            *lane,
                            observation=f"{named}写有“{quoted}”，没有 CC、SC、YC、YS、★、◆ 符号",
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
        if special and not failures and not any(chart.text(row, column) for column in special for row in chart.operation_rows()):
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
                raise incomplete(f"过程流程图各工序行的特性栏均为空白；同批有未识别类型的原件，尚不能排除其中有本零件的图纸：{'、'.join(unresolved[:4])}，需人工复核。")
            if counterparts:
                raise incomplete(f"过程流程图各工序行的特性栏均为空白；同批次有{'、'.join(counterparts)}，检查程序尚未读取其中是否确有特殊特性（若有即按漏标判不通过），需人工复核。")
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
        # Only what the read itself proved is said; no further reading is asked for, so an item left open keeps the
        # diagnosis incomplete instead of growing the findings.
        unmarked = any(failure.diagnostic_points and failure.diagnostic_points[0].point_id.startswith("feature-classification") for failure in failures)
        proved = {"key_operation": marked is False, "characteristic_marks": unmarked}
        return _all_failures(failures, settled=all(facts[name] is True or proved.get(name, False) for name in read.KEY_MARKS))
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

    # Every sheet is compared first; the other files are read for integrated test stations only when no sheet proved a
    # failure, so a failure on a later sheet is not found after those reads.
    finishes: list[Callable[[bool], Verdict]] = []
    proved = False
    for chart in charts:
        try:
            failed, finish = native_symbol_requirements(read, chart, legend, code_glyphs, uses, incomplete_legend, controlled_standard, symbol_locations)
            proved |= failed
            finishes.append(finish)
        except GuardStop as stop:
            if stop.decision != Decision.UNABLE:
                raise
            outcomes.append(unable(stop.message, None))
        any_inspections |= any(_INTEGRATED.search(op.description) or re.search(flow_resources.INSPECTION_ACTIVITY, op.description, re.I) for op in chart.operations)
    for finish in finishes:
        try:
            outcomes.append(finish(proved))
        except GuardStop as stop:
            if stop.decision != Decision.UNABLE:
                raise
            outcomes.append(unable(stop.message, None))
    outcomes.extend(symbol_consistency(uses, table=True))
    # Only the operation descriptions were matched for inspection words, and only when every flow sheet was read.
    if not any_inspections and len(charts) == len(sheets):
        outcomes.append(unable("各工序过程描述中未认出检验类活动（检验、巡检、自检等字样），是否应设检验工序须请客户确认。", None))
    result = rule_all(*outcomes)
    if result.status == "UNABLE" and read.doc.path.suffix.lower() == ".pdf":
        # The native table lost drawings or did not locate the source. Compare page-level facts instead.
        return compare_page_observations(read)
    return result


def symbol_consistency(uses: list[tuple[str, str, str, Callable[[], tuple[EvidenceSource | None, ...]]]], *, table: bool = False) -> list[Verdict]:
    """Compare actual activity operands, not merely similar words in the legend. In a table the category is the heading of
    the lane a symbol stands in, not a reading of the operation itself; the lanes right of the description are not read,
    so the finding is not the whole diagnosis."""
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
        said = f"“{name}”栏中的工序用了不同符号：{'、'.join(sorted(marks))}" if table else f"“{name}”类活动用了不同符号：{'、'.join(sorted(marks))}"
        outcomes.append(
            _violation(
                f"activity-symbol:{name}",
                SAME_SYMBOL,
                f"{said}。" if table else f"实际工序的活动类别同为“{name}”，但使用不同符号：{'、'.join(sorted(marks))}。",
                *sources,
                observation=said,
                complete=not table,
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
    stopped = False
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
        # An operation proved unmarked needs no legend: the later pages are not transcribed, and what they hold stays open.
        # A tick or line with its symbol unread proves nothing to fix, so reading goes on.
        unproved = ("unknown", "checked_lane", "linked_lane")
        if page is not None and any(op.step and op.description and op.marks_fully_examined and op.form not in unproved and (op.form == "plain_text" or not op.marks) for op in page.operations):
            stopped = True
            break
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
    legend_complete = not stopped and bool(pages) and all(page is not None and page.legend_fully_examined for page, _ in pages)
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
                # A tick or a line read with no symbol behind it is said as read, not as no mark at all.
                ticked = op.form in ("checked_lane", "linked_lane")
                said = "本工序有勾选或连线，但看不出所勾或所连的分类符号" if ticked else "本工序没有过程分类符号"
                unmarked = f"{loc}{said}。" if ticked else f"{loc}经图像识读，分类区域未见过程分类符号。"
                # A tick or line is an accepted form: with its symbol unread, nothing is located for the supplier to fix.
                outcomes.append(_violation(f"operation-symbol:{op.step}", OPERATION_SYMBOL, unmarked, None if ticked else op._site, observation=said, complete=not ticked))
                continue
            names = set()
            for symbol in dict.fromkeys(op.marks):
                meanings = legend.get(symbol, set())
                if len(meanings) != 1:
                    if not meanings and legend_complete:
                        regions = sites(*(p._legend_scope if p else None for p, _ in pages))
                        read.facts.reads.include(regions)
                        bound = sites(op._site, *regions) if regions else ()
                        outcomes.append(
                            _violation(
                                f"undefined-symbol:{symbol}:{op.step}",
                                LEGEND_COVERS,
                                f"{loc}标注的“{symbol}”在已读图例中未见定义。",
                                *bound,
                                observation=f"图例中没有“{symbol}”的定义",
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
                                f"inspection-symbol:{op.step}",
                                INSPECTION_SYMBOL,
                                f"{loc}经图像识读，未见使用图例中的检验符号。",
                                op._site,
                                *(source for mark in op.marks for source in legend_sites.get(mark, (None,))),
                                observation=f"检验活动用的是图例中含义为{'、'.join(f'“{name}”' for name in sorted(names))}的符号",
                                complete=True,
                            )
                        )
    outcomes.extend(symbol_consistency(uses))
    if not inspected and not stopped:
        outcomes.append(unable("未定位到已知的检验活动，是否应设检验工序须客户确认。", None))
    # The reminder speaks of the pages read only; after a stop it is not given at all.
    reminder = "".join(stations) + ("" if controlled or stopped else STANDARD_REMINDER)
    if not outcomes:
        return ok(f"已按原页逐工序比较全部分类符号及其图例，检验活动使用检验符号。{reminder}（目视取证，请人工复核。）", None)
    result = rule_all(*outcomes)
    if stopped:
        result = replace(result, diagnostic_complete=False)
    return replace(result, reason=result.reason + reminder) if reminder and result.status != "UNABLE" else result


# Only the parts read were searched for a controlled standard: the reminder says so and does not call the symbols self-defined.
STANDARD_REMINDER = "提醒：已读部分未见所依据的受控制图标准，请在流程图上注明所依据的制图标准。"


_PROCESSING = r"加工|制造|操作|process|manufactur|operation"


def native_symbol_requirements(read, chart, legend, code_glyphs, uses, incomplete_legend, controlled_standard, symbol_locations) -> tuple[bool, Callable[[bool], Verdict]]:
    """Every operation and symbol of the chart, compared with the legend already read: each failure is its own point,
    so the supplier fixes all in one round; the diagnosis is complete only when nothing was left open. Returns whether
    this sheet proved a failure, and the step that settles its integrated test stations once every sheet is compared
    (told whether any sheet proved one)."""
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
            lanes = _lanes_named(chart, chart.lanes)
            lined_here = _lined(chart, op.rows, chart.lanes)
            said = f"{lanes}单元格中没有过程分类符号" if lined_here else f"{lanes}没有过程分类符号"
            failures.append(
                _violation(
                    "operation-symbol",
                    OPERATION_SYMBOL,
                    f"{where}的{said}{'，栏内连线未作分类识读' if lined_here else ''}（单元格及图形解析，请人工复核）。",
                    cell_site(read, chart.sheet, op.rows[0], chart.operation),
                    *(examined_range(read, chart.sheet, min(op.rows), col, max(op.rows), col) for col in chart.lanes),
                    # Only this operation's rows of the lanes were read: the observation says so.
                    observation=f"本工序的{said}",
                )
            )
            continue
        gaps.append(f"{where}的符号区域未读全")

    # Classification written only in a code column, with no graphic in the lanes read, fails item 1;
    # other columns right of the description were not read, so the chart is not called a text list.
    text_list = bool(
        labelled
        and all(column in chart.code_columns for op, _ in labelled for column, _ in op.marks)
        and not any(code_glyphs.get(symbol) for op, _ in labelled for symbol in op.symbols)
        and not any(op.unread_lane for op, _ in labelled)
        and not chart.has_pictures()
    )
    if text_list:
        cite(chart.sheet, labelled[0][0].rows[0], next(iter(chart.code_columns)))
        # Only the classification lanes of the operation rows were read for graphics; columns right of the description
        # were not, so the point cites those lanes and says nothing of the rest of the chart. A PDF lane stays unlocated.
        listed = _runs([row for op, _ in labelled for row in op.rows])
        lanes_read = (None,) if chart.pdf else tuple(examined_range(read, chart.sheet, rows[0], col, rows[-1], col) for rows in listed for col in chart.lanes)
        # The code columns written are named apart from the graphic lanes, which were left empty.
        written = _lanes_named(chart, {column for op, _ in labelled for column, _ in op.marks})
        empty = [column for column in chart.lanes if column not in chart.code_columns]
        lined = _lined(chart, [row for op, _ in labelled for row in op.rows], chart.lanes)
        # With no graphic lane between the step and the description, nothing read can say a graphic is absent.
        graphic = f"，标代码的工序行的{_lanes_named(chart, empty)}{'单元格中' if lined else ''}没有图形符号" if empty else ""
        # What the code columns hold is quoted as read: a glyph written there is no "code".
        values = "、".join(f"“{symbol}”" for symbol in dict.fromkeys(symbol for op, _ in labelled for symbol in op.symbols))
        said = f"{written}只写了{values}{graphic}"
        failures.append(
            _violation(
                "classification-graphics",
                GRAPHIC_SYMBOLS,
                f"{said}{'，栏内连线未作分类识读' if lined else ''}，第1项不满足。",
                *lanes_read,
                observation=said,
            )
        )
        # As a text list the chart has failed item 1 as a whole; its codes are not compared with a legend the legend
        # reader cannot hold (it reads graphic definitions only), nor are inspection codes told apart.
        labelled = []
    activity = flow_resources
    inspections = {symbol for symbol, name in legend.items() if re.search(activity.INSPECTION_NAME, name, re.I)}
    processing = {symbol for symbol, name in legend.items() if re.search(_PROCESSING, name, re.I)}
    integrated = []
    headings = chart.typed_lanes()

    def bound_use(rows, column, symbol):
        return cell_site(read, chart.sheet, chart.header, column), examined_range(read, chart.sheet, min(rows), column, max(rows), column), *symbol_locations.get(symbol, (None,))

    if labelled and not legend:
        # Without a legend no symbol has a meaning: neither undefined symbols nor inspection symbols can be told apart.
        pictures = chart.has_pictures()
        if incomplete_legend or pictures:
            # Each open cause is said as it is: another sheet or a conflicting legend left unread is no unread picture.
            causes = ["单元格中未定位图例" if not incomplete_legend else "未取得可用的符号图例"]
            causes += ["图片或图形仍未辨识"] if pictures else []
            causes += ["有流程图工作表或图例未读全，图例是否存在未核实"] if incomplete_legend else []
            missing_legend = unable("，".join(causes) + "，需人工复核。", None)
            settled = rule_all(*failures, missing_legend) if failures else missing_legend
            return bool(failures), lambda _proved: settled
        # The legend reader holds two written forms only: a legend written otherwise is not read, so the sheet cannot
        # witness "no legend" and the point is not located.
        # Cells beyond the read extent were not scanned for a legend: only the extent read is named.
        rows, columns = chart.extent()
        extent = "" if (rows, columns) == (chart.sheet.ws.max_row, chart.sheet.ws.max_column) else f"前{WHOLE_SHEET_ROWS}行、前{WHOLE_SHEET_COLS}列内"
        # A PDF has no sheet or cells: its converted table holds no text printed outside the table grid, which was not read.
        if chart.pdf:
            read_cells = f"原件转换出的表格{extent}工序行以外未读到符号图例（表格外印刷的文字未读）"
            method = "转换表格文字解析"
        else:
            read_cells = f"流程图工作表“{chart.sheet.title}”{extent}工序行以外的单元格中未读到符号图例"
            method = "单元格及图形解析"
        failures.append(_violation("symbol-legend", LEGEND_COVERS, f"{read_cells}（{method}，请人工复核）。", None, observation="工序行以外没有符号图例"))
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
                    f"{where}用了符号{'、'.join(sorted(undefined))}，已读到的图例中未见其定义（单元格及图形解析，请人工复核）。",
                    *(examined_range(read, chart.sheet, min(op.rows), col, max(op.rows), col) for col, mark in op.marks if mark in undefined),
                    # A definition the legend reader cannot hold is not "undefined": the point is not located.
                    None,
                    # Items 3 and 4 of this operation are left unchecked: the finding is not the whole diagnosis.
                    observation=f"用了符号{'、'.join(f'“{mark}”' for mark in sorted(undefined))}，图例中没有它们的定义",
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
            cite(chart.sheet, op.rows[0], chart.operation)
            links.append(f"{where}为集成式测试工位，以加工符号表达，不视为未用检验符号；该工位归加工还是检验，建议客户书面确认")
        elif is_integrated and not op.unread_lane:
            integrated.append((op, where))
        elif op.unread_lane or is_integrated:
            gaps.append(f"{where}的加工/检验归类或符号未核实")
        else:
            cite(chart.sheet, op.rows[0], chart.operation)
            lanes = _lanes_named(chart, [col for col, _ in op.marks])
            failures.append(
                _violation(
                    "inspection-symbol",
                    INSPECTION_SYMBOL,
                    f"{where}的{lanes}未用图例中的检验符号（实际{'、'.join(op.symbols)}；单元格及图形解析，请人工复核）。",
                    cell_site(read, chart.sheet, op.rows[0], chart.operation),
                    *(examined_range(read, chart.sheet, min(op.rows), col, max(op.rows), col) for col, _ in op.marks),
                    *(source for glyph in op.symbols for source in symbol_locations.get(glyph, (None,))),
                    observation=f"本工序{lanes}标的是图例中含义为{'、'.join(f'“{legend[symbol].strip()}”' for symbol in dict.fromkeys(op.symbols))}的符号",
                )
            )

    def finish(proved: bool) -> Verdict:
        # An integrated station drawn otherwise passes only when the three files correspond. Read them after inspecting
        # every station of every sheet, so their availability cannot erase a proved defect elsewhere. With a defect
        # already proved, the other files are not read: the stations stay unsettled and the diagnosis says it is
        # incomplete. A symbol conflict among the uses of all sheets is proved too: the other files are not read for it.
        conflict = bool(integrated) and any(outcome.status == "NG" for outcome in symbol_consistency(uses, table=True))
        pending = bool((failures or proved or conflict) and integrated)
        if pending and not failures:
            # Proved on another sheet only: this sheet's stations stay open rather than pass.
            gaps.extend(f"{where}的集成式测试工位未与PFMEA、控制计划核对" for _op, where in integrated)
        for op, where in [] if pending else integrated:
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
            passed=f"{_lanes_named(chart, chart.lanes)}的符号均有图例定义，检验活动已核对。"
            + "".join(f"{link}。" for link in links)
            + ("" if controlled_standard else STANDARD_REMINDER)
            + "（单元格及图形解析，请人工复核。）",
            failed="已核实活动符号不符合原件图例。",
            unknown="；".join(gaps[:5]) + "；未据此判不通过，请人工复核。",
        )
        if pending:
            return replace(rule_all(*failures, rest), diagnostic_complete=False)
        return rule_all(*failures, rest) if failures else rest

    return bool(failures), finish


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
        searched = "单元格"
        for ws in ctx.workbook.worksheets if ctx.workbook else ():
            sheet = Sheet(ctx, ws)
            rows, cols = sheet_extent(sheet)
            if (rows, cols) != (ws.max_row, ws.max_column):
                # Cells beyond the read extent were not searched: neither cited nor said searched.
                ranges, searched = [], READ_EXTENT
                break
            ranges.append(examined_range(read, sheet, 1, 1, rows, cols))
        return _violation(
            "controlled-stamp",
            CONTROLLED_STAMP,
            f"原件未见嵌入图片（查了媒体、图片库和页眉页脚），{searched}中未见“受控”字样。",
            *ranges,
            # Only cells and embedded pictures were looked at, not the drawing layer: said of those, never "no stamp".
            observation=f"{'单元格' if searched == '单元格' else searched}里没有“受控”字样，文件里也没有图片",
        )
    # U16:3: "如果无法辨识则不通过，但判定依据需提醒用户进行人工复核".
    result = controlled_stamp(read.doc, read.target, read.facts.reads, unreadable_fails=True)
    if result.status != "NG":
        return result
    # "Unreadable by the reader" is neither a located imprint nor an established absence: no point is located.
    if "无法辨识" in result.reason:
        return replace(result, reason="图像识读未能看清原件上是否有受控章及章内文字，按无法辨识判不通过，请人工复核。")
    negative = visual_witnesses(read.facts.reads.sources, "controlled_stamp", False)
    point = condition_failure(point_id="controlled-stamp", requirement=CONTROLLED_STAMP, observation=NO_STAMP, sources=negative)
    # The rendering covers the print areas only: the reason says what the image reading saw, not the whole original.
    return diagnosed(replace(result, reason=f"{NO_STAMP}（原件图像目视识读，请对照原件核实）。"), point, complete=True)


# PFD:4: wording that names a node without stating it (a question, an example, a plan, a rate), and wording that denies it.
_HEDGED = re.compile(r"是否|如需|例如|图例|示例|禁止|不得|拟|建议|待批|待确认|未获准|未批准|已撤|已取消|不适用.{0,4}免检|不免检|不是|尚未|草案|返工率|报废率|偏差率|\?")
_DENIED = re.compile(r"不设|无需|不(?:需|进行|涉及)|未设|无独立")


def _naming(read: Chart, node: str, phrase: str, operation: bool) -> str | None:
    """How a phrase witnesses a node: "written" for a written declaration, "node" for the node itself, else None. Outside
    operation rows only declarations and whole disposition phrases count."""
    if not phrase or _HEDGED.search(phrase):
        return None
    if re.search(_DECLARATIONS[node], phrase):
        return "written"
    if re.search(NODES[node], phrase, re.I) and not _DENIED.search(phrase) and (read.disposition_node(phrase, operation) if node == "异常处理" else operation):
        return "node"
    return None


@clause("PFD:4", title="四类核心控制节点", formats=FORMATS, read=TABLES)
def cover_groups(read: Chart) -> Verdict:
    ctx = read.scope
    pdf = str(read.doc.path).lower().endswith(".pdf")
    if pdf and (pages := read.unread_pages()):
        return _unread_pages(read, pages, "控制节点或书面说明", "流程图含扫描页，未从扫描页核取控制节点或书面说明；请人工复核。")
    # Four existential node classes may be proved on different flow sheets. Do not require a unique chart.
    places, cells_at, lines_at = [], {}, {}
    # Without an operation table no row is read as an operation: node names in cells count only as written declarations.
    located = False
    # Where a missing node is to be added: the operation rows of each located flow sheet, step to description.
    operation_areas: list[tuple[Sheet, int, int, int, int]] = []
    # Flow sheets whose operation table was left open (UNABLE): their rows were read as cells only, which the wording says.
    unlocated: list[str] = []
    for sheet in Table(ctx).find_sheets("过程流程图", on_missing=Decision.IGNORE) if ctx.workbook is not None else []:
        try:
            section = sheet.section("流程区")
            column = section.column("过程描述").header_col
        except GuardStop as stop:
            if stop.decision != Decision.UNABLE:
                raise
            unlocated.append(f"“{sheet.title}”")
            continue
        located = True
        operation_rows = []
        for row in section.rows("工序号", "过程描述"):
            step, desc = _text(row.value("工序号")), _text(row.value("过程描述"))
            # Only rows numbered with digits are read as operations; other rows count as cells, which the wording says.
            if not desc or not re.fullmatch(r"[\d.\s/、,，-]+", step):
                continue
            loc = f"“{sheet.title}”第{row.row_index}行，工序{step}"
            cells_at[loc] = sheet, row.row_index, column
            places.append((loc, desc, True))
            operation_rows.append(row.row_index)
        if operation_rows:
            step_column = section.column("工序号").header_col
            operation_areas.append((sheet, min(operation_rows), min(step_column, column), max(operation_rows), max(step_column, column)))
    for sheet, row, col, text in read.cells(ctx):  # type: ignore[assignment]
        loc = f"“{sheet.title}”第{row}行第{col}列"
        cells_at[loc] = sheet, row, col  # type: ignore[assignment]
        # Only specific written declarations or disposition instructions outside confirmed operation-name cells.
        places.append((loc, text, False))
    # Text lines of a PDF holding a flow symbol or a work-instruction reference are not read.
    skipped = False
    if pdf:
        for line_number, (page, line, region) in enumerate(read.page_lines(), start=1):
            text = _text(line)
            if text and (any(sym in text for sym in flow_resources.SYMBOLS) or re.search(r"[《》]|instruction|作业指导", text, re.I)):
                skipped = True
            elif text:
                loc = f"第{page}页（文本行{line_number}）"
                places.append((loc, text, False))
                lines_at[loc] = (region, line)
    for loc, annotation, source, explicit_node in read.node_annotations(ctx):
        cells_at[loc] = source
        places.append((loc, annotation, explicit_node))
    if not places:
        raise incomplete("过程流程图未能读出任何工序或文字，需人工复核。")
    witnessed: dict[str, str] = {}
    for node in NODES:
        for loc, raw, operation in places:
            for phrase in re.split(r"[；;。]", raw):
                if not (how := _naming(read, node, phrase, operation)):
                    continue
                via = "按书面说明" if how == "written" else ""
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
    # A flow sheet whose operation table was not located was read as cells only: its rows are not said read as operations.
    unread_sheets = f"工作表{'、'.join(unlocated)}未定位到工序表，其行未按工序核对" if unlocated else ""
    # Operation rows are matched by node names (异常处理 by whole disposition phrases only), other text only for the
    # written declarations and disposition branches below: what was not found is said of that reading, not of the original.
    in_rows = f"以数字编号的工序行中未认出{absent}的对应工序，" if located else "未定位到流程图的工序表，"
    # Text of a drawing layer partly unread is not counted: only the cells read are said.
    in_text = f"{'其余' if located else '已读'}{'已计入的' if skipped else ''}{'单元格' if drawings.partial else ''}文字中"
    written = "，也未认出".join(_WRITTEN[node] for node in missing)
    verdict = require(
        coverage,
        passed="四类节点分别有下列工序、标注或书面说明：" + seen + "。",
        failed=f"{drawings.reviewed_scope}；{in_rows}{in_text}未认出{written}{looked}{'；' + unread_sheets if unread_sheets else ''}。",
        unknown="；".join([*([seen] if seen else []), *([unread_sheets] if unread_sheets else []), f"尚未取得{'、'.join(missing)}的对应工序、标注或书面说明{clue}"])
        + "。不以关键词未命中认定节点缺失，请工程复核。",
    )
    if verdict.status != "NG":
        return verdict
    # A category may be met anywhere in the original: a point is located only when every cell was read. A missing node
    # is added among the operations, so the operation rows are its place; without an operation table the searched
    # extent is, not the first or last unrelated node.
    regions: list[EvidenceSource | None] = []
    if not pdf:
        for ws in ctx.workbook.worksheets if ctx.workbook else ():
            sheet = Sheet(ctx, ws)
            rows, cols = sheet_extent(sheet)
            if (rows, cols) != (ws.max_row, ws.max_column):
                regions = []
                break
            regions.append(examined_range(read, sheet, 1, 1, rows, cols))
        if regions and operation_areas:
            regions = [examined_range(read, *area) for area in operation_areas]
    if drawings.visual:
        if not drawings.examined or not pdf and not regions:
            return verdict
        # A rendered workbook page is no place in the original (its image coordinates cannot be published): only the
        # pages of a PDF are cited.
        if pdf:
            regions.extend(drawings.examined)
    bound = sites(*regions)
    # A flow sheet whose operation table was not located: said as a limit of what the observation covers.
    aside = f"；工作表{'、'.join(unlocated)}里找不到列有工序号的工序表" if unlocated else ""
    return diagnosed(
        verdict,
        *(
            condition_failure(
                point_id=f"node:{node}",
                requirement=NODE_REQUIREMENTS[node],
                # What the original shows; how it was read stays in the reason. Without an operation table nothing is
                # said of operations; a drawing layer partly unread leaves only the cells said.
                observation=(f"流程图{'单元格里' if drawings.partial else ''}没有{NODE_ABSENT[node]}" if located else f"流程图里找不到列有工序号的工序表，文字中也没有{_WRITTEN[node]}") + aside,
                sources=bound,
            )
            for node in missing
        ),
        # The clause also accepts a statement in a separate submission note, which this check does not read.
        complete=False,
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
        # The model's reading of the page image is not the original itself: said as what the reading did not see.
        failed="；".join(MARK_POINTS[key][1] for key, yes in states.items() if yes is False) + "。",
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
    doubtful: list[EvidenceSource] = []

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
                doubtful.append(checked[-1])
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
            f"第{'、'.join(map(str, unclear))}页图像识读定位到疑似印章并核对局部，未能辨认章内文字或受控标识，请人工复核。"
            if unclear
            else f"已逐页查看原件全部{len(negatives)}页，未见受控章（原件图像目视识读，请对照原件核实）。"
        ),
        unknown=f"{prior}{detail}；不能据此认定整份没有受控章，需人工复核。" if unknown else "没有取得可核实的页面观察，需人工复核。",
    )
    if result.status != "NG":
        return result
    # A suspected imprint is witnessed only by the pages it was seen on, not by pages without any imprint.
    stamp, cited = (ILLEGIBLE_STAMP, doubtful) if unclear else (NO_STAMP, checked)
    return diagnosed(result, condition_failure(point_id="controlled-stamp", requirement=CONTROLLED_STAMP, observation=stamp, sources=tuple(cited)), complete=True)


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
