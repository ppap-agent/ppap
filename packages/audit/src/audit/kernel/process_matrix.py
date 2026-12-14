"""Process matrix domain enumeration and evidence."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from typing import Any

import fitz
from documents.table.address import ref

from audit.checker_lib.li.proof_shard_c import (
    _FLOW_TITLE,
    _FLOW_TITLE_DESCRIPTION,
    DEFAULT_BLANK,
    FLOW,
    FLOW_COLUMNS,
    FLOW_MAIN,
    FLOW_TYPES,
    NA_BLANK,
    PFMEA,
    PFMEA_ANCHORS,
    PFMEA_COLUMNS,
    SPECIAL_COLUMNS,
    SPECIAL_RISK,
    SPECIAL_STEP,
    Detail,
    Sheet,
    _flow_page_facts,
    _flow_sheets,
    _pdf_absence,
    compact,
    connector_pairs,
    fact_sources,
    filled,
    label_key,
    native_flow_rows,
    raw,
    select,
    sheet_region,
    word,
)
from audit.checker_lib.li.proof_shard_c import control_headers as control_headers
from audit.checker_lib.li.proof_shard_c import pfmea_dates as pfmea_dates
from audit.checker_lib.li.proof_shard_c import process_headers as process_headers
from audit.clauses import PreparedProof, SearchInput, UnreadableOriginal
from audit.contracts import GroupContextInput
from audit.engine.checkers.control_plan_section_headers import detail_section_header_merge, detail_table_bounds
from audit.engine.rule_engine import resolver
from audit.evidence import resolve
from audit.kinds import PpapDocumentType
from audit.models import EvidenceSource, ExcelCell, ExcelRange, FileSpan, PdfPage
from audit.proofs import ClauseProof, LineItems, ManualComparison, PointOutcome, ReadScope, RuleGap, StructuralPrerequisite, TargetCheckpoint, Undetermined, UnreadGap, Violated
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    SelectedRows,
    SelectedSteps,
    block_matching_scope,
    finish_carrier,
    issue_proof,
    met_outcome,
    open_carrier_workbook,
    open_related_carriers,
    undetermined_unread,
    unique_point_id,
    violated_non_empty,
    violated_scope,
)
from audit.tools.layout_extractors import DetailRow
from audit.tools.visual import OpticalReads


class Proof:
    """Collect independent checks and retain the original evidence for each one."""

    def __init__(self, carrier: CarrierWorkbook, rule_text: str) -> None:
        self.carrier = carrier
        self.rule_text = rule_text
        self.outcomes: list[PointOutcome] = []
        self.target_checks: list[TargetCheckpoint] = []
        self.witnesses: dict[EvidenceSource, None] = {}
        self.ids: set[str] = set()

    def point(self, field: str) -> str:
        return unique_point_id(self.ids, field)

    def met(self, *sources: EvidenceSource) -> None:
        self.witnesses.update(dict.fromkeys(sources))

    def observe(self, field: str, *facts: RawFact[Any]) -> bool:
        unread = tuple(fact for fact in facts if isinstance(fact, Unread))
        if unread:
            self.gap(field, "；".join(dict.fromkeys(fact.reason for fact in unread)), *fact_sources(*unread))
        return not unread

    def gap(self, field: str, reason: str, *sources: EvidenceSource) -> None:
        self.outcomes.append(undetermined_unread(self.carrier, point_id=self.point(field), scope_label=field, reason=reason, sources=sources))

    def fail(self, field: str, requirement: str, observation: str, *sources: EvidenceSource, scope: ReadScope | None = None) -> None:
        self.outcomes.append(
            violated_scope(
                self.carrier, point_id=self.point(field), requirement=requirement, observation=observation, rule_text=self.rule_text, preferred_quotes=(field,), sources=sources, scope=scope
            )
        )

    def require(self, field: str, fact: RawFact[Any], blank: Sequence[str] = DEFAULT_BLANK) -> bool:
        if not self.observe(field, fact):
            return False
        if isinstance(fact, MissingSlot):
            self.fail(field, f"提供“{field}”字段并填写内容", f"未找到“{field}”字段", *fact_sources(fact))
            return False
        assert isinstance(fact, Read)
        if filled(fact.raw, blank):
            if self.carrier.source_format == "pdf" and isinstance(fact.source.locator, ExcelCell):
                # Presence is decided on the full printed value. This does not certify scalar equality.
                printed = self.carrier.printed_cell(fact.source.locator, presence_only=True)
                if printed is None or not filled(printed.excerpt, blank):
                    self.gap(field, "无法在原件核实该字段的填写内容", fact.source)
                    return False
                self.met(printed)
                return True
            self.met(fact.source)
            return True
        source = self.carrier.translate_source(fact.source)
        if word(fact.raw) == source.excerpt.strip():
            self.outcomes.append(violated_non_empty(self.carrier, point_id=self.point(field), field=field, source=fact.source, blank_tokens=blank, rule_text=self.rule_text, preferred_quotes=(field,)))
        else:
            self.fail(field, f"“{field}”必须填写有效内容", f"“{field}”没有有效内容", *(s for s in (fact.label_source, fact.source) if s is not None))
        return False

    def finish(self) -> ClauseProof | PreparedProof:
        if self.carrier.issue is not None:
            return issue_proof(self.carrier, rule_text=self.rule_text, requirement="提供可审核表格")
        if self.witnesses or not self.outcomes:
            summary = "部分核对项符合要求" if self.outcomes else ""
            self.outcomes.append(met_outcome(self.carrier, *self.witnesses, summary=summary))
        return finish_carrier(self.carrier, self.outcomes, target_checks=self.target_checks)


def first_sheet(proof: Proof, kind: PpapDocumentType, *, unique: bool = False, history: bool = False, locate_absence: bool = False, prerequisite: StructuralPrerequisite | None = None) -> Sheet | None:
    sheets = select(proof.carrier, kind, history=history)
    if sheets and (not unique or len(sheets) == 1):
        return sheets[0]
    if proof.carrier.issue is None:
        name = "变更履历表" if history else kind.get_type_name()
        sources = tuple(sheet.region() for sheet in sheets)
        if not sources and locate_absence and proof.carrier.source_format != "pdf" and proof.carrier.workbook is not None:
            sources = tuple(sheet_region(proof.carrier, sheet) for sheet in proof.carrier.workbook.worksheets) or (proof.carrier.file_scope(),)
        proof.fail(name, f"提供一张可识别的{name}主表", f"找到{len(sheets)}张{name}表", *sources)
        if prerequisite and prerequisite.sheet_clause_id:
            block_matching_scope(proof.outcomes, tuple(proof.outcomes), prerequisite.sheet_clause_id)
    return None


def detail(
    proof: Proof,
    sheet: Sheet,
    aliases: Mapping[str, tuple[str, ...]],
    required: Sequence[str],
    *,
    header_anchors: Sequence[str],
    row_anchors: Sequence[str],
    max_rows: int,
    max_cols: int,
    min_hits: int = 2,
    band: int = 2,
    stops: Sequence[str] = (),
    blank_streak: int | None = None,
    blank: Sequence[str] = DEFAULT_BLANK,
    expand: bool = True,
    section_headers: bool = False,
    compact_match: bool = True,
    first: bool = True,
) -> Detail | None:
    anchor_aliases = {name: aliases[name] for name in header_anchors}
    header = sheet.header(anchor_aliases, hits=min_hits, max_rows=max_rows, max_cols=max_cols, compact_match=compact_match)
    region = sheet.region(1, min(max_rows, sheet.ws.max_row), min(max_cols, sheet.ws.max_column))
    if header is None:
        proof.fail("明细表表头", "提供含所需列的明细表", "未找到明细表表头", region)
        return None
    headers, _ = resolver.find_columns_near_header(
        sheet.ops,
        sheet.ws,
        header_row=header,
        keyword_map=aliases,
        band=band,
        max_col=max_cols,
        compact_match=compact_match,
    )
    missing = [name for name in required if name not in headers]
    if missing:
        for name in missing:
            proof.fail(name, f"在明细表中提供“{name}”列", f"明细表缺少“{name}”列", region)
        return None
    if not row_anchors:
        return Detail(sheet, headers, (), sheet.region(header))
    anchor_names = [name for name in row_anchors if name in headers]
    if first:
        anchor_names = anchor_names[:1]
    used = set(required) | set(anchor_names)
    start = max(resolver.data_start_row(sheet.ops, sheet.ws, *headers[name]) for name in used)
    left, right = detail_table_bounds(sheet.ws, header_row=header, columns=(headers[name][1] for name in used)) if section_headers else (1, 1)
    rows: list[int] = []
    blank_count = 0
    row = start
    stop = tuple(label_key(value) for value in stops)
    repeated = {name: tuple(label_key(value) for value in aliases[name]) for name in used}
    last = sheet.ws.max_row

    def is_repeat(index: int) -> bool:
        values = {name: label_key(raw(sheet.cell(index, headers[name][1]))) for name in used}
        matches = {name for name, value in values.items() if value and any(token == value or (len(token) >= 3 and token in value) for token in repeated[name])}
        return bool(matches.intersection(anchor_names)) and len({headers[name][1] for name in matches}) >= min(2, len(used))

    def is_section(index: int) -> bool:
        return section_headers and detail_section_header_merge(sheet.ws, index, table_left=left, table_right=right) is not None

    def is_active(index: int) -> bool:
        return any(isinstance(fact := sheet.cell(index, headers[name][1]), Unread) or filled(raw(fact), blank) for name in anchor_names)

    def is_stop(index: int) -> bool:
        if not stop:
            return False
        values = tuple(label_key(value) for value in sheet.ops.iter_effective_row_values(sheet.ws, index))
        if not any(token in value for value in values for token in stop):
            return False
        leading = next((value for value in values if value), "")
        keys = {name: raw(sheet.cell(index, headers[name][1])) for name in anchor_names}
        if leading.startswith(stop) or any(label_key(key).startswith(stop) for key in keys.values()):
            return True
        return not any(
            filled(key, blank) and any(other != name and headers[other][1] != headers[name][1] and filled(raw(sheet.cell(index, headers[other][1])), blank) for other in used)
            for name, key in keys.items()
        )

    while row <= last:
        if is_repeat(row) or is_section(row):
            blank_count = 0
            row += 1
            continue
        if is_stop(row):
            resume = next((index for index in range(row + 1, last + 1) if is_repeat(index)), None)
            if resume is None:
                break
            row = resume
            continue
        if not is_active(row):
            blank_count += bool(rows)
            if blank_streak is not None and blank_count >= blank_streak:
                for index in range(row + 1, last + 1):
                    if is_repeat(index) or not is_section(index) and (is_stop(index) or is_active(index)):
                        row = index
                        break
                else:
                    break
                blank_count = 0
                continue
            row += 1
            continue
        blank_count = 0
        rows.append(row)
        merged = sheet.merge(row, headers[anchor_names[0]][1]) if not expand and anchor_names else None
        row = merged.max_row + 1 if merged is not None else row + 1
    return Detail(sheet, headers, tuple(rows), sheet.region(header, max(header, row - 1)))


def require_rows(proof: Proof, table: Detail, field: str) -> bool:
    if table.rows:
        return True
    proof.fail(field, f"填写至少一行“{field}”", f"没有“{field}”有内容的数据行", table.area)
    return False


def pfmea_detail(proof: Proof, sheet: Sheet, required: Sequence[str], *, anchor: str | None = None) -> Detail | None:
    candidates = tuple(dict.fromkeys((*PFMEA_ANCHORS, *required)))
    return detail(
        proof,
        sheet,
        PFMEA_COLUMNS,
        required,
        header_anchors=candidates,
        row_anchors=(anchor,) if anchor else (),
        max_rows=120,
        max_cols=40,
        blank_streak=200,
        blank=NA_BLANK,
        expand=False,
    )


def flow_detail(proof: Proof, sheet: Sheet, required: Sequence[str], *, definitions: bool = False) -> Detail | None:
    return detail(
        proof,
        sheet,
        FLOW_COLUMNS,
        required,
        header_anchors=("工序名称", *FLOW_TYPES) if definitions else FLOW_MAIN,
        row_anchors=("工序名称",),
        max_rows=80,
        max_cols=80,
        stops=("说明",),
        expand=not definitions,
        section_headers=True,
        compact_match=False,
    )


def special_detail(proof: Proof, sheet: Sheet, required: Sequence[str], *, risk: bool = False) -> Detail | None:
    return detail(
        proof,
        sheet,
        SPECIAL_COLUMNS,
        required,
        header_anchors=tuple(SPECIAL_COLUMNS),
        row_anchors=(SPECIAL_STEP, SPECIAL_RISK) if risk else (SPECIAL_STEP,),
        max_rows=12,
        max_cols=64,
        blank_streak=None if risk else 8,
        stops=() if risk else ("备注",),
        first=not risk,
    )


def _flow_structure(proof: Proof, sheet: Sheet, required: Sequence[str], prerequisite: StructuralPrerequisite | None, *, definitions: bool = False) -> Detail | None:
    table = flow_detail(proof, sheet, required, definitions=definitions)
    if table and require_rows(proof, table, "工序名称"):
        return table
    if prerequisite:
        owner = Proof(proof.carrier, proof.rule_text)
        owner_table = flow_detail(owner, sheet, prerequisite.table_columns)
        if table is None and owner_table is None and prerequisite.table_clause_id:
            block_matching_scope(proof.outcomes, owner.outcomes, prerequisite.table_clause_id)
        elif table and owner_table and prerequisite.rows_clause_id and not require_rows(owner, owner_table, "工序名称"):
            block_matching_scope(proof.outcomes, owner.outcomes, prerequisite.rows_clause_id)
    return None


def flow_definitions(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...], *, connections: bool, prerequisite: StructuralPrerequisite | None = None) -> SelectedSteps:
    proof = Proof(carrier, rule)
    sheet = first_sheet(proof, FLOW, locate_absence=True, prerequisite=prerequisite)
    table = _flow_structure(proof, sheet, columns, prerequisite, definitions=True) if sheet else None
    if not table:
        return SelectedSteps((), tuple(proof.outcomes))
    rows = tuple(DetailRow(r, {field: table.fact(r, field) for field in columns}, {}) for r in table.rows)
    marks = {table.column(field) for field in columns[1:]}
    bands = {
        r: EvidenceSource(file_version_id=carrier.file_version_id, kind="structure", locator=ExcelRange(sheet=table.sheet.ws.title, start=ref(r, min(marks)), end=ref(r, max(marks))))
        for r in table.rows
    }
    links = connector_pairs(carrier, table.sheet.ws, tuple(table.rows), marks) if connections and len(rows) > 1 else None
    return SelectedSteps(rows, tuple(proof.outcomes), links, bands)


def process_category(proof: Proof, table: Detail, field: str) -> int | None:
    sheet = table.sheet
    row, col = table.headers[field]
    right = sheet.right_of(row, col)
    second = sheet.cell(row, right)
    if not proof.observe("特性类别", second):
        return None
    if "特性类别" not in compact(raw(second)):
        proof.fail("特性类别", "在过程特殊特性列右侧紧邻设置特性类别列", "未找到过程特殊特性对应的类别列", *fact_sources(second))
        return None
    preceding = [sheet.cell(row, index) for index in range(1, col)]
    first = next((fact for fact in preceding if "特性类别" in compact(raw(fact))), None)
    if first is None:
        if proof.observe("特性类别", *preceding):
            proof.fail("特性类别", "提供两个特性类别列", "过程特殊特性之前缺少第一个特性类别表头", sheet.region(row, row, right))
        return None
    proof.met(*fact_sources(first, second))
    return right


def flow_content(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...], prerequisite: StructuralPrerequisite | None = None) -> SelectedRows:
    proof = Proof(carrier, rule)
    sheet = first_sheet(proof, FLOW, locate_absence=True, prerequisite=prerequisite)
    field = columns[-1]
    product = field == "产品特殊特性"
    required = ("工序名称", field, "过程特殊特性") if product else ("工序名称", field)
    table = _flow_structure(proof, sheet, required, prerequisite) if sheet else None

    def selected() -> SelectedRows:
        return SelectedRows(tuple(rows), tuple(proof.outcomes))

    rows: list[tuple[str, DetailRow]] = []
    if not sheet or not table:
        return selected()
    category = None
    if product:
        category = table.column(field) + 1
        if category >= table.column("过程特殊特性"):
            proof.fail("特性类别", "在产品特殊特性和过程特殊特性之间设置特性类别列", "两列之间缺少特性类别列", table.area)
            return selected()
    elif field == "过程特殊特性":
        category = process_category(proof, table, field)
        if category is None:
            return selected()
    for r in table.rows:
        facts = {key: table.fact(r, key) for key in columns if key in table.headers}
        if category is not None:
            marker = sheet.cell(r, category)
            merged = sheet.merge(r, category)
            if merged and merged.min_col < category:
                marker = Unread("特性类别与左侧字段合并，无法独立核实本行类别", next(iter(fact_sources(marker)), None))
            if carrier.source_format == "pdf" and isinstance(marker, Read) and not marker.source.excerpt and isinstance(marker.source.locator, ExcelCell):
                printed = carrier.printed_cell(marker.source.locator, letters_only=True)
                if printed is not None and not printed.excerpt:
                    marker = Read("", printed)
            facts[columns[-2]] = marker
        serial = facts.get("工序号")
        if carrier.source_format == "pdf" and isinstance(serial, Read) and LineItems.count(serial.raw) > 1:
            try:
                records = tuple(native_flow_rows(carrier, table.area))
            except (OSError, RuntimeError, ValueError) as exc:
                raise UnreadableOriginal("PDF 原件流程图无法读取", None) from exc
            rows.clear()
            if not records:
                proof.gap(field, "无法确认 PDF 原件的流程图行列对应关系", carrier.file_scope())
            for i, record in enumerate(records, 1):
                rows.append((f"PDF:{i}", DetailRow(i, dict(record), {})))
            return selected()
        rows.append((f"R{r}", DetailRow(r, {k: carrier.translate_fact(v) for k, v in facts.items()}, {})))
    return selected()


def _visual_flow_headers(
    proof: Proof, carrier: CarrierWorkbook, batch: GroupContextInput, page: int, required: Sequence[str], title: tuple[EvidenceSource, ...], optical: OpticalReads
) -> tuple[EvidenceSource, ...]:
    fields = {field: f"本页流程图表的列标题是否有“{field}”？只看实际表名含流程图或flow的该表。若无法确定唯一流程图表或无法看全其表头（含横向分页），返回null。" for field in required}
    observed = _flow_page_facts(carrier, batch, page, fields, optical)
    headers: list[EvidenceSource] = []
    for field in required:
        if field not in observed:
            proof.gap(field, f"流程图表的“{field}”列尚未读清。", *title)
        elif observed[field][0]:
            headers.extend(observed[field][1])
        else:
            proof.fail(field, f"流程图表设置“{field}”列", f"流程图表头缺少“{field}”列", *title, *observed[field][1])
    return tuple(headers) if all(field in observed and observed[field][0] for field in required) else ()


def _comparison_headers(proof: Proof, sheet: Sheet, aliases: Mapping[str, tuple[str, ...]], required: Sequence[str]) -> tuple[EvidenceSource, ...]:
    """Bind column labels, independently of the data rows that the frozen clause sends for review."""
    rows, cols = sheet.ws.max_row, sheet.ws.max_column
    header = sheet.original_header(aliases, hits=1)
    found: dict[str, tuple[int, int]] = {}
    if header is not None:
        found, _ = resolver.find_columns_near_header(sheet.ops, sheet.ws, header_row=header, keyword_map=aliases, band=2, max_col=cols, compact_match=True)
    sources: list[EvidenceSource] = []
    for field in required:
        if field in found:
            fact = sheet.carrier.translate_fact(sheet.cell(*found[field]))
            if proof.observe(field, fact):
                sources.extend(fact_sources(fact))
            continue
        start, end = (max(1, header - 2), min(rows, header + 2)) if header else (1, rows)
        region = sheet_region(sheet.carrier, sheet.ws, start, end)
        search = [region]
        known = False
        if sheet.carrier.source_format in {"xlsx", "xlsm", "xls"}:
            try:
                known = resolve(sheet.carrier.doc.snapshot, region.locator).known
            except ValueError:
                pass
        elif sheet.carrier.source_format == "pdf":
            checked, pending = _pdf_absence(sheet.carrier, aliases[field])
            known, search = bool(checked) and not pending, pending or checked
        if known:
            proof.fail(field, f"“{sheet.ws.title}”表设置“{field}”列", f"明细表头缺少“{field}”列", *search)
        else:
            proof.gap(field, f"“{sheet.ws.title}”表头尚未读全，无法确认是否有“{field}”列", *(sheet.carrier.translate_source(source, unread=True) for source in search))
    return tuple(sources) if len(sources) == len(required) else ()


def flow_comparison(query: SearchInput[ManualComparison]) -> ClauseProof | PreparedProof:
    with open_carrier_workbook(query.doc, doc_type=PFMEA) as carrier:
        proof = Proof(carrier, query.rule)
        _comparison(proof, query)
        return proof.finish()


def _comparison(proof: Proof, query: SearchInput[ManualComparison]) -> None:
    batch, obligation = query.batch, query.obligation
    required = obligation.target_fields
    sheets = select(proof.carrier, PFMEA)
    target_headers: tuple[EvidenceSource, ...] = ()
    if len(sheets) == 1:
        target_headers = _comparison_headers(proof, sheets[0], PFMEA_COLUMNS, required)
        proof.met(*target_headers)
    elif proof.carrier.source_format in {"xlsx", "xlsm", "xls"}:
        proof.fail("PFMEA表", "提供一张可识别的可见PFMEA表", f"找到{len(sheets)}张PFMEA表", *(sheet.region() for sheet in sheets))
    else:
        proof.gap("PFMEA表", "原件无法确认唯一的可见PFMEA表", proof.carrier.file_scope())
    flow_fields = obligation.flow_fields

    def compare(title_sources: tuple[EvidenceSource, ...], headers: tuple[EvidenceSource, ...]) -> None:
        if target_headers and headers:
            proof.outcomes.append(
                Undetermined(
                    gap=RuleGap(
                        point_id=proof.point("PFMEA与过程流程图比对"),
                        mode="review",
                        rule_quote=obligation.rule_quote,
                        question=obligation.question,
                        sources=(*target_headers, *title_sources, *headers),
                    )
                )
            )

    def review(sheets: Sequence[tuple[Sheet, tuple[EvidenceSource, ...]]]) -> None:
        for flow, title_sources in sheets:
            headers = _comparison_headers(proof, flow, {**FLOW_COLUMNS, "特性类别": ("特性类别",)}, flow_fields)
            compare(title_sources, headers)

    if inline := _flow_sheets(proof.carrier):
        review(inline)
        return
    with ExitStack() as stack:
        try:
            references, outcome = stack.enter_context(open_related_carriers(batch, proof.carrier, FLOW, identifies=lambda carrier: bool(_flow_sheets(carrier))))
        except UnreadableOriginal as exc:
            if not any(isinstance(point, Violated) for point in proof.outcomes):
                raise
            proof.outcomes.append(Undetermined(gap=UnreadGap(point_id=proof.point("过程流程图表"), scope_label="所提交的关联流程图表", reason=str(exc))))
            return
        if isinstance(outcome, Undetermined):
            proof.outcomes.append(outcome)
        flows = tuple(flow for carrier in references for flow in _flow_sheets(carrier))
        if flows:
            review(flows)
        elif not isinstance(outcome, Undetermined):
            carriers = (proof.carrier, *references)
            checked: list[EvidenceSource] = []
            pending: list[EvidenceSource] = []
            found_title = False
            checked_count = 0
            for carrier in carriers:
                if carrier.source_format == "pdf":
                    graphics: dict[int, fitz.Rect] = {}
                    excluded, remaining = _pdf_absence(carrier, ("流程图", "flow"), unread_graphics=graphics)
                    checked.extend(excluded)
                    checked_count += len(excluded)
                    for source in remaining:
                        assert isinstance(source.locator, PdfPage)
                        page = source.locator.page
                        detail = graphics.get(page)
                        description = _FLOW_TITLE_DESCRIPTION
                        if detail is not None:
                            description = (
                                "程序已查完本页原生文字层，其中没有“流程图”或“flow”。第一幅是整页。第二幅放大显示本页所有其余可能含文字的图形区域。"
                                "这些图形中是否印有含“流程图”或“flow”的表格名称？只看放大图中的图形，可用整页确认位置。"
                                "如果其余图形只含品牌标记、表格底色、线框或数据符号，且没有该表名，答false；看不清时答null。"
                            )
                        title = _flow_page_facts(carrier, batch, page, {_FLOW_TITLE: description}, query.optical, detail_region=detail).get(_FLOW_TITLE)
                        if title is None:
                            pending.append(source)
                        elif not title[0]:
                            checked.extend(title[1])
                            checked_count += 1
                        else:
                            found_title = True
                            compare(title[1], _visual_flow_headers(proof, carrier, batch, page, flow_fields, title[1], query.optical))
                else:
                    source = EvidenceSource(file_version_id=carrier.file_version_id, kind="structure", locator=FileSpan())
                    if carrier.source_format in {"xlsx", "xlsm", "xls"} and carrier.issue is None:
                        checked.append(source)
                        checked_count += 1
                    else:
                        pending.append(source)
            if found_title:
                return
            if pending:
                proof.gap("过程流程图表", "原件中仍有区域未能确认表格名称，需人工核实是否有过程流程图表。", *pending)
            else:
                scope = ReadScope(total=checked_count, checked=checked_count, searched_sources=tuple(checked))
                proof.fail("过程流程图表", "提供名称含“流程图”或“flow”的可见过程流程图表", "已核对原件的可见工作表或全部原页，未找到过程流程图表", *checked, scope=scope)
