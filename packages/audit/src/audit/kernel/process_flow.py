"""Clause declarations; the field names, thresholds and exception policies belong to the rule that uses them."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import partial
from io import BytesIO
from itertools import groupby
from pathlib import Path
from typing import Literal

from documents.files.text_rows import pdf_page_text, unread_text_reason
from documents.original import Original
from documents.table.address import ref
from documents.table.reader import visual_region
from pydantic import Field

from audit.checker_lib.uaes.diagnostic_sites import cell_site, checked_text_range, drawing_rows, examined_range, native_range_site, occurrence, readable_text, sites
from audit.checker_lib.uaes.flowchart import FlowChart, controlled_reference, graphical_mark, placed_drawings
from audit.checker_lib.uaes.materials import own_drawings, untyped_drawings
from audit.checker_lib.uaes.process_flow import (
    _UNREAD,
    READ_EXTENT,
    Chart,
    DefinitionRegion,
    FlowRow,
    OperationMarks,
    StationRow,
    _text,
)
from audit.checker_lib.uaes.process_flow_rules import _SYMBOLS, NODES
from audit.checker_lib.uaes.resources import WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS
from audit.checker_lib.uaes.resources import flowchart as flow_resources
from audit.checker_lib.uaes.tables import sheet_extent
from audit.checker_lib.uaes.visual import controlled_label, controlled_stamp, transcribe_field
from audit.checker_lib.uaes.workbook_drawings import native_text_table
from audit.clauses import ClauseReadError, read_failure
from audit.contracts import EvidenceSource, UnavailableSourceError
from audit.customer_leaves import LEAVES
from audit.engine.rule_engine import Decision, ReadAbort, Sheet, Table
from audit.kinds import PpapDocumentType
from audit.models import ExcelSheet, FileSpan, ModelObservation, NormalizedBox, PdfPage
from audit.proofs import (
    ClauseProof,
    ClosedSearch,
    ControlledImprint,
    FeatureLegend,
    InspectionSymbols,
    Met,
    PointOutcome,
    ReadScope,
    RuleGap,
    ScopeDefect,
    SearchCriterion,
    SearchFacts,
    SearchHit,
    Undetermined,
    UnreadGap,
    Violated,
)
from audit.tools import survey
from audit.tools.audit_diagnostics import visual_witnesses
from audit.tools.batch import original_name, version_of
from audit.tools.compare import all_of, compact
from audit.tools.read import evidence_source
from audit.tools.visual import is_present, read_visual_fields, transcribe

_KEY_RULE = "文件中有关键工序标记（K、K1…、★、◆，以及加粗、底色、虚框等任一形式）"
_FEATURE_RULE = "产品特性/过程特性列中的关键、重要、特殊特性有符号标注"
_MARK_LEGEND_RULE = "文件内有图例或注释，说明关键标识的含义"
_OPERATION_RULE = "每一个有效工序行都须标注其过程分类符号，图形勾选、连线与代码列三种形式均可"
_SYMBOL_LEGEND_RULE = "图内有图例，且图例覆盖所有已使用的符号"
_CONSISTENCY_RULE = "同一活动类型在全图使用同一符号"
_INSPECTION_RULE = "进货、过程、最终、巡检、自检等检验类活动以检验符号表达"
_GRAPHICS_RULE = "工序活动以标准化图形符号表达，不能仅用纯文字框或文字列表"
_STAMP_RULE = "过程流程图中必须包含受控章；没有受控章即不通过。"
_UNREADABLE_STAMP_RULE = "存在疑似印章图形但章内文字或受控标识无法辨认的，按不通过处理并提示人工复核。"


def _sources(read: Chart) -> tuple[EvidenceSource, ...]:
    return tuple(read.facts.reads.sources)


def _gap(code: str, label: str, reason: str) -> Undetermined:
    return Undetermined(gap=UnreadGap(point_id=code, scope_label=label, reason=reason))


def _met(sources: tuple[EvidenceSource, ...], summary: str) -> Met | Undetermined:
    if sources:
        return Met(witnesses=sources, summary=summary)
    return _gap("flow-unlocated", "流程图", "未取得可追溯的原件事实，需人工复核。")


def _proof(read: Chart, *outcomes: PointOutcome, notes: Iterable[str] = ()) -> ClauseProof:
    return ClauseProof.from_points(dict.fromkeys(outcomes), _sources(read), notes=notes)


def _violation(read: Chart, code: str, quote: str, requirement: str, observation: str, *required: EvidenceSource | None, fixed_id: bool = False) -> Violated:
    sources = tuple(dict.fromkeys(source for source in required if source is not None)) or _sources(read)
    if not sources:
        sources = (EvidenceSource(file_version_id=read.doc.file_version_id, kind="structure", locator=FileSpan()),)
    return Violated(
        defect=ScopeDefect(
            point_id=code if fixed_id else occurrence(code, sources),
            requirement=requirement,
            observation=observation,
            rule_quote=quote,
            scope=ReadScope(total=len(sources), checked=len(sources), searched_sources=sources),
            sources=sources,
        )
    )


def _inspection_gap(read: Chart, reason: str) -> Undetermined:
    sources = _sources(read)
    if not sources:
        return _gap("inspection-activity", "检验活动", reason)
    return Undetermined(
        gap=RuleGap(
            point_id="inspection-activity",
            mode="review",
            rule_quote="全图检索不到任何检验类活动的，属“是否应设检验工序”的工程有效性判断，移交客户裁定，不判不通过。",
            question=reason,
            sources=sources,
        )
    )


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


def _unread_pages(read: Chart, numbers: list[int], scope: str, reason: str) -> ClauseProof:
    pages = "、".join(map(str, numbers))
    return _proof(read, _gap("unread-pages", scope, f"{reason}未读页：{pages}。"))


def _key_mark_ranges(read: Chart, chart: FlowChart, row_runs: list[list[int]], column_runs: list[list[int]]) -> tuple[EvidenceSource | None, ...]:
    """An operation range is read only if every cell and every overlapping drawing was examined for this mark."""
    reader = native_text_table(read.doc, chart.sheet.title)
    if reader is None:
        return (None,)
    plain_lines = {drawing.plain_line_source for drawing in chart.drawings() if drawing.plain_line_source}
    visuals = reader.table.get("visual_evidence", ())
    unexamined = {index: visual_region(visual) for index, visual in enumerate(visuals) if (visual["source"]["part"], visual["source"]["anchor_index"]) not in plain_lines}
    sites = []
    for rows in row_runs:
        for columns in column_runs:
            top, left, bottom, right = rows[0], columns[0], rows[-1], columns[-1]
            if any(area is None or not (area[0] > bottom or area[2] < top or area[1] > right or area[3] < left) for area in unexamined.values()):
                return (None,)
            visual_read = False
            for row in rows:
                for column in columns:
                    cell = reader.cell(row, column)
                    if cell["state"] == "known":
                        continue
                    if cell["state"] != "unknown_visual_evidence" or any(index in unexamined for index in cell["source"]["visual_evidence"]):
                        return (None,)
                    visual_read = True
            site = native_range_site(read.doc, chart.sheet.title, top, left, bottom, right)
            if site and visual_read:
                # The drawing layer was inspected at these same coordinates. A text-only range cannot cover it.
                site = site.model_copy(update={"kind": "visual"})
            sites.append(site)
    return tuple(sites)


def _mark_definitions(entries: Iterable[str], symbols: set[str], marked: bool | None, selection: FeatureLegend) -> bool:
    definitions = [entry for entry in entries if selection.legend.search(entry)]
    defined = {match[0] for text in definitions for match in selection.mark.finditer(text)}
    keys = {match[0] for text in definitions for match in re.finditer(flow_resources.KEY_MARK, text)}
    if not keys and (marked is not False or not defined):
        return False
    # A generic K definition covers its numbered occurrences. K1 alone does not explain K2.
    return all(symbol in defined or symbol in keys or (symbol.startswith("K") and "K" in keys) for symbol in symbols)


def _read_definitions(read: Chart, symbols: set[str], marked: bool | None, selection: FeatureLegend) -> PointOutcome:
    sources = []
    entries: list[str] = []
    incomplete = False
    try:
        for locator, legend in read.mark_legends():
            source = EvidenceSource(file_version_id=read.doc.file_version_id, kind="visual", locator=locator)
            read.facts.reads.include((source,))
            sources.append(source)
            entries.extend(legend.entries)
            incomplete |= bool(legend.unread)
            if _mark_definitions(entries, symbols, marked, selection):
                return _met(tuple(sources), "图例明确说明了关键标记含义。")
    except ReadAbort as stop:
        if stop.decision != Decision.UNABLE:
            raise
        incomplete = True
    except _UNREAD:
        incomplete = True
    if incomplete or not sources:
        return _gap("legend", "图例或注释", "未能读全标识及对应说明。")
    return _violation(read, "legend", _MARK_LEGEND_RULE, *MARK_POINTS["legend"], *sources)


def require_marks_and_legend(read: Chart, selection: FeatureLegend) -> ClauseProof:
    ctx = read.scope
    if pages := read.pictured_pages():
        return _unread_pages(read, pages, "关键工序标记、特性符号和图例", "流程图含扫描页，关键工序标记、特性符号和图例要看原页图形，全图关键标识未能核实，未对扫描页作图像识读。")
    try:
        chart = read.chart(ctx)
        if chart is not None and chart.unread_operations:
            return _proof(read, *(_gap("key-mark-layout", "关键工序标记和特性栏", reason) for reason in chart.unread_operations))
        keys = chart.key_marks() if chart is not None else {}
        for cell in keys.values():
            read.cite(chart.sheet, *cell)
        marked = None if chart is None else bool(keys) or chart.styled_key_operation()
    except ReadAbort as stop:
        if stop.decision != Decision.UNABLE:
            raise
        return _proof(read, _gap("key-mark-layout", "关键工序标记和特性栏", stop.message))
    failures: list[Violated] = []
    gaps: list[Undetermined] = []
    pending = dict(read.KEY_MARKS)
    if marked is not None:
        pending.pop("key_operation")
    if marked is False:
        inspected_cols = sorted({chart.step, *chart.lanes, chart.operation, *chart.identification})
        # Only the rows and columns read are cited, each contiguous run on its own, so an unread row or column between
        # them is not.
        row_runs, runs = _runs(chart.operation_rows()), _runs(inspected_cols)
        # A PDF's graphic forms are read only in the step and description cells of one operation band: a vector mark
        # elsewhere on the page was never looked at, so the page cannot witness that no operation is marked.
        where = (None,) if chart.pdf else _key_mark_ranges(read, chart, row_runs, runs)
        # The columns between the step and the description are named by position, not as classification lanes: their
        # headings may say anything. A code column outside them, left of the step or right of the description, is read too
        # and named by its heading.
        extras = [_heading(chart, column) for column in sorted(chart.code_columns) if not chart.step < column < chart.operation] + (["标识栏"] if chart.identification else [])
        # A PDF's middle columns are read as converted text only: a vector ★ or ◆ drawn there was not looked at.
        # With the description left of the step no column lies between them: only the two were read besides the extras.
        span = "工序号至过程描述各栏" if chart.step < chart.operation else "工序号栏、过程描述栏"
        read_cols = span + ("及" + "、".join(extras) if extras else "") + ("的文字中" if chart.pdf else "")
        plain_style = "工序号和过程描述栏也没有只用在部分工序上的加粗、底色或虚框"
        if not where or None in where:
            if chart.pdf:
                pending["key_operation"] = read.KEY_MARKS["key_operation"]
            else:
                gaps.append(_gap("key-operation-reading", "关键工序标记", "原件工序号或过程描述区域含未读内容，无法确认均未标记。"))
        else:
            failures.append(_violation(read, "key-operation", _KEY_RULE, KEY_OPERATION, f"工序行的{read_cols}没有 K、★、◆ 标记，{plain_style}", *where))
    cells = [] if chart is None else read.cells(ctx)
    symbols: set[str] = set()
    legend_checked = False
    others = ""
    if chart is not None:
        # A legend explains a mark; only an operation's own feature cells can show that it was used.
        header = chart.header
        _rows, columns = sheet_extent(chart.sheet)
        roles = (*selection.columns, "产品特性", "过程特性", "product characteristic", "process characteristic")
        special = [column for column in range(1, columns + 1) if any(word in compact(chart.text(header, column)) for word in map(compact, roles))]
        declared = {col for col in special if compact(chart.text(header, col)).startswith(("特殊特性", "关键特性", "重要特性", "specialcharacteristic"))}
        op_rows = set(chart.operation_rows())
        feature_issue = False
        for row in sorted(op_rows):
            texts = [chart.text(row, column) for column in special]
            marked_cells = [(column, mark[0]) for column, text in zip(special, texts, strict=True) for mark in selection.mark.finditer(text)]
            labelled = []
            for column, text in zip(special, texts, strict=True):
                label = _FEATURE_LABEL.search(text)
                content = text[label.end() :] if label else text
                if (label or column in declared and content) and compact(content) not in {"无", "不适用", "n/a", "none", "-", "/"}:
                    labelled.append((column, text))
            if not marked_cells and labelled:
                feature_issue = True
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
                            read,
                            "feature-classification",
                            _FEATURE_RULE,
                            FEATURE_MARK,
                            f"{named}写有“{quoted}”，没有 CC、SC、YC、YS、★、◆ 符号",
                            *(cell_site(read, chart.sheet, row, col) for col in feature_cols),
                            *((cell_site(read, chart.sheet, header, at),) if at in declared else ()),
                            *lane,
                        )
                    )
                    continue
                gaps.append(_gap(f"feature-image:{row}", "特性符号", f"第{row}行特性栏的图形未核实。"))
            for column, symbol in marked_cells:
                # After a proved failure a cite only adds evidence: an unmapped PDF cell must not turn the NG into UNABLE.
                if failures:
                    cell_site(read, chart.sheet, row, column)
                else:
                    read.cite(chart.sheet, row, column)
                symbols.add(symbol)
        legend_scope = [entry for entry in cells if entry[0].ws is not chart.sheet.ws or entry[1] not in op_rows]
        if special and not any(chart.text(row, column) for column in special for row in op_rows):
            # Only this part's drawings can show that the chart left special characteristics unmarked: the drawing's
            # material number against the chart's part number, a parts list being no drawing (materials.own_drawings).
            # Drawings are found as for PCE:6, comparison files of no recognised type included (materials.untyped_drawings).
            cache: dict = {}
            witness = read.facts.reads.record
            untyped, unresolved = untyped_drawings(read.batch, read.target.audit_id, read_image=transcribe_field, witness=witness, cache=cache)
            peers = [*read.batch_files("图纸", "产品图纸"), *(item for item, _ in untyped)]
            drawings, excluded = own_drawings(peers, str(read.doc.path), read_image=transcribe_field, witness=witness, version=read.doc.file_version_id, cache=cache)
            others = f"同批{'；'.join(excluded)}，不据以核对特殊特性列是否漏标。" if excluded else ""
            counterparts = [kind for kind, found in (("控制计划", read.batch_files("控制计划")), ("图纸", drawings)) if found]
            feature_issue = bool(counterparts or unresolved)
            if counterparts:
                gaps.append(_gap("related-features", "特性标记", f"过程流程图特性栏全空，需核实同批{'、'.join(counterparts)}中是否有本零件的特殊特性。"))
            elif unresolved:
                gaps.append(_gap("related-drawings", "特性标记", f"特性栏全空，尚不能排除未识别原件中有本零件的图纸：{'、'.join(unresolved[:4])}。"))
        if symbols or feature_issue:
            pending.pop("characteristic_marks")
        elif not chart.pdf and not chart.has_pictures():
            pending.pop("characteristic_marks")
            gaps.append(_gap("characteristic_marks", "特性符号", "尚未确定本零件有哪些特性需要标注。"))
        definitions = [(sheet, row, col, text) for sheet, row, col, text in legend_scope if selection.legend.search(text)]
        if _mark_definitions((entry[3] for entry in definitions), symbols.union(keys), marked, selection):
            legend_checked = True
            for sheet, row, col, text in definitions:
                if selection.mark.search(text) or re.search(flow_resources.KEY_MARK, text):
                    read.cite(sheet, row, col)
        elif (
            not chart.pdf
            and not chart.has_pictures()
            and len(ctx.workbook.worksheets) == 1
            and not any(selection.legend.search(text) or selection.mark.search(text) or re.search(flow_resources.KEY_MARK, text) for _, row, _, text in legend_scope if row != chart.header)
        ):
            rows, cols = sheet_extent(chart.sheet)
            if (rows, cols) == (chart.sheet.ws.max_row, chart.sheet.ws.max_column) and (site := checked_text_range(read.facts, chart.sheet, 1, 1, rows, cols)):
                failures.append(_violation(read, "legend", _MARK_LEGEND_RULE, *MARK_POINTS["legend"], site))
                legend_checked = True
    outcomes: list[PointOutcome] = [*failures, *gaps]
    if not legend_checked:
        outcomes.append(_read_definitions(read, symbols.union(keys), marked, selection))
    if pending:
        observed = visual_requirements(read, pending, "、".join(MARK_POINTS[key][0] for key in pending))
        outcomes.extend(observed.outcomes)
    if not outcomes:
        outcomes.append(_met(_sources(read), f"已核实关键工序标记和图例，特性列有符号{'、'.join(sorted(symbols))}。"))
    return _proof(read, *outcomes, notes=(others,))


def compare_symbols(read: Chart, selection: InspectionSymbols) -> ClauseProof:
    ctx = read.scope
    if read.pictured_pages():
        return compare_page_observations(read, selection)
    sheets = Table(ctx).find_sheets("过程流程图") if ctx.workbook is not None else []
    if not sheets:
        return compare_page_observations(read, selection) if read.doc.path.suffix.lower() == ".pdf" else _proof(read, _gap("flow-table", "工序表", "未定位含工序号与描述的表格，无法查全符号。"))
    outcomes: list[PointOutcome] = []
    charts = []
    symbol_locations: dict[str, list[EvidenceSource | None]] = {}
    names: dict[str, set[str]] = {}
    code_glyphs: dict[str, set[str]] = {}
    for sheet in sheets:
        try:
            chart = FlowChart(ctx, str(read.doc.path), sheet)
            outcomes.extend(_gap("flow-table", "工序表", reason) for reason in chart.unread_operations)
            for mark, name in chart.legend().items():
                names.setdefault(mark, set()).add(name)
                symbol_locations.setdefault(mark, []).extend(cell_site(read, sheet, row, col) for row, col in chart.symbol_locations.get(mark, ()))
            for row, col in dict.fromkeys([*chart.legend_locations, *chart.standard_locations]):
                read.cite(sheet, row, col)
            for code, glyph in chart.code_glyphs.items():
                code_glyphs.setdefault(code, set()).add(glyph)
            charts.append(chart)
        except ReadAbort as stop:
            if stop.decision != Decision.UNABLE:
                raise
            outcomes.append(_gap("flow-table", "工序表", stop.message))
    conflicts = {key for key, labels in (*names.items(), *code_glyphs.items()) if len(labels) > 1}
    if conflicts:
        outcomes.append(_gap("legend-conflict", "图例", f"同一原件图例对{'、'.join(sorted(conflicts))}有不同定义，不能任意选一种。"))
    legend = {key: next(iter(labels)) for key, labels in names.items() if key not in conflicts}
    any_inspections = False
    uses: list[tuple[str, str, str, Callable[[], tuple[EvidenceSource | None, ...]]]] = []
    incomplete_legend = bool(outcomes)
    controlled_standard = any(chart.standard_locations for chart in charts)

    for chart in charts:
        try:
            outcomes.extend(native_symbol_requirements(read, chart, legend, code_glyphs, uses, incomplete_legend, controlled_standard, symbol_locations, selection))
        except ReadAbort as stop:
            if stop.decision != Decision.UNABLE:
                raise
            outcomes.append(_gap("flow-table", "工序表", stop.message))
        any_inspections |= any(selection.integrated.search(op.description) or re.search(selection.inspection, op.description, re.I) for op in chart.operations)
    outcomes.extend(symbol_consistency(read, uses, table=True))
    # Only the operation descriptions were matched for inspection words, and only when every flow sheet was read.
    if not any_inspections and len(charts) == len(sheets) and not any(chart.unread_operations for chart in charts):
        outcomes.append(_inspection_gap(read, "各工序过程描述中未认出检验类活动（检验、巡检、自检等字样），是否应设检验工序须请客户确认。"))
    result = _proof(read, *outcomes)
    if result.status == "UNABLE" and read.doc.path.suffix.lower() == ".pdf":
        # The native table lost drawings or did not locate the source. Compare page-level facts instead.
        return compare_page_observations(read, selection)
    return result


def symbol_consistency(read: Chart, uses: list[tuple[str, str, str, Callable[[], tuple[EvidenceSource | None, ...]]]], *, table: bool = False) -> list[PointOutcome]:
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
    outcomes: list[PointOutcome] = []
    for name, marks in categories.items():
        if len(marks) <= 1:
            continue
        sources = tuple(src for glyph in sorted(marks) for src in next(entry[3] for entry in uses if entry[0] == name and entry[2] == glyph)())
        said = f"“{name}”栏中的工序用了不同符号：{'、'.join(sorted(marks))}" if table else f"实际工序的活动类别同为“{name}”，但使用不同符号：{'、'.join(sorted(marks))}"
        outcomes.append(_violation(read, f"activity-symbol:{name}", _CONSISTENCY_RULE, SAME_SYMBOL, said, *sources))
        if table or not sites(*sources):
            outcomes.append(_gap(f"activity-scope:{name}", "符号使用范围", "仅核对已读的活动分类和符号位置。"))
    for definition, pairs in definitions.items():
        if len({glyph for _, glyph in pairs}) > 1 and any(not category for category, _ in pairs):
            outcomes.append(_gap(f"activity-type:{definition}", "工序活动类别", f"不同符号的图例都写“{definition}”，但未能从工序本身确认活动类别相同，不能据此判符号混用。"))
    return outcomes


def _matches_row(op: OperationMarks, row: FlowRow) -> bool:
    return (
        op.step == row.step
        and compact(op.description) == compact(row.description)
        and op.marks_fully_examined
        and op.form != "unknown"
        and (not row.marks or op.form == "glyph" and Counter(row.marks) == Counter(op.marks))
    )


def compare_page_observations(read: Chart, selection: InspectionSymbols = _SYMBOLS) -> ClauseProof:
    """Join independent table rows to the complete visual inventory before comparing with the legend."""
    native = read.native_symbols()
    outcomes: list[PointOutcome] = []
    pages = []
    # Consume all original page readings before requesting supplementary crops.
    for number, (page, where) in enumerate(list(read.symbol_pages()), start=1):
        rows, written = native.get(number, ([], {}))
        operations = list(page.operations)
        bound: list[tuple[OperationMarks, EvidenceSource | None, str]] = []
        for row in rows:
            matches = [op for op in operations if op.step == row.step]
            unique = sum(other.step == row.step for other in rows) == 1 and len(matches) <= 1
            if unique and matches and _matches_row(matches[0], row):
                continue
            operations = [op for op in operations if op.step != row.step]
            detail = read.operation_detail(number, row) if unique else None
            if detail and _matches_row(detail, row):
                # The crop can settle the marks, never assign an activity from the legend.
                category = matches[0].quoted_activity if matches and compact(matches[0].description) == compact(row.description) else ""
                excerpt = " ".join((row.step, *detail.marks, row.description))
                witness = read.facts.reads.record(PdfPage(page=number, region=row.bounds), excerpt, visual=True)
                bound.append((detail, witness, category))
            else:
                outcomes.append(_gap(f"operation-row:{number}:{row.step}", "工序与分类符号", f"{where}工序{row.step}“{row.description}”的原生行与分类标记未能逐一核实。"))
        bound.extend((op, op._site, op.quoted_activity) for op in operations)
        if written:
            legend_read = page.legend_fully_examined or all(set(op.marks) <= written.keys() for op, _, _ in bound if op.form == "glyph")
            entries = [entry for entry in page.legend if entry.mark not in written]
            entries += [DefinitionRegion(bbox=[0, 0, 1000, 1000], quote=f"{activity} {mark}", mark=mark, glyph=mark, activity=activity) for mark, activity in written.items()]
            page = page.model_copy(update={"legend": entries, "legend_fully_examined": legend_read})
        pages.append((page, where, bound))
    legend: dict[str, set[tuple[str, str]]] = {}
    legend_sites: dict[str, list[EvidenceSource | None]] = {}
    controlled = any(controlled_reference(w.quote) for p, _, _ in pages for w in p.standard_references)
    for page, where, _ in pages:
        if not page.operations_fully_examined or not page.legend_fully_examined:
            outcomes.append(_gap("page-coverage", "工序或图例", f"{where}的工序或图例未核全。"))
        for entry in page.legend:
            legend.setdefault(entry.mark, set()).add((entry.activity.strip(), entry.glyph))
            legend_sites.setdefault(entry.mark, []).append(entry._site)
    legend_complete = bool(pages) and all(page.legend_fully_examined for page, _, _ in pages)
    uses: list[tuple[str, str, str, Callable[[], tuple[EvidenceSource | None, ...]]]] = []
    stations: list[str] = []
    flow_steps = {compact(op.step) for _, _, rows in pages for op, _, _ in rows}
    inspected = False
    for _, where, bound in pages:
        for op, site, category in bound:
            loc = f"{where}工序{op.step}“{op.description}”"
            if not op.step or not op.description or not op.marks_fully_examined:
                outcomes.append(_gap("operation-identity", "工序身份或分类符号", f"{loc}的工序身份或分类符号未读全。"))
                continue
            if op.form == "unknown":
                outcomes.append(_gap("operation-form", "分类标记", f"{loc}分类标记的载体未读清。"))
                continue
            if op.form == "plain_text" or not op.marks:
                # A tick or a line read with no symbol behind it is said as read, not as no mark at all.
                ticked = op.form in ("checked_lane", "linked_lane")
                said = "本工序有勾选或连线，但看不出所勾或所连的分类符号" if ticked else "本工序没有过程分类符号"
                if ticked:
                    outcomes.append(_gap(f"tick-symbol:{op.step}", "勾选或连线所指的分类符号", f"{loc}{said}。"))
                if not ticked or site is not None:
                    outcomes.append(_violation(read, f"operation-symbol:{op.step}", _OPERATION_RULE, OPERATION_SYMBOL, f"{loc}{said}（图像识读）。", site))
                continue
            names = set()
            for symbol in dict.fromkeys(op.marks):
                meanings = legend.get(symbol, set())
                if len(meanings) != 1:
                    if not meanings and legend_complete:
                        regions = sites(*(p._legend_scope for p, _, _ in pages))
                        read.facts.reads.include(regions)
                        outcomes.append(
                            _violation(
                                read,
                                f"undefined-symbol:{symbol}:{op.step}",
                                _SYMBOL_LEGEND_RULE,
                                LEGEND_COVERS,
                                f"{loc}标注的“{symbol}”在已读图例中未见定义。",
                                site,
                                *regions,
                                *(source for listed in legend_sites.values() for source in listed),
                            )
                        )
                        reason = f"{loc}的符号含义未确定，未与活动类型作比较。"
                        if not regions:
                            reason += "图例读取没有与原页区域绑定。"
                        outcomes.append(_gap(f"undefined-use:{symbol}:{op.step}", "符号含义及活动类别", reason))
                    else:
                        outcomes.append(_gap(f"symbol-meaning:{symbol}:{op.step}", "符号含义", f"{loc}的“{symbol}”没有唯一可读的图例定义。"))
                    continue
                name, shape = next(iter(meanings))
                effective = shape or symbol
                # A self-defined graphic, used uniformly with a complete legend, is standardized too; a bare code is not a graphic.
                if not graphical_mark(effective) and not controlled:
                    outcomes.append(_gap(f"code-graphic:{symbol}:{op.step}", "编码对应的图形或标准", f"{loc}未取得自定义编码“{symbol}”对应的图形或供应商受控标准声明。"))
                names.add(name)
                uses.append((category if len(op.marks) == 1 else "", name, effective, partial(tuple, (site, *legend_sites.get(symbol, (None,))))))
            is_integrated = bool(selection.integrated.search(op.description))
            if is_integrated or re.search(selection.inspection, op.description, re.I):
                inspected = True
                if not any(re.search(flow_resources.INSPECTION_NAME, name, re.I) for name in names):
                    if is_integrated and len(names) == len(set(op.marks)) and any(re.search(_PROCESSING, name, re.I) for name in names):
                        # An integrated test station drawn with the processing symbol is not "未用检验符号" (item 4).
                        stations.append(f"{loc}为集成式测试工位，以加工符号表达，不视为未用检验符号；该工位归加工还是检验，建议客户书面确认。")
                    elif is_integrated and site is not None and len(names) == len(set(op.marks)):
                        complete, notes = match_related_rows(read, StationRow(op.step, op.description, loc), flow_steps)
                        if complete:
                            stations.append(f"{loc}：{notes}")
                        else:
                            outcomes.append(_gap(f"inspection-type:{op.step}", "检验归类", f"{loc}：{notes}"))
                    elif is_integrated or not legend_complete or len(names) != len(set(op.marks)):
                        outcomes.append(_gap(f"inspection-type:{op.step}", "检验归类", f"{loc}未核实检验归类或三份文件的工位对应关系。"))
                    else:
                        outcomes.append(
                            _violation(
                                read,
                                f"inspection-symbol:{op.step}",
                                _INSPECTION_RULE,
                                INSPECTION_SYMBOL,
                                f"{loc}用的是图例中含义为{'、'.join(f'“{name}”' for name in sorted(names))}的符号（图像识读）",
                                site,
                                *(source for mark in op.marks for source in legend_sites.get(mark, (None,))),
                            )
                        )
    outcomes.extend(symbol_consistency(read, uses))
    if not inspected:
        coverage = all(page.operations_fully_examined for page, _, _ in pages)
        if coverage:
            outcomes.append(_inspection_gap(read, "未定位到已知的检验活动，是否应设检验工序须客户确认。"))
    if not outcomes:
        outcomes.append(_met(_sources(read), "已按原页逐工序核对分类符号、图例及检验活动的适用要求。（目视取证，请人工复核。）"))
    reminder = "" if controlled or any(isinstance(outcome, Undetermined) for outcome in outcomes) else STANDARD_REMINDER
    return _proof(read, *outcomes, notes=(*stations, reminder))


# Only the parts read were searched for a controlled standard: the reminder says so and does not call the symbols self-defined.
STANDARD_REMINDER = "提醒：已读部分未见所依据的受控制图标准，请在流程图上注明所依据的制图标准。"


_PROCESSING = r"加工|制造|操作|process|manufactur|operation"


def native_symbol_requirements(read, chart, legend, code_glyphs, uses, incomplete_legend, controlled_standard, symbol_locations, selection: InspectionSymbols) -> list[PointOutcome]:
    """Resolve independent stations even after another row has established a defect."""
    links: list[str] = []
    gaps: list[str] = []
    failures: list[Violated] = []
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
                    read,
                    "operation-symbol",
                    _OPERATION_RULE,
                    OPERATION_SYMBOL,
                    f"本工序的{said}",
                    cell_site(read, chart.sheet, op.rows[0], chart.operation),
                    *(examined_range(read, chart.sheet, min(op.rows), col, max(op.rows), col) for col in chart.lanes),
                )
            )
            gaps.append(f"{where}发现漏标，其他载体和该工序的符号含义未核对。")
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
        failures.append(_violation(read, "classification-graphics", _GRAPHICS_RULE, GRAPHIC_SYMBOLS, said, *lanes_read))
        gaps.append("仅核对已读分类栏的图形，未继续核对这些代码的图例和检验含义。")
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
            missing_legend = _gap("legend-coverage", "符号图例", "，".join(causes) + "，需人工复核。")
            return [*failures, missing_legend, *(_gap("symbol-scope", "分类符号", reason) for reason in gaps)]
        # Scope the finding to the cells and the legend forms that the reader checked.
        rows, columns = chart.extent()
        extent = "" if (rows, columns) == (chart.sheet.ws.max_row, chart.sheet.ws.max_column) else f"前{WHOLE_SHEET_ROWS}行、前{WHOLE_SHEET_COLS}列内"
        # A PDF has no sheet or cells: its converted table holds no text printed outside the table grid, which was not read.
        if chart.pdf:
            read_cells = f"原件转换出的表格{extent}工序行以外未读到符号图例（表格外印刷的文字未读）"
        else:
            read_cells = f"流程图工作表“{chart.sheet.title}”{extent}工序行以外的单元格中未读到符号图例"
        failures.append(_violation(read, "symbol-legend", _SYMBOL_LEGEND_RULE, LEGEND_COVERS, read_cells))
        gaps.append("图例读取仅支持两个文字形式，其他形式和未读范围需人工复核。")
        labelled = []
    for op, where in labelled:
        undefined = set(op.symbols) - legend.keys()
        if undefined and (incomplete_legend or chart.has_pictures()):
            gaps.append(f"{where}的符号在已读图例内未定义，但图例未读全")
            continue
        if undefined:
            for symbol in sorted(undefined):
                sources = tuple(cell_site(read, chart.sheet, op.rows[0], col) for col, mark in op.marks if mark == symbol)
                failures.append(
                    _violation(
                        read,
                        f"undefined-symbol:{symbol}",
                        _SYMBOL_LEGEND_RULE,
                        LEGEND_COVERS,
                        f"{where}用了符号“{symbol}”，已读到的图例中未见其定义",
                        *sources,
                        *(source for listed in symbol_locations.values() for source in listed),
                    )
                )
            gaps.append(f"{where}的图例读取仅支持两个文字形式，该符号的活动含义仍待核实。")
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
        is_integrated = bool(selection.integrated.search(op.description))
        if not (is_integrated or re.search(selection.inspection, op.description, re.I)):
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
                    read,
                    "inspection-symbol",
                    _INSPECTION_RULE,
                    INSPECTION_SYMBOL,
                    f"本工序{lanes}标的是图例中含义为{'、'.join(f'“{legend[symbol].strip()}”' for symbol in dict.fromkeys(op.symbols))}的符号",
                    cell_site(read, chart.sheet, op.rows[0], chart.operation),
                    *(examined_range(read, chart.sheet, min(op.rows), col, max(op.rows), col) for col, _ in op.marks),
                    *(source for glyph in op.symbols for source in symbol_locations.get(glyph, (None,))),
                )
            )

    for op, where in integrated:
        try:
            cite(chart.sheet, op.rows[0], chart.operation)
            station = StationRow(op.step, op.description, where, read.station_parts(chart.sheet, chart.header), read.station_targets(chart, op))
            complete, notes = match_related_rows(read, station, {compact(item.step) for item in chart.operations})
            (links if complete else gaps).append(f"{where}：{notes}")
        except ReadAbort as stop:
            if not stop.unread:
                raise
            gaps.append(f"{where}：{stop.message}")
    if failures and not gaps:
        gaps.append("分类栏以外的位置未按符号或图例核对。")
    if gaps:
        return [*failures, *(_gap("symbol-scope", "分类符号", reason) for reason in gaps)]
    return [
        _met(
            _sources(read),
            f"{_lanes_named(chart, chart.lanes)}的符号均有图例定义，检验活动已核对。"
            + "".join(f"{link}。" for link in links)
            + ("" if controlled_standard else STANDARD_REMINDER)
            + "（单元格及图形解析，请人工复核。）",
        )
    ]


def require_imprint(read: Chart, selection: ControlledImprint) -> ClauseProof:
    if read.doc.path.suffix.lower() == ".pdf":
        return check_stamps(read)
    stamp, observation, witnesses = controlled_stamp(read.doc, read.target, read.facts.reads, field=selection.field)
    if stamp == "present":
        return _proof(read, _met(witnesses, observation))
    if stamp == "unknown" or not witnesses:
        return _proof(read, _gap("stamp-unconfirmed", "受控章", observation))
    if stamp == "unreadable":
        return _proof(read, _violation(read, "unreadable-imprint", _UNREADABLE_STAMP_RULE, CONTROLLED_STAMP, ILLEGIBLE_STAMP, *witnesses, fixed_id=True), notes=(observation,))
    return _proof(read, _violation(read, "controlled-stamp", _STAMP_RULE, CONTROLLED_STAMP, observation, *witnesses))


# PFD:4: wording that names a node without stating it (a question, an example, a plan, a rate), and wording that denies it.
_HEDGED = re.compile(r"是否|如需|例如|图例|示例|禁止|不得|拟|建议|待批|待确认|未获准|未批准|已撤|已取消|不适用.{0,4}免检|不免检|不是|尚未|草案|返工率|报废率|偏差率|\?")
_DENIED = re.compile(r"不设|无需|不(?:需|进行|涉及)|未设|无独立")


_DISPOSITION = re.compile(r"(?:(?:不合格|不良)(?:品|件))?(?:隔离|返工(?:返修)?|返修|报废|偏差(?:处理|放行))|不(?:合格|良)(?:品|件)(?:处理|处置)|rework|scrap|quarantine", re.I)


_FAILED_BRANCH = re.compile(r"(?:(?:检测|检验|测试|判定)(?:结果)?[:：]?)?(?:不合格|不良|未通过)(?:品|件)?|(?:(?:test|inspection)(?:result)?[:：]?)?(?:ng|nok|fail(?:ed)?)", re.I)


def disposition_node(clause, operation):
    text = compact(clause)
    # A non-operation annotation must name the affected parts or explicitly connect failure to disposition.
    if _DISPOSITION.fullmatch(text):
        return operation or text.startswith(("不合格", "不良"))
    branch = re.split(r"→|->", text)
    return len(branch) == 2 and bool(_FAILED_BRANCH.fullmatch(branch[0]) and _DISPOSITION.fullmatch(branch[1]))


class BranchSearch(ModelObservation):
    box: NormalizedBox | None = Field(description="可辨识的完整分支及箭头两端，四个0到1000的坐标")
    fully_examined: bool


class ArrowReading(ModelObservation):
    condition: str
    destination: str
    arrow: bool


@dataclass(frozen=True)
class DrawingRead:
    witness: EvidenceSource | None = None
    reviewed_scope: str | None = None
    examined: tuple[EvidenceSource, ...] = ()
    partial: bool = False


def _diagram_page(original, version: str, sheet: str | None) -> DrawingRead:
    """Locate on the full page, then read the endpoints from that exact crop."""
    import fitz
    from PIL import Image

    page = original.number + 1

    def region(box: list[int] | None = None, label: str = "") -> EvidenceSource:
        locator: PdfPage | ExcelSheet
        if sheet is not None:
            locator = ExcelSheet(sheet=sheet)
            label = f"第{page}页" + (f" 图像区域{box}" if box else "") + label
        else:
            rect = original.rect
            area = None
            if box:
                area = fitz.Rect(*(origin + value * size / 1000 for origin, value, size in zip((rect.x0, rect.y0) * 2, box, (rect.width, rect.height) * 2))) * original.derotation_matrix
            locator = PdfPage(page=page, region=tuple(area) if area else None)
        return EvidenceSource(file_version_id=version, kind="visual", locator=locator, excerpt=label)

    frame = region()

    dpi = min(180, max(36, int(2400 * 72 / max(original.rect.width, original.rect.height))))
    image = original.get_pixmap(dpi=dpi).tobytes("png")
    found = transcribe(
        [image],
        "只定位实际工艺路线中清晰可见的不合格分支到异常处置动作的箭头，忽略图例、示例和说明性插图。用0至1000坐标圈住分支条件、箭头全长、目标文字；没有读到就返回null。"
        "只有整页所有分支和标注均已看清并核对才填fully_examined=true。局部模糊、可能漏读或无法确定箭头去向时填false。只读图，不做审核。",
        BranchSearch,
        frames=(frame,),
    )
    box = found.box
    if box is None:
        return DrawingRead(examined=(frame,)) if found.fully_examined else DrawingRead()
    left, top, right, bottom = box
    if (right - left) * (bottom - top) > 600_000:
        return DrawingRead(partial=True)
    img = Image.open(BytesIO(image))
    selected = img.crop((left * img.width // 1000, top * img.height // 1000, (right * img.width + 999) // 1000, (bottom * img.height + 999) // 1000))
    out = BytesIO()
    selected.save(out, format="PNG")
    read = transcribe(
        [out.getvalue()],
        "只抄此图中同一完整箭头的起点条件和所指目标文字，两个字段逐字写。arrow只在从条件到目标的箭头可完整跟踪时为true。空白或不可读写空字符串。不解释、不判定。",
        ArrowReading,
        frames=(region(box),),
    )
    # A rejected crop cannot establish absence on the rest of the page.
    if not read.arrow or not _FAILED_BRANCH.fullmatch(compact(read.condition)) or not _DISPOSITION.fullmatch(compact(read.destination)):
        return DrawingRead(partial=True)
    witness = region(box, f"“{read.condition}” → “{read.destination}”")
    return DrawingRead(witness=witness)


def _inspect_drawings(read: Chart, *, locate_arrow: bool) -> DrawingRead:
    """An arrow needs one located pair. Absence needs every applicable page."""
    import fitz
    from documents.excel.visual import has_region_graphics, render_xlsx_pdf

    ctx = read.scope
    version = version_of(read.target)
    suffix = read.doc.path.suffix.lower()
    examined: list[EvidenceSource] = []
    incomplete = partial = False

    def inspect(document, sheet: str | None) -> DrawingRead | None:
        nonlocal incomplete, partial
        if document.needs_pass or not len(document):
            incomplete = True
            return None
        for page in document:
            try:
                result = _diagram_page(page, version, sheet)
            except ReadAbort:
                raise
            except Exception as exc:
                raise read_failure(exc) from exc
            if result.witness:
                read.facts.reads.include((result.witness,))
                return result
            partial |= result.partial
            if not result.examined:
                incomplete = True
            examined.extend(result.examined)
        return None

    try:
        if suffix == ".pdf" and locate_arrow:
            with fitz.open(str(read.doc.path)) as pdf:
                if hit := inspect(pdf, None):
                    return hit
            scope = "已读原件各页的表格与文字行（含流程符号或作业指导引用的文字行未计入）"
        elif suffix in {".xlsx", ".xlsm", ".xls"} and ctx.workbook is not None and not read.__dict__.get("_drawings_unread"):
            source = read.printable()
            for sheet in Table(ctx).find_sheets("过程流程图"):
                if not has_region_graphics(source, sheet_name=sheet.title, cell_range=None):
                    continue
                if not locate_arrow:
                    return DrawingRead()
                rendered = render_xlsx_pdf(source, sheet_name=sheet.title, cell_range=None)
                with fitz.open(stream=rendered, filetype="pdf") as pdf:
                    if hit := inspect(pdf, sheet.title):
                        return hit
            partial |= bool(read.__dict__.get("_drawings_partial"))
            whole = all(sheet_extent(Sheet(ctx, ws)) == (ws.max_row, ws.max_column) for ws in ctx.workbook.worksheets)
            scope = ("已读完各工作表单元格" if partial else "已读完流程图单元格") if whole else "已读" + READ_EXTENT
            if not partial:
                scope += "与绘图层标注" if examined else "与绘图层（流程图页没有图形）"
        else:
            return DrawingRead()
    except ReadAbort:
        raise
    except _UNREAD:
        return DrawingRead()
    if incomplete:
        return DrawingRead(partial=partial)
    if examined:
        read.facts.reads.include(examined)
        scope += f"，并逐页查看原图中的不合格分支箭头（共{len(examined)}页）"
    return DrawingRead(reviewed_scope=scope, examined=tuple(examined), partial=partial)


def _phrases(text: str) -> Iterable[str]:
    return (_text(part) for part in re.split(r"[\r\n；;。]", text) if part.strip())


def _naming(node: str, phrase: str, operation: bool) -> Literal["written", "node", "unclear"] | None:
    """Only an affirmative declaration, not a mention of one, establishes an exemption."""
    if not phrase or _HEDGED.search(phrase):
        return None
    spec = NODES[node]
    text = compact(phrase)
    if re.search(spec.declaration, text):
        if re.fullmatch(rf"(?:(?:提交说明|说明|备注):)?(?:本产品|本工艺|本项目|本流程)?(?:(?:单件试制|整批直发),?)?(?:{spec.declaration})", text):
            return "written"
        return "unclear"
    if re.search(spec.operation, phrase, re.I) and not _DENIED.search(phrase) and (disposition_node(phrase, operation) if node == "异常处理" else operation):
        return "node"
    return None


def _node_statements(read: Chart, witnessed: dict[str, SearchHit], unclear: set[str]) -> tuple[bool, list[EvidenceSource], list[Original]]:
    """Locate declarations in submitted notes. An unclassified or unread original may still hold one."""
    import fitz

    def record(text: str, source: EvidenceSource, location: str, title: EvidenceSource | None = None) -> None:
        for phrase in _phrases(text):
            for node in NODES.keys() - witnessed.keys():
                status = _naming(node, phrase, False)
                if status == "written" and compact(phrase) in compact(source.excerpt):
                    witnessed[node] = SearchHit((title, source) if title else (source,), f"{node}按提交说明（{location}）“{phrase}”")
                elif status in {"written", "unclear"}:
                    unclear.add(node)

    known_types = {name for kind in PpapDocumentType if kind != PpapDocumentType.UNKNOWN for name in kind.value}
    # UAES also freezes file-type codes, including the reference-only purchased-parts plan.
    known_types.update(leaf.source_type for leaf in LEAVES["UAES"])
    known_types.add("E12")
    classified = {item.audit_id for kind, items in read.batch.by_doc_type.items() if kind in known_types for item in items}
    pending = bool(read.batch.unavailable_files)
    unclassified: list[Original] = []
    regions: list[EvidenceSource] = []
    for item in read.batch.by_audit_id.values():
        if item.audit_id == read.target.audit_id:
            continue
        name = original_name(item)
        named = "提交说明" in name
        suffix = Path(item.file_url).suffix.lower()
        if suffix == ".pdf" and (named or item.audit_id not in classified):
            version = version_of(item)
            title = None
            if not named:
                with fitz.open(item.file_url) as pdf:
                    if not len(pdf) or pdf.needs_pass:
                        pending = True
                        continue
                    heading = next((line for line in pdf[0].get_text().splitlines() if line.strip()), "")
                if compact(heading) != "提交说明":
                    unclassified.append(Original(version, Path(item.file_url)))
                    continue
                title = evidence_source(version, {"kind": "pdf_page", "page": 1}, heading)
            for number, text in enumerate(pdf_page_text(str(item.file_url)), 1):
                locator = {"kind": "pdf_page", "page": number}
                for line in text.splitlines():
                    record(line, evidence_source(version, locator, line), f"{name}第{number}页", title)
                regions.append(evidence_source(version, locator, ""))
            pending |= bool(unread_text_reason(item.file_url))
            continue
        if suffix not in {".xls", ".xlsx", ".xlsm"}:
            pending |= named or item.audit_id not in classified
            continue
        with read.reading(item, read.DOCUMENT_MODULE.PDF_SPECS) as ctx:
            for ws in ctx.workbook.worksheets:
                if not named and "提交说明" not in ws.title:
                    pending |= item.audit_id not in classified
                    continue
                sheet = Sheet(ctx, ws)
                rows, cols = sheet_extent(sheet)
                for cell in sheet.scan_non_empty(row_min=1, row_max=rows, col_min=1, col_max=cols):
                    source = read.facts.cite(sheet, cell.row_index, cell.col_index, read_original_text=True)
                    record(str(cell.value()), source, f"{name}，{sheet.title}第{cell.row_index}行")
                    if len(witnessed) == len(NODES):
                        return False, [], []
                region = checked_text_range(read, sheet, 1, 1, rows, cols) if (rows, cols) == (ws.max_row, ws.max_column) else None
                if region is None:
                    pending = True
                else:
                    regions.append(region)
    return pending, regions, unclassified


class StatementLayout(ModelObservation):
    anchor: str
    declarations: list[str]
    unclear: list[str]


def _check_attachments(attachments: list[Original]) -> tuple[EvidenceSource, ...]:
    """An unclassified PDF may be a submission note. Check its text and the complete visual surface."""
    import fitz

    if not survey.enabled(StatementLayout):
        return ()
    frames = []
    for doc in attachments:
        with fitz.open(doc.path) as pdf:
            if not len(pdf):
                return ()
            for page in pdf:
                text = page.get_text()
                if not text.strip() or any(_naming("异常处理", phrase, False) for phrase in _phrases(text)):
                    return ()
                result = survey.read_page(
                    doc,
                    page,
                    "检查提交说明。anchor 优先照抄一个清楚的连续中文栏名，没有中文才抄一个原文词组。不要拼接双语、翻译或改拼写。"
                    "declarations 逐字摘录涉及不设置异常处理、返修、隔离、报废或偏差处理工序的说明，含疑似豁免。"
                    "unclear 填写有遮挡、看不清或疑似漏读相关说明的区域。没有对应内容用空数组。",
                    StatementLayout,
                )
                if not result:
                    return ()
                view, frame = result
                if view.unclear or view.declarations or not survey.has_anchor(view.anchor, text):
                    return ()
                frames.append(frame)
    return tuple(frames)


class FlowLink(ModelObservation):
    origin: str
    destination: str


class FlowGap(ModelObservation):
    role: Literal["step", "route", "branch", "disposition", "exemption", "unknown"]
    location: str


class FlowLayout(ModelObservation):
    steps: list[str]
    links: list[FlowLink]
    branch_labels: list[str]
    disposition_notes: list[str]
    unresolved: list[FlowGap]


_FLOW_LAYOUT = (
    "沿流程图逐行读。steps 按印刷顺序逐个抄工序号（不含版次和图例）。branch_labels 抄每处分支的条件及所指去向，包括不合格、返修和例外路线。"
    "disposition_notes 抄图上另写的异常处置、豁免或不设某工序的说明。未出现的项目用空数组。"
    "links 逐个记图中箭头两端绑定的工序号 origin、destination，没有箭头填空数组。"
    "unresolved 只记录妨碍核对工序 step、路线 route、分支 branch、异常处置 disposition 或豁免 exemption 的未读位置及角色。"
    "用途不明、有遮挡而不能排除上述信息时 role 填 unknown。已确认是产品特性或尺寸公差的标注，无需辨认其具体数值或特性等级。"
)


def _route_detail(doc: Original, title: str, width: int, rows: list[int]) -> tuple[str | None, str] | None:
    """Only use original vector directions when they span exactly one unbranched chain of operation rows."""
    if doc.path.suffix.lower() not in {".xlsx", ".xlsm"}:
        return None, ""
    lines = [d.arrow for d in placed_drawings(str(doc.path), title) if d.connector]
    if not lines:
        return None, ""
    arrows = sorted((a for a in lines if a), key=lambda a: a.end)
    if len(arrows) != len(lines) or len(arrows) != len(rows) - 1:
        return None
    edges = []
    for arrow, origin, destination in zip(arrows, rows[:-1], rows[1:], strict=True):
        # An endpoint on the dividing line is not assigned to the previous
        # operation until the independent visual observation binds the pair.
        border = arrow.starts_on_top_edge and origin + 1 == arrow.start[0] == destination
        if arrow.end[0] != destination or not (arrow.start[0] == origin or border):
            return None
        edges.append(ref(*arrow.start) + ("上边界" if border else "") + "→" + ref(*arrow.end))
    right = min(width, 1 + max(max(a.start[1], a.end[1]) for a in arrows))
    return f"A{rows[0]}:{ref(rows[-1], right)}", "原件矢量端点为" + "、".join(edges) + "。结合图形和工序号逐一核对，端点落在边界时须核实所属工序，不按行号推测。"


def _flow_regions(read: Chart, expected: list[tuple[Sheet, int, int, str]]) -> tuple[EvidenceSource, ...]:
    """Only an independently traced unbranched route with the same complete step sequence closes this gap."""
    import fitz

    if not expected or not survey.enabled(FlowLayout):
        return ()
    frames = []

    def collect(result: tuple[FlowLayout, EvidenceSource] | None, sequence: list[str], *, vector: bool = False) -> bool:
        if not result:
            return False
        layout, source = result
        if layout.unresolved or layout.branch_labels or layout.disposition_notes or list(map(compact, layout.steps)) != sequence:
            return False
        if vector or layout.links:
            pairs = [(compact(link.origin), compact(link.destination)) for link in layout.links]
            if len(set(sequence)) != len(sequence) or sorted(pairs) != sorted(zip(sequence, sequence[1:])):
                return False
        frames.append(source)
        return True

    if read.doc.path.suffix.lower() == ".pdf":
        with fitz.open(read.doc.path) as pdf:
            pages: dict[int, list[str]] = {}
            for sheet, row, column, step in expected:
                number = 1 if len(pdf) == 1 else read.facts.page_of(sheet.ws, row, column)
                if number is None or not 1 <= number <= len(pdf):
                    return ()
                # Conversion can join consecutive step numbers in one cell on this page.
                pages.setdefault(number, []).extend(step.split())
            for page in pdf:
                if not (sequence := pages.get(page.number + 1)) or not collect(survey.read_page(read.doc, page, _FLOW_LAYOUT, FlowLayout), sequence):
                    return ()
    else:
        for ws in read.scope.workbook.worksheets:
            height, width = sheet_extent(Sheet(read.scope, ws))
            if (height, width) != (ws.max_row, ws.max_column) or ws.sheet_state != "visible":
                return ()
            area = native_range_site(read.doc, ws.title, 1, 1, height, width)
            if drawing_rows(read.doc, ws.title, height, width) is None:
                return ()
            if area is None or not readable_text(read.doc, ws.title, 1, height):
                return ()
            operations = [(row, compact(step)) for sheet, row, _, step in expected if sheet.ws is ws]
            if not operations:
                return ()
            detail = _route_detail(read.doc, ws.title, width, [row for row, _ in operations])
            if detail is None:
                return ()
            zoom, vectors = detail
            frames.append(area)
            view = survey.read_sheet(read.doc, ws.title, f"A1:{ref(height, width)}", _FLOW_LAYOUT + vectors, FlowLayout, detail=zoom)
            if not collect(view, [step for _, step in operations], vector=bool(vectors)):
                return ()
    return tuple(frames)


def cover_groups(criterion: SearchCriterion, read: Chart) -> SearchFacts:
    ctx = read.scope
    pdf = str(read.doc.path).lower().endswith(".pdf")
    unread_pages = read.unread_pages() if pdf else []
    # Four existential node classes may be proved on different flow sheets. Do not require a unique chart.
    places, cells_at, lines_at = [], {}, {}
    steps: list[tuple[Sheet, int, int, str]] = []
    # Without an operation table no row is read as an operation: node names in cells count only as written declarations.
    located = False
    # Flow sheets whose operation table was left open (UNABLE): their rows were read as cells only, which the wording says.
    unlocated: list[str] = []
    for sheet in Table(ctx).find_sheets("过程流程图") if ctx.workbook is not None else []:
        height, width = sheet_extent(sheet)
        try:
            section = sheet.section("流程区")
            column = section.column("过程描述").header_col
            step_column = section.column("工序号").header_col
        except ReadAbort as stop:
            if stop.decision not in {Decision.NG, Decision.UNABLE}:
                raise
            unlocated.append(f"“{sheet.title}”")
            continue
        if section.resolved.header_row > height or max(column, step_column) > width:
            unlocated.append(f"“{sheet.title}”")
            continue
        located = True
        for row in section.rows("工序号", "过程描述"):
            if row.row_index > height:
                break
            step, desc = _text(row.value("工序号")), _text(row.value("过程描述"))
            # Only rows numbered with digits are read as operations; other rows count as cells, which the wording says.
            if not desc or not re.fullmatch(r"[\d.\s/、,，-]+", step):
                continue
            loc = f"“{sheet.title}”第{row.row_index}行，工序{step}"
            cells_at[loc] = sheet, row.row_index, column
            places.append((loc, desc, True))
            steps.append((sheet, row.row_index, step_column, step))
    for sheet, row, col, text in read.cells(ctx):  # type: ignore[assignment]
        loc = f"“{sheet.title}”第{row}行第{col}列"
        cells_at[loc] = sheet, row, col  # type: ignore[assignment]
        # Only specific written declarations or disposition instructions outside confirmed operation-name cells.
        places.append((loc, text, False))
    # Text lines of a PDF holding a flow symbol or a work-instruction reference are not read.
    skipped = skipped_candidate = False
    if pdf:
        for line_number, (page, line, region) in enumerate(read.page_lines(), start=1):
            text = _text(line)
            if text and (any(sym in text for sym in flow_resources.SYMBOLS) or re.search(r"[《》]|instruction|作业指导", text, re.I)):
                skipped = True
                skipped_candidate |= bool(re.search(NODES["异常处理"].operation + "|" + NODES["异常处理"].declaration, text, re.I))
            elif text:
                loc = f"第{page}页（文本行{line_number}）"
                places.append((loc, text, False))
                lines_at[loc] = (region, line)
    for loc, annotation, source, explicit_node in read.node_annotations(ctx):
        cells_at[loc] = source
        places.append((loc, annotation, explicit_node))
    witnessed: dict[str, SearchHit] = {}
    unclear: set[str] = set()
    for node in NODES:
        for loc, raw, operation in places:
            for phrase in _phrases(raw):
                if not (how := _naming(node, phrase, operation)):
                    continue
                if how == "unclear":
                    unclear.add(node)
                    continue
                via = "按书面说明" if how == "written" else ""
                if loc in cells_at:
                    source = read.facts.cite(*cells_at[loc])
                else:
                    source = read.facts.reads.record(*lines_at[loc])
                witnessed[node] = SearchHit((source,), f"{node}{via}（{loc}）“{phrase[:90]}”")
                break
            if node in witnessed:
                break

    pending_statement, statement_regions, attachments = _node_statements(read, witnessed, unclear) if len(witnessed) < len(NODES) else (False, [], [])
    missing = [node for node in NODES if node not in witnessed]

    def gap(code: str, label: str, reason: str) -> UnreadGap:
        return UnreadGap(point_id=code, scope_label=label, reason=reason)

    def pending(*errors: UnreadGap) -> SearchFacts:
        return SearchFacts({**witnessed, **dict.fromkeys(missing, errors)})

    if missing and not places:
        return pending(gap("flow-text", "控制节点", "过程流程图未能读出任何工序或文字，需人工复核。"))
    if not missing:
        return SearchFacts(witnessed)
    drawings = _inspect_drawings(read, locate_arrow=missing == ["异常处理"])
    if missing == ["异常处理"] and drawings.witness:
        witnessed["异常处理"] = SearchHit((drawings.witness,), "异常处理" + drawings.witness.excerpt)
        return SearchFacts(witnessed)
    if unread_pages:
        pages = "、".join(map(str, unread_pages))
        return pending(gap("unread-pages", "控制节点或书面说明", f"流程图含扫描页，请人工复核。未读页：{pages}。"))
    leads = [f"{loc}“{raw[:65]}”" for loc, raw, _ in sorted(places, key=lambda entry: not entry[0].startswith("第")) if re.search(r"分选|sorting", raw, re.I)]
    clue = f"；原件有{leads[0]}，未从该表述确认异常去向" if "异常处理" in missing and leads else ""
    if not located and any(_naming(node, phrase, True) == "node" for node in missing for _, text, _ in places for phrase in _phrases(text)):
        return pending(gap("unlocated-operations", "工序行", "原件中有可能对应缺失节点的文字，但未定位到工序或标注，需核实。"))
    if unlocated:
        reason = f"工作表{'、'.join(unlocated)}未定位到工序表，无法确认{'、'.join(missing)}是否缺失"
        return pending(gap("unlocated-operations", "工序行", reason))
    if attachments:
        additional = _check_attachments(attachments) if missing == ["异常处理"] and not pending_statement else ()
        pending_statement |= not additional
        statement_regions.extend(additional)
        read.facts.reads.include(additional)
    if missing == ["异常处理"] and not (pending_statement or skipped_candidate or drawings.partial or "异常处理" in unclear or read.__dict__.get("_drawings_unread")):
        if (not pdf or not drawings.reviewed_scope or skipped) and (regions_read := _flow_regions(read, steps)):
            read.facts.reads.include(regions_read)
            drawings = DrawingRead(reviewed_scope="已逐项核对工序号、分支去向与说明", examined=regions_read)
            skipped = False
    if not drawings.reviewed_scope:
        reason = f"尚未取得{'、'.join(missing)}的对应工序、标注或书面说明{clue}。请工程复核。"
        return pending(gap("node-coverage", "控制节点", reason))

    gaps: list[UnreadGap] = []
    if skipped:
        gaps.append(gap("node-lines", "其他页面文字行", "含符号或作业指导引用的文字行未作节点核对。"))
    if drawings.partial:
        gaps.append(gap("node-annotations", "图形标注", "部分标注尚未核对。"))

    if uncertain := [node for node in missing if node in unclear]:
        gaps.append(gap("node-statement", "、".join(uncertain), "原文提到节点豁免，但未能确认是本次有效声明。"))
    if pending_statement:
        gaps.append(gap("node-submission", "节点的补充说明", "本轮有关联原件尚未核实是否含节点豁免说明。"))

    # Declarations may be anywhere in the chart. A failure needs a complete, readable search of all those cells.
    regions: list[EvidenceSource] = list(drawings.examined)
    if not pdf and not gaps and not any(source.kind == "structure" for source in regions):
        for ws in ctx.workbook.worksheets if ctx.workbook else ():
            sheet = Sheet(ctx, ws)
            rows, cols = sheet_extent(sheet)
            if (rows, cols) != (ws.max_row, ws.max_column):
                gaps.append(gap("node-extent", "控制节点未读行列", f"仅核对{READ_EXTENT}，表格其余范围未读。"))
                break
            site = checked_text_range(read, sheet, 1, 1, rows, cols)
            if site is None:
                gaps.append(gap("node-region", "控制节点查找范围", "原件表格中仍有无法核实的单元格。"))
                break
            regions.append(site)
    if not regions and not gaps:
        gaps.append(gap("node-region", "控制节点查找范围", "未能在原件定位完整的节点查找范围。"))
    if gaps:
        return pending(*gaps)

    absent = {node: f"流程图没有{NODES[node].missing_operation}" if located else f"流程图里找不到列有工序号的工序表，文字中也没有{NODES[node].missing_statement}" for node in missing}
    inspected = (*regions, *statement_regions)
    return SearchFacts({**witnessed, **{key: ClosedSearch(inspected, reason, drawings.reviewed_scope) for key, reason in absent.items()}})


def visual_requirements(read: Chart, fields: dict[str, str], description: str) -> ClauseProof:
    """Use only located observations. Evidence unavailability is not a negative answer."""
    reading, error = read_visual_fields(read.target, fields, native=False)
    read.facts.reads.include(reading.sources)
    if error is not None:
        if error.status == "ERR":
            raise ClauseReadError(error.message, read.facts.reads.evidence, priority="P1")
        return _proof(read, _gap("visual-mark-reading", description, error.message))
    quotes = {"key_operation": _KEY_RULE, "characteristic_marks": _FEATURE_RULE}
    outcomes: list[PointOutcome] = []
    for key in fields:
        state = is_present(reading.state(key), unreadable=None)
        requirement, observation = MARK_POINTS[key]
        if state is False:
            outcomes.append(_violation(read, key, quotes[key], requirement, observation, *visual_witnesses(reading, key, False)))
        elif state is None:
            outcomes.append(_gap(f"visual-mark:{key}", requirement, "需人工确认原件。"))
    if not outcomes:
        outcomes.append(_met(_sources(read), "已从原件图像核实：" + description))
    return _proof(read, *outcomes)


def check_stamps(read: Chart) -> ClauseProof:
    """A legible stamp and absence of illegible marks are separate requirements."""
    unknown, unclear, negatives = [], [], []
    positive: list[str] = []
    checked: list[EvidenceSource] = []
    doubtful: list[EvidenceSource] = []

    def observed(locator, text):
        source = evidence_source(read.doc.file_version_id, locator, text, visual=True)
        read.facts.reads.include((source,))
        checked.append(source)

    # Consume the initial readings in order before appending any supplementary observations.
    for n, whole, crop, locator, gap in tuple(read.stamp_pages()):
        if gap:
            unknown.append(gap)
            continue
        controlled = whole.controlled_stamp
        if whole.fully_examined is True and whole.seal_present is False and controlled is not True and not whole.bbox:
            negatives.append(n)
            observed(locator, "整页未见印迹")
            continue
        if crop is None:
            unknown.append(f"第{n}页未能定位或确认印迹")
            continue
        text = _text(crop.text)
        matches = controlled_label(text)
        if crop.seal_present is True:
            if all_of((controlled is True, crop.legible is True, matches)) is True:
                observed(locator, text)
                positive.append(f"原件第{n}页的印迹内可读“{text[:80]}”（全页定位后读印迹局部，请对照原件核实）。")
                if not whole.fully_examined:
                    unknown.append(f"第{n}页其他印迹尚未核实")
                continue
            if controlled is None and crop.legible is False and not matches:
                observed(locator, "疑似印章图形，章内受控标识不可辨")
                doubtful.append(checked[-1])
                unclear.append(n)
                continue
            if whole.fully_examined is True and controlled is False and crop.legible is True and text and not matches:
                observed(locator, text)
                negatives.append(n)
                continue
        if whole.fully_examined and controlled is None and crop.seal_present is False and not text:
            view = read.imprint_context(n, locator)
            if view and view[0].other_seals is False:
                observed(locator, "签署区图形为手写签名")
                checked.append(view[1])
                read.facts.reads.include((view[1],))
                negatives.append(n)
                continue
        unknown.append(f"第{n}页整页与局部读数未能共同确认印迹性质")
    gaps = [_gap("stamp-pages", "页面印迹", "；".join(unknown[:6]) + "；需人工复核。")] if unknown else []
    if unclear:
        detail = f"第{'、'.join(map(str, unclear))}页图像识读定位到疑似印章并核对局部，未能辨认章内文字或受控标识，请人工复核。"
        return _proof(read, _violation(read, "unreadable-imprint", _UNREADABLE_STAMP_RULE, CONTROLLED_STAMP, ILLEGIBLE_STAMP, *doubtful, fixed_id=True), *gaps, notes=(detail,))
    if gaps:
        return _proof(read, *gaps)
    if positive:
        return _proof(read, Met(witnesses=tuple(checked), summary="；".join(positive)))
    if not negatives:
        return _proof(read, _gap("stamp-no-observation", "页面印迹", "没有取得可核实的页面观察，需人工复核。"))
    return _proof(read, _violation(read, "controlled-stamp", _STAMP_RULE, CONTROLLED_STAMP, NO_STAMP, *checked), notes=(f"已逐页查看原件全部{len(negatives)}页（原件图像目视识读，请对照原件核实）。",))


def match_related_rows(read: Chart, station: StationRow, flow_steps: set[str]) -> tuple[bool, str]:
    """An alternative witness requires the same station across all three source documents."""
    names = {read.station_name_key(station.name)}
    parts = set(station.parts)
    targets = {compact(value) for value in station.targets}
    facts, gaps = [], []
    for kind, label in (("潜在过程失效模式及后果分析", "PFMEA"), ("控制计划", "控制计划")):
        try:
            files = read.batch_files(kind)
            if len(files) != 1:
                gaps.append(f"{label}{'同批未提交' if not files else '同批有多份，对端不唯一'}")
                continue
            source = files[0]
            if not str(source.file_url).lower().endswith((".xlsx", ".xlsm", ".xls")):
                gaps.append(f"{label}的原件表格尚未能按栏定位")
                continue
            with read.reading(source, flow_resources.PDF_SPECS) as ctx:
                matches = [row for ws in ctx.workbook.worksheets for row in read.station_rows(Sheet(ctx, ws), label, station.step, flow_steps)]
        except UnavailableSourceError:
            gaps.append(f"{label}原件不可用")
            continue
        except ReadAbort as stop:
            if not stop.unread:
                raise
            gaps.append(f"{label}：{stop.message}")
            continue
        if not matches:
            gaps.append(f"{label}未定位到同号工序的表格行")
        for row in matches:
            names.add(read.station_name_key(row.name))
            parts.update(row.parts)
            targets.update(compact(value) for value in row.targets)
            facts.append(f"{label}{row.location}同号，工序名“{row.name or '空白'}”")
    if not compact(station.step) or not all(names) or len(names) != 1:
        gaps.append("三表的工序号与工序名称未能完全对应")
    if len(parts) > 1:
        gaps.append("零件号冲突：" + "、".join(sorted(parts)))
    if len(targets) > 1:
        gaps.append("测试对象冲突：" + "、".join(sorted(targets)))
    conclusion = "未证实三表对应，不能套用加工符号例外" if gaps else "三表工序号与工序名称完全对应"
    return not gaps, "；".join([*facts, *gaps, conclusion])
