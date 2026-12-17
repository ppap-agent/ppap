"""Summary reports domain enumeration and evidence."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import fitz
from documents.files.printed import printed_text
from documents.original import Original
from documents.table.address import ref
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.li.proof_shard_b import (
    _REPORT_COLS,
    _REPORT_ROWS,
    DPVR_COLUMNS,
    DPVR_PHASE_NAMES,
    DPVR_RESULT_FIELDS,
    DPVR_SAMPLE_FIELDS,
    DPVR_TEST_TYPE_FIELDS,
    FIXTURE_CONCLUSION_MISSING,
    FIXTURE_DATE,
    FIXTURE_LIST_COLUMNS,
    FIXTURE_RESPONSIBLE,
    TOOLING_HEADER_MAX_COL,
    TOOLING_HEADER_MAX_ROW,
    Anchor,
    Attachment,
    Cells,
    Dpvr,
    PicturesUnreadable,
    ToolingHeader,
    _region_scope,
    _report_fact,
    _report_known,
    _responsible_ok,
    _row_scope,
    attachment_rows,
    conclusion_text,
    fixture_report_sheets,
    is_blank,
    pdf_field_values,
    pdf_report_numbers,
    phase_keys,
    picture_anchors,
    report_field_facts,
    sheet_cells,
    tooling_data_rows,
    tooling_header,
    tooling_sheets,
    workbook_field_facts,
    written,
)
from audit.checker_lib.li.proof_shard_b import fixture_list_sheets as fixture_list_sheets
from audit.checker_lib.li.proof_shard_b import open_dpvr as open_dpvr
from audit.checker_lib.li.proof_shard_b import phase_report as phase_report
from audit.checker_lib.li.proof_shard_b import tooling_header_fields as tooling_header_fields
from audit.checker_lib.li.proof_shard_b import tooling_photos as tooling_photos
from audit.checker_lib.li.proof_shard_b import tooling_signatures as tooling_signatures
from audit.checker_lib.report_headers import FIXTURE_REPORT_FIELDS
from audit.clauses import PreparedProof
from audit.contracts import EvidenceSource
from audit.kernel.tooling import confirmation_rows
from audit.models import ExcelCell, ExcelSheet, PdfPage
from audit.proofs import AttachmentConclusion, ClauseProof, ClosedSearch, EachRow, FixtureList, NonEmptyExpect, PointOutcome, ReadScope, SearchFacts, SearchHit, StructuralPrerequisite, UnreadGap
from audit.tools.audit_ir import NUMBERED_ROWS, MissingSlot, RawFact, Read, RowFilter, Unread
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    SelectedFields,
    SelectedRows,
    block_matching_scope,
    finish_carrier,
    met_outcome,
    undetermined_unread,
    unique_point_id,
    violated_non_empty,
    violated_scope,
)
from audit.tools.layout_extractors import ColumnBindSpec, DetailRow, MissingTableHeader, header_failure


@dataclass
class Builder:
    """Collects the outcomes of one clause over one opened carrier."""

    carrier: CarrierWorkbook
    rule_text: str
    outcomes: list[PointOutcome] = field(default_factory=list)
    witnesses: list[EvidenceSource] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)
    scopes: list[ReadScope] = field(default_factory=list)

    def pid(self, base: str) -> str:
        return unique_point_id(self.seen, base)

    def add_scope(self, scope: ReadScope | None) -> None:
        if scope is not None:
            self.scopes.append(scope)

    def witness(self, *sources: EvidenceSource | None) -> None:
        self.witnesses.extend(source for source in sources if source is not None)

    def gap(self, base: str, label: str, reason: str, sources: Iterable[EvidenceSource | None] = ()) -> None:
        self.outcomes.append(undetermined_unread(self.carrier, point_id=self.pid(base), scope_label=label, reason=reason, sources=tuple(s for s in sources if s is not None)))

    def scope_gaps(self, scope: ReadScope) -> None:
        """Rows and cells the reader could not observe stay open gaps on this clause."""
        for item in scope.unread:
            self.outcomes.append(undetermined_unread(self.carrier, point_id=self.pid(item.point_id), scope_label=item.scope_label, reason=item.reason, sources=item.sources))

    def header_failure(self, failure: UnreadGap | None, base: str, requirement: str, quotes: Sequence[str]) -> None:
        assert failure is not None
        if isinstance(failure, MissingTableHeader):
            self.violation(base, requirement, failure.reason, failure.sources, quotes=quotes, scope=ReadScope(total=1, checked=1, searched_sources=failure.sources))
        else:
            self.gap(base, requirement, failure.reason, failure.sources)

    def violation(self, base: str, requirement: str, observation: str, sources: Sequence[EvidenceSource] = (), *, quotes: Sequence[str] = (), scope: ReadScope | None = None) -> None:
        self.outcomes.append(
            violated_scope(
                self.carrier,
                point_id=self.pid(base),
                requirement=requirement,
                observation=observation,
                rule_text=self.rule_text,
                preferred_quotes=quotes,
                sources=sources,
                scope=self.carrier.translate_scope(scope) if scope is not None else None,
            )
        )

    def filled(self, base: str, label: str, fact: Any, *, tokens: Sequence[str] = (), quotes: Sequence[str] = (), scope: ReadScope | None = None) -> bool:
        """Whether a field holds a value; a blank one is a defect cited at the cell, a missing label a defect cited where it was searched."""
        if isinstance(fact, Unread):
            self.gap(base, f"“{label}”", fact.reason, (fact.source,))
            return False
        if isinstance(fact, MissingSlot):
            self.violation(base, f"须填写“{label}”", f"未找到“{label}”字段", fact.searched.searched_sources, quotes=quotes, scope=fact.searched)
            return False
        assert isinstance(fact, Read)
        if is_blank(fact.raw, tokens):
            self.outcomes.append(
                violated_non_empty(
                    self.carrier,
                    point_id=self.pid(base),
                    field=label,
                    source=fact.source,
                    blank_tokens=tokens,
                    rule_text=self.rule_text,
                    preferred_quotes=quotes,
                    scope=self.carrier.translate_scope(scope) if scope is not None else None,
                )
            )
            return False
        self.witness(fact.source)
        return True

    def finish(self, summary: str, *, scope: ReadScope | None = None) -> ClauseProof | PreparedProof:
        outcomes = list(self.outcomes)
        if not outcomes:
            witnesses = tuple(dict.fromkeys(self.witnesses))
            outcomes.append(met_outcome(self.carrier, *witnesses, summary=summary))
        joined = ReadScope.combine(*self.scopes, scope)
        return finish_carrier(self.carrier, outcomes, scope=joined)


@dataclass(frozen=True)
class Table:
    """The rows of one detail table found on one sheet, or why there is none."""

    sheet: Worksheet | None
    rows: tuple[DetailRow, ...]
    headers: Mapping[str, EvidenceSource]
    scope: ReadScope
    failure: UnreadGap | None


def scan_table(
    carrier: CarrierWorkbook,
    sheet: Worksheet,
    columns: Mapping[str, ColumnBindSpec],
    required: Sequence[str],
    *,
    header_band: int | Sequence[int] = 2,
    inherit: Iterable[str] = (),
    anchor: Sequence[str] = (),
    row_filter: RowFilter | None = None,
    skip_merged_heading: bool = False,
    stop_tokens: Sequence[str] = (),
    header_max_row: int = 40,
) -> Table:
    """Scan one sheet for its numbered rows; ``header_band`` lists the header heights to try, the first that binds every required column wins."""
    bands = (header_band,) if isinstance(header_band, int) else tuple(header_band)
    first: Table | None = None
    for band in bands:
        rows, headers, scope = carrier.scan_detail_rows(
            sheet,
            columns=columns,
            required_columns=tuple(required),
            header_max_row=header_max_row,
            header_band=band,
            inherit_merged=tuple(inherit),
            anchor_columns=tuple(anchor),
            row_filter=row_filter,
            skip_merged_heading=skip_merged_heading,
            stop_tokens=tuple(stop_tokens),
        )
        table = Table(sheet, rows, headers, scope, header_failure(scope))
        if table.failure is None:
            return table
        if first is None or isinstance(first.failure, MissingTableHeader) and not isinstance(table.failure, MissingTableHeader):
            first = table
    assert first is not None
    return first


def _fixture_sheet(builder: Builder, kind: str, found: Sequence[Worksheet], quotes: Sequence[str]) -> Worksheet | None:
    """The one worksheet of a document part; a missing or repeated part is itself the defect."""
    if len(found) == 1:
        return found[0]
    where = builder.carrier.file_scope()
    scope = ReadScope(total=1, checked=1, searched_sources=(where,))
    if not found:
        builder.violation(f"missing:{kind}", f"须有“{kind}”工作表", f"原件中没有“{kind}”工作表", (where,), quotes=quotes, scope=scope)
    else:
        names = "、".join(f"“{sheet.title}”" for sheet in found)
        builder.violation(f"repeated:{kind}", f"“{kind}”工作表只能有一张", f"原件中有{len(found)}张“{kind}”工作表：{names}", (where,), quotes=quotes, scope=scope)
    return None


def fixture_completeness(carrier: CarrierWorkbook, rule_text: str, obligation: FixtureList) -> ClauseProof | PreparedProof:
    quotes = ("缺任一份则该项判定为NG", "“/”视为已填写")
    builder = Builder(carrier, rule_text)
    listing = _fixture_sheet(builder, "检具清单", fixture_list_sheets(carrier), quotes)
    report = _fixture_sheet(builder, "检具认可报告", fixture_report_sheets(carrier), quotes)
    if listing is None or report is None:
        return builder.finish("")
    _check_report_fields(builder, Cells(carrier, report), quotes)
    _check_fixture_list(builder, listing, quotes, obligation)
    return builder.finish("检具认可报告与检具清单各项均已填写")


def _check_report_fields(builder: Builder, grid: Cells, quotes: Sequence[str]) -> None:
    known = _report_known()
    scope = _region_scope(grid, _REPORT_ROWS, _REPORT_COLS)
    for name, aliases in FIXTURE_REPORT_FIELDS:
        builder.filled(f"report:{name}", name, _report_fact(grid, aliases, known, rows=_REPORT_ROWS, cols=_REPORT_COLS, width=8), quotes=quotes, scope=scope)
    responsible = _report_fact(grid, FIXTURE_RESPONSIBLE, known, rows=_REPORT_ROWS, cols=_REPORT_COLS, width=8)
    if isinstance(responsible, MissingSlot):
        named, source = _responsible_ok(grid)
        if named:
            builder.witness(source)
        else:
            builder.violation(
                "report:检具认可负责人",
                "检具认可报告须写明检具认可负责人（没有该栏时取“技术中心检具负责人”说明中的姓名）",
                "报告上没有“检具认可负责人”栏，“技术中心检具负责人”说明中也没有写出负责人姓名",
                (grid.region(1, 1, _REPORT_ROWS, _REPORT_COLS),),
                quotes=quotes,
                scope=scope,
            )
    else:
        builder.filled("report:检具认可负责人", "检具认可负责人", responsible, quotes=quotes, scope=scope)
    builder.filled("report:日期", "日期", _report_fact(grid, FIXTURE_DATE, known, rows=_REPORT_ROWS, cols=_REPORT_COLS, width=8), quotes=quotes, scope=scope)

    items, present = attachment_rows(grid)
    if not present or not items:
        builder.violation("report:所附文件", "“所附文件”须列出文件项并写明状态", "“所附文件”一项都没有", (grid.region(1, 1, _REPORT_ROWS, _REPORT_COLS),), quotes=quotes, scope=scope)
    for index, item in enumerate(items, 1):
        builder.filled(f"report:所附文件{index}", f"所附文件“{item.name[:20]}”的状态", item.status, quotes=("状态单元格有文字即算不为空",) + tuple(quotes), scope=scope)
    fact, value = conclusion_text(grid, missing_tokens=FIXTURE_CONCLUSION_MISSING)
    if isinstance(fact, Read) and not value:
        builder.outcomes.append(
            violated_non_empty(
                builder.carrier,
                point_id=builder.pid("report:结论"),
                field="结论",
                source=fact.source,
                rule_text=builder.rule_text,
                preferred_quotes=("“结论”（“NA”“N/A”或只有“认可状态及后续是否有行动措施”提示文字视为空）",) + tuple(quotes),
                scope=builder.carrier.translate_scope(scope),
                observation=f"“结论”为“{fact.source.excerpt.strip() or '空白'}”，只有提示文字或NA，未填写有效结论",
            )
        )
    else:
        builder.filled("report:结论", "结论", fact, quotes=quotes, scope=scope)


def _fixture_list_rows(carrier: CarrierWorkbook, sheet: Worksheet) -> Table:
    roles = tuple(FIXTURE_LIST_COLUMNS)

    return scan_table(carrier, sheet, FIXTURE_LIST_COLUMNS, roles, header_band=1, inherit=("序号",), skip_merged_heading=True, header_max_row=20)


def _check_fixture_list(builder: Builder, sheet: Worksheet, quotes: Sequence[str], obligation: FixtureList) -> None:
    table = _fixture_list_rows(builder.carrier, sheet)
    if table.failure is not None:
        builder.header_failure(table.failure, f"list-header:{sheet.title}", "“检具清单”须有序号、零件号、零件名称、检具号、检具名称、检具数量列", quotes)
        return
    builder.add_scope(table.scope)
    builder.scope_gaps(table.scope)
    scope = ReadScope(total=1, checked=1, searched_sources=table.scope.searched_sources)
    previous: int | None = None
    for row in table.rows:
        serial = row.fields["序号"]
        if not isinstance(serial, Unread) and (not isinstance(serial, Read) or not written(serial.raw)):
            continue
        if obligation.stop_after_empty and previous is not None and row.row_index - previous - 1 >= obligation.stop_after_empty:
            break
        previous = row.row_index
        for role in ("零件号", "零件名称", "检具号", "检具名称", "检具数量"):
            builder.filled(
                f"list:r{row.row_index}:{role}",
                f"{role}（检具清单第{row.row_index}行）",
                row.fields[role],
                quotes=("这些行的“零件号”、“零件名称”、“检具号”、“检具名称”、“检具数量”列内容均须不为空",) + tuple(quotes),
                scope=scope,
            )


def fixture_conclusion_link(carrier: CarrierWorkbook, rule_text: str, obligation: AttachmentConclusion) -> ClauseProof | PreparedProof:
    quotes = ("“结论”取“结论”字段右侧或下一行的内容", "则“结论”区域内容必须不能为空")
    builder = Builder(carrier, rule_text)
    report = _fixture_sheet(builder, "检具认可报告", fixture_report_sheets(carrier), quotes)
    if report is None:
        return builder.finish("")
    grid = Cells(carrier, report)
    scope = _region_scope(grid, _REPORT_ROWS, _REPORT_COLS)
    items, present = attachment_rows(grid)
    if not present or not items:
        builder.violation("report:所附文件", "“所附文件”区域须有文件项", "“所附文件”区域没有任何文件项", (grid.region(1, 1, _REPORT_ROWS, _REPORT_COLS),), quotes=quotes, scope=scope)
        return builder.finish("")
    negative: list[Attachment] = []
    for index, item in enumerate(items, 1):
        if isinstance(item.status, Unread):
            builder.gap(f"report:所附文件{index}", f"所附文件“{item.name[:20]}”的状态", item.status.reason, (item.status.source,))
        elif obligation.triggered(item.status.raw):
            negative.append(item)
        else:
            builder.witness(item.status.source)
    if negative:
        fact, value = conclusion_text(grid, missing_tokens=("",))
        names = "、".join(item.name[:20] for item in negative[:3])
        if isinstance(fact, Read) and value:
            builder.witness(fact.source, *(item.status.source for item in negative if isinstance(item.status, Read)))
        elif isinstance(fact, Read):
            builder.violation(
                "report:结论",
                "有附件勾选“不合格”或“未完成”时，“结论”须填写",
                f"所附文件“{names}”勾选了不合格或未完成，但“结论”为空白",
                (fact.source, *(item.status.source for item in negative[:3] if isinstance(item.status, Read))),
                quotes=quotes,
                scope=scope,
            )
        elif isinstance(fact, Unread):
            builder.gap("report:结论", "“结论”", fact.reason, (fact.source,))
        else:
            builder.violation(
                "report:结论",
                "有附件勾选“不合格”或“未完成”时，“结论”须填写",
                f"所附文件“{names}”勾选了不合格或未完成，但找不到“结论”字段",
                fact.searched.searched_sources,
                quotes=quotes,
                scope=fact.searched,
            )
    return builder.finish("没有附件勾选不合格或未完成，或其结论已填写")


def _tooling_header_defect(
    builder: Builder, sheet: Worksheet, grid: Cells, header: ToolingHeader | None, roles: Sequence[str], quotes: Sequence[str], prerequisite: StructuralPrerequisite | None = None
) -> ToolingHeader | None:
    scope = _region_scope(grid, min(grid.max_row, TOOLING_HEADER_MAX_ROW), min(grid.max_col, TOOLING_HEADER_MAX_COL))
    if header is None:
        builder.violation(f"header:{sheet.title}", "模具验收报告须有含“工艺类型”等列的表头", f"工作表“{sheet.title}”未找到模具验收表头", scope.searched_sources, quotes=quotes, scope=scope)
        if prerequisite and prerequisite.table_clause_id:
            block_matching_scope(builder.outcomes, builder.outcomes[-1:], prerequisite.table_clause_id)
        return None
    missing = [role for role in roles if role not in header.columns]
    if missing:
        names = "、".join(f"“{role}”" for role in missing)
        builder.violation(
            f"header:{sheet.title}",
            f"模具验收报告须包含{'、'.join(f'“{role}”' for role in roles)}列",
            f"工作表“{sheet.title}”表头缺少{names}列",
            scope.searched_sources,
            quotes=quotes,
            scope=scope,
        )
        if prerequisite and prerequisite.table_clause_id and set(missing) <= set(prerequisite.table_columns):
            owner = Builder(builder.carrier, builder.rule_text)
            _tooling_header_defect(owner, sheet, grid, header, prerequisite.table_columns, ())
            block_matching_scope(builder.outcomes, owner.outcomes, prerequisite.table_clause_id)
        return None
    return header


def _no_process_rows(builder: Builder, sheet: Worksheet, grid: Cells, header: ToolingHeader, quotes: Sequence[str]) -> None:
    builder.violation(
        f"rows:{sheet.title}",
        "模具验收报告须有“工艺类型”有内容的数据行",
        f"工作表“{sheet.title}”没有任何“工艺类型”有内容的数据行",
        (header.source("工艺类型"),),
        quotes=quotes,
        scope=_row_scope(grid, header, ()),
    )


def _missing_tooling_sheet(builder: Builder, prerequisite: StructuralPrerequisite | None) -> None:
    where = builder.carrier.file_scope()
    builder.violation("sheet:missing", "须有模具验收报告工作表", "原件中没有模具验收报告工作表", (where,), scope=ReadScope(total=1, checked=1, searched_sources=(where,)))
    if prerequisite and prerequisite.sheet_clause_id:
        block_matching_scope(builder.outcomes, builder.outcomes[-1:], prerequisite.sheet_clause_id)


def tooling_items(carrier: CarrierWorkbook, rule: str, each: EachRow, prerequisite: StructuralPrerequisite | None = None) -> SelectedRows:
    builder = Builder(carrier, rule)
    columns = each.columns
    presence_only = each.predicate == NonEmptyExpect() and each.when is None
    entries: list[tuple[str, DetailRow]] = []
    sheets = tooling_sheets(carrier)
    if not sheets:
        _missing_tooling_sheet(builder, prerequisite)
    for sheet in sheets:
        grid = Cells(carrier, sheet)
        located = tooling_header(grid)
        header = _tooling_header_defect(builder, sheet, grid, located, columns, (), prerequisite)
        if not header and located and "工艺类型" in located.columns and carrier.scan_table(sheet):
            header = located
        if not header:
            continue
        rows, stop = tooling_data_rows(header)
        if stop:
            col = header.columns["工艺类型"]
            builder.gap(f"{sheet.title}!R{stop}", "工艺类型", "该行工艺类型未能读清，无法确定后续应查范围。", (grid.region(stop, col, stop, col),))
        elif not rows:
            _no_process_rows(builder, sheet, grid, header, ())
        for item in rows:
            facts: dict[str, RawFact[Any]] = {"工艺类型": item.process}
            for role in columns:
                if role == "工艺类型":
                    continue
                if role in header.columns:
                    facts[role] = header.field(item.index, role, presence_only=presence_only)
                else:
                    site = carrier.translate_source(grid.region(header.row, 1, header.row, grid.max_col), unread=True)
                    facts[role] = Unread(f"未定位{role}列", site)
            entries.append((f"{sheet.title}!R{item.index}", DetailRow(item.index, facts, {})))
    return SelectedRows(tuple(entries), tuple(builder.outcomes))


def tooling_confirmations(carrier: CarrierWorkbook, rule: str, field: str, prerequisite: StructuralPrerequisite | None = None) -> SelectedFields:
    builder = Builder(carrier, rule)
    sheets = tooling_sheets(carrier)
    entries: list[tuple[str, RawFact[Any]]] = []
    if not sheets:
        _missing_tooling_sheet(builder, prerequisite)
    for sheet in sheets:
        grid = Cells(carrier, sheet)
        header = _tooling_header_defect(builder, sheet, grid, tooling_header(grid), ("工艺类型", field), (), prerequisite)
        if header is None:
            continue
        selected = confirmation_rows(carrier, sheet, header.row + 1, header.columns["工艺类型"], header.columns[field])
        if not selected.entries and not selected.layout:
            _no_process_rows(builder, sheet, grid, header, ())
        entries.extend(selected.entries)
        builder.outcomes.extend(selected.layout)
    return SelectedFields(tuple(entries), tuple(builder.outcomes))


def dpvr_rows(report: Dpvr, roles: Sequence[str]) -> list[tuple[Worksheet, DetailRow]]:
    """The numbered rows of every report sheet that has the required columns; a sheet without the table contributes none."""
    rows: list[tuple[Worksheet, DetailRow]] = []
    for sheet in report.sheets:
        table = scan_table(
            report.carrier,
            sheet,
            {role: DPVR_COLUMNS[role] for role in roles},
            ("序号",),
            header_band=(1, 2),
            inherit=roles,
            anchor=("序号",),
            row_filter=NUMBERED_ROWS,
            stop_tokens=("职责说明", "备注", "本页结束"),
            header_max_row=180,
        )
        if table.failure is not None:
            continue
        rows.extend((sheet, row) for row in table.rows)
    return rows


def report_values(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    report = open_dpvr(carrier)
    entries: list[tuple[str, RawFact[Any]]] = []
    if role == "报告编号":
        entries.extend((f"number:{i}", f) for i, f in enumerate(pdf_report_numbers(report), 1))
    elif role == "判定或结论":
        entries.extend((f"result:{i}", f) for i, f in enumerate(report_field_facts(report, DPVR_RESULT_FIELDS), 1))
    elif role == "试验类型":
        entries.extend((f"type:{i}", f) for i, f in enumerate(report_field_facts(report, DPVR_TEST_TYPE_FIELDS, phase=True), 1))
    if not entries and role != "试验类型":
        columns = {"报告编号": ("试验报告编号",), "判定或结论": ("实际试验结果",), "样品数量": ("试验样本描述", "数量")}[role]
        rows = dpvr_rows(report, ("序号", *columns))
        for sheet, row in rows:
            for column in columns:
                fact = row.fields[column]
                if not isinstance(fact, MissingSlot):
                    entries.append((f"{sheet.title}!R{row.row_index}:{role}", fact))
                    break
            else:
                entries.append((f"{sheet.title}!R{row.row_index}:{role}", row.fields[columns[0]]))
    if role == "样品数量":
        numbered = {f.source.location_key for _, f in entries if not isinstance(f, MissingSlot) and f.source}
        values = workbook_field_facts(report, DPVR_SAMPLE_FIELDS) or pdf_field_values(report, DPVR_SAMPLE_FIELDS)
        entries.extend((f"sample:{i}", f) for i, f in enumerate(values, 1) if not f.source or f.source.location_key not in numbered)
    if not entries:
        entries.append((role, report.obscured_field(role) or MissingSlot(ReadScope(total=1, checked=1, searched_sources=(carrier.file_scope(),)))))
    return SelectedFields(tuple(entries))


def dpvr_phase_pictures(report: Original | CarrierWorkbook) -> SearchFacts:
    from documents.files.text_rows import page_scanned

    regions: list[EvidenceSource] = []
    unread: list[EvidenceSource] = []
    hits: dict[str, SearchHit] = {}
    if isinstance(report, Original):
        with fitz.open(report.path) as pdf:
            for number, page in enumerate(pdf, 1):
                source = EvidenceSource(file_version_id=report.file_version_id, kind="structure", locator=PdfPage(page=number))
                regions.append(source)
                if not page.get_image_info():
                    continue
                if page_scanned(page):
                    unread.append(source)
                    continue
                for phase in phase_keys(printed_text(page)):
                    hits.setdefault(phase, SearchHit((source,), f"{DPVR_PHASE_NAMES[phase]}文字和图片在同一页"))
    else:
        for sheet in sheet_cells(report):
            area = EvidenceSource(file_version_id=report.file_version_id, kind="structure", locator=ExcelSheet(sheet=sheet.title))
            regions.append(area)
            try:
                anchors = picture_anchors(report, sheet)
            except PicturesUnreadable:
                unread.append(area)
                continue
            if not anchors:
                continue
            for phase, location in _phase_anchors(report, sheet, anchors, unread, area):
                source = EvidenceSource(file_version_id=report.file_version_id, kind="visual", locator=location)
                hits.setdefault(phase, SearchHit((source,), f"{DPVR_PHASE_NAMES[phase]}图片位置已核实"))

    missing = {key: f"未找到{name}阶段文字及对应图片" for key, name in DPVR_PHASE_NAMES.items() if key not in hits}
    if not missing:
        return SearchFacts(hits)
    if unread or not regions:
        gap = UnreadGap(point_id="phase:unread", scope_label="试验阶段图片", reason="无法核实全部阶段文字及图片位置，需人工核对", sources=tuple(unread))
        return SearchFacts({**hits, **dict.fromkeys(missing, (gap,))})
    return SearchFacts({**hits, **{key: ClosedSearch(tuple(regions), reason, "按原页、工作表或试验项目行核对阶段图片") for key, reason in missing.items()}})


def _phase_anchors(carrier: CarrierWorkbook, sheet: Worksheet, anchors: Sequence[Anchor], unread: list[EvidenceSource], area: EvidenceSource) -> Iterator[tuple[str, ExcelCell]]:
    columns = {role: DPVR_COLUMNS[role] for role in ("序号", "试验前图片", "试验中图片", "试验后图片")}
    table = scan_table(
        carrier,
        sheet,
        columns,
        ("序号",),
        header_band=(1, 2),
        inherit=("序号",),
        anchor=("序号",),
        row_filter=NUMBERED_ROWS,
        stop_tokens=("职责说明", "备注", "本页结束"),
        header_max_row=sheet.max_row,
    )
    if table.failure is None and any(role in table.headers for role in columns if role != "序号"):
        rows = {row.row_index for row in table.rows if isinstance(row.fields["序号"], Read)}
        if len(rows) < len(table.rows):
            unread.append(area)
        for phase, name in DPVR_PHASE_NAMES.items():
            header = table.headers.get(name + "图片")
            if header is None or not isinstance(header.locator, ExcelCell):
                continue
            column = coordinate_to_tuple(header.locator.cell)[1]
            for row, col, _, _ in anchors:
                if col == column and row in rows:
                    yield phase, ExcelCell(sheet=sheet.title, cell=ref(row, col))
                    break
        return
    top, left, _, _ = anchors[0]
    location = ExcelCell(sheet=sheet.title, cell=ref(top, left))
    for cells in sheet.iter_rows():
        for cell in cells:
            if cell.data_type == "e":
                if area not in unread:
                    unread.append(area)
            elif isinstance(cell.value, str):
                for phase in phase_keys(cell.value):
                    yield phase, location
