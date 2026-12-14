"""Numbered reports domain enumeration and evidence."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.nio.proof_shard_b import (
    _BLANK_PLACEHOLDERS,
    _DPVR_STOP,
    DPVR_COLUMNS,
    FIXTURE_DATE_LABELS,
    FIXTURE_LIST_COLUMNS,
    FIXTURE_LIST_FILLED,
    FIXTURE_LIST_ROLES,
    FIXTURE_LIST_SPEC,
    FIXTURE_NAME_PLACEHOLDERS,
    FIXTURE_REPORT_FIELDS,
    FIXTURE_RESPONSIBLE_LABELS,
    FIXTURE_RESPONSIBLE_NAME,
    QUOTES,
    TOOLING_REQUIRED,
    Attachment,
    Cell,
    Quotes,
    SheetView,
    TableSpec,
    ToolingLayout,
    _geometry,
    _tooling_fact,
    find_labels,
    first_right,
    picture_source,
    pictures_in,
    read_attachments,
    read_conclusion,
    row_tag,
    select_tooling_sheets,
    sheet_pictures,
    squash,
    tooling_layout,
    tooling_rows,
)
from audit.checker_lib.nio.proof_shard_b import DPVR_SPEC as DPVR_SPEC
from audit.checker_lib.nio.proof_shard_b import fixture_sheets as fixture_sheets
from audit.checker_lib.nio.proof_shard_b import select_dpvr_sheets as select_dpvr_sheets
from audit.checker_lib.nio.proof_shard_b import tooling_header_fields as tooling_header_fields
from audit.checker_lib.nio.proof_shard_b import tooling_photos as tooling_photos
from audit.checker_lib.nio.proof_shard_b import tooling_signatures as tooling_signatures
from audit.checker_lib.report_headers import NUMBER_LABELS
from audit.clauses import PreparedProof, SearchInput
from audit.contracts import EvidenceSource
from audit.kernel.tooling import confirmation_rows
from audit.kinds import PpapDocumentType
from audit.proofs import (
    AttachmentConclusion,
    ClauseProof,
    FixtureList,
    PhasePictures,
    PointOutcome,
    ReadScope,
    StructuralPrerequisite,
    TargetCheckpoint,
    Undetermined,
    UnreadGap,
    Violated,
    is_blank_token,
)
from audit.tools.audit_ir import NUMBERED_ROWS, MissingSlot, RawFact, Read, RowFilter, Unread
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    SelectedFields,
    SelectedRows,
    block_matching_scope,
    finish_carrier,
    issue_proof,
    met_outcome,
    open_carrier_workbook,
    undetermined_unread,
    unique_point_id,
    violated_non_empty,
    violated_scope,
)
from audit.tools.layout_extractors import ColumnBindSpec, DetailRow, FieldBindSpec, MissingTableHeader, header_failure
from audit.tools.layout_extractors import scan_detail_rows as raw_scan_detail_rows


class Findings:
    """Collects the point outcomes of one clause; no failure and no open point means every read point was met."""

    def __init__(self, carrier: CarrierWorkbook, rule_text: str, quotes: Quotes) -> None:
        self.carrier = carrier
        self.rule_text = rule_text
        self.quotes = quotes
        self.outcomes: list[PointOutcome] = []
        self.witnesses: list[EvidenceSource] = []
        self.target_checks: list[TargetCheckpoint] = []
        self.checked = 0
        self._seen: set[str] = set()

    def point(self, base: str) -> str:
        return unique_point_id(self._seen, base)

    @property
    def open(self) -> bool:
        return any(isinstance(outcome, (Violated, Undetermined)) for outcome in self.outcomes)

    def witness(self, *sources: EvidenceSource) -> None:
        for source in sources:
            if source not in self.witnesses:
                self.witnesses.append(source)

    def blank(self, base: str, field_name: str, source: EvidenceSource, *, tokens: Sequence[str] = (), observation: str | None = None, quotes: tuple[str, ...] | None = None) -> None:
        self.outcomes.append(
            violated_non_empty(
                self.carrier,
                point_id=self.point(base),
                field=field_name,
                source=source,
                blank_tokens=tokens,
                rule_text=self.rule_text,
                preferred_quotes=quotes or self.quotes.rule,
                observation=observation,
            )
        )

    def defect(self, base: str, requirement: str, observation: str, *sources: EvidenceSource, kind: str = "rule") -> None:
        quotes = {"rule": self.quotes.rule, "column": self.quotes.column, "rows": self.quotes.rows, "sheet": self.quotes.sheet}[kind]
        self.outcomes.append(
            violated_scope(
                self.carrier,
                point_id=self.point(base),
                requirement=requirement,
                observation=observation,
                rule_text=self.rule_text,
                preferred_quotes=quotes + self.quotes.rule if kind != "rule" else quotes,
                sources=sources,
            )
        )

    def gap(self, base: str, label: str, reason: str, sources: Sequence[EvidenceSource] = ()) -> None:
        self.outcomes.append(undetermined_unread(self.carrier, point_id=self.point(base), scope_label=label, reason=reason, sources=sources))

    def finish(self, summary: str) -> ClauseProof | PreparedProof:
        outcomes = list(self.outcomes)
        if not outcomes or self.witnesses and not self.open:
            outcomes.append(met_outcome(self.carrier, *self.witnesses, summary=summary))
        total = max(1, self.checked)
        return finish_carrier(self.carrier, outcomes, scope=ReadScope(total=total, checked=total), target_checks=self.target_checks)

    def fact(self, table: TableRead, row: DetailRow, role: str) -> Read[Any] | None:
        """The row's read value of one role, or None after recording why it could not be observed."""
        fact = row.fields.get(role)
        if isinstance(fact, Read):
            return fact
        if isinstance(fact, Unread):
            self.gap(f"{table.sheet.title}!R{row.row_index}!{role}", f"{row_tag(row)}“{role}”", fact.reason, (fact.source,) if fact.source is not None else ())
        return None

    def cell(self, base: str, label: str, cell: Cell) -> Cell | None:
        """A cell that could be observed, else None after recording why it could not."""
        if cell.unread:
            self.gap(base, label, cell.unread, (cell.source,))
            return None
        return cell


@dataclass
class TableRead:
    """One worksheet's detail table: header columns bound by role, data rows, and why a header could not be established."""

    sheet: Worksheet
    rows: tuple[DetailRow, ...] = ()
    headers: Mapping[str, EvidenceSource] = field(default_factory=dict)
    columns: Mapping[str, int] = field(default_factory=dict)
    header_row: int | None = None
    problem: str | None = None
    reason: str = ""
    search: EvidenceSource | None = None
    gaps: tuple[UnreadGap, ...] = ()


def read_table(
    carrier: CarrierWorkbook,
    sheet: Worksheet,
    columns: Mapping[str, ColumnBindSpec],
    required: Sequence[str],
    *,
    stop_tokens: Sequence[str] = (),
    header_max_row: int = 120,
    max_cols: int = 80,
    anchor_columns: Sequence[str] = (),
    row_filter: RowFilter | None = NUMBERED_ROWS,
    inherit_merged: bool = True,
) -> TableRead:
    """Bind the header by column roles (one header row first, then a two-row header) and read every data row beneath it."""
    attempts = []
    for band in (1, 2):
        rows, headers, scope = raw_scan_detail_rows(
            sheet,
            file_version_id=carrier.file_version_id,
            columns=columns,
            required_columns=tuple(required),
            header_max_row=header_max_row,
            header_band=band,
            max_cols=max_cols,
            inherit_merged=tuple(columns) if inherit_merged else (),
            anchor_columns=tuple(anchor_columns),
            row_filter=row_filter,
            stop_tokens=tuple(stop_tokens),
            uncomputed=carrier.uncomputed,
        )
        failure = header_failure(scope)
        attempts.append((rows, headers, scope, failure))
        if failure is None:
            break
    rows, headers, scope, failure = min(attempts, key=lambda attempt: (attempt[3] is not None, isinstance(attempt[3], MissingTableHeader)))
    geometry, header_row = _geometry(headers)
    translated_headers = {role: carrier.translate_source(source) for role, source in headers.items()}
    if failure is not None:
        search = carrier.translate_source(failure.sources[0]) if failure.sources else None
        return TableRead(
            sheet,
            headers=translated_headers,
            columns=geometry,
            header_row=header_row,
            problem="missing" if isinstance(failure, MissingTableHeader) else "unread",
            reason=failure.reason,
            search=search,
        )
    translated_rows = tuple(
        DetailRow(
            row.row_index,
            {role: carrier.translate_fact(fact) for role, fact in row.fields.items()},
            {role: (unit, carrier.translate_source(source)) for role, (unit, source) in row.units.items()},
        )
        for row in rows
    )
    gaps = tuple(gap for gap in scope.unread if gap.point_id.endswith("!行数"))
    search = carrier.translate_source(scope.searched_sources[0]) if scope.searched_sources else None
    return TableRead(sheet, rows=translated_rows, headers=translated_headers, columns=geometry, header_row=header_row, search=search, gaps=gaps)


def table_problem(found: Findings, table: TableRead, spec: TableSpec) -> bool:
    """Record a header that could not be established. True when the table cannot be read."""
    title = table.sheet.title
    source = table.search or SheetView(found.carrier, table.sheet).head()
    if table.problem == "unread":
        found.gap(f"{title}!header", f"工作表“{title}”表头", table.reason, (source,))
        return True
    if table.problem is not None:
        found.defect(f"{title}!header", f"{spec.kind}表须含所需表头列", table.reason, source, kind="column")
        return True
    for gap in table.gaps:
        found.gap(f"{title}!rows", gap.scope_label, gap.reason, gap.sources)
    return False


def check_tables(
    found: Findings,
    tables: Sequence[TableRead],
    spec: TableSpec,
    scope: ReadScope,
    row_check: Callable[[Findings, TableRead, DetailRow], None],
    *,
    required: Sequence[str],
    each_sheet_needs_rows: bool = False,
    sheet_check: Callable[[Findings, TableRead], bool] | None = None,
) -> None:
    """Check every table's detail rows with ``row_check``; a table that cannot be established or has no test row is a defect."""
    total = 0
    for table in tables:
        sheet = table.sheet
        if table_problem(found, table, spec):
            continue
        found.witness(*(table.headers[role] for role in required if role in table.headers))
        if sheet_check is not None and not sheet_check(found, table):
            continue
        if not table.rows and each_sheet_needs_rows:
            found.defect(
                f"{sheet.title}!rows", f"工作表“{sheet.title}”须有试验项", f"工作表“{sheet.title}”中没有“序号”为数字的试验项", table.search or SheetView(found.carrier, sheet).head(), kind="rows"
            )
            continue
        total += len(table.rows)
        for row in table.rows:
            found.checked += 1
            found.witness(*(fact.source for fact in (row.fields.get("序号"),) if isinstance(fact, Read)))
            row_check(found, table, row)
    if total == 0 and not found.open:
        found.defect("rows", f"须有{spec.clause_label}试验项", f"所有{spec.kind}工作表中都没有“序号”为数字的可检查行", *scope.searched_sources, kind="rows")


def _select_table_rows(
    found: Findings,
    spec: TableSpec,
    required: Sequence[str],
    row_check: Callable[[Findings, TableRead, DetailRow], None],
    *,
    each_sheet_needs_rows: bool = False,
    optional: Sequence[str] = (),
    sheet_check: Callable[[Findings, TableRead], bool] | None = None,
) -> None:
    carrier = found.carrier
    sheets, scope = spec.select(carrier)
    if not sheets:
        found.defect("sheet", f"须有{spec.kind}工作表", f"未找到{spec.kind}工作表（名称或表头均不符）", *scope.searched_sources, kind="sheet")
        return
    columns = {role: bind for role, bind in spec.columns.items() if role in required or role in optional}
    tables = [read_table(carrier, sheet, columns, required, stop_tokens=spec.stop_tokens) for sheet in sheets]
    check_tables(found, tables, spec, scope, row_check, required=required, each_sheet_needs_rows=each_sheet_needs_rows, sheet_check=sheet_check)


def filled_check(roles: Sequence[str], *, tokens: Sequence[str] = _BLANK_PLACEHOLDERS) -> Callable[[Findings, TableRead, DetailRow], None]:
    """Every listed column of the row must be written; ``tokens`` are values that count as empty."""

    def check(found: Findings, table: TableRead, row: DetailRow) -> None:
        for role in roles:
            fact = found.fact(table, row, role)
            if fact is not None and is_blank_token(fact.raw, blank_tokens=tokens):
                found.blank(f"{table.sheet.title}!R{row.row_index}!{role}", f"{row_tag(row)}“{role}”", fact.source, tokens=tokens)

    return check


def selected_test_rows(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...], spec: TableSpec, clause: str) -> SelectedRows:
    found = Findings(carrier, rule, QUOTES[clause])
    rows: list[tuple[str, DetailRow]] = []

    def collect(_found: Findings, table: TableRead, row: DetailRow) -> None:
        rows.append((f"{table.sheet.title}!R{row.row_index}", row))

    _select_table_rows(found, spec, columns, collect)
    return SelectedRows(tuple(rows), tuple(found.outcomes))


def report_numbers(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    found = Findings(carrier, rule, QUOTES["N07:1"])
    sheets, scope = select_dpvr_sheets(carrier)
    if not sheets:
        return SelectedFields(((role, MissingSlot(scope)),))
    required = ("序号", "试验报告编号")
    columns = {role: DPVR_COLUMNS[role] for role in (*required, "试验类型", "实际试验结果")}
    tables = [read_table(carrier, sheet, columns, required, stop_tokens=_DPVR_STOP) for sheet in sheets]
    spec = {"报告编号": FieldBindSpec(NUMBER_LABELS, directions=("inline", "right"), max_offset=8)}
    fields: list[tuple[Worksheet, RawFact[Any]]] = []
    for table in tables:
        last_row = table.header_row - 1 if table.header_row else 20
        if last_row < 1:
            continue
        header, _ = carrier.bind_fields(table.sheet, spec, max_rows=last_row, max_cols=40, search_area="header")
        fact = header["报告编号"]
        if not isinstance(fact, MissingSlot):
            fields.append((table.sheet, fact))
    if fields:
        return SelectedFields(tuple((f"{sheet.title}!number", fact) for sheet, fact in fields))
    entries: list[tuple[str, RawFact[Any]]] = []

    def collect(_found: Findings, table: TableRead, row: DetailRow) -> None:
        entries.append((f"{table.sheet.title}!R{row.row_index}!number", row.fields["试验报告编号"]))

    check_tables(found, tables, DPVR_SPEC, scope, collect, required=required)
    return SelectedFields(tuple(entries), tuple(found.outcomes))


def phase_pictures(query: SearchInput[PhasePictures]) -> ClauseProof | PreparedProof:
    doc, rule_text = query.doc, query.rule
    quotes = QUOTES["N07:5"]
    phase_roles = tuple(role for _, role in query.obligation.phases)
    with open_carrier_workbook(doc, doc_type=PpapDocumentType.DPVR) as carrier:
        if carrier.issue is not None:
            return issue_proof(carrier, rule_text=rule_text, requirement="试验阶段图片检查", preferred_quotes=quotes.rule)
        found = Findings(carrier, rule_text, quotes)
        sheets, scope = select_dpvr_sheets(carrier)
        if not sheets:
            found.defect("sheet", "须有试验报告工作表", "未找到试验报告工作表（名称或表头均不符）", *scope.searched_sources, kind="sheet")
            return found.finish("")
        columns = {role: DPVR_COLUMNS[role] for role in ("序号", *phase_roles)}
        for sheet in sheets:
            table = read_table(carrier, sheet, columns, ("序号",), stop_tokens=_DPVR_STOP)
            if table_problem(found, table, DPVR_SPEC):
                continue
            title = sheet.title
            if not table.rows:
                found.defect(f"{title}!rows", f"工作表“{title}”须有试验项", f"工作表“{title}”中没有“序号”为数字的试验项", table.search or SheetView(carrier, sheet).head(), kind="rows")
                continue
            found.checked += 1
            pictures = sheet_pictures(sheet)
            unplaced = sum(1 for picture in pictures if picture.box is None)
            row_min = min(row.row_index for row in table.rows)
            row_max = max(sheet.max_row or 1, max(row.row_index for row in table.rows))
            missing: list[str] = []
            for phase, role in query.obligation.phases:
                column = table.columns.get(role)
                hits = pictures_in(pictures, row_min=row_min, row_max=row_max, col_min=column, col_max=column) if column is not None else []
                if hits:
                    found.witness(picture_source(carrier, sheet, hits[0]))
                    if role in table.headers:
                        found.witness(table.headers[role])
                else:
                    missing.append(phase)
            if not missing:
                continue
            names = "、".join(f"试验{phase}" for phase in missing)
            where = tuple(table.headers[role] for phase, role in query.obligation.phases if phase in missing and role in table.headers) or (table.search or SheetView(carrier, sheet).head(),)
            if unplaced:
                found.gap(f"{title}!pictures", f"工作表“{title}”的试验阶段图片", f"缺少{names}阶段图片，且有{unplaced}张图片无法定位到单元格，不能确认试验阶段图片", where)
            else:
                found.defect(f"{title}!pictures", f"工作表“{title}”须有试验前、试验中、试验后的图片", f"工作表“{title}”缺少{names}阶段图片（该阶段图片列下没有图片）", *where)
        return found.finish("各试验报告工作表均有试验前、试验中、试验后的图片。")


def _has_sample_column(found: Findings, table: TableRead) -> bool:
    if "试验样本描述" in table.columns or "数量" in table.columns:
        return True
    title = table.sheet.title
    found.defect(
        f"{title}!sample",
        f"工作表“{title}”须有样品数量或样本数量列",
        f"工作表“{title}”表头中没有“样品数量”“样本数量”“样品数”“样本数”“试验样本描述”或“数量”列",
        table.search or SheetView(found.carrier, table.sheet).head(),
        kind="column",
    )
    return False


def sample_quantities(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    found = Findings(carrier, rule, QUOTES["N07:6"])
    entries: list[tuple[str, RawFact[Any]]] = []

    def collect(_found: Findings, table: TableRead, row: DetailRow) -> None:
        column = "试验样本描述" if "试验样本描述" in table.columns else "数量"
        entries.append((f"{table.sheet.title}!R{row.row_index}!{column}", row.fields[column]))

    _select_table_rows(found, DPVR_SPEC, ("序号",), collect, each_sheet_needs_rows=True, optional=("试验样本描述", "数量"), sheet_check=_has_sample_column)
    return SelectedFields(tuple(entries), tuple(found.outcomes))


def _unique_sheet(found: Findings, sheets: tuple[Worksheet, ...], scope: ReadScope, name: str) -> Worksheet | None:
    if not sheets:
        found.defect(f"sheet!{name}", f"须有{name}", f"未找到{name}（按工作表名称或表头均未识别）", *scope.searched_sources, kind="sheet")
        return None
    if len(sheets) > 1:
        titles = "、".join(f"“{sheet.title}”" for sheet in sheets)
        found.defect(f"sheet!{name}", f"{name}只能有一张工作表", f"识别到多张{name}工作表：{titles}", *(SheetView(found.carrier, sheet).head() for sheet in sheets[:5]), kind="sheet")
        return None
    return sheets[0]


def _check_report_fields(found: Findings, view: SheetView) -> None:
    for role, aliases in FIXTURE_REPORT_FIELDS.items():
        _check_field(found, view, role, aliases)
    labels = find_labels(view, FIXTURE_RESPONSIBLE_LABELS, max_rows=80, max_cols=12)
    if labels:
        _check_field(found, view, "检具认可负责人", FIXTURE_RESPONSIBLE_LABELS)
    else:
        narrative = next((cell for cell in view.anchors(max_rows=80, max_cols=12) if "技术中心检具负责人" in squash(cell.text)), None)
        match = FIXTURE_RESPONSIBLE_NAME.search(narrative.text) if narrative is not None else None
        if narrative is not None:
            found.witness(narrative.source)
        if match is None or match.group(1).strip().lower() in FIXTURE_NAME_PLACEHOLDERS:
            where = narrative.source if narrative is not None else view.head(80, 12)
            found.defect("report!检具认可负责人", "检具认可负责人字段或核查叙述须写出负责人姓名", "检具认可报告中没有“检具认可负责人”字段，“技术中心检具负责人”说明文字中也没有写出负责人姓名", where)
    _check_field(found, view, "日期", FIXTURE_DATE_LABELS)


def _check_field(found: Findings, view: SheetView, role: str, aliases: Sequence[str]) -> None:
    base = f"report!{role}"
    labels = find_labels(view, aliases, max_rows=80, max_cols=12)
    if not labels:
        found.defect(base, f"检具认可报告须有“{role}”字段", f"检具认可报告中找不到“{role}”字段", view.head(80, 12))
        return
    label = labels[0]
    value = first_right(view, label, 8)
    if value is not None and value.unread:
        found.gap(base, f"“{role}”字段", value.unread, (value.source,))
        return
    found.checked += 1
    if value is None:
        found.blank(base, f"“{role}”", label.source, observation=f"检具认可报告的“{role}”字段右侧8格内没有内容")
    else:
        found.witness(label.source, value.source)


def _check_attachment_states(found: Findings, items: Sequence[Attachment]) -> None:
    for entry in items:
        name = "".join(entry.item.text.split())
        base = f"report!attachment!{entry.item.row}"
        if entry.status is None or entry.status.blank:
            source = entry.status.source if entry.status is not None else entry.item.source
            found.blank(base, f"所附文件“{name}”的状态", source, observation=f"所附文件“{name}”的状态为空")
        elif entry.status.unread:
            found.gap(base, f"所附文件“{name}”的状态", entry.status.unread, (entry.status.source,))
        else:
            found.witness(entry.status.source)


def _check_fixture_list(found: Findings, carrier: CarrierWorkbook, sheet: Worksheet, obligation: FixtureList) -> None:
    columns = {role: FIXTURE_LIST_COLUMNS[role] for role in (*FIXTURE_LIST_ROLES, "备注")}
    table = read_table(carrier, sheet, columns, FIXTURE_LIST_ROLES, header_max_row=20, max_cols=30, anchor_columns=("序号",), row_filter=None, inherit_merged=False)
    if table_problem(found, table, FIXTURE_LIST_SPEC):
        return
    if obligation.require_numbered_row and not table.rows:
        found.defect(f"{sheet.title}!rows", "检具清单须有“序号”有内容的行", f"检具清单“{sheet.title}”中没有任何“序号”有内容的行", table.search or SheetView(carrier, sheet).head(), kind="rows")
        return
    check = filled_check(FIXTURE_LIST_FILLED, tokens=())
    for row in table.rows:
        found.checked += 1
        check(found, table, row)
    found.witness(*(table.headers[role] for role in FIXTURE_LIST_ROLES if role in table.headers))


def fixture_completeness(carrier: CarrierWorkbook, rule_text: str, obligation: FixtureList) -> ClauseProof | PreparedProof:
    quotes = QUOTES["N11:1"]
    found = Findings(carrier, rule_text, quotes)
    sel = fixture_sheets(carrier)
    list_sheet = _unique_sheet(found, sel.lists, sel.scope, "检具清单")
    report_sheet = _unique_sheet(found, sel.reports, sel.scope, "检具认可报告")
    if report_sheet is not None:
        view = SheetView(carrier, report_sheet)
        _check_report_fields(found, view)
        head, items = read_attachments(view)
        if head is None or not items:
            found.defect("report!attachments", "检具认可报告的“所附文件”区域须列有文件", "“所附文件”区域找不到或没有任何文件", head.source if head is not None else view.head(80, 12))
        else:
            _check_attachment_states(found, items)
        label, cells, conclusion = read_conclusion(view)
        if label is None:
            found.defect("report!结论", "检具认可报告须有“结论”内容", "检具认可报告中找不到“结论”字段", view.head(80, 12))
        elif not conclusion or conclusion.lower() in {"na", "n/a", "none", "nan"}:
            found.defect("report!结论", "“结论”内容不得为空", "检具认可结论为空（只有“NA”或模板提示不算填写）", label.source, *(cell.source for cell in cells))
        else:
            found.witness(label.source, *(cell.source for cell in cells))
    if list_sheet is not None:
        _check_fixture_list(found, carrier, list_sheet, obligation)
    return found.finish("检具认可报告的各字段、所附文件状态和结论，以及检具清单的各序号行均已填写。")


def fixture_conclusion_link(carrier: CarrierWorkbook, rule_text: str, obligation: AttachmentConclusion) -> ClauseProof | PreparedProof:
    quotes = QUOTES["N11:3"]
    found = Findings(carrier, rule_text, quotes)
    sel = fixture_sheets(carrier)
    report_sheet = _unique_sheet(found, sel.reports, sel.scope, "检具认可报告")
    if report_sheet is None:
        return found.finish("")
    view = SheetView(carrier, report_sheet)
    head, items = read_attachments(view)
    if head is None or not items:
        found.defect("report!attachments", "检具认可报告的“所附文件”区域须列有文件", "“所附文件”区域找不到或没有任何文件", head.source if head is not None else view.head(80, 12), kind="rows")
        return found.finish("")
    found.checked = len(items)
    failing: list[Attachment] = []
    for entry in items:
        if entry.status is None:
            continue
        if entry.status.unread:
            found.gap(f"report!attachment!{entry.item.row}", f"所附文件“{entry.item.text.strip()}”的状态", entry.status.unread, (entry.status.source,))
        elif obligation.triggered(entry.status.text):
            failing.append(entry)
    found.witness(head.source, *(entry.item.source for entry in items[:5]))
    if not failing:
        return found.finish("所附文件中没有勾选“不合格”或“未完成”的文件。")
    label, cells, conclusion = read_conclusion(view)
    evidence = [*(entry.status.source for entry in failing if entry.status is not None), *([label.source] if label is not None else []), *(cell.source for cell in cells)]
    if label is None or not conclusion:
        first = failing[0]
        found.defect(
            "report!结论",
            "所附文件勾选“不合格”或“未完成”时，“结论”内容不得为空",
            f"所附文件“{first.item.text.strip()}”勾选了不合格或未完成，但“结论”区域没有内容",
            *evidence,
        )
    else:
        found.witness(*evidence)
    return found.finish("所附文件勾选“不合格”或“未完成”的，“结论”区域均有内容。")


def _missing_tooling_sheet(found: Findings, scope: ReadScope, prerequisite: StructuralPrerequisite | None) -> None:
    found.defect("sheet", "须有模具验收报告工作表", "未找到模具验收报告工作表（名称或表头均不符）", *scope.searched_sources, kind="sheet")
    if prerequisite and prerequisite.sheet_clause_id:
        block_matching_scope(found.outcomes, found.outcomes[-1:], prerequisite.sheet_clause_id)


def _tooling_columns(found: Findings, layout: ToolingLayout, roles: Sequence[str], prerequisite: StructuralPrerequisite | None) -> None:
    title = layout.view.ws.title
    found.defect(
        f"{title}!columns", f"模具验收报告须含{'、'.join(f'“{role}”' for role in roles[:3])}等列", f"工作表“{title}”未找到列：{'、'.join(layout.missing)}", layout.view.head(60, 40), kind="column"
    )
    if prerequisite and prerequisite.table_clause_id and set(layout.missing) <= set(prerequisite.table_columns):
        owner = Findings(found.carrier, found.rule_text, QUOTES["N12:2"])
        owner_layout = tooling_layout(layout.view, prerequisite.table_columns)
        if owner_layout.missing and set(layout.missing) <= set(owner_layout.missing):
            _tooling_columns(owner, owner_layout, prerequisite.table_columns, None)
            block_matching_scope(found.outcomes, owner.outcomes, prerequisite.table_clause_id)


def _tooling_process_rows(layout: ToolingLayout, roles: Sequence[str]) -> Iterator[int]:
    return tooling_rows(layout, layout.col("工艺类型"), layout.start_row(roles), max(layout.col(role) for role in roles))


def tooling_items(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...], prerequisite: StructuralPrerequisite | None = None) -> SelectedRows:
    dimensions = "模具设计尺寸" in columns
    roles = columns if dimensions else TOOLING_REQUIRED
    found = Findings(carrier, rule, QUOTES["N12:3" if dimensions else "N12:2"])
    entries: list[tuple[str, DetailRow]] = []
    sheets, scope = select_tooling_sheets(carrier)
    if not sheets:
        _missing_tooling_sheet(found, scope, prerequisite)
        return SelectedRows((), tuple(found.outcomes))
    for sheet in sheets:
        view = SheetView(carrier, sheet)
        layout = tooling_layout(view, roles)
        title = sheet.title
        if layout.missing:
            _tooling_columns(found, layout, roles, prerequisite)
            continue
        rows = list(_tooling_process_rows(layout, roles))
        if not rows:
            found.defect(f"{title}!rows", f"工作表“{title}”须有“工艺类型”有内容的数据行", f"工作表“{title}”未找到任何有效的工艺类型数据行", view.head(60, 40), kind="rows")
            continue
        for row in rows:
            facts = {role: _tooling_fact(view.cell(row, layout.col(role))) for role in columns}
            entries.append((f"{title}!R{row}", DetailRow(row, facts, {})))
    return SelectedRows(tuple(entries), tuple(found.outcomes))


def tooling_confirmations(carrier: CarrierWorkbook, rule: str, field: str, prerequisite: StructuralPrerequisite | None = None) -> SelectedFields:
    entries: list[tuple[str, RawFact[Any]]] = []
    found = Findings(carrier, rule, QUOTES["N12:6"])
    sheets, scope = select_tooling_sheets(carrier)
    if not sheets:
        _missing_tooling_sheet(found, scope, prerequisite)
    for sheet in sheets:
        view = SheetView(carrier, sheet)
        roles = ("工艺类型", field)
        layout = tooling_layout(view, roles)
        if layout.missing:
            _tooling_columns(found, layout, roles, prerequisite)
            continue
        selected = confirmation_rows(carrier, sheet, layout.start_row(roles), layout.col("工艺类型"), layout.col(field))
        if not selected.entries and not selected.layout:
            found.defect(f"{sheet.title}!rows", f"工作表“{sheet.title}”须有需检查的数据行", f"工作表“{sheet.title}”未找到任何有效的工艺类型数据行", view.head(view.max_row, view.max_col), kind="rows")
        entries.extend(selected.entries)
        found.outcomes.extend(selected.layout)
    return SelectedFields(tuple(entries), tuple(found.outcomes))
