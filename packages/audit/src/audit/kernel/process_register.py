"""Process register domain enumeration and evidence."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Literal

from documents.original import Original
from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.nio.cross_file_extractors import (
    normalize_text,
    operation_number_key,
    part_number_fields,
)
from audit.checker_lib.nio.proof_shard_c import (
    BLANKS,
    CP_FIELDS,
    FLOW,
    FLOW_FIELDS,
    PFMEA,
    PFMEA_FLOW_FIELDS,
    PFMEA_SELF_FIELDS,
    Cell,
    cell,
    cp_sheet,
    file_source,
    flow_sheet,
    normalize_key,
    pfmea_sheet,
    printed_sheets,
    scl_sheet,
    span,
    workbook,
)
from audit.clauses import PreparedProof
from audit.contracts import GroupContextInput
from audit.kinds import PpapDocumentType
from audit.models import EvidenceSource, ExcelCell, ExcelRange, FileSpan
from audit.proofs import ClauseProof, Met, OperationCoverage, PointOutcome, ReadScope, RelationCheckpoint, SupplyDefect, TargetCheckpoint, Violated, part_identity_criterion
from audit.tools.audit_ir import Read
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    Operation,
    OperationTable,
    SelectedOperations,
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
from audit.tools.compare import part_number_field, part_number_in_excerpt
from audit.tools.layout_extractors import ColumnBindSpec, DetailRow, MissingTableHeader, header_failure
from audit.tools.part_consensus import has_batch_part_consensus, part_consensus_key, worksheet_part_keys


@dataclass(frozen=True)
class LocatedRow:
    index: int
    fields: dict[str, Cell]

    def value(self, key: str) -> str:
        item = self.fields.get(key)
        if item is None:
            return ""
        if key.endswith("_no") and not item.unread and isinstance(item.raw, (int, float)) and not isinstance(item.raw, bool):
            pattern = re.sub(r'"[^"]*"|\[[^\]]*\]', "", item.number_format)
            match = re.search(r"0\.(0+)(?![0#])", pattern)
            if match:
                return f"{item.raw:.{len(match[1])}f}"
        return normalize_text(item.text)

    def sources(self, *keys: str) -> tuple[EvidenceSource, ...]:
        return tuple(dict.fromkeys(self.fields[key].source for key in keys or tuple(self.fields) if key in self.fields))


@dataclass(frozen=True)
class Rows:
    rows: tuple[LocatedRow, ...]
    scope: ReadScope
    headers: dict[str, EvidenceSource]
    table_header: tuple[Worksheet, int] | None

    @property
    def sources(self) -> tuple[EvidenceSource, ...]:
        return self.scope.searched_sources

    @property
    def unread(self) -> tuple[EvidenceSource, ...]:
        return tuple(dict.fromkeys(item.source for row in self.rows for item in row.fields.values() if item.unread))


def _original_scope(*sources: EvidenceSource) -> ReadScope:
    return ReadScope(total=len(sources), checked=len(sources), searched_sources=sources, empty_basis=None if sources else "原件无可见工作表")


def cross_rows(carrier: CarrierWorkbook, aliases: dict[str, list[str]], required: tuple[str, ...], *, sheets: Sequence[Worksheet] | None = None) -> Rows:
    """Bind the strongest two-row header, preserving alias priority and vertical merges."""
    candidates = tuple(workbook(carrier).worksheets if sheets is None else sheets)
    keys = {role: tuple(map(normalize_key, values)) for role, values in aliases.items()}
    header_keys = {key for values in keys.values() for key in values}
    best_sheet: Worksheet | None = None
    best: dict[str, tuple[int, int, int]] = {}
    first = 0
    for sheet in candidates:
        max_row, max_col = sheet.max_row, min(sheet.max_column, 80)
        labels = [[normalize_key(sheet.cell(row, col).value) for col in range(1, max_col + 1)] for row in range(1, min(max_row, 41) + 1)]
        for index, top in enumerate(labels[:40]):
            below = labels[index + 1] if index + 1 < len(labels) else [""] * max_col
            fields: dict[str, tuple[int, int, int]] = {}
            for col, (upper, lower) in enumerate(zip(top, below), 1):
                for role, options in keys.items():
                    for priority, option in enumerate(options):
                        if option in upper + lower:
                            if role not in fields or priority < fields[role][1]:
                                fields[role] = (col, priority, index + (1 if option in upper else 2))
                            break
            if len(fields) > len(best) or (len(fields) == len(best) and any(fields[role][1] < best[role][1] for role in fields.keys() & best.keys())):
                best_sheet, best = sheet, fields
                first = max(value[2] for value in fields.values()) + 1
    if best_sheet is None or not set(required) <= best.keys():
        return Rows((), _original_scope(*(span(carrier, sheet, end=min(sheet.max_row, 41), right=min(sheet.max_column, 80)) for sheet in candidates)), {}, None)
    sheet = best_sheet
    headers = {role: cell(carrier, sheet, label_row, col).source for role, (col, _, label_row) in best.items()}
    vertical: dict[tuple[int, int], int] = {}
    columns = {col for col, _, _ in best.values()}
    for area in sheet.merged_cells.ranges:
        if area.min_col == area.max_col and area.min_col in columns:
            for row in range(max(first, area.min_row + 1), area.max_row + 1):
                vertical[row, area.min_col] = area.min_row
    rows: list[LocatedRow] = []
    end = sheet.max_row
    for number in range(first, end + 1):
        values = {role: cell(carrier, sheet, vertical.get((number, col), number), col) for role, (col, _, _) in best.items()}
        if not any(item.text or item.unread for item in values.values()):
            continue
        row_keys = {key for item in values.values() if (key := normalize_key(item.text))}
        if row_keys and row_keys <= header_keys and not any(item.unread for item in values.values()):
            continue
        rows.append(LocatedRow(number, values))
    # The comparison covers the bound columns, including their headings. Other columns
    # (e.g. a broken process-number formula) are not operands of this comparison.
    searched = (span(carrier, sheet, start=heading, end=end, left=col, right=col) for col, _, heading in sorted(set(best.values())))
    return Rows(tuple(rows), _original_scope(*dict.fromkeys(searched)), headers, (sheet, first - 1))


def cross_witnesses(*tables: Rows) -> tuple[EvidenceSource, ...]:
    return tuple(dict.fromkeys(source for table in tables for source in (*table.sources, *(table.rows[0].sources() if table.rows else ()))))


def named_sheets(carrier: CarrierWorkbook, *, include: Sequence[str], exclude: Sequence[str] = (), visible: bool = True) -> tuple[tuple[Worksheet, ...], ReadScope]:
    if carrier.source_format == "pdf":
        selected = printed_sheets(carrier, include)
    else:
        selected, _ = carrier.select_sheets(include=include, exclude=exclude)
    sheets = tuple(sheet for sheet in selected if not visible or sheet.sheet_state == "visible")
    locations = tuple(span(carrier, sheet) for sheet in (sheets or tuple(workbook(carrier).worksheets)))
    return sheets, _original_scope(*locations)


def table_rows(
    carrier: CarrierWorkbook,
    sheet: Worksheet,
    columns: dict[str, ColumnBindSpec],
    required: Sequence[str],
    *,
    anchors: Sequence[str],
    inherit: Sequence[str] = (),
    stop: str,
    header_rows: int,
    stop_after_empty: int | None = None,
) -> tuple[tuple[DetailRow, ...], dict[str, EvidenceSource], ReadScope]:
    def scan(band: int) -> tuple[tuple[DetailRow, ...], dict[str, EvidenceSource], ReadScope]:
        return carrier.scan_detail_rows(
            sheet,
            columns=columns,
            required_columns=required,
            header_max_row=header_rows,
            header_band=band,
            max_cols=80,
            max_rows=sheet.max_row,
            inherit_merged=inherit,
            anchor_columns=anchors,
            stop_tokens=(stop,),
            stop_after_empty=stop_after_empty,
            empty_basis="数据区没有明细行",
        )

    rows, headers, scope = scan(1)
    if sheet.max_row > 1 and not set(required) <= headers.keys():
        recovered_rows, recovered_headers, recovered_scope = scan(2)
        if set(required) <= recovered_headers.keys() or isinstance(header_failure(scope), MissingTableHeader) and not isinstance(header_failure(recovered_scope), MissingTableHeader):
            rows, headers, scope = recovered_rows, recovered_headers, recovered_scope
    return rows, headers, scope


def scl_entries(rows: Sequence[LocatedRow]) -> Iterator[tuple[str, LocatedRow]]:
    for row in rows:
        category = row.value("char_class")
        description = row.value("char_description")
        value = row.value("char_value")
        if normalize_key(category) in {"产品", "过程"} and (description or value):
            yield f"【{category}】【{row.value('special_type')}】{description}：{value}".strip("："), row


def is_flow_header(row: LocatedRow) -> bool:
    return normalize_key(row.value("operation_no")) in {"工序号", "工序编号", "序号", "operationno", "processno"} or normalize_key(row.value("operation_name")) in {
        "工序名称",
        "工序内容",
        "过程名称",
        "操作描述",
        "operationname",
        "processname",
        "operationdescription",
    }


def _operations(table: Rows, layout: Literal["flow", "plan", "step"], *, special: bool) -> OperationTable:
    records = []
    for row in table.rows:
        if layout == "step":
            text = normalize_text(row.value("process_step"))
            code = re.match(r"^\s*((?:OP|工序|序号|[A-Za-z])?\s*\d+(?:[.\-]\d+)*)", text, re.I)
            number, name = (operation_number_key(code[1]), text[code.end() :].strip()) if code and not special else ("", text)
            roles: tuple[str, ...] = ("process_step",)
            mark_fields: tuple[str, ...] = ("special_char",)
        else:
            if (is_cp_operation_header if layout == "plan" else is_flow_header)(row):
                continue
            number, name = operation_number_key(row.value("operation_no")), row.value("operation_name")
            roles = ("operation_name",) if special else ("operation_no", "operation_name")
            mark_fields = ("product_char_type", "process_char_type")
        if special:
            roles += mark_fields
        if not (name or number and not special) or any(row.fields[k].unread for k in roles if k in row.fields):
            continue
        marks = frozenset(token.upper() for k in mark_fields for token in re.findall(r"[A-Za-z0-9]+", row.value(k))) if special else frozenset()
        records.append(Operation(number, name, marks, row.sources(*roles)))
    return OperationTable(tuple(records), table.scope, table.unread)


def operation_label(row: LocatedRow) -> str:
    return f"{row.value('operation_no')} {row.value('operation_name')}".strip()


def is_cp_operation_header(row: LocatedRow) -> bool:
    return normalize_key(row.value("operation_no")) in {normalize_key(alias) for alias in CP_FIELDS["operation_no"]} or normalize_key(row.value("operation_name")) in {
        normalize_key(alias) for alias in CP_FIELDS["operation_name"]
    }


def _step_text_matches(needle: str, haystack: str, *, either: bool) -> bool:
    n = normalize_key(needle)
    h = normalize_key(haystack)
    if not n or not h:
        return False
    if either and len(n) > len(h):
        n, h = h, n
    prefix = r"(?<![0-9])" if n[0].isdigit() else ""
    suffix = r"(?![0-9])" if n[-1].isdigit() else ""
    return re.search(prefix + re.escape(n) + suffix, h) is not None


def matching_cp_steps(rows: Sequence[LocatedRow], step: str, *, measures: bool) -> list[LocatedRow]:
    matched = [row for row in rows if _step_text_matches(step.replace("|", ""), row.value("operation_name") if measures else operation_label(row), either=measures)]
    if matched:
        return matched
    number = re.match(r"(\d+(?:[.\-]\d+)?)" if measures else r"(\d+(?:\.\d+)?)", step)
    if number is None:
        return []
    if measures:
        return [row for row in rows if _step_text_matches(number[1], row.value("operation_no"), either=True)]
    return [row for row in rows if normalize_key(number[1]) == normalize_key(row.value("operation_no"))]


@dataclass
class Proof:
    carrier: CarrierWorkbook
    rule_text: str
    requirement: str
    outcomes: list[PointOutcome] = field(default_factory=list)
    points: set[str] = field(default_factory=set)
    target_checks: list[TargetCheckpoint] = field(default_factory=list)
    relation_checks: list[RelationCheckpoint] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def met(self, *sources: EvidenceSource, summary: str = "") -> None:
        self.outcomes.append(met_outcome(self.carrier, *sources, summary=summary, points=self.points))

    def gap(self, reason: str, *sources: EvidenceSource) -> None:
        self.outcomes.append(undetermined_unread(self.carrier, point_id=unique_point_id(self.points, "unread"), scope_label=self.requirement, reason=reason, sources=sources))

    def missing_sheet(self, carrier: CarrierWorkbook, observation: str, *sources: EvidenceSource) -> None:
        if carrier.source_format == "pdf":
            self.gap("原页未能定位所需表格，无法确认缺表", *(sources or (file_source(carrier),)))
        else:
            self.miss(observation, *(sources or (file_source(carrier),)))

    def miss(self, observation: str, *sources: EvidenceSource, scope: ReadScope | None = None, requirement: str | None = None) -> None:
        self.outcomes.append(
            violated_scope(
                self.carrier,
                point_id=unique_point_id(self.points, "requirement"),
                requirement=requirement or self.requirement,
                observation=observation,
                rule_text=self.rule_text,
                sources=sources,
                scope=scope,
            )
        )

    def empty(self, label: str, value: Cell, *, blank_tokens: Sequence[str] = BLANKS) -> None:
        if value.unread:
            self.gap(f"“{label}”无法确认", value.source)
        elif not value.present(blank_tokens):
            if self.carrier.source_format == "pdf" or isinstance(value.source.locator, FileSpan) or (value.source.excerpt.strip() and value.text == ""):
                self.miss(f"“{label}”为空白", value.source, requirement=f"填写“{label}”")
            else:
                self.outcomes.append(
                    violated_non_empty(
                        self.carrier,
                        point_id=unique_point_id(self.points, "empty"),
                        field=label,
                        source=value.source,
                        blank_tokens=blank_tokens,
                        rule_text=self.rule_text,
                        preferred_quotes=(label,),
                    )
                )
        else:
            self.met(value.source)

    def finish(self, *witnesses: EvidenceSource) -> ClauseProof | PreparedProof:
        if self.carrier.issue is not None:
            proof = issue_proof(self.carrier, rule_text=self.rule_text, requirement=self.requirement)
            self.outcomes.extend(proof.outcomes)
        elif not self.outcomes:
            self.met(*witnesses)
        outcomes = self.outcomes
        if any(not isinstance(item, Met) for item in outcomes):
            outcomes = [item if not isinstance(item, Met) or item.summary else item.model_copy(update={"summary": "已核实部分比较项"}) for item in outcomes]
        return finish_carrier(self.carrier, outcomes, notes=self.notes, target_checks=self.target_checks, relation_checks=self.relation_checks)


@contextmanager
def read_clause(doc: Original, rule: str, doc_type: PpapDocumentType, requirement: str) -> Iterator[Proof]:
    with open_carrier_workbook(doc, doc_type=doc_type) as carrier:
        yield Proof(carrier, rule, requirement)


@contextmanager
def related(proof: Proof, batch: GroupContextInput, doc_type: PpapDocumentType, *, single: bool = True) -> Iterator[tuple[CarrierWorkbook, ...]]:
    def identifies(carrier: CarrierWorkbook) -> bool:
        if doc_type == FLOW:
            return flow_sheet(carrier) is not None
        if doc_type == PFMEA:
            return pfmea_sheet(carrier, fallback=False) is not None
        return scl_sheet(carrier) is not None

    with open_related_carriers(batch, proof.carrier, doc_type, identifies=identifies, single=single) as (carriers, outcome):
        if outcome is not None:
            proof.outcomes.append(outcome)
        yield carriers


def part_identity(
    proof: Proof,
    ref_carrier: CarrierWorkbook,
    left_sheets: Sequence[Worksheet],
    right_sheets: Sequence[Worksheet],
    *,
    batch: GroupContextInput | None = None,
    target_role: str = "",
    peer_doc_type: PpapDocumentType | None = None,
    left_header_end: int | None = None,
    left_cover: Worksheet | None = None,
) -> bool:
    """Known mismatches stop the comparison; absent identities keep an otherwise good result open."""

    def read(
        carrier: CarrierWorkbook, sheets: Sequence[Worksheet], header_end: int | None = None
    ) -> tuple[dict[str, tuple[str, EvidenceSource]] | None, dict[str, set[str]], tuple[EvidenceSource, ...]]:
        readings: dict[str, tuple[str, EvidenceSource]] = {}
        levels: dict[str, set[str]] = {}
        sources: list[EvidenceSource] = []
        ambiguous = False
        for sheet in sheets:
            if sheet.sheet_state != "visible":
                continue
            for entry in part_number_fields(sheet, header_end=header_end):
                source = cell(carrier, sheet, entry.row, entry.column).source
                sources.append(source)
                if entry.level_header and isinstance(source.locator, ExcelCell):
                    heading = cell(carrier, sheet, *entry.level_header).source
                    if isinstance(heading.locator, ExcelCell):
                        area = ExcelRange(sheet=sheet.title, start=heading.locator.cell, end=source.locator.cell)
                        excerpt = part_number_field(area, f"{heading.excerpt}\0{source.excerpt}")
                        if excerpt and len(excerpt) <= 500:
                            sources.append(EvidenceSource(file_version_id=carrier.file_version_id, kind="structure", locator=area, excerpt=excerpt))
                if not entry.numbers:
                    ambiguous = True
                for token in entry.numbers:
                    key = part_consensus_key(token)
                    readings.setdefault(key, (token, source))
                    if entry.change_level:
                        levels.setdefault(key, set()).add(part_consensus_key(entry.change_level))
        return None if ambiguous else readings, levels, tuple(dict.fromkeys(sources))

    left, left_levels, left_sources = read(proof.carrier, left_sheets, left_header_end)
    if not left_sources and left_cover is not None:
        left, left_levels, left_sources = read(proof.carrier, (left_cover,))
    right, right_levels, right_sources = read(ref_carrier, right_sheets)
    peer_id = ref_carrier.file_version_id
    if left is None or right is None:
        proof.gap("零件号与最新更改水平无法唯一分开，需核实两份原件的对应关系", *left_sources, *right_sources)
        return False
    if left and right and left.keys().isdisjoint(right):
        single_parts = len(left) == len(right) == 1
        if single_parts and peer_doc_type == PpapDocumentType.PROCESS_SPECIAL_CHARACTERISTIC_LIST:
            # Check the entire part column before treating a list as a single part.
            single_parts = all(len(worksheet_part_keys(sheet)) <= 1 for sheet in right_sheets)
        if peer_doc_type is not None and single_parts:
            peer_doc_name = peer_doc_type.get_type_name()
            ((left_raw, left_src),) = left.values()
            ((right_raw, right_src),) = right.values()
            own_version = proof.carrier.file_version_id
            if not all(any(part_number_in_excerpt(raw, s.excerpt) for s in sites) for raw, sites in ((left_raw, left_sources), (right_raw, right_sources))):
                proof.gap("未能在关联原件中分别核实完整零件号，无法判定件号是否相同", *left_sources, *right_sources)
                return False
            if has_batch_part_consensus(batch, own_version=own_version, own_part=left_raw, peer_version=peer_id, peer_part=right_raw):
                candidate = SupplyDefect(
                    point_id=unique_point_id(proof.points, f"wrong-document:{peer_doc_name}:{peer_id}"),
                    merge_scope="batch",
                    mode="wrong_part",
                    document=peer_doc_name,
                    part_number=left_raw,
                    found_part_number=right_raw,
                    checked_versions=tuple(sorted({own_version, *(batch.by_audit_id if batch else ())})),
                    sources=(*left_sources, *right_sources),
                )
                proof.outcomes.append(Violated(defect=candidate))
                return False
            if target_role and all("".join(raw.split()) in "".join(source.excerpt.split()) for raw, source in ((left_raw, left_src), (right_raw, right_src))):
                criterion = part_identity_criterion(target_role, peer_doc_name)
                checkpoint = criterion.checkpoint(unique_point_id(proof.points, f"part-mismatch:{peer_id}"), "零件号", left=Read(left_raw, left_src), right=Read(right_raw, right_src))
                proof.relation_checks.append(checkpoint)
                proof.outcomes.append(Violated(defect=checkpoint.violation(extra_sources=tuple(s for s in (*left_sources, *right_sources) if s not in {left_src, right_src}))))
                return False
        proof.outcomes.append(
            violated_scope(
                proof.carrier,
                point_id=unique_point_id(proof.points, f"part-mismatch:{peer_id}"),
                merge_scope="file",
                requirement="提交同一零件号的关联资料",
                observation="源错配：请上传同零件号的待审文件进行审核",
                rule_text=proof.rule_text,
                sources=(*left_sources, *right_sources),
            )
        )
        return False
    if any(left_levels[key] != right_levels[key] for key in left_levels.keys() & right_levels.keys()):
        proof.outcomes.append(
            violated_scope(
                proof.carrier,
                point_id=unique_point_id(proof.points, f"ecl-mismatch:{peer_id}"),
                merge_scope="file",
                requirement="提交同一工程更改水平的关联资料",
                observation="同零件号的工程更改水平不一致",
                rule_text=proof.rule_text,
                sources=(*left_sources, *right_sources),
            )
        )
        return False
    if not left or not right:
        proof.outcomes.append(
            undetermined_unread(
                proof.carrier,
                point_id=unique_point_id(proof.points, f"part-unread:{peer_id}"),
                merge_scope="file",
                scope_label="关联资料零件号",
                reason="缺少可定位的关联零件号，无法确认两份文件的对应关系",
                sources=(*left_sources, *right_sources),
            )
        )
    else:
        proof.met(*left_sources, *right_sources)
    return True


def require_cross_rows(proof: Proof, table: Rows, name: str, carrier: CarrierWorkbook) -> bool:
    if table.rows:
        if table.unread:
            proof.gap(f"{name}有无法读取的比对单元格", *table.unread)
        return True
    if carrier.source_format == "pdf":
        # As for a table not found: a conversion that shows no such rows does not prove the original has none.
        proof.missing_sheet(carrier, "", *table.sources)
    else:
        proof.miss(f"{name}无法识别必要列结构或明细行", *(table.sources or (file_source(carrier),)))
    return False


def operation_tables(carrier: CarrierWorkbook, batch: GroupContextInput, rule: str, each: OperationCoverage) -> SelectedOperations:
    proof = Proof(carrier, rule, f"核对{each.target}与过程流程图中的工序")
    plan = each.target == "控制计划"
    with related(proof, batch, FLOW) as references:
        if not references:
            return SelectedOperations(tuple(proof.outcomes))
        (reference,) = references
        flow_ws = flow_sheet(reference)
        target_ws = cp_sheet(carrier) if plan else pfmea_sheet(carrier)
        if flow_ws is None:
            proof.missing_sheet(reference, "缺少过程流程图，请补充。过程流程图无法识别必要列结构")
        elif target_ws is None:
            proof.missing_sheet(carrier, f"缺少{each.target}，请补充")
        elif not plan or part_identity(proof, reference, (target_ws,), (flow_ws,), batch=batch, target_role=each.target, peer_doc_type=FLOW):
            keys = ("operation_no", "operation_name")
            flow_columns = PFMEA_FLOW_FIELDS if each.marks else FLOW_FIELDS
            flow = cross_rows(reference, flow_columns, keys if plan else ("operation_name",), sheets=(flow_ws,))
            target_columns = {key: CP_FIELDS[key] for key in keys} if plan else PFMEA_SELF_FIELDS if each.marks else {"process_step": PFMEA_SELF_FIELDS["process_step"]}
            target = cross_rows(carrier, target_columns, keys if plan else ("process_step",), sheets=(target_ws,))
            first = require_cross_rows(proof, flow, "过程流程图", reference)
            second = require_cross_rows(proof, target, each.target, carrier)
            if first and second:
                left = _operations(flow, "flow", special=bool(each.marks))
                right = _operations(target, "plan" if plan else "step", special=bool(each.marks))
                if (left.rows and right.rows) or each.marks:
                    return SelectedOperations(tuple(proof.outcomes), (left, right))
                if not flow.unread and not target.unread:
                    proof.miss(f"过程流程图或{each.target}未提取到有效工序数据", *cross_witnesses(flow, target))
        return SelectedOperations(tuple(proof.outcomes), relation_checks=tuple(proof.relation_checks))


def header_problem(proof: Proof, scope: ReadScope, observation: str) -> None:
    if failure := next((item for item in scope.unread if not isinstance(item, MissingTableHeader)), None):
        proof.gap(failure.reason, *failure.sources)
    else:
        proof.miss(observation, *scope.searched_sources)
