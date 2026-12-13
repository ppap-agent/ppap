"""Clause declarations; the field names, thresholds and exception policies belong to the rule that uses them."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import partial
from io import BytesIO
from itertools import groupby
from pathlib import Path
from typing import Literal

from documents.files.text_rows import pdf_page_text, unread_text_reason
from documents.table.reader import visual_region
from pydantic import Field

from audit.checker_lib.uaes.diagnostic_sites import cell_site, checked_text_range, examined_range, native_range_site, native_text_table, occurrence, sites
from audit.checker_lib.uaes.flowchart import FlowChart, controlled_reference, graphical_mark
from audit.checker_lib.uaes.materials import own_drawings, untyped_drawings
from audit.checker_lib.uaes.process_flow import (
    _UNREAD,
    READ_EXTENT,
    Chart,
    DefinitionRegion,
    _text,
)
from audit.checker_lib.uaes.process_flow_rules import _SYMBOLS, NODES
from audit.checker_lib.uaes.resources import WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS
from audit.checker_lib.uaes.resources import flowchart as flow_resources
from audit.checker_lib.uaes.tables import sheet_extent
from audit.checker_lib.uaes.visual import controlled_label, controlled_stamp, transcribe_field
from audit.clauses import ClauseReadError, read_failure
from audit.contracts import EvidenceSource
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
from audit.tools.audit_diagnostics import visual_witnesses
from audit.tools.batch import original_name, version_of
from audit.tools.compare import all_of, compact, same_unique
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
    sources = _sources(read)
    unique: list[PointOutcome] = []
    used: set[str] = set()
    for outcome in dict.fromkeys(outcomes):
        if isinstance(outcome, (Violated, Undetermined)):
            point = outcome.defect if isinstance(outcome, Violated) else outcome.gap
            point_id = point.point_id
            index = 2
            while point_id in used:
                point_id = f"{point.point_id}#{index}"
                index += 1
            if point_id != point.point_id:
                suffix = point.model_copy(update={"point_id": point_id})
                outcome = outcome.model_copy(update={"defect" if isinstance(outcome, Violated) else "gap": suffix})
            used.add(point_id)
        unique.append(outcome)
    unread = tuple(outcome.gap for outcome in unique if isinstance(outcome, Undetermined) and isinstance(outcome.gap, UnreadGap))
    count = max(1, len(sources))
    return ClauseProof(outcomes=tuple(unique), notes=tuple(text for text in notes if text), scope=ReadScope(total=count, checked=count, unread=unread, searched_sources=sources))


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


def require_marks_and_legend(read: Chart, selection: FeatureLegend) -> ClauseProof:
    ctx = read.scope
    if pages := read.pictured_pages():
        return _unread_pages(read, pages, "关键工序标记、特性符号和图例", "流程图含扫描页，关键工序标记、特性符号和图例要看原页图形，全图关键标识未能核实，未对扫描页作图像识读。")
    try:
        chart = read.chart(ctx)
        if chart is not None and chart.unread_operations:
            return _proof(read, *(_gap("key-mark-layout", "关键工序标记和特性栏", reason) for reason in chart.unread_operations))
        marked = None if chart is None else chart.key_operation()
    except ReadAbort as stop:
        if stop.decision != Decision.UNABLE:
            raise
        return _proof(read, _gap("key-mark-layout", "关键工序标记和特性栏", stop.message))
    failures: list[Violated] = []
    unread_features: list[Undetermined] = []
    key_range_unread = False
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
        # The graphic forms were read where key_operation looked: a PDF's one header page, a spreadsheet's whole-cell
        # styles (in-cell rich text, conditional formats and drawn lines were not).
        plain_style = ("表头所在页工序区的" if chart.pdf else "") + "工序号和过程描述栏也没有只用在部分工序上的加粗、底色或虚框"
        if not chart.pdf and (not where or None in where):
            marked = None
            key_range_unread = True
            unread_features.append(_gap("key-operation-reading", "关键工序标记", "原件工序号或过程描述区域含未读内容，无法确认均未标记。"))
        else:
            failures.append(_violation(read, "key-operation", _KEY_RULE, KEY_OPERATION, f"工序行的{read_cols}没有 K、★、◆ 标记，{plain_style}", *where))
    cells = [] if chart is None else read.cells(ctx)
    symbols: set[str] = set()
    legend_scope = []
    others = ""
    if chart is not None:
        # A legend explains a mark; only an operation's own feature cells can show that it was used.
        header = chart.header
        _rows, columns = sheet_extent(chart.sheet)
        roles = (*selection.columns, "产品特性", "过程特性", "product characteristic", "process characteristic")
        special = [column for column in range(1, columns + 1) if any(word in compact(chart.text(header, column)) for word in map(compact, roles))]
        op_rows = set(chart.operation_rows())
        for row in sorted(op_rows):
            texts = [chart.text(row, column) for column in special]
            marked_cells = [(column, mark[0]) for column, text in zip(special, texts, strict=True) for mark in selection.mark.finditer(text)]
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
                            read,
                            "feature-classification",
                            _FEATURE_RULE,
                            FEATURE_MARK,
                            f"{named}写有“{quoted}”，没有 CC、SC、YC、YS、★、◆ 符号",
                            *(cell_site(read, chart.sheet, row, col) for col in feature_cols),
                            *lane,
                        )
                    )
                    continue
                unread_features.append(_gap(f"feature-image:{row}", "特性符号", f"第{row}行特性栏的图形未核实。"))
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
            untyped, unresolved = untyped_drawings(read.batch, read.target.audit_id, read_image=transcribe_field, witness=witness, cache=cache)
            peers = [*read.batch_files("图纸", "产品图纸"), *(item for item, _ in untyped)]
            drawings, excluded = own_drawings(peers, str(read.doc.path), read_image=transcribe_field, witness=witness, version=read.doc.file_version_id, cache=cache)
            others = f"同批{'；'.join(excluded)}，不据以核对特殊特性列是否漏标。" if excluded else ""
            counterparts = [kind for kind, found in (("控制计划", read.batch_files("控制计划")), ("图纸", drawings)) if found]
            if not counterparts and unresolved:
                return _proof(
                    read, _gap("related-drawings", "特性标记", f"过程流程图各工序行的特性栏均为空白；同批有未识别类型的原件，尚不能排除其中有本零件的图纸：{'、'.join(unresolved[:4])}，需人工复核。")
                )
            if counterparts:
                return _proof(read, _gap("related-features", "特性标记", f"过程流程图各工序行的特性栏均为空白；同批次有{'、'.join(counterparts)}，尚未读取其中是否确有特殊特性，需人工复核。"))
    legend_cells = [
        (sheet, row, column, text)
        for sheet, row, column, text in legend_scope
        if any(symbol in text for symbol in symbols) and selection.legend.search(text.replace(next((s for s in symbols if s in text), ""), ""))
    ]
    key_legend = [text for _sheet, _row, _column, text in legend_scope if re.search(r"(?<![A-Za-z])K\d*(?![A-Za-z])|[★◆]", text) and selection.legend.search(text)]
    # Ask for missing observations only. Until both kinds of legend are identified, read the
    # characteristic and legend together so that a graphic cannot validate an unrelated legend.
    have_characteristic_and_legend = all_of((bool(symbols), all(any(symbol in entry[3] for entry in legend_cells) for symbol in symbols), bool(key_legend))) is True
    facts = {"key_operation": marked, "characteristic_marks": have_characteristic_and_legend, "legend": have_characteristic_and_legend}
    if failures or key_range_unread:
        # Only what the read itself proved is said; no further reading is asked for, so an item left open keeps the
        # diagnosis incomplete instead of growing the findings.
        unmarked = any(failure.defect.point_id.startswith("feature-classification") for failure in failures)
        proved = {"key_operation": marked is False or key_range_unread, "characteristic_marks": unmarked}
        labels = {"key_operation": "关键工序标记", "characteristic_marks": "特性符号", "legend": "图例或注释"}
        return _proof(read, *failures, *unread_features, *(_gap(name, labels[name], "该项仍缺少原件依据。") for name in read.KEY_MARKS if facts[name] is not True and not proved.get(name, False)))
    if all_of(facts.values()) is not True:
        fields = {name: text for name, text in read.KEY_MARKS.items() if facts[name] is not True}
        found = visual_requirements(read, fields, "关键工序、特性标记和标记定义")
        return found.model_copy(update={"notes": (*found.notes, others)}) if others and found.status == "PASS" else found
    sheet, row, column, text = legend_cells[0]
    read.cite(sheet, row, column)
    return _proof(read, _met(_sources(read), f"工序有关键工序标记；特性列有符号{'、'.join(sorted(symbols))}；图例/注释“{text[:60]}”说明了标识含义。"), notes=(others,))


def compare_symbols(read: Chart, selection: InspectionSymbols) -> ClauseProof:
    ctx = read.scope
    if pages := read.pictured_pages():
        return _unread_pages(read, pages, "工序图形符号及检验活动", "流程图有扫描页，图形符号要看原页图形，不能从其余页面认定全图符号及检验活动，未对扫描页作图像识读。")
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

    # Every sheet is compared first; the other files are read for integrated test stations only when no sheet proved a
    # failure, so a failure on a later sheet is not found after those reads.
    finishes: list[Callable[[bool], list[PointOutcome]]] = []
    proved = False
    for chart in charts:
        try:
            failed, finish = native_symbol_requirements(read, chart, legend, code_glyphs, uses, incomplete_legend, controlled_standard, symbol_locations, selection)
            proved |= failed
            finishes.append(finish)
        except ReadAbort as stop:
            if stop.decision != Decision.UNABLE:
                raise
            outcomes.append(_gap("flow-table", "工序表", stop.message))
        any_inspections |= any(selection.integrated.search(op.description) or re.search(selection.inspection, op.description, re.I) for op in chart.operations)
    for finish in finishes:
        try:
            outcomes.extend(finish(proved))
        except ReadAbort as stop:
            if stop.decision != Decision.UNABLE:
                raise
            outcomes.append(_gap("flow-table", "工序表", stop.message))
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


def compare_page_observations(read: Chart, selection: InspectionSymbols = _SYMBOLS) -> ClauseProof:
    """Use the independently located legend, then compare individual observed operations in code."""
    native = read.native_symbols()
    pages = []
    # The text layer is the original's own characters: where it binds one glyph to a step or a legend line,
    # it replaces the visual transcription of that glyph.
    for number, (page, where) in enumerate(read.symbol_pages(), start=1):
        steps, written = native.get(number, ({}, {}))
        if steps or written:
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
    controlled = any(controlled_reference(w.quote) for p, _ in pages for w in p.standard_references)
    outcomes: list[PointOutcome] = []
    for page, where in pages:
        if not page.operations_fully_examined or not page.legend_fully_examined:
            outcomes.append(_gap("page-coverage", "工序或图例", f"{where}的工序或图例未核全。"))
        for entry in page.legend:
            legend.setdefault(entry.mark, set()).add((entry.activity.strip(), entry.glyph))
            legend_sites.setdefault(entry.mark, []).append(entry._site)
    legend_complete = bool(pages) and all(page.legend_fully_examined for page, _ in pages)
    uses: list[tuple[str, str, str, Callable[[], tuple[EvidenceSource | None, ...]]]] = []
    stations: list[str] = []
    inspected = False
    for page, where in pages:
        for op in page.operations:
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
                if not ticked or op._site is not None:
                    outcomes.append(_violation(read, f"operation-symbol:{op.step}", _OPERATION_RULE, OPERATION_SYMBOL, f"{loc}{said}（图像识读）。", op._site))
                continue
            names = set()
            for symbol in dict.fromkeys(op.marks):
                meanings = legend.get(symbol, set())
                if len(meanings) != 1:
                    if not meanings and legend_complete:
                        regions = sites(*(p._legend_scope if p else None for p, _ in pages))
                        read.facts.reads.include(regions)
                        outcomes.append(
                            _violation(
                                read,
                                f"undefined-symbol:{symbol}:{op.step}",
                                _SYMBOL_LEGEND_RULE,
                                LEGEND_COVERS,
                                f"{loc}标注的“{symbol}”在已读图例中未见定义。",
                                op._site,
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
                category = op.activity_label.strip()
                uses.append((category if category in op.quote and len(op.marks) == 1 else "", name, effective, partial(tuple, (op._site, *legend_sites.get(symbol, (None,))))))
            is_integrated = bool(selection.integrated.search(op.description))
            if is_integrated or re.search(selection.inspection, op.description, re.I):
                inspected = True
                if not any(re.search(flow_resources.INSPECTION_NAME, name, re.I) for name in names):
                    if is_integrated and len(names) == len(set(op.marks)) and any(re.search(_PROCESSING, name, re.I) for name in names):
                        # An integrated test station drawn with the processing symbol is not "未用检验符号" (item 4).
                        stations.append(f"{loc}为集成式测试工位，以加工符号表达，不视为未用检验符号；该工位归加工还是检验，建议客户书面确认。")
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
                                op._site,
                                *(source for mark in op.marks for source in legend_sites.get(mark, (None,))),
                            )
                        )
    outcomes.extend(symbol_consistency(read, uses))
    if not inspected:
        coverage = all(page.operations_fully_examined for page, _ in pages)
        if coverage:
            outcomes.append(_inspection_gap(read, "未定位到已知的检验活动，是否应设检验工序须客户确认。"))
    if not outcomes:
        outcomes.append(_met(_sources(read), "已按原页逐工序比较全部分类符号及其图例，检验活动使用检验符号。（目视取证，请人工复核。）"))
    reminder = "" if controlled or any(isinstance(outcome, Undetermined) for outcome in outcomes) else STANDARD_REMINDER
    return _proof(read, *outcomes, notes=(*stations, reminder))


# Only the parts read were searched for a controlled standard: the reminder says so and does not call the symbols self-defined.
STANDARD_REMINDER = "提醒：已读部分未见所依据的受控制图标准，请在流程图上注明所依据的制图标准。"


_PROCESSING = r"加工|制造|操作|process|manufactur|operation"


def native_symbol_requirements(
    read, chart, legend, code_glyphs, uses, incomplete_legend, controlled_standard, symbol_locations, selection: InspectionSymbols
) -> tuple[bool, Callable[[bool], list[PointOutcome]]]:
    """Every operation and symbol of the chart, compared with the legend already read: each failure is its own point,
    so the supplier fixes all in one round; the diagnosis is complete only when nothing was left open. Returns whether
    this sheet proved a failure, and the step that settles its integrated test stations once every sheet is compared
    (told whether any sheet proved one)."""
    ctx = read.scope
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
            return bool(failures), lambda _proved: [*failures, missing_legend, *(_gap("symbol-scope", "分类符号", reason) for reason in gaps)]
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

    def finish(proved: bool) -> list[PointOutcome]:
        # A proved defect in any sheet takes precedence over reading peers for an unresolved station.
        conflict = bool(integrated) and any(isinstance(outcome, Violated) for outcome in symbol_consistency(read, uses, table=True))
        pending = bool((failures or proved or conflict) and integrated)
        if pending:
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

    return bool(failures), finish


def require_imprint(read: Chart, selection: ControlledImprint) -> ClauseProof:
    ctx = read.scope
    from audit.checker_lib.uaes.flowchart import carries_pictures

    path = str(read.doc.path)
    if path.lower().endswith(".pdf"):
        return check_stamps(read)
    try:
        pictures = carries_pictures(path)
    except Exception:
        pictures = True
    # A stamp is a picture or the words "受控"; a spreadsheet with neither has none.
    if not pictures and not read.mentions_controlled(ctx, selection.text):
        ranges: list[EvidenceSource | None] = []
        truncated = False
        for ws in ctx.workbook.worksheets if ctx.workbook else ():
            sheet = Sheet(ctx, ws)
            rows, cols = sheet_extent(sheet)
            truncated |= (rows, cols) != (ws.max_row, ws.max_column)
            ranges.append(examined_range(read, sheet, 1, 1, rows, cols))
        searched = READ_EXTENT if truncated else "单元格"
        defect = _violation(read, "controlled-stamp", _STAMP_RULE, CONTROLLED_STAMP, f"{searched}里没有“受控”字样，文件里也没有图片", *ranges)
        reason = "表格超出已读行列，其他位置的受控标识尚未核对。" if truncated else "单元格及嵌入图片以外的位置未核对。"
        return _proof(read, defect, _gap("stamp-extent", "受控章其他位置", reason))

    stamp, observation = controlled_stamp(read.doc, read.target, read.facts.reads)
    if stamp == "present":
        return _proof(read, _met(_sources(read), observation))
    if stamp == "unknown":
        return _proof(read, _gap("stamp-unconfirmed", "受控章", observation))
    if stamp == "unreadable":
        reason = "图像识读未能看清原件上是否有受控章及章内文字，按无法辨识判不通过，请人工复核。"
        defect = _violation(read, "unreadable-imprint", _UNREADABLE_STAMP_RULE, CONTROLLED_STAMP, reason, *_sources(read), fixed_id=True)
        return _proof(read, defect, _gap("imprint-text", "章内文字或受控标识", "图像识读未辨认章内文字。"))
    negative = visual_witnesses(read.facts.reads, selection.field, False)
    return _proof(read, _violation(read, "controlled-stamp", _STAMP_RULE, CONTROLLED_STAMP, f"{NO_STAMP}（原件图像目视识读，请对照原件核实）", *negative))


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
        return DrawingRead()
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
        return DrawingRead()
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
    incomplete = False

    def inspect(document, sheet: str | None) -> DrawingRead | None:
        nonlocal incomplete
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
            if not result.examined:
                incomplete = True
            examined.extend(result.examined)
        return None

    partial = False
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
            partial = bool(read.__dict__.get("_drawings_partial"))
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
        return DrawingRead()
    if examined:
        read.facts.reads.include(examined)
        scope += f"，并逐页查看原图中的不合格分支箭头（共{len(examined)}页）"
    return DrawingRead(reviewed_scope=scope, examined=tuple(examined), partial=partial)


def _naming(read: Chart, node: str, phrase: str, operation: bool) -> Literal["written", "node", "unclear"] | None:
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


def _node_statements(read: Chart, witnessed: dict[str, SearchHit], unclear: set[str]) -> tuple[bool, list[EvidenceSource]]:
    """Locate declarations in submitted notes. An unclassified or unread original may still hold one."""

    def record(text: str, source: EvidenceSource, location: str) -> None:
        for phrase in re.split(r"[；;。]", _text(text)):
            for node in NODES.keys() - witnessed.keys():
                status = _naming(read, node, phrase, False)
                if status == "written" and compact(phrase) in compact(source.excerpt):
                    witnessed[node] = SearchHit((source,), f"{node}按提交说明（{location}）“{phrase}”")
                elif status in {"written", "unclear"}:
                    unclear.add(node)

    known_types = {name for kind in PpapDocumentType if kind != PpapDocumentType.UNKNOWN for name in kind.value}
    classified = {item.audit_id for kind, items in read.batch.by_doc_type.items() if kind in known_types for item in items}
    pending = bool(read.batch.unavailable_files)
    regions: list[EvidenceSource] = []
    for item in read.batch.by_audit_id.values():
        if item.audit_id == read.target.audit_id:
            continue
        name = original_name(item)
        named = "提交说明" in name
        suffix = Path(item.file_url).suffix.lower()
        if named and suffix == ".pdf":
            version = version_of(item)
            for number, text in enumerate(pdf_page_text(str(item.file_url)), 1):
                locator = {"kind": "pdf_page", "page": number}
                for line in text.splitlines():
                    record(line, evidence_source(version, locator, line), f"{name}第{number}页")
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
                        return False, []
                region = checked_text_range(read, sheet, 1, 1, rows, cols) if (rows, cols) == (ws.max_row, ws.max_column) else None
                if region is None:
                    pending = True
                else:
                    regions.append(region)
    return pending, regions


def cover_groups(criterion: SearchCriterion, read: Chart) -> SearchFacts:
    ctx = read.scope
    pdf = str(read.doc.path).lower().endswith(".pdf")
    unread_pages = read.unread_pages() if pdf else []
    # Four existential node classes may be proved on different flow sheets. Do not require a unique chart.
    places, cells_at, lines_at = [], {}, {}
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
    witnessed: dict[str, SearchHit] = {}
    unclear: set[str] = set()
    for node in NODES:
        for loc, raw, operation in places:
            for phrase in re.split(r"[；;。]", raw):
                if not (how := _naming(read, node, phrase, operation)):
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

    pending_statement, statement_regions = _node_statements(read, witnessed, unclear) if len(witnessed) < len(NODES) else (False, [])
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
    if not located and any(_naming(read, node, phrase, True) == "node" for node in missing for _, text, _ in places for phrase in re.split(r"[；;。]", text)):
        return pending(gap("unlocated-operations", "工序行", "原件中有可能对应缺失节点的文字，但未定位到工序或标注，需核实。"))
    if unlocated:
        reason = f"工作表{'、'.join(unlocated)}未定位到工序表，无法确认{'、'.join(missing)}是否缺失"
        return pending(gap("unlocated-operations", "工序行", reason))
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
    if not pdf and not gaps:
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
    quotes = {"key_operation": _KEY_RULE, "characteristic_marks": _FEATURE_RULE, "legend": _MARK_LEGEND_RULE}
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

    for n, whole, crop, locator, gap in read.stamp_pages():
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
